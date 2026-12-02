"""Receptionist domain logic: the rules for booking, independent of storage.

Everything a voice agent needs to do mid-call: find open slots, book / move / cancel
appointments, recognize returning callers, take messages, and log human handoffs.
Persistence is delegated to a Repository (SQLite locally, Supabase in production),
and nothing here imports MCP, so it is unit-tested directly.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .config import WEEKDAYS, BusinessConfig, ReceptionistError
from .repository import Repository, Row, SlotTakenError, SQLiteRepository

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


def _parse_utc(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class ReceptionistStore:
    def __init__(
        self,
        config: BusinessConfig,
        backend: Repository | str | Path = ":memory:",
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.config = config
        self.repo: Repository = (
            SQLiteRepository(backend) if isinstance(backend, (str, Path)) else backend
        )
        self._now = now or (lambda: datetime.now(timezone.utc))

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

    def _fmt(self, utc_iso: str) -> str:
        return _parse_utc(utc_iso).astimezone(self.config.tz).isoformat(timespec="minutes")

    # ---------- availability ----------

    def _check_rules(self, start: datetime, duration: int) -> datetime:
        """Business-rule checks that don't need the database. Returns the end time."""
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
        open_at = datetime.combine(d, hours[0], tzinfo=cfg.tz)
        close_at = datetime.combine(d, hours[1], tzinfo=cfg.tz)
        # One query per day, not per slot: matters when the backend is a network hop.
        busy = [
            (_parse_utc(b["starts_at"]), _parse_utc(b["ends_at"]))
            for b in self.repo.booked_between(_utc_iso(open_at), _utc_iso(close_at))
        ]
        duration = timedelta(minutes=service.duration_minutes)
        slots: list[str] = []
        cursor = open_at
        while cursor + duration <= close_at and len(slots) < limit:
            try:
                end = self._check_rules(cursor, service.duration_minutes)
                if not any(s < end and e > cursor for s, e in busy):
                    slots.append(cursor.isoformat(timespec="minutes"))
            except ReceptionistError:
                pass
            cursor += timedelta(minutes=cfg.slot_minutes)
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
        phone = normalize_phone(phone)
        self.repo.upsert_caller(phone, _utc_iso(self.now()), name, email, notes)
        return self.lookup_caller(phone)

    def lookup_caller(self, phone: str) -> dict:
        phone = normalize_phone(phone)
        row = self.repo.get_caller(phone)
        if row is None:
            return {"known_caller": False, "phone": phone}
        upcoming = self.repo.upcoming_appointments(phone, _utc_iso(self.now()))
        return {
            "known_caller": True,
            "phone": phone,
            "name": row.get("name"),
            "email": row.get("email"),
            "notes": row.get("notes"),
            "upcoming_appointments": [self._appt_dict(a) for a in upcoming],
        }

    # ---------- appointments ----------

    def _appt_dict(self, row: Row) -> dict:
        svc = self.config.services.get(row["service_id"])
        return {
            "appointment_id": row["id"],
            "service": svc.name if svc else row["service_id"],
            "service_id": row["service_id"],
            "starts_at": self._fmt(row["starts_at"]),
            "ends_at": self._fmt(row["ends_at"]),
            "status": row["status"],
            "notes": row.get("notes"),
        }

    def _get_appt(self, appointment_id: str) -> Row:
        row = self.repo.get_appointment(appointment_id)
        if row is None:
            raise ReceptionistError(f"No appointment with id '{appointment_id}'")
        return row

    def book(self, phone: str, name: str, service_id: str, starts_at: str, notes: str | None = None) -> dict:
        service = self.config.service(service_id)
        start = self._parse_local(starts_at)
        end = self._check_rules(start, service.duration_minutes)
        phone = normalize_phone(phone)
        ts = _utc_iso(self.now())
        self.repo.upsert_caller(phone, ts, name=name)
        appt_id = "apt_" + uuid.uuid4().hex[:10]
        self.repo.insert_appointment({  # raises SlotTakenError atomically on overlap
            "id": appt_id, "phone": phone, "service_id": service_id,
            "starts_at": _utc_iso(start), "ends_at": _utc_iso(end), "status": "booked",
            "notes": notes, "created_at": ts, "updated_at": ts,
        })
        return {"confirmed": True, **self._appt_dict(self._get_appt(appt_id))}

    def reschedule(self, appointment_id: str, new_starts_at: str) -> dict:
        row = self._get_appt(appointment_id)
        if row["status"] != "booked":
            raise ReceptionistError("That appointment is cancelled. Book a new one instead.")
        service = self.config.service(row["service_id"])
        start = self._parse_local(new_starts_at)
        end = self._check_rules(start, service.duration_minutes)
        self.repo.move_appointment(appointment_id, _utc_iso(start), _utc_iso(end), _utc_iso(self.now()))
        return {"rescheduled": True, **self._appt_dict(self._get_appt(appointment_id))}

    def cancel(self, appointment_id: str, reason: str | None = None) -> dict:
        row = self._get_appt(appointment_id)
        if row["status"] == "cancelled":
            return {"cancelled": True, "already_cancelled": True, **self._appt_dict(row)}
        notes = "; ".join(filter(None, [row.get("notes"), f"Cancelled: {reason}" if reason else None]))
        self.repo.cancel_appointment(appointment_id, notes or None, _utc_iso(self.now()))
        return {"cancelled": True, **self._appt_dict(self._get_appt(appointment_id))}

    # ---------- messages & escalation ----------

    def _log(self, kind: str, phone: str, reason: str, urgency: str, name: str | None) -> dict:
        if urgency not in URGENCIES:
            raise ReceptionistError(f"urgency must be one of {', '.join(URGENCIES)}")
        if not reason.strip():
            raise ReceptionistError("reason is required")
        phone = normalize_phone(phone)
        msg_id = ("msg_" if kind == "message" else "esc_") + uuid.uuid4().hex[:10]
        self.repo.insert_message({
            "id": msg_id, "phone": phone, "name": name, "reason": reason.strip(),
            "urgency": urgency, "kind": kind, "created_at": _utc_iso(self.now()),
        })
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
        return self.repo.recent_messages(limit)


__all__ = ["ReceptionistStore", "SlotTakenError", "normalize_phone"]
