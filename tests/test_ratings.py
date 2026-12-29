import threading
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.db import IntegrityError, connection
from django.test import Client
from rest_framework.test import APIClient

from accounts.models import AuthToken
from bookings import attendance
from bookings.models import Booking, WaitlistEntry
from classes import ratings, series
from classes.models import ClassRating, StudioClass
from core import clock

pytestmark = pytest.mark.django_db


def _make_past_class(make_class, instructor, ended_hours_ago=25, **kw):
    now = clock.now()
    duration = kw.pop("duration_minutes", 60)
    starts_at = now - timedelta(hours=ended_hours_ago, minutes=duration)
    return make_class(instructor=instructor, starts_at=starts_at, duration_minutes=duration, **kw)


def _make_booking(user, cls, status=Booking.Status.ATTENDED, credits_paid=1):
    return Booking.objects.create(
        user=user,
        studio_class=cls,
        status=status,
        credits_paid=credits_paid,
        created_at=cls.starts_at - timedelta(days=2),
    )


def _web_client_for(user) -> Client:
    c = Client()
    c.force_login(user)
    return c


# ---------------------------------------------------------------------------
# A-01: Eligibility and ownership
# ---------------------------------------------------------------------------


def test_a01_eligible_attended_own_booking_allowed(member, member_api, instructor, make_class):
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25)
    _make_booking(member, cls, status=Booking.Status.ATTENDED)

    r = member_api.put(f"/api/classes/{cls.id}/rating", {"stars": 5, "comment": "Tuyệt vời"}, format="json")
    assert r.status_code == 200, r.json()
    body = r.json()
    assert set(body.keys()) == {"id", "stars"}
    assert body["stars"] == 5
    row = ClassRating.objects.get(pk=body["id"])
    assert row.member_id == member.id and row.studio_class_id == cls.id and row.comment == "Tuyệt vời"


@pytest.mark.parametrize(
    "booking_status",
    [
        Booking.Status.BOOKED,
        Booking.Status.NO_SHOW,
        Booking.Status.LATE_CANCELLED,
        Booking.Status.CANCELLED,
        Booking.Status.CLASS_CANCELLED,
    ],
)
def test_a01_ineligible_booking_statuses_rejected(member, member_api, instructor, make_class, booking_status):
    cls_status = (
        StudioClass.Status.CANCELLED
        if booking_status == Booking.Status.CLASS_CANCELLED
        else StudioClass.Status.SCHEDULED
    )
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25, status=cls_status)
    _make_booking(member, cls, status=booking_status)

    r = member_api.put(f"/api/classes/{cls.id}/rating", {"stars": 4}, format="json")
    assert r.status_code == 409
    assert r.json()["error"]["code"] in ("RATING_NOT_ELIGIBLE", "CLASS_CANCELLED")
    assert ClassRating.objects.count() == 0


@pytest.mark.parametrize(
    "role, expected_status, expected_code",
    [
        (None, 401, "UNAUTHENTICATED"),
        ("admin", 403, "FORBIDDEN"),
        ("instructor", 403, "FORBIDDEN"),
        ("member", 200, None),
    ],
)
def test_a01_signed_out_and_role_authorization(
    api, admin, instructor, member, client_for, make_class, role, expected_status, expected_code
):
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25)
    _make_booking(member, cls, status=Booking.Status.ATTENDED)

    user_map = {"admin": admin, "instructor": instructor, "member": member}
    client = api if role is None else client_for(user_map[role])
    r = client.put(f"/api/classes/{cls.id}/rating", {"stars": 5}, format="json")
    assert r.status_code == expected_status
    if expected_code:
        assert r.json()["error"]["code"] == expected_code


def test_a01_other_members_booking_and_no_booking_rejected(member, member_api, make_user, instructor, make_class):
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25)
    other = make_user("member")
    _make_booking(other, cls, status=Booking.Status.ATTENDED)

    # Member has no booking while other member attended
    r = member_api.put(f"/api/classes/{cls.id}/rating", {"stars": 5}, format="json")
    assert r.status_code == 409 and r.json()["error"]["code"] == "RATING_NOT_ELIGIBLE"
    assert ClassRating.objects.count() == 0

    # Nonexistent class
    r_missing = member_api.put("/api/classes/999999/rating", {"stars": 5}, format="json")
    assert r_missing.status_code == 404 and r_missing.json()["error"]["code"] == "NOT_FOUND"


def test_a01_eligibility_rechecked_on_edit(member, member_api, instructor, make_class):
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25)
    booking = _make_booking(member, cls, status=Booking.Status.ATTENDED)

    r1 = member_api.put(f"/api/classes/{cls.id}/rating", {"stars": 5, "comment": "Initial"}, format="json")
    assert r1.status_code == 200

    # Booking status changes between create and edit -> edit must be rejected
    Booking.objects.filter(pk=booking.pk).update(status=Booking.Status.NO_SHOW)
    r2 = member_api.put(f"/api/classes/{cls.id}/rating", {"stars": 1, "comment": "Changed"}, format="json")
    assert r2.status_code == 409 and r2.json()["error"]["code"] == "RATING_NOT_ELIGIBLE"
    row = ClassRating.objects.get(pk=r1.json()["id"])
    assert row.stars == 5 and row.comment == "Initial"


