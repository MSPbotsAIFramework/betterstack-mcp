"""Adapter/registration tests for the spec-generated BetterStack tools (SpecClient, grant gate, retry rules)."""
import json

import httpx
import pytest

from betterstack_mcp.api_client import BetterStackAPIError, BetterStackClient, SpecClient
from betterstack_mcp.server import RequestCredentials, _credentials, build_mcp
from betterstack_mcp.tools.generated_ops import OPS

BASE = "https://uptime.betterstack.com/api/v2"
_ORIG = httpx.AsyncClient


def _install(monkeypatch, handler):
    """Make every BetterStackClient use a MockTransport."""
    class Patched(_ORIG):
        def __init__(self, *a, **k):
            k["transport"] = httpx.MockTransport(handler)
            super().__init__(*a, **k)

    monkeypatch.setattr("betterstack_mcp.api_client.httpx.AsyncClient", Patched)


def _spec():
    return SpecClient(lambda: BetterStackClient("tok", BASE))


@pytest.mark.asyncio
async def test_spec_client_uses_origin_bearer_and_json_body(monkeypatch):
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json={"data": []})

    _install(monkeypatch, handler)
    await _spec().request("POST", "/api/v6/monitors", params={"team_id": "t1"}, json_body={"url": "https://x"}, headers={"Authorization": "evil", "X-Foo": "1"})
    r = seen[0]
    assert str(r.url) == "https://uptime.betterstack.com/api/v6/monitors?team_id=t1"
    assert r.headers["Authorization"] == "Bearer tok" and r.headers["X-Foo"] == "1"
    assert json.loads(r.content) == {"url": "https://x"}


@pytest.mark.asyncio
async def test_telemetry_marker_goes_to_telemetry_host(monkeypatch):
    seen = []
    _install(monkeypatch, lambda req: (seen.append(req), httpx.Response(200, json={}))[1])
    await _spec().request("GET", "/@telemetry/api/v7/sources")
    assert str(seen[0].url) == "https://telemetry.betterstack.com/api/v7/sources"
    assert seen[0].headers["Authorization"] == "Bearer tok"


@pytest.mark.asyncio
async def test_write_retries_only_429_and_never_5xx_or_timeout(monkeypatch):
    calls = {"n": 0}

    def h429(req):
        calls["n"] += 1
        return httpx.Response(429, json={}) if calls["n"] < 3 else httpx.Response(200, json={"ok": 1})

    _install(monkeypatch, h429)
    assert await _spec().request("POST", "/api/v6/monitors", json_body={}) == {"ok": 1} and calls["n"] == 3

    calls["n"] = 0
    _install(monkeypatch, lambda req: (calls.__setitem__("n", calls["n"] + 1), httpx.Response(503, json={}))[1])
    with pytest.raises(BetterStackAPIError) as ei:
        await _spec().request("DELETE", "/api/v6/monitors/1")
    assert ei.value.status_code == 503 and calls["n"] == 1

    calls["n"] = 0

    def boom(req):
        calls["n"] += 1
        raise httpx.ReadTimeout("t")

    _install(monkeypatch, boom)
    with pytest.raises(BetterStackAPIError):
        await _spec().request("PATCH", "/api/v6/monitors/1", json_body={})
    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_get_still_retries_5xx(monkeypatch):
    calls = {"n": 0}

    def h(req):
        calls["n"] += 1
        return httpx.Response(502, json={}) if calls["n"] == 1 else httpx.Response(200, json={"a": 1})

    _install(monkeypatch, h)
    assert await _spec().request("GET", "/api/v6/monitors") == {"a": 1} and calls["n"] == 2


@pytest.mark.asyncio
async def test_generated_tools_registered_only_behind_grant():
    names = {t.name for t in await build_mcp().list_tools()}
    assert not any(o["name"] in names for o in OPS)
    assert "betterstack_list_monitors" in names
    gated = {t.name: t for t in await build_mcp(check_grant=lambda n: True).list_tools()}
    served = [o for o in OPS if o["cls"] == "read"]
    assert served and all(o["name"] in gated and gated[o["name"]].meta["requiresExplicitGrant"] is True for o in served)
    assert not any(o["name"] in gated for o in OPS if o["cls"] != "read")  # only plain reads are registered


@pytest.mark.asyncio
async def test_generated_write_end_to_end_confirm_and_envelope(monkeypatch):
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(429, json={"errors": "slow"})

    _install(monkeypatch, handler)
    tok = _credentials.set(RequestCredentials(token="tok", base_url=BASE))
    try:
        from mcp.server.fastmcp import FastMCP

        from betterstack_mcp.api_client import SpecClient
        from betterstack_mcp.server import get_client
        from betterstack_mcp.tools import generated

        mcp = FastMCP("t")
        generated.register(mcp, lambda: SpecClient(get_client), check_grant=lambda n: True, served=("read", "restricted_read", "write", "high_risk"))
        name = next(o["name"] for o in OPS if o["method"] == "POST" and o["path"] == "/api/v8/incidents/{id}/resolve")
        content, _ = await mcp.call_tool(name, {"id": "5", "confirm": True})
        err = json.loads(content[0].text)["error"]
        assert err["code"] == "rate_limited" and err["retryable"] is False
        assert all(r.method == "POST" and r.url.path == "/api/v8/incidents/5/resolve" for r in seen)
    finally:
        _credentials.reset(tok)
