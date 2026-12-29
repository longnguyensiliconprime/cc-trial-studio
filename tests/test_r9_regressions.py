"""KAN-1488: round 9 regressions (criteria C01 through C07)."""

import json
import re
import threading
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.db import connection, transaction
from django.test import Client

from accounts.models import User
from billing.models import CreditLedger
from billing.services import sign
from bookings import services as booking_services
from bookings import suspensions, waitlist
from bookings.models import Booking, WaitlistEntry
from classes.models import ClassRating, StudioClass
from core import clock
from core.pagination import paginate
from memberships import services as membership_services
from memberships.models import Membership, MembershipPause, Renewal

pytestmark = pytest.mark.django_db

T0 = datetime.fromisoformat("2026-01-31T09:00:00+07:00")
TOO_LONG = "Tối đa 500 ký tự."
PAUSE_URL = "/api/me/membership/pause"
DENIED = {401: "UNAUTHENTICATED", 403: "FORBIDDEN"}


def at(t):
    clock.set_override(t)


def code(r):
    return r.json()["error"]["code"]


def web_for(user) -> Client:
    c = Client()
    c.force_login(user)
    return c


@pytest.fixture
def now():
    at(T0)
    return T0


@pytest.fixture
def as_role(api, admin, instructor, member, client_for):
    users = {"admin": admin, "instructor": instructor, "member": member}
    return lambda role: api if role is None else client_for(users[role])


@pytest.fixture
def provider(api, monkeypatch):
    """FakePay delivers its webhooks through the test client instead of HTTP."""
    from billing import fakepay

    monkeypatch.setattr(fakepay, "deliver", lambda body, sig: api.post(
        "/api/payments/webhook", body, content_type="application/json", HTTP_X_FAKEPAY_SIGNATURE=sig).status_code)


@pytest.fixture
def plan(admin_api):
    r = admin_api.post("/api/admin/plans", {"name": "Không giới hạn", "priceVnd": 1200000}, format="json")
    assert r.status_code == 201, r.json()
    return r.json()


@pytest.fixture
def subscribe(api, member_api, plan):
    def run() -> Membership:
        cid = member_api.post(f"/api/plans/{plan['id']}/checkout").json()["checkoutId"]
        raw = json.dumps({"eventId": f"evt_{cid}", "type": "subscription.succeeded", "checkoutId": cid,
                          "amountVnd": plan["priceVnd"]}).encode()
        r = api.post("/api/payments/webhook", raw, content_type="application/json", HTTP_X_FAKEPAY_SIGNATURE=sign(raw))
        assert r.json()["outcome"] == "paid"
        return Membership.objects.get(checkout_id=cid)

    return run


@pytest.fixture
def subscribed(now, subscribe):
    return subscribe()


@pytest.fixture
def renew(api, provider):
    def run(m):
        r = api.post("/__test/fakepay/renewal", {"membershipId": m.id, "outcome": "succeeded"}, format="json")
        assert r.status_code == 200 and r.json()["renewalStatus"] == "succeeded", r.json()
        m.refresh_from_db()

    return run


@pytest.fixture
def pause(member_api):
    return lambda days=7: member_api.post(PAUSE_URL, {"days": days}, format="json")


@pytest.fixture
def attended_class(now, make_class, member, member_api, admin_api, give_credits):
    """A class the member booked and attended through the API; the clock is at the opening of its rating window."""
    give_credits(member, 5)
    cls = make_class(starts_at=T0 + timedelta(days=2))
    booking = member_api.post(f"/api/classes/{cls.id}/bookings").json()["id"]
    at(cls.starts_at)
    r = admin_api.put(f"/api/instructor/classes/{cls.id}/attendance", {"bookingId": booking, "status": "attended"},
                      format="json")
    assert r.status_code == 200, r.json()
    at(cls.ends_at + timedelta(hours=24))
    return cls


@pytest.fixture
def rate(member_api):
    return lambda cls, comment="", stars=5: member_api.put(
        f"/api/classes/{cls.id}/rating", {"stars": stars, "comment": comment}, format="json")


def add_raters(cls, n, stars=4, first=0):
    """n ratings by other members, one second apart, oldest first."""
    users = User.objects.bulk_create(
        [User(email=f"rater{cls.id}-{first + i}@example.com", full_name=f"Rater {i}", role="member") for i in range(n)])
    base = clock.now()
    return ClassRating.objects.bulk_create([
        ClassRating(member=u, studio_class=cls, stars=stars, comment=f"c{i}", created_at=base + timedelta(seconds=i),
                    updated_at=base + timedelta(seconds=i)) for i, u in enumerate(users)])


# --- C01: class deletion keeps ratings, moderation and booking history ---------------------------------------