def test_a01_member_id_from_session_not_body(member, member_api, make_user, instructor, make_class):
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25)
    other = make_user("member")
    _make_booking(other, cls, status=Booking.Status.ATTENDED)

    # Passing attended member's memberId in request body must not bypass session identity
    r = member_api.put(
        f"/api/classes/{cls.id}/rating",
        {"memberId": other.id, "stars": 5},
        format="json",
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "RATING_NOT_ELIGIBLE"
    assert ClassRating.objects.count() == 0


def test_a01_web_ineligible_member_cannot_see_or_submit_form(member, instructor, make_class):
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25)
    _make_booking(member, cls, status=Booking.Status.NO_SHOW)

    wc = _web_client_for(member)
    page = wc.get("/me")
    assert page.status_code == 200
    assert 'data-testid="rating-form"' not in page.content.decode()

    post = wc.post(f"/classes/{cls.id}/rating", {"stars": "5", "comment": "Sneaky"}, follow=True)
    assert post.status_code == 200
    assert ClassRating.objects.count() == 0


# ---------------------------------------------------------------------------
# A-02: Rating window boundaries and app clock
# ---------------------------------------------------------------------------


def test_a02_window_boundaries(member, member_api, instructor, make_class):
    base = datetime(2030, 5, 1, 9, 0, tzinfo=UTC)
    clock.set_override(base)
    cls = make_class(instructor=instructor, starts_at=base, duration_minutes=60)  # ends at 10:00 UTC
    _make_booking(member, cls, status=Booking.Status.ATTENDED)
    opens = cls.ends_at + timedelta(hours=24)
    closes = opens + timedelta(days=7)

    # Just before open -> rejected
    clock.set_override(opens - timedelta(seconds=1))
    r = member_api.put(f"/api/classes/{cls.id}/rating", {"stars": 4}, format="json")
    assert r.status_code == 409 and r.json()["error"]["code"] == "RATING_WINDOW_CLOSED"

    # Exactly at open (inclusive) -> accepted
    clock.set_override(opens)
    r = member_api.put(f"/api/classes/{cls.id}/rating", {"stars": 4}, format="json")
    assert r.status_code == 200

    # Last instant before close -> accepted
    clock.set_override(closes - timedelta(microseconds=1))
    r = member_api.put(f"/api/classes/{cls.id}/rating", {"stars": 5}, format="json")
    assert r.status_code == 200 and r.json()["stars"] == 5

    # Exactly at close (exclusive) -> rejected
    clock.set_override(closes)
    r = member_api.put(f"/api/classes/{cls.id}/rating", {"stars": 3}, format="json")
    assert r.status_code == 409 and r.json()["error"]["code"] == "RATING_WINDOW_CLOSED"

    # After close -> rejected
    clock.set_override(closes + timedelta(hours=1))
    r = member_api.put(f"/api/classes/{cls.id}/rating", {"stars": 2}, format="json")
    assert r.status_code == 409 and r.json()["error"]["code"] == "RATING_WINDOW_CLOSED"


def test_a02_window_uses_elapsed_time_across_dst(instructor, make_class):
    # America/New_York springs forward on 2026-03-08 02:00 -> 03:00 (23-hour local day)
    ny = ZoneInfo("America/New_York")
    starts_at = datetime(2026, 3, 6, 10, 0, tzinfo=ny)
    cls = make_class(instructor=instructor, starts_at=starts_at, duration_minutes=60)
    opens, closes = ratings.rating_window(cls)

    assert (opens - cls.ends_at) == timedelta(hours=24)
    assert (closes - opens) == timedelta(hours=168)
    assert ratings.is_window_open(cls, opens) is True
    assert ratings.is_window_open(cls, opens + timedelta(hours=168) - timedelta(seconds=1)) is True
    assert ratings.is_window_open(cls, opens + timedelta(hours=168)) is False


def test_a02_app_clock_used_not_system_or_client_clock(member, member_api, instructor, make_class):
    # Class far in the future relative to real system clock, but open under app clock
    far_start = datetime(2040, 1, 1, 8, 0, tzinfo=UTC)
    cls = make_class(instructor=instructor, starts_at=far_start, duration_minutes=60)
    _make_booking(member, cls, status=Booking.Status.ATTENDED)

    clock.set_override(cls.ends_at + timedelta(hours=24))
    r = member_api.put(
        f"/api/classes/{cls.id}/rating",
        {"stars": 5, "clientTime": "2040-01-01T00:00:00Z"},
        format="json",
    )
    assert r.status_code == 200


