"""No-show penalty: a member's 3rd no-show within 30 days suspends booking for 7 days.

No-shows are placed in time by their class's start. Only no-shows recorded after the member's previous
suspension started count towards the next one, so each suspension takes three fresh no-shows.
"""

from collections.abc import Callable
from datetime import timedelta

from django.db import transaction

from accounts.models import User
from bookings.models import Booking, Suspension
from core import clock, emails
from core.errors import ApiError

WINDOW = timedelta(days=30)
LENGTH = timedelta(days=7)
THRESHOLD = 3
SUBJECT = "Tài khoản tạm khóa đặt lớp"


def active(user_id, now) -> Suspension | None:
    return (
        Suspension.objects.filter(user_id=user_id, lifted_at__isnull=True, started_at__lte=now, until__gt=now)
        .order_by("-until")
        .first()
    )


def check_can_book(user_id, now) -> None:
    s = active(user_id, now)
    if s is not None:
        raise ApiError(
            409, "BOOKING_SUSPENDED",
            f"Tài khoản tạm khóa đặt lớp đến {clock.format_vi(s.until)} do vắng mặt nhiều lần.",
            extra={"suspendedUntil": clock.iso(s.until)},
        )


def to_dict(s: Suspension | None, member_id) -> dict:
    return {
        "memberId": member_id,
        "suspendedUntil": clock.iso(s.until) if s and s.lifted_at is None else None,
        "startedAt": clock.iso(s.started_at) if s else None,
        "liftedAt": clock.iso(s.lifted_at) if s else None,
    }


def after_no_show(booking: Booking, now) -> Callable[[], None] | None:
    """Called when `booking` has just become a no-show, with the member's row locked. Starts a suspension
    when this is the member's 3rd no-show within 30 days; returns the email to send after commit."""
    if active(booking.user_id, now) is not None:
        return None
    last = Suspension.objects.filter(user_id=booking.user_id).order_by("-started_at").first()
    rows = Booking.objects.filter(user_id=booking.user_id, status=Booking.Status.NO_SHOW)
    if last is not None:
        rows = rows.filter(marked_at__gt=last.started_at)
    times = list(rows.order_by("studio_class__starts_at", "id").values_list("id", "studio_class__starts_at"))
    i = next((k for k, (pk, _) in enumerate(times) if pk == booking.id), None)
    if i is None:
        return None
    hit = any(
        0 <= j and j + THRESHOLD - 1 < len(times) and times[j + THRESHOLD - 1][1] - times[j][1] < WINDOW
        for j in range(i - THRESHOLD + 1, i + 1)
    )
    if not hit:
        return None
    s = Suspension.objects.create(user_id=booking.user_id, started_at=now, until=now + LENGTH, booking=booking)
    user = User.objects.get(pk=booking.user_id)
    return lambda: emails.send_quietly(
        user.email,
        SUBJECT,
        f"Xin chào {user.full_name},\n\nBạn đã vắng mặt {THRESHOLD} buổi học trong vòng 30 ngày mà không hủy trước. "
        f"Tài khoản của bạn tạm thời không thể đặt lớp mới cho đến {clock.format_vi(s.until)}.\n"
        f"Các lớp bạn đã đặt vẫn được giữ nguyên.\n\nStudio",
    )


def _member(member_id) -> User:
    user = User.objects.filter(pk=member_id, role=User.Role.MEMBER).first()
    if user is None:
        raise ApiError(404, "NOT_FOUND", "Không tìm thấy học viên.")
    return user


def current(member_id) -> dict:
    user = _member(member_id)
    return to_dict(active(user.id, clock.now()), user.id)


def lift(member_id, admin) -> dict:
    user = _member(member_id)
    with transaction.atomic():
        User.objects.select_for_update().filter(pk=user.id).values_list("pk", flat=True).first()
        now = clock.now()
        s = active(user.id, now)
        if s is None:
            raise ApiError(409, "NOT_SUSPENDED", "Học viên không bị tạm khóa đặt lớp.")
        # Lift every overlapping one, so none is left active.
        Suspension.objects.filter(user=user, lifted_at__isnull=True, until__gt=now).update(
            lifted_at=now, lifted_by=admin
        )
        s.refresh_from_db()
    return to_dict(s, user.id)
