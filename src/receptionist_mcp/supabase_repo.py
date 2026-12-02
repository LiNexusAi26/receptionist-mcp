"""Supabase (Postgres) backend over the PostgREST API, using only the standard library.

Apply ``supabase/migrations/0001_receptionist.sql`` to your project first. Double-booking
is prevented by a Postgres exclusion constraint, so it holds even with several server
processes or other apps writing to the same tables.

Uses the service-role key: keep this server on trusted infrastructure, never in a browser.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from .config import ReceptionistError
from .repository import Row, SlotTakenError

# (method, url, headers, body) -> (status, parsed JSON or None)
Transport = Callable[[str, str, dict[str, str], bytes | None], tuple[int, Any]]

EXCLUSION_VIOLATION = "23P01"


def urllib_transport(timeout: float = 10.0) -> Transport:
    def send(method, url, headers, body):
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as err:
            raw = err.read()
            try:
                return err.code, json.loads(raw) if raw else None
            except ValueError:
                return err.code, {"message": raw.decode(errors="replace")}

    return send


class SupabaseError(RuntimeError):
    """Unexpected backend failure. Not shown to callers."""


class SupabaseRepository:
    def __init__(self, url: str, key: str, transport: Transport | None = None) -> None:
        self.base = url.rstrip("/") + "/rest/v1"
        self.headers = {
            "apikey": key,
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        }
        self.send = transport or urllib_transport()

    @classmethod
    def from_env(cls) -> SupabaseRepository:
        url, key = os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_SERVICE_ROLE_KEY")
        if not url or not key:
            raise ReceptionistError("Set SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY to use the Supabase backend")
        return cls(url, key)

    # ---------- HTTP ----------

    def _request(self, method: str, table: str, params: list[tuple[str, str]] | None = None,
                 body: Any = None, prefer: str | None = None) -> Any:
        url = f"{self.base}/{table}"
        if params:
            url += "?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
        headers = dict(self.headers)
        if prefer:
            headers["Prefer"] = prefer
        data = json.dumps(body).encode() if body is not None else None
        status, payload = self.send(method, url, headers, data)
        if status >= 400:
            if isinstance(payload, dict) and payload.get("code") == EXCLUSION_VIOLATION:
                raise SlotTakenError()
            raise SupabaseError(f"{method} {table} failed ({status}): {payload}")
        return payload

    def _select(self, table: str, params: list[tuple[str, str]]) -> list[Row]:
        return self._request("GET", table, [("select", "*"), *params]) or []

    # ---------- Repository ----------

    def upsert_caller(self, phone, ts, name=None, email=None, notes=None) -> None:
        # Only send provided fields so a missing name never overwrites a stored one.
        row = {"phone": phone, "last_seen": ts}
        row.update({k: v for k, v in {"name": name, "email": email, "notes": notes}.items() if v is not None})
        self._request("POST", "callers", [("on_conflict", "phone")], row,
                      prefer="resolution=merge-duplicates,return=minimal")

    def get_caller(self, phone):
        rows = self._select("callers", [("phone", f"eq.{phone}")])
        return rows[0] if rows else None

    def upcoming_appointments(self, phone, after):
        return self._select("appointments", [
            ("phone", f"eq.{phone}"), ("status", "eq.booked"),
            ("starts_at", f"gte.{after}"), ("order", "starts_at.asc"),
        ])

    def booked_between(self, start, end, exclude_id=None):
        params = [("select", "id,starts_at,ends_at"), ("status", "eq.booked"),
                  ("starts_at", f"lt.{end}"), ("ends_at", f"gt.{start}")]
        if exclude_id:
            params.append(("id", f"neq.{exclude_id}"))
        return self._request("GET", "appointments", params) or []

    def insert_appointment(self, row):
        self._request("POST", "appointments", body=row, prefer="return=minimal")

    def move_appointment(self, appointment_id, starts_at, ends_at, ts):
        self._request("PATCH", "appointments", [("id", f"eq.{appointment_id}")],
                      {"starts_at": starts_at, "ends_at": ends_at, "updated_at": ts},
                      prefer="return=minimal")

    def cancel_appointment(self, appointment_id, notes, ts):
        self._request("PATCH", "appointments", [("id", f"eq.{appointment_id}")],
                      {"status": "cancelled", "notes": notes, "updated_at": ts},
                      prefer="return=minimal")

    def get_appointment(self, appointment_id):
        rows = self._select("appointments", [("id", f"eq.{appointment_id}")])
        return rows[0] if rows else None

    def insert_message(self, row):
        self._request("POST", "messages", body=row, prefer="return=minimal")

    def recent_messages(self, limit):
        return self._select("messages", [("order", "created_at.desc"), ("limit", str(limit))])