@pytest.mark.parametrize("hidden", [False, True])
def test_r9_c01_delete_class_with_ratings_returns_conflict_and_keeps_rows(
    attended_class, rate, admin_api, admin, hidden
):
    rating_id = rate(attended_class, "Tốt").json()["id"]
    if hidden:
        assert admin_api.post(f"/api/admin/class-ratings/{rating_id}/hide").status_code == 200
    before = ClassRating.objects.values().get(pk=rating_id)
    bookings = list(Booking.objects.values())

    r = admin_api.delete(f"/api/admin/classes/{attended_class.id}")
    assert r.status_code == 409 and code(r) == "CLASS_HAS_BOOKINGS"

    assert StudioClass.objects.filter(pk=attended_class.id).exists()
    assert list(Booking.objects.values()) == bookings
    assert ClassRating.objects.values().get(pk=rating_id) == before
    assert before["comment_hidden"] is hidden and before["hidden_by_id"] == (admin.id if hidden else None)


def test_r9_c01_rating_alone_protects_class(now, make_class, admin_api):
    cls = make_class()
    add_raters(cls, 1)
    r = admin_api.delete(f"/api/admin/classes/{cls.id}")
    assert r.status_code == 409 and code(r) == "CLASS_HAS_BOOKINGS"
    assert ClassRating.objects.filter(studio_class=cls).count() == 1


def test_r9_c01_delete_studio_cancelled_class_keeps_historical_bookings(
    now, make_class, member, member_api, admin_api, give_credits
):
    give_credits(member, 5)
    cls = make_class(credit_cost=2)
    bid = member_api.post(f"/api/classes/{cls.id}/bookings").json()["id"]
    r = admin_api.post(f"/api/admin/classes/{cls.id}/cancel")
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    b = Booking.objects.get(pk=bid)
    member.refresh_from_db()
    assert (b.status, b.refunded_credits, member.credit_balance) == ("class_cancelled", 2, 5)
    ledger = list(CreditLedger.objects.values())

    r = admin_api.delete(f"/api/admin/classes/{cls.id}")
    assert r.status_code == 409 and code(r) == "CLASS_HAS_BOOKINGS"
    assert Booking.objects.get(pk=bid).status == "class_cancelled"
    assert list(CreditLedger.objects.values()) == ledger


@pytest.mark.parametrize("status", ["booked", "attended", "no_show", "late_cancelled", "class_cancelled"])
def test_r9_c01_delete_class_with_booking_history_conflicts(now, make_class, member, admin_api, status):
    cls = make_class()
    b = Booking.objects.create(user=member, studio_class=cls, status=status, credits_paid=1, created_at=T0)
    r = admin_api.delete(f"/api/admin/classes/{cls.id}")
    assert r.status_code == 409 and code(r) == "CLASS_HAS_BOOKINGS"
    assert Booking.objects.filter(pk=b.id).exists()


def test_r9_c01_delete_class_without_protected_history_still_deleted(
    now, make_class, member, member_api, admin_api, give_credits
):
    give_credits(member, 5)
    empty, cancelled = make_class(), make_class()
    bid = member_api.post(f"/api/classes/{cancelled.id}/bookings").json()["id"]
    assert member_api.delete(f"/api/bookings/{bid}").json()["status"] == "cancelled"
    for cls in (empty, cancelled):
        assert admin_api.delete(f"/api/admin/classes/{cls.id}").status_code == 204
    assert not StudioClass.objects.exists() and not Booking.objects.exists()


def test_r9_c01_web_admin_delete_respects_history(now, make_class, member, admin):
    rated, cancelled, empty = make_class(), make_class(status="cancelled"), make_class()
    add_raters(rated, 1)
    Booking.objects.create(user=member, studio_class=cancelled, status="class_cancelled", credits_paid=1, created_at=T0)
    web = web_for(admin)
    for cls in (rated, cancelled):
        page = web.post(f"/admin/classes/{cls.id}/delete", follow=True)
        assert "toast-error" in page.content.decode()
        assert StudioClass.objects.filter(pk=cls.id).exists()
    assert "toast-success" in web.post(f"/admin/classes/{empty.id}/delete", follow=True).content.decode()
    assert not StudioClass.objects.filter(pk=empty.id).exists()
    assert ClassRating.objects.count() == 1 and Booking.objects.count() == 1


@pytest.mark.parametrize("role, status", [(None, 401), ("instructor", 403), ("member", 403), ("admin", 204)])
def test_r9_c01_delete_class_authorization(now, make_class, as_role, role, status):
    cls = make_class()
    r = as_role(role).delete(f"/api/admin/classes/{cls.id}")
    assert r.status_code == status
    if status in DENIED:
        assert code(r) == DENIED[status]
    assert StudioClass.objects.filter(pk=cls.id).exists() is (status != 204)


# --- C02: moderation reaches ratings beyond the newest 100 ---------------------------------------------------


def rating_ids(html):
    return [int(x) for x in re.findall(r'data-testid="admin-rating-row" data-rating-id="(\d+)"', html)]


def older_link(html):
    m = re.search(r'href="([^"]+)" data-testid="ratings-older"', html)
    return m and m[1]