def test_a02_edit_after_close_rejected(member, member_api, instructor, make_class):
    base = datetime(2030, 6, 1, 9, 0, tzinfo=UTC)
    cls = make_class(instructor=instructor, starts_at=base, duration_minutes=60)
    _make_booking(member, cls, status=Booking.Status.ATTENDED)

    clock.set_override(cls.ends_at + timedelta(hours=25))
    r1 = member_api.put(f"/api/classes/{cls.id}/rating", {"stars": 5, "comment": "Good"}, format="json")
    assert r1.status_code == 200

    clock.set_override(cls.ends_at + timedelta(hours=24, days=7))
    r2 = member_api.put(f"/api/classes/{cls.id}/rating", {"stars": 2, "comment": "Late edit"}, format="json")
    assert r2.status_code == 409 and r2.json()["error"]["code"] == "RATING_WINDOW_CLOSED"
    row = ClassRating.objects.get(pk=r1.json()["id"])
    assert row.stars == 5 and row.comment == "Good"


def test_a02_web_form_and_api_agree_at_boundaries(member, member_api, instructor, make_class):
    base = datetime(2030, 7, 1, 9, 0, tzinfo=UTC)
    cls = make_class(instructor=instructor, starts_at=base, duration_minutes=60)
    _make_booking(member, cls, status=Booking.Status.ATTENDED)
    opens = cls.ends_at + timedelta(hours=24)
    closes = opens + timedelta(days=7)
    wc = _web_client_for(member)

    # Before open: both reject
    clock.set_override(opens - timedelta(seconds=1))
    assert member_api.put(f"/api/classes/{cls.id}/rating", {"stars": 4}, format="json").status_code == 409
    wc.post(f"/classes/{cls.id}/rating", {"stars": "4"})
    assert ClassRating.objects.count() == 0

    # At open: web form succeeds
    clock.set_override(opens)
    assert 'data-testid="rating-form"' in wc.get("/me").content.decode()
    wc.post(f"/classes/{cls.id}/rating", {"stars": "4", "comment": "Web open"})
    assert ClassRating.objects.get(member=member, studio_class=cls).stars == 4

    # At close: both reject edit
    clock.set_override(closes)
    assert 'data-testid="rating-form"' not in wc.get("/me").content.decode()
    wc.post(f"/classes/{cls.id}/rating", {"stars": "1"})
    assert ClassRating.objects.get(member=member, studio_class=cls).stars == 4


# ---------------------------------------------------------------------------
# A-03: Validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("stars", [1, 2, 3, 4, 5])
def test_a03_stars_valid_1_to_5_accepted(member, member_api, instructor, make_class, stars):
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25)
    _make_booking(member, cls, status=Booking.Status.ATTENDED)

    r = member_api.put(f"/api/classes/{cls.id}/rating", {"stars": stars}, format="json")
    assert r.status_code == 200 and r.json()["stars"] == stars


@pytest.mark.parametrize("bad_stars", [0, 6, -1, 3.5, "3", True, False, None, "MISSING"])
def test_a03_stars_invalid_values_rejected(member, member_api, instructor, make_class, bad_stars):
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25)
    _make_booking(member, cls, status=Booking.Status.ATTENDED)

    payload = {} if bad_stars == "MISSING" else {"stars": bad_stars}
    r = member_api.put(f"/api/classes/{cls.id}/rating", payload, format="json")
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "VALIDATION_ERROR"
    assert "stars" in err["fields"]
    assert ClassRating.objects.count() == 0


def test_a03_comment_optional_and_trimmed_length_boundaries(member, member_api, instructor, make_class):
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25)
    _make_booking(member, cls, status=Booking.Status.ATTENDED)

    # Absent comment
    assert member_api.put(f"/api/classes/{cls.id}/rating", {"stars": 5}, format="json").status_code == 200
    assert ClassRating.objects.get(member=member, studio_class=cls).comment == ""

    # Empty and whitespace-only comment
    r_empty = member_api.put(f"/api/classes/{cls.id}/rating", {"stars": 5, "comment": ""}, format="json")
    assert r_empty.status_code == 200
    assert ClassRating.objects.get(member=member, studio_class=cls).comment == ""
    r_ws = member_api.put(f"/api/classes/{cls.id}/rating", {"stars": 5, "comment": "   \t\n  "}, format="json")
    assert r_ws.status_code == 200
    assert ClassRating.objects.get(member=member, studio_class=cls).comment == ""

    # Exactly 500 chars with surrounding whitespace -> accepted and stored trimmed
    text_500 = "a" * 500
    r = member_api.put(f"/api/classes/{cls.id}/rating", {"stars": 4, "comment": f"  {text_500}  "}, format="json")
    assert r.status_code == 200
    assert ClassRating.objects.get(member=member, studio_class=cls).comment == text_500

    # 501 chars after trimming -> rejected, existing row unchanged
    r_bad = member_api.put(f"/api/classes/{cls.id}/rating", {"stars": 2, "comment": "b" * 501}, format="json")
    assert r_bad.status_code == 422
    assert r_bad.json()["error"]["code"] == "VALIDATION_ERROR"
    assert "comment" in r_bad.json()["error"]["fields"]
    row = ClassRating.objects.get(member=member, studio_class=cls)
    assert row.stars == 4 and row.comment == text_500

    # Non-string comment -> rejected
    r_type = member_api.put(f"/api/classes/{cls.id}/rating", {"stars": 3, "comment": 12345}, format="json")
    assert r_type.status_code == 422 and "comment" in r_type.json()["error"]["fields"]


