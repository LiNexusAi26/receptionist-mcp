import pytest

from receptionist_mcp import SupabaseRepository
from receptionist_mcp.config import ReceptionistError
from receptionist_mcp.supabase_repo import SupabaseError

from .fake_postgrest import FakePostgREST


@pytest.fixture
def fake():
    return FakePostgREST()


@pytest.fixture
def repo(fake):
    return SupabaseRepository("https://proj.supabase.co/", "service-key", transport=fake)


def test_sends_auth_headers_and_encodes_timestamps(repo, fake):
    repo.booked_between("2026-12-08T13:00:00+00:00", "2026-12-08T23:00:00+00:00")
    method, url, headers = fake.requests[-1]
    assert method == "GET"
    assert url.startswith("https://proj.supabase.co/rest/v1/appointments?")
    assert "%2B00%3A00" in url  # '+' must not be sent raw (it would decode as a space)
    assert headers["apikey"] == "service-key"
    assert headers["Authorization"] == "Bearer service-key"


def test_upsert_never_overwrites_name_with_null(repo, fake):
    repo.upsert_caller("+14045550123", "2026-12-07T12:00:00+00:00", name="Dana")
    repo.upsert_caller("+14045550123", "2026-12-08T12:00:00+00:00")
    caller = repo.get_caller("+14045550123")
    assert caller["name"] == "Dana" and caller["last_seen"].startswith("2026-12-08")
    assert fake.requests[-2][2]["Prefer"].startswith("resolution=merge-duplicates")


def test_unexpected_errors_are_not_caller_facing(fake):
    def broken(method, url, headers, body):
        return 500, {"message": "boom"}

    repo = SupabaseRepository("https://proj.supabase.co", "k", transport=broken)
    with pytest.raises(SupabaseError) as exc:
        repo.get_caller("+14045550123")
    assert not isinstance(exc.value, ReceptionistError)


def test_from_env_requires_credentials(monkeypatch):
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
    with pytest.raises(ReceptionistError, match="SUPABASE_URL"):
        SupabaseRepository.from_env()