def test_r9_c02_admin_page_reaches_and_hides_rating_older_than_newest_100(now, make_class, admin):
    made = add_raters(make_class(), 205)
    ClassRating.objects.filter(pk__in=[r.pk for r in made[100:110]]).update(updated_at=made[105].updated_at)
    web = web_for(admin)

    html = web.get("/admin").content.decode()
    assert len(rating_ids(html)) == 100 and 'data-testid="ratings-newest"' not in html
    seen, url = rating_ids(html), "/admin"
    while link := older_link(html):
        url = link
        html = web.get(url).content.decode()
        assert 'data-testid="ratings-newest"' in html
        seen += rating_ids(html)
    assert sorted(seen) == sorted(r.pk for r in made)  # every rating exactly once

    oldest = made[0].pk
    assert seen[-1] == oldest
    cursor = re.search(r"ratings_after=([0-9-]+)", url)[1]
    form = html[html.index(f'action="/admin/class-ratings/{oldest}/hide"'):].split("</form>")[0]
    assert f'name="ratings_after" value="{cursor}"' in form
    r = web.post(f"/admin/class-ratings/{oldest}/hide", {"ratings_after": cursor})
    assert r.status_code == 302 and r["Location"] == f"/admin?ratings_after={cursor}#ratings"
    assert ClassRating.objects.get(pk=oldest).comment_hidden is True
    html = web.get(r["Location"]).content.decode()
    assert oldest in rating_ids(html) and f'/admin/class-ratings/{oldest}/hide"' not in html


def test_r9_c02_hiding_old_rating_keeps_stars_counted(now, make_class, instructor, client_for, admin, api):
    old = make_class(starts_at=T0 - timedelta(days=3))
    made = add_raters(old, 3, stars=3)
    ClassRating.objects.filter(pk=made[0].pk).update(stars=5)
    at(T0 + timedelta(hours=1))
    add_raters(make_class(), 101)
    web = web_for(admin)
    html = web.get(older_link(web.get("/admin").content.decode())).content.decode()
    assert made[0].pk in rating_ids(html)
    web.post(f"/admin/class-ratings/{made[0].pk}/hide")

    body = client_for(instructor).get(f"/api/instructor/classes/{old.id}/ratings").json()
    assert (body["ratingCount"], body["average"]) == (3, 3.7)
    assert {c["id"] for c in body["comments"]} == {made[1].pk, made[2].pk}
    day = clock.local(old.starts_at).date()
    assert api.get(f"/api/classes?from={day}&to={day}").json()[0]["ratingAverage"] == 3.7


def test_r9_c02_hidden_comment_stays_hidden_after_member_edit(
    attended_class, rate, member, admin_api, instructor, client_for
):
    rid = rate(attended_class, "xấu", 1).json()["id"]
    assert admin_api.post(f"/api/admin/class-ratings/{rid}/hide").status_code == 200
    assert rate(attended_class, "xấu lắm", 2).status_code == 200
    ratings_url = f"/api/instructor/classes/{attended_class.id}/ratings"
    assert client_for(instructor).get(ratings_url).json() == {"ratingCount": 1, "average": 2.0, "comments": []}
    web_for(member).post(f"/classes/{attended_class.id}/rating", {"stars": "4", "comment": "sửa lại"})
    row = ClassRating.objects.get(pk=rid)
    assert row.comment == "sửa lại" and row.comment_hidden is True
    assert client_for(instructor).get(ratings_url).json() == {"ratingCount": 1, "average": 4.0, "comments": []}


@pytest.mark.parametrize("bad", ["", "abc", "1", "-1-2", "1-2-3", "1-", "9" * 18 + "-1", "9" * 30 + "-1",
                                 "1-²", "1-2\n"])
def test_r9_c02_invalid_ratings_cursor_falls_back_to_first_page(now, make_class, admin, bad):
    made = add_raters(make_class(), 101)
    web = web_for(admin)
    r = web.get("/admin", {"ratings_after": bad})
    assert r.status_code == 200
    assert rating_ids(r.content.decode()) == [x.pk for x in reversed(made[1:])]
    r = web.post(f"/admin/class-ratings/{made[0].pk}/hide", {"ratings_after": bad})
    assert r["Location"] == "/admin#ratings"


@pytest.mark.parametrize("role, status", [(None, 401), ("instructor", 403), ("member", 403), ("admin", 200)])
def test_r9_c02_moderation_permissions_preserved(now, make_class, as_role, admin, instructor, member, role, status):
    a, b = add_raters(make_class(), 2)
    web = Client() if role is None else web_for({"admin": admin, "instructor": instructor, "member": member}[role])
    page = web.get("/admin")
    posted = web.post(f"/admin/class-ratings/{a.pk}/hide")
    if role == "admin":
        assert page.status_code == 200
    else:
        assert page.status_code == posted.status_code == 302
        assert page["Location"].startswith("/login" if role is None else "/")
        assert "/admin?" not in posted["Location"] and "#ratings" not in posted["Location"]
    r = as_role(role).post(f"/api/admin/class-ratings/{b.pk}/hide")
    assert r.status_code == status
    if status in DENIED:
        assert code(r) == DENIED[status]
    assert ClassRating.objects.filter(comment_hidden=True).count() == (2 if role == "admin" else 0)


# --- C03: one 500 code point limit for the API and the form --------------------------------------------------


