"""Storage backends. The receptionist rules live in store.py; these only persist rows.

All timestamps cross this boundary as UTC ISO-8601 strings. Every backend must make
``insert_appointment`` / ``move_appointment`` atomic with respect to overlap: two callers
racing for the same slot must not both succeed (SQLite: BEGIN IMMEDIATE; Postgres: an
exclusion constraint).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Protocol

from .config import ReceptionistError

Row = dict[str, Any]


class SlotTakenError(ReceptionistError):
    def __init__(self) -> None:
        super().__init__("That slot was just taken. Check availability again.")


class Repository(Protocol):
    def upsert_caller(self, phone: str, ts: str, name: str | None = None,
                      email: str | None = None, notes: str | None = None) -> None: ...
    def get_caller(self, phone: str) -> Row | None: ...
    def upcoming_appointments(self, phone: str, after: str) -> list[Row]: ...
    def booked_between(self, start: str, end: str, exclude_id: str | None = None) -> list[Row]: ...
    def insert_appointment(self, row: Row) -> None: ...
    def move_appointment(self, appointment_id: str, starts_at: str, ends_at: str, ts: str) -> None: ...
    def cancel_appointment(self, appointment_id: str, notes: str | None, ts: str) -> None: ...
    def get_appointment(self, appointment_id: str) -> Row | None: ...
    def insert_message(self, row: Row) -> None: ...
    def recent_messages(self, limit: int) -> list[Row]: ...


SQLITE_SCHEMA = """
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
    starts_at   TEXT NOT NULL,
    ends_at     TEXT NOT NULL,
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


class SQLiteRepository:
    """Zero-setup local backend. Fine for a single server process."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SQLITE_SCHEMA)

    def _atomic(self, fn) -> None:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            fn()
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    def _overlaps(self, start: str, end: str, exclude_id: str | None) -> bool:
        return bool(self.booked_between(start, end, exclude_id))

    def upsert_caller(self, phone, ts, name=None, email=None, notes=None) -> None:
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

    def get_caller(self, phone):
        row = self.db.execute("SELECT * FROM callers WHERE phone=?", (phone,)).fetchone()
        return dict(row) if row else None

    def upcoming_appointments(self, phone, after):
        rows = self.db.execute(
            "SELECT * FROM appointments WHERE phone=? AND status='booked' AND starts_at >= ?"
            " ORDER BY starts_at",
            (phone, after),
        ).fetchall()
        return [dict(r) for r in rows]

    def booked_between(self, start, end, exclude_id=None):
        rows = self.db.execute(
            "SELECT id, starts_at, ends_at FROM appointments"
            " WHERE status='booked' AND starts_at < ? AND ends_at > ? AND id IS NOT ?",
            (end, start, exclude_id),
        ).fetchall()
        return [dict(r) for r in rows]

    def insert_appointment(self, row):
        def run():
            if self._overlaps(row["starts_at"], row["ends_at"], None):
                raise SlotTakenError()
            self.db.execute(
                "INSERT INTO appointments (id, phone, service_id, starts_at, ends_at, status, notes,"
                " created_at, updated_at) VALUES (:id, :phone, :service_id, :starts_at, :ends_at,"
                " :status, :notes, :created_at, :updated_at)",
                row,
            )
        self._atomic(run)

    def move_appointment(self, appointment_id, starts_at, ends_at, ts):
        def run():
            if self._overlaps(starts_at, ends_at, appointment_id):
                raise SlotTakenError()
            self.db.execute(
                "UPDATE appointments SET starts_at=?, ends_at=?, updated_at=? WHERE id=?",
                (starts_at, ends_at, ts, appointment_id),
            )
        self._atomic(run)

    def cancel_appointment(self, appointment_id, notes, ts):
        self.db.execute(
            "UPDATE appointments SET status='cancelled', notes=?, updated_at=? WHERE id=?",
            (notes, ts, appointment_id),
        )

    def get_appointment(self, appointment_id):
        row = self.db.execute("SELECT * FROM appointments WHERE id=?", (appointment_id,)).fetchone()
        return dict(row) if row else None

    def insert_message(self, row):
        self.db.execute(
            "INSERT INTO messages (id, phone, name, reason, urgency, kind, created_at)"
            " VALUES (:id, :phone, :name, :reason, :urgency, :kind, :created_at)",
            row,
        )

    def recent_messages(self, limit):
        rows = self.db.execute(
            "SELECT * FROM messages ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]
