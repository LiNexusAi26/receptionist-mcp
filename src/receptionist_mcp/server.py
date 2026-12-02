"""MCP server exposing receptionist tools to any voice or chat agent.

Run over stdio (Claude Desktop, Claude Code, Pipecat MCP client) or streamable HTTP:

    receptionist-mcp --config config/business.example.json --db receptionist.db
    receptionist-mcp --backend supabase      # reads SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY
    receptionist-mcp --transport streamable-http --port 8000
"""

from __future__ import annotations

import argparse
import functools
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, TypeVar

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from .config import BusinessConfig, ReceptionistError, load_config
from .repository import SQLiteRepository
from .store import ReceptionistStore
from .supabase_repo import SupabaseRepository

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
WRITES = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
DESTRUCTIVE = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False
)

F = TypeVar("F", bound=Callable[..., Any])


def caller_facing_errors(fn: F) -> F:
    """Surface expected problems ("slot taken", "closed Sundays") to the agent as tool errors.

    The SDK hides the text of unexpected exceptions from clients; these messages are meant
    to be read back to the caller, so they're re-raised as ToolError.
    """

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except ReceptionistError as exc:
            raise ToolError(str(exc)) from exc

    return wrapper  # type: ignore[return-value]

Urgency = Literal["low", "normal", "high", "emergency"]

# Bundled in the wheel for pip installs; falls back to the repo copy for source checkouts.
_PKG_CONFIG = Path(__file__).resolve().parent / "business.example.json"
DEFAULT_CONFIG = _PKG_CONFIG if _PKG_CONFIG.exists() else Path(__file__).resolve().parents[2] / "config" / "business.example.json"


def receptionist_instructions(cfg: BusinessConfig) -> str:
    return f"""You are the phone receptionist for {cfg.name}. Times are in {cfg.timezone}.
- Call lookup_caller with the caller's number at the start of every call and greet returning callers by name.
- Before offering times, call check_availability. Offer at most 3 options, spoken naturally ("Tuesday at 9:30 AM").
- Read the time and service back and get a clear yes before calling book_appointment.
- Never invent prices, hours, or policies: use get_business_info.
- Emergencies (no heat in freezing weather, no cooling for vulnerable people, gas smell, water leak at the unit) or a caller asking for a person: call escalate_to_human.
- If you can't help, call take_message so the team can call back.
- Keep replies short. This is a phone call."""