FAMILY = "👨‍👩‍👧"  # one grapheme, five code points
# Each text is 500 code points after normalization and trimming; appending "x" makes it 501.
AT_LIMIT = {
    "ascii": "a" * 500,
    "emoji": "😀" * 500,
    "emoji-sequence": FAMILY * 100,
    "lf": "b" + "a\n" * 249 + "a",
    "crlf": "b" + "a\r\n" * 249 + "a",
    "cr": "b" + "a\r" * 249 + "a",
    "mixed": "bb" + "a\r\nb\rc\n" * 83,
    "emoji-crlf": "😀\r\n" * 249 + "😀😀",
}
AT_LIMIT["mixed"] = AT_LIMIT["mixed"].rstrip("\n") + "z"


def normalized(text):
    return re.sub("\r\n|\r", "\n", text)


@pytest.mark.parametrize("name", AT_LIMIT)
def test_r9_c03_api_accepts_500_and_rejects_501_code_points(attended_class, rate, name):
    text = AT_LIMIT[name]
    assert len(normalized(text)) == 500
    for padded in (text, f"\r\n \t{text} \r\n\r"):
        assert rate(attended_class, padded).status_code == 200
        assert ClassRating.objects.get().comment == normalized(text)
        r = rate(attended_class, padded.replace(text, text + "x"))
        assert r.status_code == 422 and code(r) == "VALIDATION_ERROR"
        assert r.json()["error"]["fields"] == {"comment": TOO_LONG}


def test_r9_c03_api_normalizes_crlf_and_cr_before_counting(attended_class, rate):
    for eol in ("\r\n", "\r", "\n"):
        assert rate(attended_class, f"a{eol}" * 250).status_code == 200  # 499: the last line break is trimmed
        assert ClassRating.objects.get().comment == ("a\n" * 250).strip()
        assert rate(attended_class, f"a{eol}" * 251).status_code == 422


@pytest.mark.parametrize("name", AT_LIMIT)
def test_r9_c03_web_form_post_matches_api_limit(attended_class, member, name):
    web, url = web_for(member), f"/classes/{attended_class.id}/rating"
    submitted = normalized(AT_LIMIT[name]).replace("\n", "\r\n")  # browsers submit CRLF

    page = web.post(url, {"stars": "5", "comment": submitted + "x"}, follow=True).content.decode()
    assert "toast-error" in page and TOO_LONG in page
    assert not ClassRating.objects.exists()

    page = web.post(url, {"stars": "5", "comment": submitted}, follow=True).content.decode()
    assert "toast-success" in page
    assert ClassRating.objects.get().comment == normalized(AT_LIMIT[name])


def test_r9_c03_me_page_textarea_allows_500_code_points(attended_class, member):
    html = web_for(member).get("/me").content.decode()
    textarea = re.search(r'<textarea name="comment"[^>]*>', html)[0]
    assert "maxlength" not in textarea and 'data-max-codepoints="500"' in textarea
    script = html[html.index("textarea[data-max-codepoints]"):]
    assert "Array.from(" in script and "setCustomValidity" in script


@pytest.mark.parametrize("role, status", [(None, 401), ("admin", 403), ("instructor", 403), ("member", 200),
                                          ("other member", 409)])
def test_r9_c03_rating_put_authorization(attended_class, as_role, make_user, client_for, role, status):
    client = client_for(make_user()) if role == "other member" else as_role(role)
    r = client.put(f"/api/classes/{attended_class.id}/rating", {"stars": 5, "comment": "😀" * 500}, format="json")
    assert r.status_code == status
    if status != 200:
        assert code(r) == (DENIED | {409: "RATING_NOT_ELIGIBLE"})[status]


# --- C04: cursor pagination on the public classes list -------------------------------------------------------


RANGE = "from=2026-02-01&to=2026-02-03"


@pytest.fixture
def week(now, make_class):
    """Three classes in RANGE (two at the same instant, with sub-second precision) and one on each side of it."""
    same = datetime.fromisoformat("2026-02-02T10:00:00.123457+07:00")
    late = make_class(title="late", starts_at=datetime.fromisoformat("2026-02-03T23:59:00+07:00"), status="cancelled")
    a, b = make_class(title="a", starts_at=same), make_class(title="b", starts_at=same)
    make_class(title="before", starts_at=datetime.fromisoformat("2026-01-31T23:59:00+07:00"))
    make_class(title="after", starts_at=datetime.fromisoformat("2026-02-04T00:00:00+07:00"))
    return [a, b, late]


def walk(api, query):
    pages, cursor = [], None
    while True:
        r = api.get(f"/api/classes?{query}" + (f"&cursor={cursor}" if cursor else ""))
        assert r.status_code == 200 and set(r.json()) == {"items", "nextCursor"}, r.json()
        pages.append(r.json()["items"])
        cursor = r.json()["nextCursor"]
        if cursor is None:
            return pages
        assert isinstance(cursor, str)


def test_r9_c04_limit_one_returns_single_occurrence_and_usable_next_cursor(week, api):
    pages = walk(api, f"{RANGE}&limit=1")
    assert [[c["id"] for c in p] for p in pages] == [[c.id] for c in week]


