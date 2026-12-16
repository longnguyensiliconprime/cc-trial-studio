"""F3-C: private calendar feed, token rotation, .ics attachment on booking confirmations."""

from datetime import UTC, datetime, timedelta

import pytest

from bookings.models import Booking
from calendars import ics
from calendars.models import CalendarToken
from classes.models import StudioClass
from core import clock

pytestmark = pytest.mark.django_db

CONFIRM = "Xác nhận đặt lớp"


@pytest.fixture
def now():
    t = datetime(2026, 3, 10, 1, 0, tzinfo=UTC)
    clock.set_override(t)
    return t


@pytest.fixture
def book(give_credits):
    def do(api, user, c):
        give_credits(user, c.credit_cost)
        r = api.post(f"/api/classes/{c.id}/bookings")
        assert r.status_code == 201, r.json()
        return r.json()["id"]

    return do


def _feed_path(api):
    url = api.get("/api/me/calendar-token").json()["url"]
    return url.removeprefix("http://testserver")


def _unfold(text: str) -> list[str]:
    return text.replace("\r\n ", "").split("\r\n")


def _events(text: str) -> list[dict]:
    events, cur = [], None
    for line in _unfold(text):
        if line == "BEGIN:VEVENT":
            cur = {}
        elif line == "END:VEVENT":
            events.append(cur)
            cur = None
        elif cur is not None:
            key, _, value = line.partition(":")
            cur[key] = value
    return events


# --- token ------------------------------------------------------------------------------------------------


def test_token_is_created_once_and_retrievable(member_api, member):
    r = member_api.get("/api/me/calendar-token")
    assert r.status_code == 200
    body = r.json()
    assert body["url"] == f"http://testserver/cal/{body['token']}.ics"
    assert len(body["token"]) >= 40
    assert member_api.get("/api/me/calendar-token").json() == body
    assert CalendarToken.objects.get(user=member).token == body["token"]


def test_token_endpoint_is_member_only(api, admin_api, client_for, instructor):
    assert api.get("/api/me/calendar-token").status_code == 401
    assert api.post("/api/me/calendar-token").status_code == 401
    assert admin_api.get("/api/me/calendar-token").status_code == 403
    assert client_for(instructor).post("/api/me/calendar-token").status_code == 403


def test_rotation_kills_old_url(api, member_api):
    old = _feed_path(member_api)
    assert api.get(old).status_code == 200
    r = member_api.post("/api/me/calendar-token")
    assert r.status_code == 200
    new = r.json()["url"].removeprefix("http://testserver")
    assert new != old
    assert api.get(old).status_code == 404
    assert api.get(new).status_code == 200
    assert _feed_path(member_api) == new


def test_first_post_creates_token(api, member_api):
    r = member_api.post("/api/me/calendar-token")
    assert r.status_code == 200
    assert api.get(r.json()["url"].removeprefix("http://testserver")).status_code == 200


@pytest.mark.parametrize("path", ["/cal/nope.ics", "/cal/.ics", "/cal/abc"])
def test_unknown_token_is_404(api, path):
    r = api.get(path)
    assert r.status_code == 404
    assert not r["Content-Type"].startswith("text/calendar")


def test_disabled_account_feed_is_404(api, member_api, member):
    path = _feed_path(member_api)
    member.is_active = False
    member.save(update_fields=["is_active"])
    assert api.get(path).status_code == 404


def test_feed_only_answers_get(api, member_api):
    assert api.post(_feed_path(member_api)).status_code == 405


# --- feed content -----------------------------------------------------------------------------------------


def test_feed_lists_held_bookings(now, api, member, member_api, make_class, book):
    c1 = make_class(title="Yoga, sáng; nhẹ", starts_at=now + timedelta(days=1), duration_minutes=90)
    c2 = make_class(title="Pilates", starts_at=now + timedelta(days=2))
    b1, b2 = book(member_api, member, c1), book(member_api, member, c2)
    r = api.get(_feed_path(member_api))
    assert r.status_code == 200
    assert r["Content-Type"] == "text/calendar; charset=utf-8"
    text = r.content.decode()
    assert text.startswith("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:")
    assert text.endswith("END:VCALENDAR\r\n")
    assert "\n" not in text.replace("\r\n", "")
    events = _events(text)
    assert [e["UID"] for e in events] == [f"booking-{b1}@studio.local", f"booking-{b2}@studio.local"]
    e1 = events[0]
    assert e1["DTSTART"] == "20260311T010000Z"
    assert e1["DTEND"] == "20260311T023000Z"
    assert e1["SUMMARY"] == "Yoga\\, sáng\\; nhẹ"
    assert e1["LOCATION"] == "Studio"
    assert e1["DTSTAMP"] == "20260310T010000Z"


