"""Changes are sent once and report an unknown outcome as unknown; secrets stay out of plain tools."""
import json

import httpx
import pytest
import respx

from betterstack_mcp.server import build_mcp
from betterstack_mcp.tools.generated_ops import OPS
from tests.conftest import TEST_BASE_URL, call_tool

ORIGIN = "https://uptime.betterstack.com"
OLD_WRITES = [
    ("betterstack_create_monitor", {"url": "https://x.example", "monitor_type": "status", "pronounceable_name": "x"}, "POST", "/monitors"),
    ("betterstack_update_monitor", {"id": "1", "paused": True}, "PATCH", "/monitors/1"),
    ("betterstack_delete_monitor", {"id": "1"}, "DELETE", "/monitors/1"),
    ("betterstack_acknowledge_incident", {"id": "1"}, "POST", "/incidents/1/acknowledge"),
    ("betterstack_resolve_incident", {"id": "1"}, "POST", "/incidents/1/resolve"),
]
OK = {"data": {"id": "1", "attributes": {}}}


def _env(text):
    return json.loads(text)["error"]


@pytest.mark.parametrize("name,args,method,path", OLD_WRITES)
@pytest.mark.parametrize("resp", [
    httpx.Response(500, json={}), httpx.Response(503, text="x"), httpx.Response(302, headers={"Location": "https://e.example/"}),
    httpx.ReadTimeout("t"), httpx.ConnectError("c"),
])
async def test_old_write_unknown_outcome_is_not_retryable_and_sent_once(mcp, credentials, betterstack_api, name, args, method, path, resp):
    kw = {"side_effect": resp} if isinstance(resp, Exception) else {"return_value": resp}
    route = betterstack_api.route(method=method, url=TEST_BASE_URL + path).mock(**kw)
    err = _env(await call_tool(mcp, name, args))
    assert err["retryable"] is False and "may already have been carried out" in err["message"]
    assert route.call_count == 1


@pytest.mark.parametrize("name,args,method,path", OLD_WRITES[:2] + OLD_WRITES[3:])
@pytest.mark.parametrize("resp", [httpx.Response(200, text="<html>ok</html>"), httpx.Response(200), httpx.Response(200, json={})])
async def test_old_write_empty_or_non_json_success_confirms_nothing(mcp, credentials, betterstack_api, name, args, method, path, resp):
    route = betterstack_api.route(method=method, url=TEST_BASE_URL + path).mock(return_value=resp)
    err = _env(await call_tool(mcp, name, args))
    assert err["retryable"] is False and "may already have been carried out" in err["message"]
    assert route.call_count == 1


async def test_old_delete_non_json_200_is_unknown(mcp, credentials, betterstack_api):
    betterstack_api.delete(TEST_BASE_URL + "/monitors/1").mock(return_value=httpx.Response(200, text="<html>"))
    assert "may already" in _env(await call_tool(mcp, "betterstack_delete_monitor", {"id": "1"}))["message"]


@pytest.mark.parametrize("name,args,method,path", OLD_WRITES)
async def test_old_write_429_not_run_and_4xx_reason(mcp, credentials, betterstack_api, name, args, method, path):
    route = betterstack_api.route(method=method, url=TEST_BASE_URL + path).mock(return_value=httpx.Response(429, json={}))
    err = _env(await call_tool(mcp, name, args))
    assert err["retryable"] is True and "Nothing was changed" in err["message"]  # 429 was not run, so the client may repeat it
    route.mock(return_value=httpx.Response(422, json={"errors": "Url is invalid"}))
    err = _env(await call_tool(mcp, name, args))
    assert err["code"] == "invalid_argument" and err["retryable"] is False and "Url is invalid" in err["message"]


def _grant_mcp():
    return build_mcp(check_grant=lambda n: True)


def _op(name):
    return next(o for o in OPS if o["name"] == name)