def test_r9_c04_cursor_alone_and_limit_alone_trigger_pagination(now, api, make_class):
    made = [make_class(starts_at=T0 + timedelta(hours=i)) for i in range(1, 24)]
    first = api.get("/api/classes?limit=20").json()
    rest = api.get("/api/classes", {"cursor": first["nextCursor"]}).json()  # default page size
    assert [c["id"] for c in first["items"] + rest["items"]] == [c.id for c in made] and rest["nextCursor"] is None
    one = api.get("/api/classes?limit=1").json()
    assert len(api.get("/api/classes", {"cursor": one["nextCursor"]}).json()["items"]) == 20
    assert api.get("/api/classes?from=2027-01-01&to=2027-01-01&limit=5").json() == {"items": [], "nextCursor": None}


def test_r9_c04_invalid_pagination_parameters_rejected(week, api):
    for limit in ("0", "101", "-1", "abc", "1.5", "", "²"):
        r = api.get(f"/api/classes?{RANGE}", {"limit": limit} | {"from": "2026-02-01", "to": "2026-02-03"})
        assert r.status_code == 422 and code(r) == "VALIDATION_ERROR" and set(r.json()["error"]["fields"]) == {"limit"}
    assert api.get(f"/api/classes?{RANGE}&limit=100").status_code == 200

    good = api.get(f"/api/classes?{RANGE}&limit=1").json()["nextCursor"]
    plans_scope = paginate({"limit": "1"}, StudioClass.objects.all(), scope="plans")[1]
    for cursor in ("", "garbage", good[:-1], "x" + good, "abc.é", plans_scope):
        r = api.get("/api/classes", {"from": "2026-02-01", "to": "2026-02-03", "cursor": cursor})
        assert r.status_code == 422 and code(r) == "VALIDATION_ERROR" and set(r.json()["error"]["fields"]) == {"cursor"}
    r = api.get("/api/classes", {"from": "2026-02-01", "to": "2026-02-04", "cursor": good})
    assert r.status_code == 422 and set(r.json()["error"]["fields"]) == {"cursor"}
    r = api.get("/api/classes?from=2026-02-03&to=2026-02-01&limit=1")
    assert r.status_code == 422 and set(r.json()["error"]["fields"]) == {"to"}


def test_r9_c04_paginated_results_keep_date_filters_and_rating_exposure(week, api):
    a, b, late = week
    add_raters(a, 2, stars=5)
    add_raters(a, 1, stars=4, first=2)
    add_raters(b, 2, stars=5)
    legacy = api.get(f"/api/classes?{RANGE}").json()
    paged = [c for page in walk(api, f"{RANGE}&limit=1") for c in page]
    assert paged == legacy
    assert paged[0]["ratingAverage"] == 4.7 and "ratingAverage" not in paged[1]
    assert paged[2]["id"] == late.id and paged[2]["status"] == "cancelled"


def test_r9_c04_legacy_response_unchanged_without_pagination_params(now, make_class, api):
    made = [make_class(starts_at=T0 + timedelta(minutes=i)) for i in range(1, 26)]
    body = api.get("/api/classes").json()
    assert isinstance(body, list) and [c["id"] for c in body] == [c.id for c in made]


@pytest.mark.parametrize("role", [None, "admin", "instructor", "member"])
def test_r9_c04_public_classes_authorization(week, as_role, role):
    client = as_role(role)
    assert len(client.get(f"/api/classes?{RANGE}&limit=2").json()["items"]) == 2
    assert len(client.get(f"/api/classes?{RANGE}").json()) == 3


def test_r9_c04_pagination_helper_integer_and_datetime_keys(week):
    for keys, datetime_keys in ((("capacity", "id"), ()), (("starts_at", "id"), ("starts_at",))):
        for desc in (False, True):
            order = [f"-{k}" if desc else k for k in keys]
            expected = list(StudioClass.objects.order_by(*order))
            got, params = [], {"limit": "1"}
            while True:
                rows, cursor = paginate(params, StudioClass.objects.all(), keys, desc=desc, datetime_keys=datetime_keys)
                got += rows
                if cursor is None:
                    break
                params["cursor"] = cursor
            assert got == expected


# --- C05: one pause per active paid interval -----------------------------------------------------------------


def local(text):
    return datetime.fromisoformat(text + "+07:00")


def test_r9_c05_early_renewal_does_not_allow_second_pause_before_next_interval(subscribed, renew, pause, member):
    at(T0 + timedelta(days=2))
    assert pause().status_code == 200
    at(T0 + timedelta(days=10))
    renew(subscribed)
    assert subscribed.period_start == local("2026-03-07T09:00:00") > clock.now()
    for t in (clock.now(), subscribed.period_start - timedelta(seconds=1)):
        at(t)
        r = pause()
        assert r.status_code == 409 and code(r) == "ALREADY_PAUSED"
        assert 'data-testid="pause-membership-form"' not in web_for(member).get("/me").content.decode()
    assert MembershipPause.objects.count() == 1


