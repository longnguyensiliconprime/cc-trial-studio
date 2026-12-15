import threading
from datetime import timedelta

import pytest
from django.db import connection

from accounts.models import AuthToken
from core import clock

pytestmark = pytest.mark.django_db


def test_book_and_cancel(member, member_api, make_class, give_credits, outbox):
    c = make_class(credit_cost=2, capacity=3)
    give_credits(member, 5)
    r = member_api.post(f"/api/classes/{c.id}/bookings")
    assert r.status_code == 201
    b = r.json()
    assert b["status"] == "booked" and b["class"]["spotsLeft"] == 2
    assert member_api.get("/api/me/credits").json()["balance"] == 3
    assert [m.subject for m in outbox] == ["Xác nhận đặt lớp"]

    r = member_api.post(f"/api/classes/{c.id}/bookings")
    assert r.status_code == 409 and r.json()["error"]["code"] == "ALREADY_BOOKED"

    assert [x["id"] for x in member_api.get("/api/me/bookings").json()] == [b["id"]]
    r = member_api.delete(f"/api/bookings/{b['id']}")
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert member_api.get("/api/me/credits").json()["balance"] == 5
    assert outbox[-1].subject == "Đã hủy đặt lớp"
    assert member_api.delete(f"/api/bookings/{b['id']}").status_code == 409
    # can book again after cancelling
    assert member_api.post(f"/api/classes/{c.id}/bookings").status_code == 201


def test_booking_errors(member, member_api, make_class, give_credits, make_user, client_for, admin_api):
    give_credits(member, 1)
    expensive = make_class(credit_cost=2)
    r = member_api.post(f"/api/classes/{expensive.id}/bookings")
    assert r.status_code == 402 and r.json()["error"]["code"] == "INSUFFICIENT_CREDITS"

    started = make_class(starts_at=clock.now() - timedelta(minutes=1))
    assert member_api.post(f"/api/classes/{started.id}/bookings").json()["error"]["code"] == "CLASS_STARTED"

    cancelled = make_class(status="cancelled")
    assert member_api.post(f"/api/classes/{cancelled.id}/bookings").json()["error"]["code"] == "CLASS_CANCELLED"

    full = make_class(capacity=1)
    other = make_user("member")
    give_credits(other, 1)
    assert client_for(other).post(f"/api/classes/{full.id}/bookings").status_code == 201
    r = member_api.post(f"/api/classes/{full.id}/bookings")
    assert r.status_code == 409 and r.json()["error"]["code"] == "CLASS_FULL"
    assert member_api.post("/api/classes/999999/bookings").status_code == 404
    assert admin_api.post(f"/api/classes/{full.id}/bookings").status_code == 403


def test_cancel_rules(member, member_api, make_class, give_credits, make_user, client_for):
    give_credits(member, 1)
    c = make_class()
    bid = member_api.post(f"/api/classes/{c.id}/bookings").json()["id"]
    stranger = make_user("member")
    r = client_for(stranger).delete(f"/api/bookings/{bid}")
    assert r.status_code == 404 and r.json()["error"]["code"] == "NOT_FOUND"
    clock.set_override(c.starts_at)
    r = member_api.delete(f"/api/bookings/{bid}")
    assert r.status_code == 409 and r.json()["error"]["code"] == "CLASS_STARTED"


def _race(n, fn):
    barrier = threading.Barrier(n)
    results = [None] * n

    def run(i):
        try:
            barrier.wait()
            results[i] = fn(i)
        finally:
            connection.close()

    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


@pytest.mark.django_db(transaction=True)
def test_race_for_last_spot(make_user, make_class, give_credits):
    from rest_framework.test import APIClient

    c = make_class(capacity=1)
    tokens = []
    for _ in range(8):
        u = make_user("member")
        give_credits(u, 1)
        tokens.append(AuthToken.issue(u))

    def attempt(i):
        api = APIClient()
        api.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens[i]}")
        return api.post(f"/api/classes/{c.id}/bookings").status_code

    codes = _race(8, attempt)
    assert sorted(codes) == [201] + [409] * 7


