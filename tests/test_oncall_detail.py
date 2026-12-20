import json
import pytest
import respx
from tests.conftest import call_tool
from betterstack_mcp.api_client import BetterStackClient

PREFIX = "betterstack_get_oncall_"
BASE = "https://uptime.betterstack.com/api/v7/on-call-schedules/3"


@pytest.mark.parametrize("event", [True, False])
async def test_project(mcp, credentials, event):
    name = PREFIX + ("event" if event else "schedule")
    args = {"schedule_id": "3"}
    if event:
        args["event_id"] = "4"
    result = (
        {"id": "4", "starts_at": "start", "ends_at": "end"}
        if event
        else {"id": "3", "name": "name"}
    )
    body = (
        {**result, "users": ["hidden"]}
        if event
        else {"data": {"id": "3", "attributes": {"name": "name", "extra": "hidden"}}}
    )
    with respx.mock as router:
        router.get(BASE + ("/events/4" if event else "")).respond(json=body)
        assert json.loads(await call_tool(mcp, name, args)) == {"data": result}


@pytest.mark.parametrize("value", ["../me", "0", "", "1/2", "3?x", "3%20"])
async def test_bad_id(mcp, credentials, value):
    assert "invalid_argument" in await call_tool(
        mcp, PREFIX + "schedule", {"schedule_id": value}
    )


async def test_custom_base():
    async with BetterStackClient("mock", "https://example.invalid/api/v2") as client:
        with pytest.raises(ValueError):
            await client.oncall_detail("3")


async def test_redirect(mcp, credentials):
    with respx.mock as router:
        router.get(BASE).respond(
            302,
            headers={"Location": "https://example.invalid"},
            json={"data": {"id": "3", "attributes": {"name": "hidden"}}},
        )
        result = await call_tool(mcp, PREFIX + "schedule", {"schedule_id": "3"})
        assert "upstream_error" in result and "hidden" not in result


async def test_no_context(mcp):
    assert "not_configured" in await call_tool(
        mcp, PREFIX + "schedule", {"schedule_id": "3"}
    )
