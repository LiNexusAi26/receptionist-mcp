"""Receptionist domain logic on top of SQLite.

Everything a voice agent needs to do mid-call: find open slots, book / move / cancel
appointments, recognize returning callers, take messages, and log human handoffs.
Kept free of MCP so it can be unit-tested directly and swapped for another backend
(e.g. Supabase/Postgres) behind the same interface.
"""

from __future__ import annotations

import re
import sqlite3
import uuid
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .config import WEEKDAYS, BusinessConfig, ReceptionistError

SCHEMA = """
CREATE TABLE IF NOT EXISTS callers (
    phone       TEXT PRIMARY KEY,
    name        TEXT,
    email       TEXT,
    notes       TEXT,
    created_at  TEXT NOT NULL,
    last_seen   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS appointments (
    id          TEXT PRIMARY KEY,
    phone       TEXT NOT NULL REFERENCES callers(phone),
    service_id  TEXT NOT NULL,
    starts_at   TEXT NOT NULL,   -- UTC ISO-8601
    ends_at     TEXT NOT NULL,   -- UTC ISO-8601
    status      TEXT NOT NULL CHECK (status IN ('booked', 'cancelled')),
    notes       TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_appt_time ON appointments(status, starts_at);
CREATE TABLE IF NOT EXISTS messages (
    id          TEXT PRIMARY KEY,
    phone       TEXT NOT NULL,
    name        TEXT,
    reason      TEXT NOT NULL,
    urgency     TEXT NOT NULL CHECK (urgency IN ('low', 'normal', 'high', 'emergency')),
    kind        TEXT NOT NULL CHECK (kind IN ('message', 'escalation')),
    created_at  TEXT NOT NULL
);
"""

URGENCIES = ("low", "normal", "high", "emergency")


def normalize_phone(raw: str) -> str:
    """Normalize to E.164. Bare 10-digit numbers are assumed to be US/Canada."""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 10:
        digits = "1" + digits
    if not 11 <= len(digits) <= 15:
        raise ReceptionistError(f"'{raw}' doesn't look like a valid phone number")
    return "+" + digits


def _utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