def test_feed_excludes_inactive_and_other_members(now, api, member, member_api, make_class, book, make_user,
                                                  client_for, admin_api):
    kept = make_class(title="Kept")
    attended = make_class(title="Attended")
    cancelled_booking = make_class(title="Cancelled booking")
    cancelled_class = make_class(title="Cancelled class")
    b_kept = book(member_api, member, kept)
    b_att = book(member_api, member, attended)
    Booking.objects.filter(pk=b_att).update(status=Booking.Status.ATTENDED)
    b_cb = book(member_api, member, cancelled_booking)
    assert member_api.delete(f"/api/bookings/{b_cb}").status_code == 200
    book(member_api, member, cancelled_class)
    assert admin_api.post(f"/api/admin/classes/{cancelled_class.id}/cancel").status_code == 200
    other = make_user("member")
    book(client_for(other), other, make_class(title="Not mine"))

    summaries = [e["SUMMARY"] for e in _events(api.get(_feed_path(member_api)).content.decode())]
    assert sorted(summaries) == ["Attended", "Kept"]
    assert {e["UID"] for e in _events(api.get(_feed_path(member_api)).content.decode())} == {
        f"booking-{b_kept}@studio.local", f"booking-{b_att}@studio.local"}


def test_feed_reads_class_times_live(now, api, member, member_api, make_class, book):
    c = make_class(starts_at=now + timedelta(days=1))
    book(member_api, member, c)
    StudioClass.objects.filter(pk=c.pk).update(starts_at=now + timedelta(days=3), duration_minutes=45, title="Mới")
    (e,) = _events(api.get(_feed_path(member_api)).content.decode())
    assert (e["DTSTART"], e["DTEND"], e["SUMMARY"]) == ("20260313T010000Z", "20260313T014500Z", "Mới")


def test_empty_feed_is_valid(api, member_api):
    text = api.get(_feed_path(member_api)).content.decode()
    assert "BEGIN:VEVENT" not in text
    assert text.startswith("BEGIN:VCALENDAR\r\n") and text.endswith("END:VCALENDAR\r\n")


# --- format helpers ---------------------------------------------------------------------------------------


def test_escape():
    assert ics.escape("a\\b;c,d\ne\r\nf") == "a\\\\b\\;c\\,d\\ne\\nf"


@pytest.mark.parametrize("line", [
    "SUMMARY:" + "x" * 200,
    "SUMMARY:" + "Yoga buổi sáng nhẹ nhàng cho người mới bắt đầu — " * 6,
    "SUMMARY:" + "ệ" * 100,  # 3-byte characters must not be split
    "SHORT:ok",
])
def test_fold_keeps_lines_within_75_octets(line):
    folded = ics.fold(line)
    for part in folded.split("\r\n"):
        assert len(part.encode()) <= 75
        part.encode().decode()  # every chunk is whole UTF-8
    assert folded.replace("\r\n ", "") == line


# --- confirmation email attachment ------------------------------------------------------------------------


def _attachment(msg):
    (att,) = msg.attachments
    name, content, mimetype = att
    if isinstance(content, bytes):
        content = content.decode()
    return name, content, mimetype


def test_booking_confirmation_has_ics_with_feed_uid(now, api, member, member_api, make_class, book, outbox):
    c = make_class(title="Yoga sáng", starts_at=now + timedelta(days=1))
    bid = book(member_api, member, c)
    (msg,) = [m for m in outbox if m.subject == CONFIRM]
    name, content, mimetype = _attachment(msg)
    assert name == f"booking-{bid}.ics"
    assert mimetype.startswith("text/calendar")
    (e,) = _events(content)
    (feed_e,) = _events(api.get(_feed_path(member_api)).content.decode())
    assert e["UID"] == feed_e["UID"] == f"booking-{bid}@studio.local"
    assert (e["DTSTART"], e["DTEND"], e["SUMMARY"], e["LOCATION"]) == (
        "20260311T010000Z", "20260311T020000Z", "Yoga sáng", "Studio")
    assert "METHOD:PUBLISH" in _unfold(content)
    assert msg.body.startswith(f"Xin chào {member.full_name}")