def test_a03_invalid_create_and_edit_persist_nothing_and_use_api_error_format(
    member, member_api, instructor, make_class
):
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25)
    _make_booking(member, cls, status=Booking.Status.ATTENDED)

    # Invalid create writes nothing
    r1 = member_api.put(f"/api/classes/{cls.id}/rating", {"stars": 0, "comment": "x" * 501}, format="json")
    assert r1.status_code == 422
    body = r1.json()
    assert body["error"]["code"] == "VALIDATION_ERROR"
    assert set(body["error"]["fields"].keys()) == {"stars", "comment"}
    assert ClassRating.objects.count() == 0

    # Valid create then invalid edit leaves row unchanged
    ok = member_api.put(f"/api/classes/{cls.id}/rating", {"stars": 5, "comment": "Keep me"}, format="json")
    assert ok.status_code == 200
    r2 = member_api.put(f"/api/classes/{cls.id}/rating", {"stars": 9, "comment": "Bad"}, format="json")
    assert r2.status_code == 422
    row = ClassRating.objects.get(pk=ok.json()["id"])
    assert row.stars == 5 and row.comment == "Keep me"


def test_a03_web_form_shows_validation_errors(member, instructor, make_class):
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25)
    _make_booking(member, cls, status=Booking.Status.ATTENDED)
    wc = _web_client_for(member)

    resp = wc.post(f"/classes/{cls.id}/rating", {"stars": "6", "comment": "c" * 501}, follow=True)
    assert resp.status_code == 200
    assert 'data-testid="toast-error"' in resp.content.decode()
    assert ClassRating.objects.count() == 0


# ---------------------------------------------------------------------------
# A-04: One rating per (member, occurrence), concurrency, isolation
# ---------------------------------------------------------------------------


def test_a04_second_put_updates_same_row_same_id(member, member_api, instructor, make_class):
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25)
    _make_booking(member, cls, status=Booking.Status.ATTENDED)

    r1 = member_api.put(f"/api/classes/{cls.id}/rating", {"stars": 3, "comment": "First"}, format="json")
    r2 = member_api.put(f"/api/classes/{cls.id}/rating", {"stars": 5, "comment": "Updated"}, format="json")
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json()["id"] == r2.json()["id"]
    assert r2.json()["stars"] == 5
    assert ClassRating.objects.filter(member=member, studio_class=cls).count() == 1
    assert ClassRating.objects.get(pk=r1.json()["id"]).comment == "Updated"


@pytest.mark.django_db(transaction=True)
def test_a04_concurrent_creates_single_row_and_count_once(member, instructor, make_class, client_for):
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25)
    _make_booking(member, cls, status=Booking.Status.ATTENDED)
    token = AuthToken.issue(member)

    n = 6
    barrier = threading.Barrier(n)
    results = [None] * n

    def worker(i):
        try:
            c = APIClient()
            c.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
            barrier.wait()
            results[i] = c.put(
                f"/api/classes/{cls.id}/rating",
                {"stars": 5, "comment": f"Concurrent {i}"},
                format="json",
            ).status_code
        finally:
            connection.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert all(code == 200 for code in results), results
    assert ClassRating.objects.filter(member=member, studio_class=cls).count() == 1
    ins_data = client_for(instructor).get(f"/api/instructor/classes/{cls.id}/ratings").json()
    assert ins_data["ratingCount"] == 1 and ins_data["average"] == 5.0


def test_a04_db_unique_constraint_member_occurrence(member, instructor, make_class):
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25)
    now = clock.now()
    ClassRating.objects.create(member=member, studio_class=cls, stars=4, created_at=now, updated_at=now)
    with pytest.raises(IntegrityError):
        ClassRating.objects.create(member=member, studio_class=cls, stars=5, created_at=now, updated_at=now)


def test_a04_edit_does_not_modify_other_members_rating_or_target_by_id(
    member, member_api, make_user, client_for, instructor, make_class
):
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25)
    member_b = make_user("member", name="Member B")
    _make_booking(member, cls, status=Booking.Status.ATTENDED)
    _make_booking(member_b, cls, status=Booking.Status.ATTENDED)

    r_a = member_api.put(f"/api/classes/{cls.id}/rating", {"stars": 5, "comment": "From A"}, format="json")
    assert r_a.status_code == 200
    rating_a_id = r_a.json()["id"]

    # Member B creates and edits their own rating, even trying to pass A's rating id in body
    api_b = client_for(member_b)
    r_b = api_b.put(
        f"/api/classes/{cls.id}/rating",
        {"id": rating_a_id, "memberId": member.id, "stars": 2, "comment": "From B"},
        format="json",
    )
    assert r_b.status_code == 200
    assert r_b.json()["id"] != rating_a_id

    row_a = ClassRating.objects.get(pk=rating_a_id)
    assert row_a.stars == 5 and row_a.comment == "From A"