async def test_generated_4xx_shows_vendor_reason(credentials, betterstack_api):
    route = betterstack_api.post(ORIGIN + "/api/v8/incidents/5/resolve").mock(return_value=httpx.Response(422, json={"errors": "Already resolved"}))
    err = _env(await call_tool(_grant_mcp(), "betterstack_resolve_incident_9039fc", {"id": "5"}))
    assert "Already resolved" in err["message"] and err["retryable"] is False and route.call_count == 1


async def test_generated_non_json_and_redirect_on_write_are_unknown(credentials, betterstack_api):
    route = betterstack_api.post(ORIGIN + "/api/v8/incidents/5/resolve").mock(return_value=httpx.Response(200, text="<html>"))
    mcp = _grant_mcp()
    assert "may already" in _env(await call_tool(mcp, "betterstack_resolve_incident_9039fc", {"id": "5"}))["message"]
    route.mock(return_value=httpx.Response(301, headers={"Location": "https://e.example/"}))
    err = _env(await call_tool(mcp, "betterstack_resolve_incident_9039fc", {"id": "5"}))
    assert err["retryable"] is False and "may already" in err["message"]


MONITOR = {"data": {"id": "1", "type": "monitor", "attributes": {
    "url": "https://x.example", "pronounceable_name": "x", "auth_username": "bob", "auth_password": "hunter2",
    "request_headers": [{"name": "Authorization", "value": "Bearer abc"}], "request_body": "pw=1", "playwright_script": "s"}}}


async def test_plain_tool_withholds_credentials(credentials, betterstack_api):
    betterstack_api.get(ORIGIN + "/api/v6/monitors/1").mock(return_value=httpx.Response(200, json=MONITOR))
    text = await call_tool(_grant_mcp(), "betterstack_get_monitor_72dce8", {"id": "1"})
    for leaked in ("hunter2", "bob", "Bearer", "pw=1", "auth_", "request_headers", "playwright"):
        assert leaked not in text
    assert "https://x.example" in text


HEARTBEAT = {"data": {"id": "9", "type": "heartbeat", "attributes": {"name": "hb", "url": "https://uptime.betterstack.com/api/v1/heartbeat/SECRETTOKEN" + "x" * 700}}}
SECRET_GET = {
    "betterstack_get_heartbeat": ("/api/v5/heartbeats/9", HEARTBEAT),
}


async def test_secret_tool_returns_url_whole_and_says_so(credentials, betterstack_api):
    mcp = _grant_mcp()
    betterstack_api.get(ORIGIN + "/api/v5/heartbeats/9").mock(return_value=httpx.Response(200, json=HEARTBEAT))
    text = await call_tool(mcp, "betterstack_get_heartbeat", {"id": "9"})
    assert "SECRETTOKEN" + "x" * 700 in text
    tool = next(t for t in await mcp.list_tools() if t.name == "betterstack_get_heartbeat")
    assert tool.description.startswith("Returns a password / secret in plain text.")


async def test_other_tools_do_not_carry_the_secret_url(credentials, betterstack_api):
    mcp = _grant_mcp()
    listing = {"data": [HEARTBEAT["data"]], "pagination": {}}
    betterstack_api.get(ORIGIN + "/api/v5/heartbeats").mock(return_value=httpx.Response(200, json=listing))
    betterstack_api.patch(ORIGIN + "/api/v5/heartbeats/9").mock(return_value=httpx.Response(200, json=HEARTBEAT))
    betterstack_api.post(ORIGIN + "/api/v5/heartbeats").mock(return_value=httpx.Response(200, json=HEARTBEAT))
    for name, args in (("betterstack_list_heartbeat", {}), ("betterstack_update_heartbeat", {"id": "9", "body": {"name": "n"}}),
                       ("betterstack_create_heartbeat", {"body": {"name": "n"}})):
        text = await call_tool(mcp, name, args)
        assert "SECRETTOKEN" not in text and '"hb"' in text, name


