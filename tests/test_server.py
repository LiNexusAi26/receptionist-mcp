"""End-to-end: a real MCP client talking to the server in memory."""

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from mcp.client import Client

from receptionist_mcp import ReceptionistStore, create_server, load_config

CONFIG = Path(__file__).resolve().parents[1] / "config" / "business.example.json"
NOW = datetime(2026, 12, 7, 7, 0, tzinfo=ZoneInfo("America/New_York"))

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def server():
    cfg = load_config(CONFIG)
    return create_server(cfg, ReceptionistStore(cfg, ":memory:", now=lambda: NOW))


def payload(result):
    assert not result.is_error, result.content
    if result.structured_content is not None:
        return result.structured_content.get("result", result.structured_content)
    return json.loads(result.content[0].text)


async def test_lists_tools_resources_prompts(server):
    async with Client(server) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert set(tools) == {
            "get_business_info", "check_availability", "lookup_caller", "book_appointment",
            "reschedule_appointment", "cancel_appointment", "take_message", "escalate_to_human",
        }
        assert tools["lookup_caller"].annotations.read_only_hint is True
        assert tools["cancel_appointment"].annotations.destructive_hint is True
        uris = {str(r.uri) for r in (await client.list_resources()).resources}
        assert {"business://info", "business://messages"} <= uris
        prompts = [p.name for p in (await client.list_prompts()).prompts]
        assert "receptionist_system_prompt" in prompts


async def test_full_call_flow(server):
    async with Client(server) as client:
        caller = payload(await client.call_tool("lookup_caller", {"phone": "(404) 555-0123"}))
        assert caller["known_caller"] is False

        avail = payload(await client.call_tool("check_availability",
                                               {"service_id": "diagnostic", "date": "2026-12-08"}))
        first = avail["slots"][0]

        booked = payload(await client.call_tool("book_appointment", {
            "phone": "(404) 555-0123", "name": "Dana", "service_id": "diagnostic",
            "starts_at": first, "notes": "AC blowing warm air",
        }))
        assert booked["confirmed"] is True

        again = payload(await client.call_tool("lookup_caller", {"phone": "4045550123"}))
        assert again["name"] == "Dana" and len(again["upcoming_appointments"]) == 1


async def test_errors_come_back_as_tool_errors(server):
    async with Client(server) as client:
        result = await client.call_tool("check_availability", {"service_id": "plumbing"})
        assert result.is_error
        assert "Unknown service" in result.content[0].text