def test_a04_web_member_edits_own_rating_in_window(member, instructor, make_class):
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25)
    _make_booking(member, cls, status=Booking.Status.ATTENDED)
    wc = _web_client_for(member)

    wc.post(f"/classes/{cls.id}/rating", {"stars": "3", "comment": "Ổn"})
    r1 = ClassRating.objects.get(member=member, studio_class=cls)
    assert r1.stars == 3 and r1.comment == "Ổn"

    wc.post(f"/classes/{cls.id}/rating", {"stars": "5", "comment": "Rất tốt"})
    r2 = ClassRating.objects.get(member=member, studio_class=cls)
    assert r2.id == r1.id and r2.stars == 5 and r2.comment == "Rất tốt"


# ---------------------------------------------------------------------------
# A-05: Instructor ratings view and isolation
# ---------------------------------------------------------------------------


def test_a05_owner_instructor_gets_count_average_visible_comments_without_member_identity(
    instructor, make_user, client_for, make_class
):
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25)
    m1 = make_user("member", name="Secret Member One", email="secret1@example.com")
    m2 = make_user("member", name="Secret Member Two", email="secret2@example.com")
    _make_booking(m1, cls, status=Booking.Status.ATTENDED)
    _make_booking(m2, cls, status=Booking.Status.ATTENDED)

    r1 = client_for(m1).put(
        f"/api/classes/{cls.id}/rating", {"stars": 5, "comment": "Great pace"}, format="json"
    ).json()
    client_for(m2).put(f"/api/classes/{cls.id}/rating", {"stars": 4, "comment": ""}, format="json")

    resp = client_for(instructor).get(f"/api/instructor/classes/{cls.id}/ratings")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ratingCount"] == 2
    assert body["average"] == 4.5
    assert body["comments"] == [{"id": r1["id"], "text": "Great pace"}]
    raw = str(body)
    assert "Secret Member" not in raw and "secret1@example.com" not in raw and "memberId" not in raw


@pytest.mark.parametrize(
    "role, expected_status, expected_code",
    [
        (None, 401, "UNAUTHENTICATED"),
        ("admin", 403, "FORBIDDEN"),
        ("member", 403, "FORBIDDEN"),
        ("instructor", 200, None),
    ],
)
def test_a05_role_authorization_and_non_leaking_other_instructor_or_nonexistent(
    api, admin, instructor, member, make_user, client_for, make_class, role, expected_status, expected_code
):
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25)
    _make_booking(member, cls, status=Booking.Status.ATTENDED)
    client_for(member).put(f"/api/classes/{cls.id}/rating", {"stars": 5, "comment": "Private feedback"}, format="json")

    user_map = {"admin": admin, "instructor": instructor, "member": member}
    client = api if role is None else client_for(user_map[role])
    r = client.get(f"/api/instructor/classes/{cls.id}/ratings")
    assert r.status_code == expected_status
    if expected_code:
        assert r.json()["error"]["code"] == expected_code
        assert "Private feedback" not in r.content.decode()

    # Another instructor gets the exact same non-leaking 404 as a nonexistent class ID
    other_instructor = make_user("instructor", name="Other Coach")
    other_client = client_for(other_instructor)
    r_other = other_client.get(f"/api/instructor/classes/{cls.id}/ratings")
    r_missing = other_client.get("/api/instructor/classes/999999/ratings")
    assert r_other.status_code == 404 and r_missing.status_code == 404
    assert r_other.json() == r_missing.json()
    assert "Private feedback" not in r_other.content.decode()


def test_a05_future_and_ongoing_occurrence_not_returned(instructor, client_for, make_class):
    now = clock.now()
    future_cls = make_class(instructor=instructor, starts_at=now + timedelta(hours=2), duration_minutes=60)
    ongoing_cls = make_class(instructor=instructor, starts_at=now - timedelta(minutes=30), duration_minutes=60)

    ins_api = client_for(instructor)
    r_future = ins_api.get(f"/api/instructor/classes/{future_cls.id}/ratings")
    r_ongoing = ins_api.get(f"/api/instructor/classes/{ongoing_cls.id}/ratings")
    assert r_future.status_code == 409 and r_future.json()["error"]["code"] == "CLASS_NOT_ENDED"
    assert r_ongoing.status_code == 409 and r_ongoing.json()["error"]["code"] == "CLASS_NOT_ENDED"


