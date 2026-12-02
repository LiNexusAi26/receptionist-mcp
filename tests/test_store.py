from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from receptionist_mcp import ReceptionistStore, SQLiteRepository, SupabaseRepository, load_config, normalize_phone

from .fake_postgrest import FakePostgREST

CONFIG = Path(__file__).resolve().parents[1] / "config" / "business.example.json"
TZ = ZoneInfo("America/New_York")
# Monday 2026-12-07, 07:00 local
NOW = datetime(2026, 12, 7, 7, 0, tzinfo=TZ)


@pytest.fixture(params=["sqlite", "supabase"])
def store(request):
    """Every rule is tested against both backends."""
    if request.param == "sqlite":
        repo = SQLiteRepository(":memory:")
    else:
        repo = SupabaseRepository("https://test.supabase.co", "key", transport=FakePostgREST())
    return ReceptionistStore(load_config(CONFIG), repo, now=lambda: NOW)


def test_normalize_phone():
    assert normalize_phone("(404) 555-0123") == "+14045550123"
    assert normalize_phone("+1 404.555.0123") == "+14045550123"
    with pytest.raises(ValueError):
        normalize_phone("555-0123")


def test_slots_respect_hours_and_notice(store):
    # 08:00 open, 2h min notice from 07:00 -> first slot 09:00; 60-min service ends by 18:00
    slots = store.available_slots("2026-12-07", "diagnostic", limit=100)
    assert slots[0] == "2026-12-07T09:00-05:00"
    assert slots[-1] == "2026-12-07T17:00-05:00"


def test_closed_on_sunday(store):
    assert store.available_slots("2026-12-13", "diagnostic") == []


def test_unknown_service(store):
    with pytest.raises(ValueError, match="Unknown service"):
        store.available_slots("2026-12-08", "plumbing")


def test_book_blocks_overlapping_slots(store):
    appt = store.book("404-555-0123", "Dana", "tuneup", "2026-12-08T10:00", notes="Upstairs unit")
    assert appt["confirmed"] and appt["starts_at"] == "2026-12-08T10:00-05:00"
    slots = store.available_slots("2026-12-08", "diagnostic", limit=100)
    # 90-min tune-up 10:00-11:30 blocks diagnostic starts at 09:30 through 11:00
    for blocked in ("09:30", "10:00", "10:30", "11:00"):
        assert f"2026-12-08T{blocked}-05:00" not in slots
    assert "2026-12-08T09:00-05:00" in slots and "2026-12-08T11:30-05:00" in slots
    with pytest.raises(ValueError, match="just taken"):
        store.book("4045550999", "Lee", "diagnostic", "2026-12-08T11:00")


def test_rejects_off_grid_after_hours_and_short_notice(store):
    with pytest.raises(ValueError, match="boundaries"):
        store.book("4045550123", "Dana", "diagnostic", "2026-12-08T10:15")
    with pytest.raises(ValueError, match="business hours"):
        store.book("4045550123", "Dana", "diagnostic", "2026-12-08T17:30")
    with pytest.raises(ValueError, match="notice"):
        store.book("4045550123", "Dana", "diagnostic", "2026-12-07T08:00")


def test_returning_caller_lookup(store):
    assert store.lookup_caller("4045550123")["known_caller"] is False
    appt = store.book("4045550123", "Dana", "diagnostic", "2026-12-08T09:00")
    found = store.lookup_caller("+1 (404) 555-0123")
    assert found["name"] == "Dana"
    assert [a["appointment_id"] for a in found["upcoming_appointments"]] == [appt["appointment_id"]]


def test_reschedule_and_cancel(store):
    appt = store.book("4045550123", "Dana", "diagnostic", "2026-12-08T09:00")
    assert "2026-12-08T08:30-05:00" not in store.available_slots("2026-12-08", "diagnostic")
    moved = store.reschedule(appt["appointment_id"], "2026-12-08T09:30")  # overlaps its own old slot: allowed
    assert moved["starts_at"] == "2026-12-08T09:30-05:00"
    assert "2026-12-08T08:30-05:00" in store.available_slots("2026-12-08", "diagnostic")
    cancelled = store.cancel(appt["appointment_id"], "Fixed it myself")
    assert cancelled["status"] == "cancelled" and "Fixed it myself" in cancelled["notes"]
    assert "2026-12-08T09:30-05:00" in store.available_slots("2026-12-08", "diagnostic")
    with pytest.raises(ValueError, match="cancelled"):
        store.reschedule(appt["appointment_id"], "2026-12-08T13:00")


def test_messages_and_escalation(store):
    store.take_message("4045550123", "Wants a quote for a heat pump", "low", "Dana")
    esc = store.escalate("4045550123", "No heat, elderly resident", "emergency")
    assert esc["transfer_to"] == "+14045550199"
    kinds = [m["kind"] for m in store.recent_messages()]
    assert sorted(kinds) == ["escalation", "message"]
    with pytest.raises(ValueError, match="urgency"):
        store.take_message("4045550123", "x", "whenever")


def test_public_info_hides_escalation_number(store):
    assert "escalation_number" not in store.config.public_info()
