"""Thin async wrapper around BetterStack's Uptime/Incidents REST API.

One instance is created per inbound /mcp request (see server.py's
credential middleware) and reused for every upstream call made while
handling that request -- never cached across requests, never shared
between tenants (vendor-mcp-development SOP section 3.4 / section 5).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

import httpx

from betterstack_mcp.errors import BetterStackAPIError
from betterstack_mcp.telemetry import current_request_id

logger = logging.getLogger("betterstack_mcp.api_client")

CONNECT_TIMEOUT_S = 5.0
READ_TIMEOUT_S = 30.0
MAX_RETRIES = 3
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
DEFAULT_RETRY_AFTER_S = 2.0
MAX_BACKOFF_S = 20.0

# Indirection so tests can patch out the backoff wait without touching the
# global asyncio.sleep used elsewhere in the process.
_sleep = asyncio.sleep


class BetterStackClient:
    """Async client for one request's worth of BetterStack API calls."""

    def __init__(self, token: str, base_url: str) -> None:
        self._token = token
        self._http = httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(connect=CONNECT_TIMEOUT_S, read=READ_TIMEOUT_S, write=READ_TIMEOUT_S, pool=READ_TIMEOUT_S),
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> "BetterStackClient":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def oncall_detail(self, schedule_id: str, event_id: str | None = None):
        """Use the pinned v7 paths on the same official host as this v2 connection."""
        import re

        base = self._http.base_url
        if str(base) not in {
            "https://uptime.betterstack.com/api/v2/",
            "https://incidents.betterstack.com/api/v2/",
        }:
            raise ValueError("Unsupported connection")
        parts = [schedule_id] if event_id is None else [schedule_id, event_id]
        if not all(re.fullmatch(r"[1-9][0-9]{0,18}", part) for part in parts):
            raise ValueError("Expected positive decimal IDs")
        path = f"/api/v7/on-call-schedules/{schedule_id}"
        if event_id is not None:
            path += f"/events/{event_id}"
        return await self.request("GET", str(base.copy_with(path=path)))

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | list[Any] | None = None,
        headers: dict[str, str] | None = None,
        url: str | None = None,
        only_429: bool = False,
        vendor_reason: bool = False,
    ) -> dict[str, Any] | None:
        """Issue one request with limited retry on 429/5xx, backoff + Retry-After.

        Every attempt is logged at request scope (request_id from
        ``telemetry.current_request_id()``) with the path, outcome, status
        code (when there is one), and this call's running duration -- on
        the success path too, not just on warning/retry (SOP section 6).
        ``only_429`` (spec-generated write tools): retry on 429 only and never after a
        timeout/network error, so a write whose outcome is unknown is not replayed.
        ``url`` is an absolute URL overriding base_url + path (the v3+ API paths live
        beside, not under, the configured /api/v2 base).
        Never logs the request/response body or the credential header; see
        ``_safe_message`` for the one place an upstream body is touched.
        """
        request_id = current_request_id()
        write = method.upper() not in ("GET", "HEAD")
        only_429 = only_429 or write  # a change is never replayed after a timeout, network error or 5xx
        start = time.monotonic()
        attempt = 0
        last_exc: BetterStackAPIError | None = None
        while attempt <= MAX_RETRIES:
            try:
                response = await self._http.request(method, url or path, params=params, json=json_body, headers=headers)
            except httpx.TimeoutException:
                last_exc = BetterStackAPIError(f"Request to {path} timed out", status_code=None)
                if only_429:
                    raise last_exc
                logger.warning(
                    "request_id=%s method=%s path=%s attempt=%s outcome=timeout",
                    request_id, method, path, attempt,
                )
            except httpx.TransportError as exc:
                last_exc = BetterStackAPIError(f"Network error calling {path}: {type(exc).__name__}", status_code=None)
                if only_429:
                    raise last_exc
                logger.warning(
                    "request_id=%s method=%s path=%s attempt=%s outcome=network_error error=%s",
                    request_id, method, path, attempt, type(exc).__name__,
                )
            else:
                if response.is_success:
                    duration_ms = (time.monotonic() - start) * 1000
                    logger.info(
                        "request_id=%s method=%s path=%s attempt=%s status=%s duration_ms=%.1f outcome=ok",
                        request_id, method, path, attempt, response.status_code, duration_ms,
                    )
                    if write and response.status_code == 204:
                        return {"no_content": True}  # a real 204 confirms a change; an empty 200 does not
                    if response.status_code == 204 or not response.content:
                        return None
                    try:
                        return response.json()
                    except ValueError:
                        if write:  # a change answered with something that is not JSON confirms nothing
                            return {"raw_response": response.text[:200]}
                        raise
                retryable = {429} if only_429 else RETRYABLE_STATUS
                if response.status_code not in retryable or attempt == MAX_RETRIES:
                    duration_ms = (time.monotonic() - start) * 1000
                    logger.warning(
                        "request_id=%s method=%s path=%s attempt=%s status=%s duration_ms=%.1f outcome=error",
                        request_id, method, path, attempt, response.status_code, duration_ms,
                    )
                    message = _safe_message(response, with_reason=write or vendor_reason)
                    raise BetterStackAPIError(message, status_code=response.status_code)
                last_exc = BetterStackAPIError(_safe_message(response), status_code=response.status_code)
                delay = _retry_delay(response, attempt)
                logger.warning(
                    "request_id=%s method=%s path=%s attempt=%s status=%s outcome=retrying delay_s=%.1f",
                    request_id, method, path, attempt, response.status_code, delay,
                )
                await _sleep(delay)
                attempt += 1
                continue
            attempt += 1
            if attempt > MAX_RETRIES:
                break
            await _sleep(_retry_delay(None, attempt))
        duration_ms = (time.monotonic() - start) * 1000
        logger.warning(
            "request_id=%s method=%s path=%s attempt=%s duration_ms=%.1f outcome=exhausted",
            request_id, method, path, attempt, duration_ms,
        )
        assert last_exc is not None
        raise last_exc


