"""Simulate one inbound call against the server over stdio, the way a voice agent would.

    python examples/demo_call.py
"""

import asyncio
import json
import sys
import tempfile
from pathlib import Path

from mcp import StdioServerParameters
from mcp.client import Client

ROOT = Path(__file__).resolve().parents[1]


def show(step: str, result) -> dict:
    data = result.structured_content or json.loads(result.content[0].text)
    data = data.get("result", data)
    print(f"\n--> {step}\n{json.dumps(data, indent=2)}")
    return data


async def main() -> None:
    db = Path(tempfile.mkdtemp()) / "demo.db"
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "receptionist_mcp", "--config", str(ROOT / "config/business.example.json"), "--db", str(db)],
        env={"PYTHONPATH": str(ROOT / "src")},
    )
    async with Client(params) as client:
        tools = await client.list_tools()
        print("Tools:", ", ".join(t.name for t in tools.tools))

        phone = "(404) 555-0123"
        show("Caller ID lookup", await client.call_tool("lookup_caller", {"phone": phone}))
        slots = show("Caller: 'My AC is blowing warm air. When can someone come out?'",
                     await client.call_tool("check_availability", {"service_id": "diagnostic"}))["slots"]
        booked = show(f"Caller accepts {slots[0]}", await client.call_tool("book_appointment", {
            "phone": phone, "name": "Dana Brooks", "service_id": "diagnostic",
            "starts_at": slots[0], "notes": "AC blowing warm air, upstairs unit",
        }))
        show("Same caller phones back later", await client.call_tool("lookup_caller", {"phone": "4045550123"}))
        show("Caller: 'Can we push it 30 minutes?'", await client.call_tool("reschedule_appointment", {
            "appointment_id": booked["appointment_id"], "new_starts_at": slots[1],
        }))
        err = await client.call_tool("book_appointment", {
            "phone": "4045550999", "name": "Lee", "service_id": "diagnostic", "starts_at": slots[1],
        })
        print(f"\n--> Another caller tries the same slot\nerror={err.is_error}: {err.content[0].text}")
        show("Caller: 'There's a gas smell near the furnace'", await client.call_tool("escalate_to_human", {
            "phone": "4045550777", "reason": "Gas smell near furnace", "urgency": "emergency",
        }))


if __name__ == "__main__":
    asyncio.run(main())