def test_a05_old_occurrence_not_in_attendance_pages_still_returned(instructor, member, client_for, make_class):
    # Class ended 60 days ago -> long gone from attendance pages (which stop 24h after end)
    old_start = datetime(2030, 1, 1, 9, 0, tzinfo=UTC)
    cls = make_class(instructor=instructor, starts_at=old_start, duration_minutes=60)
    _make_booking(member, cls, status=Booking.Status.ATTENDED)

    clock.set_override(cls.ends_at + timedelta(hours=30))
    client_for(member).put(
        f"/api/classes/{cls.id}/rating", {"stars": 5, "comment": "Old class feedback"}, format="json"
    )

    # Advance 60 days later (far past attendance window AND rating window)
    clock.set_override(cls.ends_at + timedelta(days=60))
    ins_api = client_for(instructor)
    assert ins_api.get("/api/instructor/classes").json() == []  # not in upcoming API
    resp = ins_api.get(f"/api/instructor/classes/{cls.id}/ratings")
    assert resp.status_code == 200
    assert resp.json()["ratingCount"] == 1
    assert resp.json()["comments"][0]["text"] == "Old class feedback"


def test_a05_web_instructor_view_lists_past_ratings_without_member_identity(
    instructor, make_user, client_for, make_class
):
    old_start = datetime(2030, 1, 1, 9, 0, tzinfo=UTC)
    cls = make_class(instructor=instructor, starts_at=old_start, duration_minutes=60, title="Old Yoga")
    m = make_user("member", name="Hidden Name", email="hidden@example.com")
    _make_booking(m, cls, status=Booking.Status.ATTENDED)

    clock.set_override(cls.ends_at + timedelta(hours=25))
    client_for(m).put(f"/api/classes/{cls.id}/rating", {"stars": 5, "comment": "Loved the flow"}, format="json")

    clock.set_override(cls.ends_at + timedelta(days=30))
    html = _web_client_for(instructor).get("/instructor").content.decode()
    assert "Old Yoga" in html
    assert "Loved the flow" in html
    assert "5.0/5" in html
    assert "Hidden Name" not in html and "hidden@example.com" not in html


# ---------------------------------------------------------------------------
# A-06: Admin moderation (hide comment) and public privacy
# ---------------------------------------------------------------------------


def test_a06_admin_hide_removes_comment_from_instructor_and_stays_hidden_after_member_edit(
    admin_api, instructor, member, member_api, client_for, make_class
):
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25)
    _make_booking(member, cls, status=Booking.Status.ATTENDED)

    created = member_api.put(
        f"/api/classes/{cls.id}/rating", {"stars": 4, "comment": "Rude comment"}, format="json"
    ).json()
    rid = created["id"]

    hide_r = admin_api.post(f"/api/admin/class-ratings/{rid}/hide")
    assert hide_r.status_code == 200
    assert hide_r.json()["commentHidden"] is True and hide_r.json()["stars"] == 4

    ins_api = client_for(instructor)
    after_hide = ins_api.get(f"/api/instructor/classes/{cls.id}/ratings").json()
    assert after_hide["comments"] == []
    assert after_hide["ratingCount"] == 1 and after_hide["average"] == 4.0

    # Member edits comment and stars within window -> comment must STAY hidden, stars update
    edit_r = member_api.put(
        f"/api/classes/{cls.id}/rating", {"stars": 5, "comment": "Edited comment"}, format="json"
    )
    assert edit_r.status_code == 200
    after_edit = ins_api.get(f"/api/instructor/classes/{cls.id}/ratings").json()
    assert after_edit["comments"] == []
    assert after_edit["ratingCount"] == 1 and after_edit["average"] == 5.0


def test_a06_hide_keeps_stars_in_average_and_count(admin_api, instructor, make_user, client_for, make_class):
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25)
    rids = []
    for idx, stars in enumerate([5, 4, 3]):
        u = make_user("member", name=f"M{idx}")
        _make_booking(u, cls, status=Booking.Status.ATTENDED)
        r = client_for(u).put(f"/api/classes/{cls.id}/rating", {"stars": stars, "comment": f"C{idx}"}, format="json")
        rids.append(r.json()["id"])

    assert admin_api.post(f"/api/admin/class-ratings/{rids[0]}/hide").status_code == 200

    ins = client_for(instructor).get(f"/api/instructor/classes/{cls.id}/ratings").json()
    assert ins["ratingCount"] == 3
    assert ins["average"] == 4.0
    assert [c["text"] for c in ins["comments"]] == ["C1", "C2"]

    day = clock.local(cls.starts_at).date().isoformat()
    pub = APIClient().get(f"/api/classes?from={day}&to={day}").json()
    assert pub[0]["ratingAverage"] == 4.0


@pytest.mark.parametrize(
    "role, expected_status, expected_code",
    [
        (None, 401, "UNAUTHENTICATED"),
        ("member", 403, "FORBIDDEN"),
        ("instructor", 403, "FORBIDDEN"),
        ("admin", 200, None),
    ],
)
def test_a06_hide_role_authorization_and_unknown_id(
    api, admin, admin_api, instructor, member, member_api, client_for, make_class, role, expected_status, expected_code
):
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25)
    _make_booking(member, cls, status=Booking.Status.ATTENDED)
    rid = member_api.put(
        f"/api/classes/{cls.id}/rating", {"stars": 4, "comment": "Visible"}, format="json"
    ).json()["id"]

    user_map = {"admin": admin, "instructor": instructor, "member": member}
    client = api if role is None else client_for(user_map[role])
    r = client.post(f"/api/admin/class-ratings/{rid}/hide")
    assert r.status_code == expected_status
    if expected_code:
        assert r.json()["error"]["code"] == expected_code
        assert ClassRating.objects.get(pk=rid).comment_hidden is False

    assert admin_api.post("/api/admin/class-ratings/999999/hide").status_code == 404