async def test_integration_urls_withheld_by_plain_tools(credentials, betterstack_api):
    body = {"data": {"id": "3", "attributes": {"name": "wh", "url": "https://hooks.example/SECRET", "token": "t0k"}}}
    betterstack_api.get(ORIGIN + "/api/v4/outgoing-webhook-integrations/3").mock(return_value=httpx.Response(200, json=body))
    text = await call_tool(_grant_mcp(), "betterstack_get_incidents_outgoing_webhook_integration", {"id": "3"})
    assert "SECRET" not in text and "t0k" not in text and "wh" in text


def test_secret_tools_are_restricted_and_described():
    secret = {"betterstack_get_heartbeat", "betterstack_get_incidents_incoming_webhook_integration",
              "betterstack_get_incidents_incoming_email_integration"}
    assert {o["name"] for o in OPS if o["cls"] == "restricted_read"} >= secret


async def test_descriptions_say_effect_and_untested():
    tools = {t.name: t for t in await _grant_mcp().list_tools()}
    d = tools["betterstack_delete_monitor_7ceb38"].description
    assert "cannot be restored" in d and "not yet tested" in d
    assert tools["betterstack_delete_monitor_7ceb38"].annotations.destructiveHint is True
    assert tools["betterstack_list_incident"].annotations.readOnlyHint is True
    assert "not yet tested" in tools["betterstack_list_incident"].description


async def test_empty_200_to_a_change_is_unknown_but_204_is_done(credentials, betterstack_api):
    mcp = _grant_mcp()
    route = betterstack_api.patch(ORIGIN + "/api/v3/severities/1").mock(return_value=httpx.Response(200))
    assert "may already" in _env(await call_tool(mcp, "betterstack_update_severity", {"id": "1", "body": {"name": "n"}}))["message"]
    route.mock(return_value=httpx.Response(204))
    assert "error" not in json.loads(await call_tool(mcp, "betterstack_update_severity", {"id": "1", "body": {"name": "n"}}))


async def test_old_delete_empty_200_is_unknown(mcp, credentials, betterstack_api):
    route = betterstack_api.delete(TEST_BASE_URL + "/monitors/1").mock(return_value=httpx.Response(200))
    assert "may already" in _env(await call_tool(mcp, "betterstack_delete_monitor", {"id": "1"}))["message"]
    route.mock(return_value=httpx.Response(204))
    assert json.loads(await call_tool(mcp, "betterstack_delete_monitor", {"id": "1"}))["deleted"] is True


async def test_more_secret_shaped_fields_are_withheld(credentials, betterstack_api):
    body = {"data": {"id": "1", "attributes": {"key": "PDKEY", "name": "pd", "headers": [{"name": "X-Auth", "value": "Z"}],
                                               "environment_variables": {"DB": "postgres://u:pw@h/db"}}}}
    betterstack_api.get(ORIGIN + "/api/v3/outgoing-pagerduty-integrations/1").mock(return_value=httpx.Response(200, json=body))
    text = await call_tool(_grant_mcp(), "betterstack_get_incidents_outgoing_pagerduty_integration", {"id": "1"})
    assert "PDKEY" not in text and "X-Auth" not in text and "postgres" not in text and "pd" in text
    upload = {"data": {"id": "1", "attributes": {"upload_url": "https://s3.example/signed?sig=abc", "curl": "curl signed"}}}
    betterstack_api.post(ORIGIN + "/api/v3/file-uploads").mock(return_value=httpx.Response(200, json=upload))
    text = await call_tool(_grant_mcp(), "betterstack_create_file_upload", {"body": {"filename": "a.png"}})
    assert "signed" not in text


async def test_batch_tools_describe_what_they_do():
    tools = {t.name: t for t in await _grant_mcp().list_tools()}
    assert "Deletes every record listed" in tools["betterstack_batch_delete_catalog_record"].description
    assert "Replaces the whole set" in tools["betterstack_batch_replace_catalog_record"].description
