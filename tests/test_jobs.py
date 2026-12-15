from datetime import datetime, timedelta

import pytest
from django.core.management import call_command

from billing.models import Checkout, CreditPack
from core import clock

pytestmark = pytest.mark.django_db


def set_now(client, dt):
    assert client.post("/__test/clock", {"now": dt.isoformat()}, content_type="application/json").status_code == 200


def run_jobs(client):
    return client.post("/__test/jobs/run").json()["ran"]


def test_reminder_window_once_and_format(client, member, make_class, give_credits, outbox, make_user):
    tz = clock.studio_tz()
    starts = datetime(2030, 3, 16, 7, 0, tzinfo=tz)  # a Saturday
    set_now(client, starts - timedelta(days=3))
    c = make_class(starts_at=starts, title="Yoga sáng thứ Bảy")
    give_credits(member, 1)
    from bookings.services import book

    book(member, c.id)
    other = make_user("member")
    give_credits(other, 1)
    b2 = book(other, c.id)
    from bookings.services import cancel_booking

    cancel_booking(other, b2.id)  # cancelled bookings get no reminder
    outbox.clear()

    set_now(client, starts - timedelta(hours=24, minutes=10))
    assert run_jobs(client) == 0 and outbox == []
    set_now(client, starts - timedelta(hours=24, minutes=3))
    assert run_jobs(client) == 1
    assert [(m.subject, m.to) for m in outbox] == [("Nhắc lịch: lớp học ngày mai", [member.email])]
    assert "Thứ Bảy, 16/03/2030 lúc 07:00" in outbox[0].body
    set_now(client, starts - timedelta(hours=24))
    assert run_jobs(client) == 0 and len(outbox) == 1


def test_no_reminder_for_cancelled_class(client, member, make_class, give_credits, outbox):
    starts = clock.now() + timedelta(days=3)
    c = make_class(starts_at=starts)
    give_credits(member, 1)
    from bookings.services import book, cancel_class

    book(member, c.id)
    cancel_class(c.id)
    outbox.clear()
    set_now(client, starts - timedelta(hours=24))
    assert run_jobs(client) == 0 and outbox == []


def test_checkout_expiry_job(client, member):
    pack = CreditPack.objects.create(name="P", credits=5, price_vnd=100)
    from billing.services import start_checkout

    set_now(client, datetime(2030, 1, 1, 9, 0, tzinfo=clock.studio_tz()))
    c = start_checkout(member, pack.id)
    set_now(client, datetime(2030, 1, 1, 9, 29, tzinfo=clock.studio_tz()))
    assert run_jobs(client) == 0
    set_now(client, datetime(2030, 1, 1, 9, 30, tzinfo=clock.studio_tz()))
    assert run_jobs(client) == 1
    c.refresh_from_db()
    assert c.status == Checkout.Status.EXPIRED


def test_run_worker_once(member):
    call_command("run_worker", "--once")


def test_admin_web_flow(client, admin, instructor, outbox):
    client.force_login(admin)
    page = client.get("/admin")
    for tid in ("input-title", "input-starts-at", "select-instructor", "btn-save", "input-pack-name"):
        assert f'data-testid="{tid}"'.encode() in page.content
    r = client.post("/admin/classes", {"title": "Hatha", "description": "", "starts_at": "2030-05-02T18:30",
                                       "duration": "75", "capacity": "8", "credit_cost": "2",
                                       "instructor": str(instructor.id)}, follow=True)
    assert b'data-testid="toast-success"' in r.content and b'data-testid="admin-class-row"' in r.content
    from classes.models import StudioClass

    c = StudioClass.objects.get()
    assert clock.iso(c.starts_at) == "2030-05-02T18:30:00+07:00" and c.duration_minutes == 75
    r = client.post("/admin/classes", {"title": "", "duration": "5"})
    assert r.status_code == 400 and b'data-testid="toast-error"' in r.content
    r = client.post(f"/admin/classes/{c.id}/cancel", follow=True)
    assert b'data-testid="toast-success"' in r.content
    r = client.post("/admin/packs", {"name": "Gói 5", "credits": "5", "price": "600000"}, follow=True)
    assert b'data-testid="admin-pack-row"' in r.content
    client.post("/admin/instructors", {"email": "new@x.com", "fullName": "Thầy Nam"})
    assert outbox[-1].subject == "Lời mời giảng dạy"


def test_instructor_page_and_role_guard(client, instructor, member, make_class, give_credits):
    c = make_class(title="Kids yoga")
    give_credits(member, 1)
    from bookings.services import book

    book(member, c.id)
    client.force_login(instructor)
    r = client.get("/instructor")
    assert b"Kids yoga" in r.content and r.content.count(b'data-testid="roster-row"') == 1
    assert client.get("/admin").status_code == 302


def test_one_failing_reminder_does_not_block_others(member, make_user, make_class, give_credits, outbox, monkeypatch):
    import smtplib

    from bookings.models import Booking
    from bookings.services import book
    from core import emails
    from jobs.runner import run_due_jobs

    clock.set_override(clock.now())
    c = make_class(starts_at=clock.now() + timedelta(hours=24))
    a, b = member, make_user("member")
    for u in (a, b):
        give_credits(u, 1)
        book(u, c.id)
    assert Booking.objects.get(user=a).pk < Booking.objects.get(user=b).pk
    outbox.clear()
    real_send = emails.send

    def flaky(to, subject, body):
        if to == a.email:
            raise smtplib.SMTPRecipientsRefused({to: (550, b"rejected")})
        real_send(to, subject, body)

    monkeypatch.setattr(emails, "send", flaky)
    for _ in range(3):
        run_due_jobs()
    assert [m.to for m in outbox] == [[b.email]]
    assert Booking.objects.get(user=b).reminder_sent_at is not None
    assert Booking.objects.get(user=a).reminder_sent_at is None  # retried on later ticks

    monkeypatch.setattr(emails, "send", real_send)  # recipient recovers within the window
    run_due_jobs()
    assert sorted(m.to[0] for m in outbox) == sorted([a.email, b.email])


def test_admin_web_huge_ids(client, admin):
    client.force_login(admin)
    big = 10**20
    assert client.get(f"/admin?edit={big}").status_code == 200
    for path in (f"/admin/classes/{big}", f"/admin/classes/{big}/cancel", f"/admin/classes/{big}/delete",
                 f"/admin/packs/{big}/active"):
        assert client.post(path).status_code == 404, path


def test_rebooking_in_window_does_not_repeat_reminder(client, member, make_class, give_credits, outbox):
    """R4-1: cancel + re-book after the reminder creates a new booking row; it must not be reminded again."""
    from bookings.services import book, cancel_booking

    starts = datetime(2030, 3, 16, 7, 0, tzinfo=clock.studio_tz())
    set_now(client, starts - timedelta(days=2))
    c = make_class(starts_at=starts)
    give_credits(member, 1)
    first = book(member, c.id)
    outbox.clear()

    set_now(client, starts - timedelta(hours=24))
    assert run_jobs(client) == 1
    cancel_booking(member, first.id)
    second = book(member, c.id)
    assert second.pk != first.pk
    outbox.clear()

    set_now(client, starts - timedelta(hours=23, minutes=58))
    assert run_jobs(client) == 0 and outbox == []