class ReceptionistStore:
    def __init__(
        self,
        config: BusinessConfig,
        db_path: str | Path = ":memory:",
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.config = config
        self._now = now or (lambda: datetime.now(timezone.utc))
        self.db = sqlite3.connect(str(db_path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    # ---------- time helpers ----------

    def now(self) -> datetime:
        return self._now().astimezone(self.config.tz)

    def _parse_local(self, value: str) -> datetime:
        """Parse an ISO datetime; naive values are read as business-local time."""
        try:
            dt = datetime.fromisoformat(value)
        except ValueError:
            raise ReceptionistError(f"'{value}' is not an ISO-8601 datetime like 2026-12-08T09:30") from None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=self.config.tz)
        return dt.astimezone(self.config.tz)

    def _fmt(self, dt_utc_iso: str) -> str:
        return datetime.fromisoformat(dt_utc_iso).astimezone(self.config.tz).isoformat(timespec="minutes")

    # ---------- availability ----------

    def _busy(self, start: datetime, end: datetime, exclude_id: str | None = None) -> bool:
        row = self.db.execute(
            "SELECT 1 FROM appointments WHERE status='booked' AND starts_at < ? AND ends_at > ?"
            " AND id IS NOT ? LIMIT 1",
            (_utc_iso(end), _utc_iso(start), exclude_id),
        ).fetchone()
        return row is not None

    def _validate_slot(self, start: datetime, duration: int, exclude_id: str | None = None) -> datetime:
        cfg = self.config
        end = start + timedelta(minutes=duration)
        hours = cfg.hours[WEEKDAYS[start.weekday()]]
        if hours is None:
            raise ReceptionistError(f"{cfg.name} is closed on {start:%A}s")
        open_at = start.replace(hour=hours[0].hour, minute=hours[0].minute, second=0, microsecond=0)
        close_at = start.replace(hour=hours[1].hour, minute=hours[1].minute, second=0, microsecond=0)
        if start < open_at or end > close_at:
            raise ReceptionistError(f"That time is outside business hours ({hours[0]:%H:%M}-{hours[1]:%H:%M})")
        if (start - open_at).total_seconds() % (cfg.slot_minutes * 60):
            raise ReceptionistError(f"Appointments start on {cfg.slot_minutes}-minute boundaries")
        now = self.now()
        if start < now + timedelta(minutes=cfg.min_notice_minutes):
            raise ReceptionistError(f"Appointments need at least {cfg.min_notice_minutes} minutes' notice")
        if start.date() > now.date() + timedelta(days=cfg.booking_horizon_days):
            raise ReceptionistError(f"Bookings are only open {cfg.booking_horizon_days} days ahead")
        if self._busy(start, end, exclude_id):
            raise ReceptionistError("That slot was just taken. Check availability again.")
        return end

    def available_slots(self, day: str, service_id: str, limit: int = 12) -> list[str]:
        cfg = self.config
        service = cfg.service(service_id)
        try:
            d = date.fromisoformat(day)
        except ValueError:
            raise ReceptionistError(f"'{day}' is not a date like 2026-12-08") from None
        hours = cfg.hours[WEEKDAYS[d.weekday()]]
        if hours is None:
            return []
        cursor = datetime.combine(d, hours[0], tzinfo=cfg.tz)
        close_at = datetime.combine(d, hours[1], tzinfo=cfg.tz)
        slots: list[str] = []
        step = timedelta(minutes=cfg.slot_minutes)
        while cursor + timedelta(minutes=service.duration_minutes) <= close_at and len(slots) < limit:
            try:
                self._validate_slot(cursor, service.duration_minutes)
                slots.append(cursor.isoformat(timespec="minutes"))
            except ReceptionistError:
                pass
            cursor += step
        return slots

    def next_available(self, service_id: str, days: int = 7, limit: int = 5) -> list[str]:
        start = self.now().date()
        found: list[str] = []
        for offset in range(days):
            found += self.available_slots((start + timedelta(days=offset)).isoformat(), service_id)
            if len(found) >= limit:
                break
        return found[:limit]

    # ---------- callers ----------

    def upsert_caller(self, phone: str, name: str | None = None, email: str | None = None,
                      notes: str | None = None) -> dict:
        with self.db:
            phone = self._upsert_caller_row(phone, name, email, notes)
        return self.lookup_caller(phone)

    def _upsert_caller_row(self, phone: str, name: str | None, email: str | None, notes: str | None) -> str:
        """Insert/update a caller without committing, so it can join a larger transaction."""
        phone = normalize_phone(phone)
        ts = _utc_iso(self.now())
        self.db.execute(
            """INSERT INTO callers (phone, name, email, notes, created_at, last_seen)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(phone) DO UPDATE SET
                 name = COALESCE(excluded.name, callers.name),
                 email = COALESCE(excluded.email, callers.email),
                 notes = COALESCE(excluded.notes, callers.notes),
                 last_seen = excluded.last_seen""",
            (phone, name, email, notes, ts, ts),
        )
        return phone

    def lookup_caller(self, phone: str) -> dict:
        phone = normalize_phone(phone)
        row = self.db.execute("SELECT * FROM callers WHERE phone=?", (phone,)).fetchone()
        if row is None:
            return {"known_caller": False, "phone": phone}
        upcoming = self.db.execute(
            "SELECT * FROM appointments WHERE phone=? AND status='booked' AND starts_at >= ?"
            " ORDER BY starts_at",
            (phone, _utc_iso(self.now())),
        ).fetchall()
        return {
            "known_caller": True,
            "phone": phone,
            "name": row["name"],
            "email": row["email"],
            "notes": row["notes"],
            "upcoming_appointments": [self._appt_dict(a) for a in upcoming],
        }

    # ---------- appointments ----------

    def _appt_dict(self, row: sqlite3.Row) -> dict:
        svc = self.config.services.get(row["service_id"])
        return {
            "appointment_id": row["id"],
            "service": svc.name if svc else row["service_id"],
            "service_id": row["service_id"],
            "starts_at": self._fmt(row["starts_at"]),
            "ends_at": self._fmt(row["ends_at"]),
            "status": row["status"],
            "notes": row["notes"],
        }

    def _get_appt(self, appointment_id: str) -> sqlite3.Row:
        row = self.db.execute("SELECT * FROM appointments WHERE id=?", (appointment_id,)).fetchone()
        if row is None:
            raise ReceptionistError(f"No appointment with id '{appointment_id}'")
        return row

    def book(self, phone: str, name: str, service_id: str, starts_at: str, notes: str | None = None) -> dict:
        service = self.config.service(service_id)
        start = self._parse_local(starts_at)
        with self.db:  # one transaction: check + insert
            end = self._validate_slot(start, service.duration_minutes)
            caller_phone = self._upsert_caller_row(phone, name, None, None)
            appt_id = "apt_" + uuid.uuid4().hex[:10]
            ts = _utc_iso(self.now())
            self.db.execute(
                "INSERT INTO appointments VALUES (?, ?, ?, ?, ?, 'booked', ?, ?, ?)",
                (appt_id, caller_phone, service_id, _utc_iso(start), _utc_iso(end), notes, ts, ts),
            )
        return {"confirmed": True, **self._appt_dict(self._get_appt(appt_id))}

    def reschedule(self, appointment_id: str, new_starts_at: str) -> dict:
        row = self._get_appt(appointment_id)
        if row["status"] != "booked":
            raise ReceptionistError("That appointment is cancelled. Book a new one instead.")
        service = self.config.service(row["service_id"])
        start = self._parse_local(new_starts_at)
        with self.db:
            end = self._validate_slot(start, service.duration_minutes, exclude_id=appointment_id)
            self.db.execute(
                "UPDATE appointments SET starts_at=?, ends_at=?, updated_at=? WHERE id=?",
                (_utc_iso(start), _utc_iso(end), _utc_iso(self.now()), appointment_id),
            )
        return {"rescheduled": True, **self._appt_dict(self._get_appt(appointment_id))}

    def cancel(self, appointment_id: str, reason: str | None = None) -> dict:
        row = self._get_appt(appointment_id)
        if row["status"] == "cancelled":
            return {"cancelled": True, "already_cancelled": True, **self._appt_dict(row)}
        notes = "; ".join(filter(None, [row["notes"], f"Cancelled: {reason}" if reason else None]))
        with self.db:
            self.db.execute(
                "UPDATE appointments SET status='cancelled', notes=?, updated_at=? WHERE id=?",
                (notes or None, _utc_iso(self.now()), appointment_id),
            )
        return {"cancelled": True, **self._appt_dict(self._get_appt(appointment_id))}

    # ---------- messages & escalation ----------

    def _log(self, kind: str, phone: str, reason: str, urgency: str, name: str | None) -> dict:
        if urgency not in URGENCIES:
            raise ReceptionistError(f"urgency must be one of {', '.join(URGENCIES)}")
        if not reason.strip():
            raise ReceptionistError("reason is required")
        phone = normalize_phone(phone)
        msg_id = ("msg_" if kind == "message" else "esc_") + uuid.uuid4().hex[:10]
        with self.db:
            self.db.execute(
                "INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?, ?)",
                (msg_id, phone, name, reason.strip(), urgency, kind, _utc_iso(self.now())),
            )
        return {"id": msg_id, "phone": phone, "urgency": urgency}

    def take_message(self, phone: str, reason: str, urgency: str = "normal", name: str | None = None) -> dict:
        return {"saved": True, **self._log("message", phone, reason, urgency, name)}

    def escalate(self, phone: str, reason: str, urgency: str = "high", name: str | None = None) -> dict:
        logged = self._log("escalation", phone, reason, urgency, name)
        return {
            "escalated": True,
            **logged,
            "transfer_to": self.config.escalation_number or None,
            "instruction": (
                "Tell the caller you are connecting them to a team member now, then transfer the call."
                if self.config.escalation_number
                else "No transfer line is configured. Tell the caller a team member will call back shortly."
            ),
        }

    def recent_messages(self, limit: int = 20) -> list[dict]:
        rows = self.db.execute(
            "SELECT * FROM messages ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]