@pytest.mark.django_db(transaction=True)
def test_parallel_bookings_never_overdraw(make_user, make_class, give_credits):
    from rest_framework.test import APIClient

    u = make_user("member")
    give_credits(u, 3)
    classes = [make_class(credit_cost=2) for _ in range(6)]
    token = AuthToken.issue(u)

    def attempt(i):
        api = APIClient()
        api.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        return api.post(f"/api/classes/{classes[i].id}/bookings").status_code

    codes = _race(6, attempt)
    assert sorted(codes) == [201] + [402] * 5
    u.refresh_from_db()
    assert u.credit_balance == 1


def test_web_book_and_cancel(client, member, make_class, give_credits):
    c = make_class(title="Pilates")
    give_credits(member, 2)
    assert client.post(f"/classes/{c.id}/book").status_code == 302  # -> login
    client.force_login(member)
    page = client.get("/classes?from=" + str(clock.local(c.starts_at).date()))
    assert b'data-testid="class-row"' in page.content and b"Pilates" in page.content
    r = client.post(f"/classes/{c.id}/book", follow=True)
    assert b'data-testid="toast-success"' in r.content
    r = client.post(f"/classes/{c.id}/book", follow=True)
    assert b'data-testid="toast-error"' in r.content
    me = client.get("/me")
    assert b'data-testid="booking-row"' in me.content and b'data-testid="credit-balance">1<' in me.content
    bid = member.bookings.get().id
    r = client.post(f"/bookings/{bid}/cancel", follow=True)
    assert b'data-testid="toast-success"' in r.content and b'data-testid="credit-balance">2<' in r.content


def _book_during(monkeypatch, target, attr, admin_action, member, cls_id):
    """Run admin_action; once it has passed its booking check (inside `target.attr`), a member tries to book."""
    from bookings.services import book

    checked, outcome = threading.Event(), {}
    original = getattr(target, attr)

    def slow(*args, **kwargs):
        checked.set()
        threading.Event().wait(0.5)  # give the booking thread time to hit the class lock
        return original(*args, **kwargs)

    monkeypatch.setattr(target, attr, slow)

    def booker(_):
        checked.wait(5)
        try:
            outcome["booking"] = book(member, cls_id).id
        except Exception as e:  # noqa: BLE001
            outcome["error"] = getattr(e, "code", repr(e))

    def admin(_):
        try:
            admin_action()
        except Exception as e:  # noqa: BLE001
            outcome["admin_error"] = getattr(e, "code", repr(e))

    _race(2, lambda i: (admin, booker)[i](i))
    return outcome


@pytest.mark.django_db(transaction=True)
def test_delete_class_cannot_race_a_booking(monkeypatch, member, make_class, give_credits):
    from bookings.models import Booking
    from classes import services
    from classes.models import StudioClass

    c = make_class(credit_cost=2, capacity=5)
    give_credits(member, 5)
    out = _book_during(monkeypatch, StudioClass, "delete", lambda: services.delete_class(c.id), member, c.id)
    member.refresh_from_db()
    # The delete won the lock: the booking sees no class and charges nothing.
    assert out == {"error": "NOT_FOUND"} and member.credit_balance == 5
    assert not Booking.objects.exists() and not StudioClass.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_capacity_change_cannot_race_a_booking(monkeypatch, member, make_user, make_class, give_credits, client_for):
    from django.db.models import QuerySet

    from classes import services

    c = make_class(capacity=2)
    first = make_user("member")
    give_credits(first, 1)
    give_credits(member, 1)
    assert client_for(first).post(f"/api/classes/{c.id}/bookings").status_code == 201
    out = _book_during(monkeypatch, QuerySet, "update", lambda: services.update_class(c.id, {"capacity": 1}),
                       member, c.id)
    c.refresh_from_db()
    assert out == {"error": "CLASS_FULL"} and c.capacity == 1 and c.bookings.filter(status="booked").count() == 1
