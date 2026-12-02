"""Business configuration: hours, services, and policies for one service business."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path
from zoneinfo import ZoneInfo

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


class ReceptionistError(ValueError):
    """An expected problem the agent should explain to the caller (slot taken, closed, etc.)."""


@dataclass(frozen=True)
class Service:
    id: str
    name: str
    duration_minutes: int
    price: str = ""


@dataclass(frozen=True)
class BusinessConfig:
    name: str
    timezone: str
    hours: dict[str, tuple[time, time] | None]
    services: dict[str, Service]
    phone: str = ""
    address: str = ""
    service_area: str = ""
    escalation_number: str = ""
    slot_minutes: int = 30
    min_notice_minutes: int = 60
    booking_horizon_days: int = 30
    faq: list[dict[str, str]] = field(default_factory=list)

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def service(self, service_id: str) -> Service:
        try:
            return self.services[service_id]
        except KeyError:
            valid = ", ".join(self.services)
            raise ReceptionistError(f"Unknown service '{service_id}'. Valid services: {valid}") from None

    def public_info(self) -> dict:
        """What a caller is allowed to hear. Excludes the internal escalation number."""
        return {
            "name": self.name,
            "phone": self.phone,
            "address": self.address,
            "service_area": self.service_area,
            "timezone": self.timezone,
            "hours": {
                day: (f"{h[0]:%H:%M}-{h[1]:%H:%M}" if h else "closed")
                for day, h in self.hours.items()
            },
            "services": [
                {"id": s.id, "name": s.name, "duration_minutes": s.duration_minutes, "price": s.price}
                for s in self.services.values()
            ],
            "faq": self.faq,
        }


def _parse_hours(raw: dict) -> dict[str, tuple[time, time] | None]:
    hours: dict[str, tuple[time, time] | None] = {}
    for day in WEEKDAYS:
        span = raw.get(day)
        if not span:
            hours[day] = None
            continue
        start, end = (time.fromisoformat(span[0]), time.fromisoformat(span[1]))
        if end <= start:
            raise ReceptionistError(f"Closing time must be after opening time on {day}")
        hours[day] = (start, end)
    return hours


def load_config(path: str | Path) -> BusinessConfig:
    raw = json.loads(Path(path).read_text())
    ZoneInfo(raw["timezone"])  # fail fast on a bad timezone
    services = {s["id"]: Service(**s) for s in raw["services"]}
    return BusinessConfig(
        name=raw["name"],
        timezone=raw["timezone"],
        hours=_parse_hours(raw["hours"]),
        services=services,
        phone=raw.get("phone", ""),
        address=raw.get("address", ""),
        service_area=raw.get("service_area", ""),
        escalation_number=raw.get("escalation_number", ""),
        slot_minutes=raw.get("slot_minutes", 30),
        min_notice_minutes=raw.get("min_notice_minutes", 60),
        booking_horizon_days=raw.get("booking_horizon_days", 30),
        faq=raw.get("faq", []),
    )