def test_a06_public_api_and_page_never_expose_comment_or_member_identity(
    api, instructor, make_user, client_for, make_class
):
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25)
    for i in range(3):
        u = make_user("member", name=f"PrivateUser{i}", email=f"private{i}@example.com")
        _make_booking(u, cls, status=Booking.Status.ATTENDED)
        client_for(u).put(f"/api/classes/{cls.id}/rating", {"stars": 5, "comment": f"SecretComment{i}"}, format="json")

    day = clock.local(cls.starts_at).date().isoformat()
    api_body = api.get(f"/api/classes?from={day}&to={day}").content.decode()
    page_body = Client().get(f"/classes?from={day}").content.decode()
    for body in (api_body, page_body):
        assert "SecretComment" not in body
        assert "PrivateUser" not in body
        assert "private0@example.com" not in body


def test_a06_web_admin_hide_control_updates_instructor_view(admin, instructor, member, member_api, make_class):
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25)
    _make_booking(member, cls, status=Booking.Status.ATTENDED)
    rid = member_api.put(
        f"/api/classes/{cls.id}/rating", {"stars": 5, "comment": "Moderation target"}, format="json"
    ).json()["id"]

    admin_wc = _web_client_for(admin)
    assert "Moderation target" in admin_wc.get("/admin").content.decode()
    admin_wc.post(f"/admin/class-ratings/{rid}/hide")

    ins_html = _web_client_for(instructor).get("/instructor").content.decode()
    assert "Moderation target" not in ins_html


# ---------------------------------------------------------------------------
# A-07: Public class list threshold, rounding, per-occurrence isolation
# ---------------------------------------------------------------------------


def test_a07_public_api_threshold_and_one_decimal_rounding(api, instructor, make_user, client_for, make_class):
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25)
    day = clock.local(cls.starts_at).date().isoformat()
    url = f"/api/classes?from={day}&to={day}"

    # 0 raters -> no ratingAverage
    assert "ratingAverage" not in api.get(url).json()[0]

    # 1 rater (and repeated edit by same member) -> still < 3, no ratingAverage
    m1 = make_user("member")
    _make_booking(m1, cls, status=Booking.Status.ATTENDED)
    client_for(m1).put(f"/api/classes/{cls.id}/rating", {"stars": 5}, format="json")
    client_for(m1).put(f"/api/classes/{cls.id}/rating", {"stars": 4}, format="json")
    assert "ratingAverage" not in api.get(url).json()[0]

    # 2 raters -> still < 3, no ratingAverage
    m2 = make_user("member")
    _make_booking(m2, cls, status=Booking.Status.ATTENDED)
    client_for(m2).put(f"/api/classes/{cls.id}/rating", {"stars": 5}, format="json")
    assert "ratingAverage" not in api.get(url).json()[0]

    # 3 raters -> (4 + 5 + 5) / 3 = 4.666... -> 4.7 numeric
    m3 = make_user("member")
    _make_booking(m3, cls, status=Booking.Status.ATTENDED)
    client_for(m3).put(f"/api/classes/{cls.id}/rating", {"stars": 5}, format="json")
    row = api.get(url).json()[0]
    assert row["ratingAverage"] == 4.7 and isinstance(row["ratingAverage"], float)

    # 4 raters -> (4 + 5 + 5 + 3) / 4 = 4.25 -> rounded 1 decimal numeric
    m4 = make_user("member")
    _make_booking(m4, cls, status=Booking.Status.ATTENDED)
    client_for(m4).put(f"/api/classes/{cls.id}/rating", {"stars": 3}, format="json")
    row4 = api.get(url).json()[0]
    assert row4["ratingAverage"] == round(17 / 4, 1) and isinstance(row4["ratingAverage"], float)


def test_a07_recurring_series_occurrences_have_separate_averages(api, instructor, make_user, client_for):
    tz = clock.studio_tz()
    clock.set_override(datetime(2030, 4, 1, 8, 0, tzinfo=tz))  # Monday
    created_series, _ = series.create_series(
        {
            "title": "Series Yoga",
            "instructorId": instructor.id,
            "weekdays": [1, 3],  # Mon & Wed
            "localTime": "09:00",
            "durationMinutes": 60,
            "capacity": 10,
            "creditCost": 1,
            "startDate": "2030-04-01",
            "count": 2,
        }
    )
    occ1, occ2 = list(StudioClass.objects.filter(series=created_series).order_by("starts_at"))

    # Advance clock so both occurrences are inside their rating windows
    clock.set_override(occ2.ends_at + timedelta(hours=25))

    # 3 members rate occ1 with 5 stars; only 1 member rates occ2 with 1 star
    for i in range(3):
        u = make_user("member")
        _make_booking(u, occ1, status=Booking.Status.ATTENDED)
        client_for(u).put(f"/api/classes/{occ1.id}/rating", {"stars": 5}, format="json")
        if i == 0:
            _make_booking(u, occ2, status=Booking.Status.ATTENDED)
            client_for(u).put(f"/api/classes/{occ2.id}/rating", {"stars": 1}, format="json")

    rows = api.get("/api/classes?from=2030-04-01&to=2030-04-05").json()
    by_id = {r["id"]: r for r in rows}
    assert by_id[occ1.id]["ratingAverage"] == 5.0
    assert "ratingAverage" not in by_id[occ2.id]