def test_r9_c05_first_pause_allowed_once_next_interval_starts(subscribed, renew, pause, member):
    at(T0 + timedelta(days=2))
    assert pause().status_code == 200
    at(T0 + timedelta(days=10))
    renew(subscribed)
    at(subscribed.period_start)
    assert 'data-testid="pause-membership-form"' in web_for(member).get("/me").content.decode()
    r = pause(8)
    assert r.status_code == 200 and r.json()["pauseStartsAt"] == clock.iso(subscribed.period_start)
    assert r.json()["periodStart"] == clock.iso(subscribed.period_start)
    assert list(MembershipPause.objects.order_by("id").values_list("paid_cycle_id", flat=True)) == [1, 2]
    at(clock.now() + timedelta(days=9))
    assert code(pause()) == "ALREADY_PAUSED"


def test_r9_c05_early_renewal_without_prior_pause_allows_exactly_one_pause(subscribed, renew, pause):
    at(T0 + timedelta(days=1))
    renew(subscribed)
    start, end = subscribed.period_start, subscribed.period_end
    at(T0 + timedelta(days=2))
    r = pause()
    assert r.status_code == 200
    assert r.json()["pauseStartsAt"] == clock.iso(T0 + timedelta(days=2))
    subscribed.refresh_from_db()
    assert subscribed.period_start == start + timedelta(days=7) and subscribed.period_end == end + timedelta(days=7)
    assert MembershipPause.objects.get().paid_cycle_id == 1
    for t in (T0 + timedelta(days=10), start, subscribed.period_start - timedelta(seconds=1)):
        at(t)
        assert code(pause()) == "ALREADY_PAUSED"
    at(subscribed.period_start)
    assert pause().status_code == 200


def test_r9_c05_several_early_renewals_still_allow_one_pause_per_interval(subscribed, renew, pause):
    at(T0 + timedelta(days=2))
    assert pause().status_code == 200
    at(T0 + timedelta(days=10))
    renew(subscribed)
    second_start = subscribed.period_start
    renew(subscribed)
    third_start = subscribed.period_start
    for t in (T0 + timedelta(days=11), second_start - timedelta(seconds=1)):
        at(t)
        assert code(pause()) == "ALREADY_PAUSED"
    at(second_start)
    assert pause().status_code == 200
    third_start += timedelta(days=7)
    at(third_start - timedelta(seconds=1))
    assert code(pause()) == "ALREADY_PAUSED"
    at(third_start)
    assert pause().status_code == 200
    assert list(MembershipPause.objects.order_by("id").values_list("paid_cycle_id", flat=True)) == [1, 2, 3]


@pytest.mark.parametrize("paused_before_renewal", [True, False])
def test_r9_c05_pause_stored_under_renewed_interval_counts_for_running_one(
    subscribed, renew, pause, member, member_api, paused_before_renewal
):
    """Rows from before KAN-1488: a pause taken after an early renewal has the renewed interval's paid_cycle_id."""
    if paused_before_renewal:
        at(T0 + timedelta(days=1))
        assert pause().status_code == 200
        at(T0 + timedelta(days=9))
    renew(subscribed)
    starts, ends = clock.now(), clock.now() + timedelta(days=7)
    MembershipPause.objects.create(
        user=member, membership=subscribed, paid_cycle_id=2, starts_at=starts, ends_at=ends, duration_days=7,
        original_period_end=subscribed.period_end, revised_period_end=subscribed.period_end + timedelta(days=7),
        created_at=starts)
    for t in (starts + timedelta(days=1), ends + timedelta(days=1)):  # while paused, and after it resumed
        at(t)
        body = member_api.get("/api/me/membership").json()
        assert (body["pauseStartsAt"], body["pauseEndsAt"]) == (clock.iso(starts), clock.iso(ends))
        assert code(pause()) == "ALREADY_PAUSED"
        page = web_for(member).get("/me").content.decode()
        assert clock.format_vi(ends) in page and 'data-testid="pause-membership-form"' not in page


@pytest.mark.parametrize("pause_first", [True, False])
def test_r9_c05_month_end_renewal_anchor_unchanged(subscribed, renew, pause, pause_first):
    at(T0 + timedelta(days=1))
    steps = [pause, lambda: renew(subscribed)]
    for step in steps if pause_first else reversed(steps):
        step()
        at(clock.now() + timedelta(days=8))
    subscribed.refresh_from_db()
    assert subscribed.period_start == local("2026-02-28T09:00:00") + timedelta(days=7)
    assert subscribed.period_end == local("2026-03-31T09:00:00") + timedelta(days=7)
    renew(subscribed)
    assert subscribed.period_end == local("2026-04-30T09:00:00") + timedelta(days=7)


@pytest.mark.parametrize("role, status", [(None, 401), ("admin", 403), ("instructor", 403), ("member", 200)])
def test_r9_c05_pause_authorization(subscribed, renew, as_role, role, status):
    renew(subscribed)
    r = as_role(role).post(PAUSE_URL, {"days": 7}, format="json")
    assert r.status_code == status
    if status in DENIED:
        assert code(r) == DENIED[status]


# --- C06: membership entitlement is decided under the member lock --------------------------------------------