def create_server(config: BusinessConfig, store: ReceptionistStore) -> MCPServer:
    mcp = MCPServer(
        name="receptionist-mcp",
        title=f"{config.name} Receptionist",
        version="0.2.0",
        instructions=receptionist_instructions(config),
    )

    # ---------- read-only ----------

    @mcp.tool(annotations=READ_ONLY)
    @caller_facing_errors
    def get_business_info() -> dict:
        """Business hours, services with durations and prices, address, service area, and FAQ answers."""
        return config.public_info()

    @mcp.tool(annotations=READ_ONLY)
    @caller_facing_errors
    def check_availability(service_id: str, date: str | None = None) -> dict:
        """Open appointment start times for a service.

        Args:
            service_id: Service id from get_business_info (e.g. "diagnostic").
            date: Day to check as YYYY-MM-DD in business-local time. Omit to get the
                next few open slots over the coming week.
        """
        if date:
            slots = store.available_slots(date, service_id)
        else:
            slots = store.next_available(service_id)
        return {
            "service_id": service_id,
            "date": date,
            "timezone": config.timezone,
            "slots": slots,
            "note": None if slots else "No openings. Offer another day or take a message.",
        }

    @mcp.tool(annotations=READ_ONLY)
    @caller_facing_errors
    def lookup_caller(phone: str) -> dict:
        """Look up a caller by phone number: name, notes, and upcoming appointments.

        Args:
            phone: Caller's phone number in any format (caller ID).
        """
        return store.lookup_caller(phone)

    # ---------- writes ----------

    @mcp.tool(annotations=WRITES)
    @caller_facing_errors
    def book_appointment(
        phone: str, name: str, service_id: str, starts_at: str, notes: str | None = None
    ) -> dict:
        """Book an appointment after the caller has confirmed the time and service.

        Args:
            phone: Caller's phone number.
            name: Caller's name.
            service_id: Service id from get_business_info.
            starts_at: Start time from check_availability, ISO-8601 (e.g. "2026-12-08T09:30").
                Times without an offset are read as business-local time.
            notes: Problem description, gate codes, address details, etc.
        """
        return store.book(phone, name, service_id, starts_at, notes)

    @mcp.tool(annotations=WRITES)
    @caller_facing_errors
    def reschedule_appointment(appointment_id: str, new_starts_at: str) -> dict:
        """Move an existing appointment to a new open time (confirm with the caller first).

        Args:
            appointment_id: Id from lookup_caller or book_appointment.
            new_starts_at: New start time from check_availability, ISO-8601.
        """
        return store.reschedule(appointment_id, new_starts_at)

    @mcp.tool(annotations=DESTRUCTIVE)
    @caller_facing_errors
    def cancel_appointment(appointment_id: str, reason: str | None = None) -> dict:
        """Cancel an appointment (confirm with the caller first).

        Args:
            appointment_id: Id from lookup_caller or book_appointment.
            reason: Why the caller is cancelling, if they said.
        """
        return store.cancel(appointment_id, reason)

    @mcp.tool(annotations=WRITES)
    @caller_facing_errors
    def take_message(phone: str, reason: str, urgency: Urgency = "normal", name: str | None = None) -> dict:
        """Leave a callback message for the team when the request can't be handled on the call.

        Args:
            phone: Callback number.
            reason: What the caller needs, in one or two sentences.
            urgency: low, normal, high, or emergency.
            name: Caller's name, if given.
        """
        return store.take_message(phone, reason, urgency, name)

    @mcp.tool(annotations=WRITES)
    @caller_facing_errors
    def escalate_to_human(phone: str, reason: str, urgency: Urgency = "high", name: str | None = None) -> dict:
        """Hand the call to a person: emergencies, complaints, or when the caller asks for a human.

        Returns the number to transfer to. The voice pipeline performs the actual transfer.

        Args:
            phone: Caller's phone number.
            reason: Why the call is being escalated.
            urgency: low, normal, high, or emergency.
            name: Caller's name, if given.
        """
        return store.escalate(phone, reason, urgency, name)

    # ---------- resources & prompts ----------

    @mcp.resource("business://info", mime_type="application/json", description="Public business profile")
    def business_info() -> str:
        return json.dumps(config.public_info(), indent=2)

    @mcp.resource("business://messages", mime_type="application/json",
                  description="Most recent callback messages and escalations, newest first")
    def messages() -> str:
        return json.dumps(store.recent_messages(), indent=2)

    @mcp.prompt(title="Receptionist system prompt")
    def receptionist_system_prompt() -> str:
        """System prompt for a voice agent using these tools."""
        return receptionist_instructions(config)

    return mcp


def main() -> None:
    parser = argparse.ArgumentParser(description="Receptionist MCP server")
    parser.add_argument("--config", default=os.getenv("RECEPTIONIST_CONFIG", str(DEFAULT_CONFIG)))
    parser.add_argument("--backend", choices=["sqlite", "supabase"],
                        default=os.getenv("RECEPTIONIST_BACKEND", "sqlite"))
    parser.add_argument("--db", default=os.getenv("RECEPTIONIST_DB", "receptionist.db"),
                        help="SQLite file (sqlite backend only)")
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    config = load_config(args.config)
    repo = SupabaseRepository.from_env() if args.backend == "supabase" else SQLiteRepository(args.db)
    store = ReceptionistStore(config, repo)
    server = create_server(config, store)
    if args.transport == "stdio":
        server.run("stdio")
    else:
        server.run("streamable-http", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