@pytest.mark.parametrize("role", [None, "admin", "instructor", "member"])
def test_a07_public_api_accessible_to_all_roles(api, admin, instructor, member, client_for, make_class, role):
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25)
    day = clock.local(cls.starts_at).date().isoformat()
    user_map = {"admin": admin, "instructor": instructor, "member": member}
    client = api if role is None else client_for(user_map[role])
    r = client.get(f"/api/classes?from={day}&to={day}")
    assert r.status_code == 200 and len(r.json()) == 1


def test_a07_web_public_page_threshold_and_one_decimal_display(instructor, make_user, client_for, make_class):
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25)
    day = clock.local(cls.starts_at).date().isoformat()
    pub = Client()

    # 2 raters -> page hides average
    for stars in (5, 4):
        u = make_user("member")
        _make_booking(u, cls, status=Booking.Status.ATTENDED)
        client_for(u).put(f"/api/classes/{cls.id}/rating", {"stars": stars}, format="json")
    assert 'data-testid="class-rating-average"' not in pub.get(f"/classes?from={day}").content.decode()

    # 3rd rater -> (5 + 4 + 3) / 3 = 4.0 -> displayed with one decimal place "4.0/5"
    u3 = make_user("member")
    _make_booking(u3, cls, status=Booking.Status.ATTENDED)
    client_for(u3).put(f"/api/classes/{cls.id}/rating", {"stars": 3}, format="json")
    html = pub.get(f"/classes?from={day}").content.decode()
    assert 'data-testid="class-rating-average"' in html
    assert "4.0/5" in html


# ---------------------------------------------------------------------------
# A-08 & Regressions: Web flows + non-interference with bookings/attendance/credits/waitlist
# ---------------------------------------------------------------------------


def test_a08_web_member_instructor_admin_flows_and_non_admin_cannot_hide(
    admin, instructor, member, make_class
):
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25)
    _make_booking(member, cls, status=Booking.Status.ATTENDED)

    # Member creates via /me form (input name="stars")
    m_wc = _web_client_for(member)
    me_html = m_wc.get("/me").content.decode()
    assert 'name="stars"' in me_html
    m_wc.post(f"/classes/{cls.id}/rating", {"stars": "5", "comment": "Web E2E comment"})
    rating = ClassRating.objects.get(member=member, studio_class=cls)

    # Non-admin (member / instructor) cannot hide via web endpoint
    m_wc.post(f"/admin/class-ratings/{rating.id}/hide")
    _web_client_for(instructor).post(f"/admin/class-ratings/{rating.id}/hide")
    rating.refresh_from_db()
    assert rating.comment_hidden is False

    # Instructor sees comment before hide
    assert "Web E2E comment" in _web_client_for(instructor).get("/instructor").content.decode()

    # Admin hides via /admin control
    _web_client_for(admin).post(f"/admin/class-ratings/{rating.id}/hide")
    rating.refresh_from_db()
    assert rating.comment_hidden is True
    assert "Web E2E comment" not in _web_client_for(instructor).get("/instructor").content.decode()


def test_a08_rating_actions_do_not_change_attendance_bookings_credits_waitlist_or_cancellation(
    admin_api, instructor, member, member_api, make_class, give_credits
):
    give_credits(member, 5)
    cls = _make_past_class(make_class, instructor, ended_hours_ago=25)
    booking = _make_booking(member, cls, status=Booking.Status.ATTENDED, credits_paid=2)
    wl = WaitlistEntry.objects.create(
        user=member,
        studio_class=cls,
        status=WaitlistEntry.Status.CLOSED,
        created_at=cls.starts_at - timedelta(days=3),
    )

    def snapshot():
        member.refresh_from_db()
        booking.refresh_from_db()
        wl.refresh_from_db()
        return (
            member.credit_balance,
            member.ledger.count(),
            booking.status,
            booking.credits_paid,
            booking.refunded_credits,
            booking.marked_at,
            wl.status,
            attendance.CLOSES_AFTER_END,
        )

    before = snapshot()

    # Create, edit, and admin-hide rating
    rid = member_api.put(f"/api/classes/{cls.id}/rating", {"stars": 4, "comment": "Nice"}, format="json").json()["id"]
    member_api.put(f"/api/classes/{cls.id}/rating", {"stars": 5, "comment": "Great"}, format="json")
    admin_api.post(f"/api/admin/class-ratings/{rid}/hide")

    assert snapshot() == before