@pytest.fixture
def stale_once(monkeypatch):
    """After `module.name` is entered/returns, the next clock reading is `value`, as if it was read before a wait."""
    real, pending = clock.now, []
    monkeypatch.setattr(clock, "now", lambda: pending.pop() if pending else real())

    def arm(module, name, value, before=False):
        original = getattr(module, name)

        def wrapped(*args, **kwargs):
            if before:
                pending.append(value)
                return original(*args, **kwargs)
            result = original(*args, **kwargs)
            pending.append(value)
            return result

        monkeypatch.setattr(module, name, wrapped)

    return arm


def test_r9_c06_booking_with_stale_clock_after_pause_is_paid_by_credits(
    subscribed, pause, member, member_api, make_class, give_credits, stale_once
):
    give_credits(member, 5)
    cls = make_class(starts_at=T0 + timedelta(days=3), credit_cost=2)
    at(T0 + timedelta(hours=1))
    assert pause().status_code == 200
    stale_once(booking_services, "locked_class", T0)
    r = member_api.post(f"/api/classes/{cls.id}/bookings")
    assert r.status_code == 201 and r.json()["creditsPaid"] == 2
    b = Booking.objects.get(pk=r.json()["id"])
    assert b.membership_id is None
    assert CreditLedger.objects.filter(reason="booking", ref=f"booking:{b.id}", delta=-2).count() == 1


def test_r9_c06_booking_with_stale_clock_and_no_credits_rejected_after_pause(
    subscribed, pause, member_api, make_class, stale_once
):
    cls = make_class(starts_at=T0 + timedelta(days=3))
    at(T0 + timedelta(hours=1))
    assert pause().status_code == 200
    stale_once(booking_services, "locked_class", T0)
    r = member_api.post(f"/api/classes/{cls.id}/bookings")
    assert r.status_code == 402 and code(r) == "INSUFFICIENT_CREDITS"
    assert not Booking.objects.exists() and not CreditLedger.objects.exists()


@pytest.mark.parametrize("credits", [0, 5])
def test_r9_c06_waitlist_promotion_with_stale_clock_skips_paused_member(
    subscribed, pause, member, member_api, make_user, client_for, make_class, give_credits, stale_once, credits
):
    holder = make_user()
    give_credits(holder, 5)
    give_credits(member, credits)
    cls = make_class(starts_at=T0 + timedelta(days=3), capacity=1)
    held = client_for(holder).post(f"/api/classes/{cls.id}/bookings").json()["id"]
    entry = member_api.post(f"/api/classes/{cls.id}/waitlist").json()["entryId"]
    at(T0 + timedelta(hours=1))
    assert pause().status_code == 200
    stale_once(waitlist, "promote", T0, before=True)
    assert client_for(holder).delete(f"/api/bookings/{held}").status_code == 200
    assert WaitlistEntry.objects.get(pk=entry).status == "waiting"
    assert not Booking.objects.filter(user=member).exists()


@pytest.fixture
def in_thread():
    threads, errors = [], []

    def start(fn):
        def run():
            try:
                fn()
            except Exception as e:  # noqa: BLE001 - reported by the test
                errors.append(e)
            finally:
                connection.close()

        threads.append(threading.Thread(target=run))
        threads[-1].start()

    def join():
        for t in threads:
            t.join(timeout=20)
            assert not t.is_alive()
        assert errors == []

    start.join = join
    return start


@pytest.mark.django_db(transaction=True)
def test_r9_c06_concurrent_pause_between_clock_read_and_member_lock(
    subscribe, member, make_class, give_credits, monkeypatch, in_thread
):
    """Real clock and real locks: the pause commits after the booking read its time, before it locks the member."""
    subscribe()
    give_credits(member, 5)
    cls = make_class(starts_at=clock.now() + timedelta(days=3))
    read, paused, real = threading.Event(), threading.Event(), suspensions.check_can_book

    def check(*args):
        read.set()
        assert paused.wait(10)
        return real(*args)

    monkeypatch.setattr(suspensions, "check_can_book", check)
    in_thread(lambda: booking_services.book(member, cls.id))
    assert read.wait(10)
    membership_services.pause_membership(member, {"days": 7})
    paused.set()
    in_thread.join()
    b = Booking.objects.get()
    assert (b.status, b.credits_paid, b.membership_id) == ("booked", 1, None)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("booking_first", [True, False])
def test_r9_c06_concurrent_booking_and_pause_leave_no_free_booking(
    subscribe, member, make_class, give_credits, in_thread, booking_first
):
    """Both requests queue behind the member row lock, in either order."""
    m = subscribe()
    give_credits(member, 5)
    cls = make_class(starts_at=clock.now() + timedelta(days=3))
    actions = [lambda: booking_services.book(member, cls.id),
               lambda: membership_services.pause_membership(member, {"days": 7})]
    with transaction.atomic():
        User.objects.select_for_update().get(pk=member.pk)
        for action in actions if booking_first else reversed(actions):
            in_thread(action)
            threading.Event().wait(0.5)
    in_thread.join()
    assert MembershipPause.objects.filter(membership=m).count() == 1
    assert Booking.objects.count() == 1
    assert not Booking.objects.filter(status="booked", membership__isnull=False).exists()