def test_waitlist_promotion_confirmation_has_ics(now, make_class, make_user, client_for, give_credits, outbox):
    c = make_class(capacity=1, starts_at=now + timedelta(days=2))
    first, second = make_user("member"), make_user("member")
    give_credits(first, 1)
    give_credits(second, 1)
    first_api, second_api = client_for(first), client_for(second)
    first_booking = first_api.post(f"/api/classes/{c.id}/bookings").json()["id"]
    assert second_api.post(f"/api/classes/{c.id}/waitlist").status_code == 201
    outbox.clear()
    assert first_api.delete(f"/api/bookings/{first_booking}").status_code == 200
    promoted = Booking.objects.get(user=second, studio_class=c)
    (msg,) = [m for m in outbox if m.subject == CONFIRM]
    assert msg.to == [second.email]
    _, content, _ = _attachment(msg)
    assert _events(content)[0]["UID"] == f"booking-{promoted.id}@studio.local"


def test_accepted_offer_confirmation_has_ics(now, make_class, make_user, client_for, give_credits, outbox):
    c = make_class(capacity=1, starts_at=now + timedelta(hours=1))
    first, second = make_user("member"), make_user("member")
    give_credits(first, 1)
    give_credits(second, 1)
    first_api, second_api = client_for(first), client_for(second)
    first_booking = first_api.post(f"/api/classes/{c.id}/bookings").json()["id"]
    entry = second_api.post(f"/api/classes/{c.id}/waitlist").json()["entryId"]
    assert first_api.delete(f"/api/bookings/{first_booking}").status_code == 200
    outbox.clear()
    r = second_api.post(f"/api/waitlist/{entry}/accept")
    assert r.status_code == 201
    (msg,) = [m for m in outbox if m.subject == CONFIRM]
    _, content, _ = _attachment(msg)
    assert _events(content)[0]["UID"] == f"booking-{r.json()['id']}@studio.local"


def test_mail_failure_does_not_fail_booking(now, member, member_api, make_class, give_credits, monkeypatch):
    def broken(self, fail_silently=False):
        raise OSError("smtp down")

    monkeypatch.setattr("django.core.mail.EmailMessage.send", broken)
    c = make_class()
    give_credits(member, 1)
    assert member_api.post(f"/api/classes/{c.id}/bookings").status_code == 201


# --- /me --------------------------------------------------------------------------------------------------


def test_me_page_shows_feed_and_rotates(client, api, member):
    client.force_login(member)
    r = client.get("/me")
    assert r.status_code == 200
    token = CalendarToken.objects.get(user=member).token
    html = r.content.decode()
    assert 'data-testid="calendar-feed-url"' in html
    assert f"http://testserver/cal/{token}.ics" in html
    r = client.post("/me/calendar/rotate")
    assert r.status_code == 302 and r["Location"] == "/me"
    assert api.get(f"/cal/{token}.ics").status_code == 404
    new = CalendarToken.objects.get(user=member).token
    assert new != token and api.get(f"/cal/{new}.ics").status_code == 200


def test_web_rotate_requires_member(client):
    r = client.post("/me/calendar/rotate")
    assert r.status_code == 302 and r["Location"].startswith("/login")


def test_first_rotation_racing_first_creation(api, member_api, member, monkeypatch):
    """A concurrent first GET inserts the member's row after rotate() saw none (review R1-1): 200, not 500."""
    from calendars import services

    real_existing = services._existing
    raced = []

    def existing(user):
        found = real_existing(user)
        if found is None and not raced:  # the competing request commits its insert right after our check
            raced.append(CalendarToken.objects.create(user=user, token="competitor-token", created_at=clock.now()))
        return found

    monkeypatch.setattr(services, "_existing", existing)
    r = member_api.post("/api/me/calendar-token")
    assert r.status_code == 200
    assert raced
    token = r.json()["token"]
    assert token != "competitor-token"
    assert CalendarToken.objects.get(user=member).token == token
    assert api.get("/cal/competitor-token.ics").status_code == 404
    assert api.get(f"/cal/{token}.ics").status_code == 200


def test_first_get_racing_first_get(member, monkeypatch):
    """Two first-time token_for() calls: the loser returns the winner's row."""
    from calendars import services

    real_existing = services._existing

    def existing(user):
        found = real_existing(user)
        if found is None:
            CalendarToken.objects.create(user=user, token="winner-token", created_at=clock.now())
        return found

    monkeypatch.setattr(services, "_existing", existing)
    assert services.token_for(member).token == "winner-token"