def _retry_delay(response: httpx.Response | None, attempt: int) -> float:
    if response is not None:
        retry_after = response.headers.get("Retry-After")
        if retry_after is not None:
            try:
                return min(float(retry_after), MAX_BACKOFF_S)
            except ValueError:
                pass
    backoff = DEFAULT_RETRY_AFTER_S * (2**attempt)
    return min(backoff, MAX_BACKOFF_S)


def _reason(response: httpx.Response) -> str:
    """The vendor's own short reason for a 4xx refusal (its `errors` / `error` / `message` field), else empty."""
    if not 400 <= response.status_code < 500:
        return ""
    try:
        body = response.json()
    except ValueError:
        return ""
    found = body.get("errors", body.get("error", body.get("message"))) if isinstance(body, dict) else None
    if found is None:
        return ""
    text = found if isinstance(found, str) else json.dumps(found, ensure_ascii=False, separators=(",", ":"))
    return text[:300]


def _safe_message(response: httpx.Response, with_reason: bool = False) -> str:
    """Build an error message that never echoes the full upstream body (SOP section 4.2); 4xx may add the vendor's short reason."""
    message = f"BetterStack API returned HTTP {response.status_code} for {response.request.method} {response.request.url.path}"
    reason = _reason(response) if with_reason else ""
    return f"{message}: {reason}" if reason else message


TELEMETRY_MARK = "/@telemetry"
DEFAULT_TELEMETRY_ORIGIN = "https://telemetry.betterstack.com"
_AUTH_HEADERS = frozenset({"authorization", "accept", "host", "content-length"})


class SpecClient:
    """Adapter the spec-generated tools (tools/generated.py) call: ``request(method, path, params=, json_body=)``.

    Generated paths are the spec's full paths (``/api/v8/incidents``), so they are sent to the
    origin of the configured base URL, not under its ``/api/v2`` suffix. Paths marked
    ``/@telemetry`` belong to the Telemetry API (its own host). Credentials stay in
    BetterStackClient (one client per call, closed afterwards). Writes retry on 429 only.
    """

    def __init__(self, client_factory, telemetry_origin: str = DEFAULT_TELEMETRY_ORIGIN) -> None:
        self._factory = client_factory
        self._telemetry_origin = telemetry_origin.rstrip("/")

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
        side_effect: bool = False,
    ) -> Any:
        from urllib.parse import urlsplit

        safe = {k: v for k, v in (headers or {}).items() if k.lower() not in _AUTH_HEADERS}
        async with self._factory() as client:
            if path.startswith(TELEMETRY_MARK + "/"):
                url = self._telemetry_origin + path[len(TELEMETRY_MARK):]
            else:
                parts = urlsplit(str(client._http.base_url))
                url = f"{parts.scheme}://{parts.netloc}{path}"
            return await client.request(
                method, path, params=params, json_body=json_body, headers=safe or None, url=url,
                only_429=(method != "GET" or side_effect),
                vendor_reason=True,
            )