def test_r9_c06_booking_before_pause_effective_still_free_and_swept(
    subscribed, pause, member, member_api, make_class, give_credits
):
    give_credits(member, 5)
    cls = make_class(starts_at=T0 + timedelta(days=3))
    r = member_api.post(f"/api/classes/{cls.id}/bookings")
    assert r.status_code == 201 and r.json()["creditsPaid"] == 0
    at(T0 + timedelta(hours=1))
    assert pause().status_code == 200
    b = Booking.objects.get()
    member.refresh_from_db()
    assert (b.status, b.refunded_credits, b.refund_reason) == ("cancelled", 0, "MEMBERSHIP_PAUSED")
    assert member.credit_balance == 5


@pytest.mark.parametrize("role, status", [(None, 401), ("admin", 403), ("instructor", 403), ("member", 201)])
def test_r9_c06_book_endpoint_authorization(subscribed, make_class, as_role, role, status):
    r = as_role(role).post(f"/api/classes/{make_class().id}/bookings")
    assert r.status_code == status
    if status in DENIED:
        assert code(r) == DENIED[status]


# --- C07: pause days are 24 elapsed hours across DST ---------------------------------------------------------


NEW_YORK = ZoneInfo("America/New_York")


@pytest.mark.parametrize("started, days, anchor, expected", [
    # Spring forward, 2027-03-14: noon EST + 24 h days is 13:00 EDT.
    ("2027-01-10T12:00", 7, "2027-03-10T17:00", "2027-03-17T13:00-04:00"),
    # Fall back, 2027-11-07: noon EDT + 24 h days is 11:00 EST.
    ("2027-09-05T12:00", 7, "2027-11-05T16:00", "2027-11-12T11:00-05:00"),
    # Month-end anchors stay clamped in studio-local time (28 Feb, 31 Oct).
    ("2026-12-31T12:00", 14, "2027-02-28T17:00", "2027-03-14T13:00-04:00"),
    ("2027-08-31T12:00", 7, "2027-10-31T16:00", "2027-11-07T11:00-05:00"),
])
def test_r9_c07_dst_pause_offset_adds_24_hour_days(settings, subscribe, renew, pause, started, days, anchor, expected):
    settings.STUDIO_TIMEZONE = "America/New_York"
    at(datetime.fromisoformat(started).replace(tzinfo=NEW_YORK))
    m = subscribe()
    at(clock.now() + timedelta(days=1))
    assert pause(days).status_code == 200
    at(clock.now() + timedelta(days=days))
    renew(m)
    assert m.period_end - datetime.fromisoformat(anchor).replace(tzinfo=UTC) == timedelta(hours=24 * days)
    assert m.period_end == datetime.fromisoformat(expected)


def test_r9_c07_dst_intervals_stay_contiguous_after_early_renewals(settings, subscribe, renew, pause):
    settings.STUDIO_TIMEZONE = "America/New_York"
    at(datetime(2027, 1, 10, 12, tzinfo=NEW_YORK))
    m = subscribe()
    renew(m)
    second_end = m.period_end
    renew(m)
    assert pause().status_code == 200
    m.refresh_from_db()
    assert m.period_start == second_end + timedelta(days=7) == datetime(2027, 3, 17, 17, tzinfo=UTC)
    second_start = datetime(2027, 2, 17, 17, tzinfo=UTC)
    at(second_start - timedelta(seconds=1))
    assert code(pause()) == "ALREADY_PAUSED"
    at(second_start)
    assert pause().status_code == 200


def test_r9_c07_default_studio_timezone_behavior_unchanged(subscribed, renew, pause):
    at(T0 + timedelta(days=1))
    assert pause(10).status_code == 200
    ends = [subscribed.period_end + timedelta(days=10)]
    at(T0 + timedelta(days=12))
    for _ in range(3):
        renew(subscribed)
        assert subscribed.period_start == ends[-1]
        ends.append(subscribed.period_end)
    assert [clock.iso(e) for e in ends] == [
        "2026-03-10T09:00:00+07:00", "2026-04-10T09:00:00+07:00", "2026-05-10T09:00:00+07:00",
        "2026-06-10T09:00:00+07:00"]


@pytest.mark.parametrize("role, status", [(None, 302), ("instructor", 404), ("member", 302), ("admin", 302)])
def test_r9_c07_renewal_webhook_authorization(
    subscribed, provider, as_role, admin, instructor, member, role, status
):
    r = as_role(role).post("/__test/fakepay/renewal", {"membershipId": subscribed.id, "outcome": "failed"},
                           format="json")
    assert r.status_code == 200 and r.json()["renewalStatus"] == "failed"  # the test hook has no roles

    renewal = membership_services.pending_or_start(subscribed.id, clock.now())
    web = Client() if role is None else web_for({"admin": admin, "instructor": instructor, "member": member}[role])
    r = web.post(f"/fakepay/renewals/{renewal.id}/success")
    assert r.status_code == status
    if role is None:
        assert r["Location"].startswith("/login")
    renewal.refresh_from_db()
    assert renewal.status == (Renewal.Status.SUCCEEDED if role in ("member", "admin") else Renewal.Status.PENDING)
