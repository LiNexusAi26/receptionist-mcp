"""In-memory stand-in for Supabase's PostgREST API, covering the subset SupabaseRepository uses.

Lets the full store test-suite run against the Supabase backend without a network.
Mirrors the real schema's exclusion constraint by answering 409 / SQLSTATE 23P01.
"""

from __future__ import annotations

import json
import urllib.parse
from typing import Any

OPS = {
    "eq": lambda a, b: a == b,
    "neq": lambda a, b: a != b,
    "lt": lambda a, b: a is not None and a < b,
    "gt": lambda a, b: a is not None and a > b,
    "gte": lambda a, b: a is not None and a >= b,
}
PKS = {"callers": "phone", "appointments": "id", "messages": "id"}


class FakePostgREST:
    def __init__(self) -> None:
        self.tables: dict[str, dict[str, dict[str, Any]]] = {t: {} for t in PKS}
        self.requests: list[tuple[str, str, dict[str, str]]] = []

    def __call__(self, method: str, url: str, headers: dict[str, str], body: bytes | None):
        parsed = urllib.parse.urlparse(url)
        table = parsed.path.rsplit("/", 1)[-1]
        params = urllib.parse.parse_qsl(parsed.query)
        self.requests.append((method, url, headers))
        payload = json.loads(body) if body else None
        rows = self.tables[table]

        filters, select, order, limit, on_conflict = [], "*", None, None, None
        for key, value in params:
            if key == "select":
                select = value
            elif key == "order":
                order = value
            elif key == "limit":
                limit = int(value)
            elif key == "on_conflict":
                on_conflict = value
            else:
                op, _, operand = value.partition(".")
                filters.append((key, OPS[op], operand))

        def matches(r):
            return all(fn(r.get(col), operand) for col, fn, operand in filters)

        if method == "GET":
            out = [r for r in rows.values() if matches(r)]
            if order:
                col, _, direction = order.partition(".")
                out.sort(key=lambda r: r[col], reverse=direction == "desc")
            if limit is not None:
                out = out[:limit]
            if select != "*":
                cols = select.split(",")
                out = [{c: r.get(c) for c in cols} for r in out]
            return 200, [dict(r) for r in out]

        if method == "POST":
            pk = PKS[table]
            existing = rows.get(payload[pk])
            if existing is not None and on_conflict:
                candidate = {**existing, **payload}
            elif existing is not None:
                return 409, {"code": "23505", "message": "duplicate key"}
            else:
                candidate = {**payload}
            if (err := self._check(table, candidate)) is not None:
                return err
            rows[payload[pk]] = candidate
            return 201, None

        if method == "PATCH":
            for key, r in list(rows.items()):
                if matches(r):
                    candidate = {**r, **payload}
                    if (err := self._check(table, candidate)) is not None:
                        return err
                    rows[key] = candidate
            return 204, None

        return 405, {"message": f"unsupported {method}"}

    def _check(self, table: str, row: dict[str, Any]):
        if table == "appointments" and row["status"] == "booked":
            for other in self.tables["appointments"].values():
                if (other["id"] != row["id"] and other["status"] == "booked"
                        and other["starts_at"] < row["ends_at"] and other["ends_at"] > row["starts_at"]):
                    return 409, {"code": "23P01", "message": "conflicting key value violates exclusion constraint"}
        return None
