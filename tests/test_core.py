import pytest

from core import clock


@pytest.mark.django_db
def test_healthz(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


@pytest.mark.django_db
def test_hooks_404_when_disabled(client, settings):
    settings.TEST_HOOKS = False
    for p in ("/__test/reset", "/__test/clock", "/__test/jobs/run"):
        r = client.post(p, "{}", content_type="application/json")
        assert r.status_code == 404
        assert r.json()["error"]["code"] == "NOT_FOUND"


@pytest.mark.django_db
def test_clock_override_roundtrip(client):
    r = client.post("/__test/clock", {"now": "2026-03-13T07:00:00+07:00"}, content_type="application/json")
    assert r.status_code == 200
    assert clock.iso(clock.now()) == "2026-03-13T07:00:00+07:00"
    client.post("/__test/clock", {"now": None}, content_type="application/json")
    assert clock.now().year >= 2026 and clock.iso(clock.now()) != "2026-03-13T07:00:00+07:00"
    r = client.post("/__test/clock", {"now": "2026-03-13T07:00:00"}, content_type="application/json")
    assert r.status_code == 422


@pytest.mark.django_db(transaction=True)
def test_reset_recreates_admin(client, make_user, settings):
    make_user("member")
    r = client.post("/__test/reset")
    assert r.status_code == 200
    from accounts.models import User

    assert list(User.objects.values_list("email", "role")) == [(settings.ADMIN_EMAIL, "admin")]


@pytest.mark.django_db
def test_jobs_run_hook(client):
    r = client.post("/__test/jobs/run")
    assert r.status_code == 200 and isinstance(r.json()["ran"], int)


def test_format_vi():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    dt = datetime(2026, 3, 14, 0, 0, tzinfo=ZoneInfo("UTC"))
    assert clock.format_vi(dt) == "Thứ Bảy, 14/03/2026 lúc 07:00"


@pytest.mark.django_db
def test_unknown_api_path_uses_error_shape(api):
    r = api.get("/api/nope")
    assert r.status_code == 404 and r.json()["error"]["code"] == "NOT_FOUND"
