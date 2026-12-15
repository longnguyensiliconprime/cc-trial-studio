"""Attendance: the instructor (or the admin) marks each booking attended or no_show around the class;
bookings still unmarked 24 hours after the end become attended (job)."""

from datetime import timedelta

from django.db import transaction
from django.db.models import DateTimeField, ExpressionWrapper, F

from accounts.models import User
from bookings import services, suspensions
from bookings.models import HELD, Booking
from classes.models import StudioClass
from core import clock
from core.errors import ApiError, validation_error

OPENS_BEFORE_START = timedelta(minutes=15)
CLOSES_AFTER_END = timedelta(hours=24)
MARKS = (Booking.Status.ATTENDED, Booking.Status.NO_SHOW)


def window(cls) -> tuple:
    return cls.starts_at - OPENS_BEFORE_START, cls.ends_at + CLOSES_AFTER_END


def is_open(cls, now) -> bool:
    opens, closes = window(cls)
    return cls.status == StudioClass.Status.SCHEDULED and opens <= now < closes


def roster(cls) -> list[dict]:
    """Bookings holding a spot in the class, with their attendance status."""
    rows = Booking.objects.filter(studio_class=cls, status__in=HELD).select_related("user")
    return [roster_row(b) for b in rows.order_by("created_at", "id")]


def roster_row(b: Booking) -> dict:
    return {"bookingId": b.id, "memberId": b.user_id, "fullName": b.user.full_name, "email": b.user.email,
            "bookedAt": clock.iso(b.created_at), "status": b.status, "markedAt": clock.iso(b.marked_at)}


def mark(actor, class_id, booking_id, status) -> Booking:
    if status not in MARKS:
        raise validation_error({"status": "Phải là 'attended' hoặc 'no_show'."})
    if not isinstance(booking_id, int) or isinstance(booking_id, bool) or not 0 < booking_id < 2**63:
        raise validation_error({"bookingId": "Phải là mã lượt đặt hợp lệ."})
    with transaction.atomic():
        cls = services.locked_class(class_id)
        if actor.role != User.Role.ADMIN and cls.instructor_id != actor.id:
            raise ApiError(404, "NOT_FOUND", "Không tìm thấy lớp học.")
        booking = Booking.objects.select_for_update().filter(pk=booking_id, studio_class=cls).first()
        if booking is None:
            raise ApiError(404, "NOT_FOUND", "Không tìm thấy lượt đặt trong lớp này.")
        if cls.status == StudioClass.Status.CANCELLED:
            raise ApiError(409, "CLASS_CANCELLED", "Lớp học đã bị hủy.")
        now = clock.now()
        if not is_open(cls, now):
            raise ApiError(409, "ATTENDANCE_WINDOW_CLOSED",
                           "Chỉ điểm danh từ 15 phút trước giờ học đến 24 giờ sau khi lớp kết thúc.")
        if booking.status not in HELD:
            raise ApiError(409, "BOOKING_NOT_ACTIVE", "Lượt đặt này đã bị hủy.")
        notice = None
        if booking.status != status:
            User.objects.select_for_update().filter(pk=booking.user_id).values_list("pk", flat=True).first()
            booking.status, booking.marked_at, booking.marked_by = status, now, actor
            booking.save(update_fields=["status", "marked_at", "marked_by"])
            if status == Booking.Status.NO_SHOW:
                notice = suspensions.after_no_show(booking, now)
    if notice:
        notice()
    return Booking.objects.select_related("user").get(pk=booking.pk)


def auto_attend(now) -> int:
    """Job: bookings still unmarked 24 hours after their class ended become attended."""
    ended = (
        StudioClass.objects.filter(status=StudioClass.Status.SCHEDULED)
        .alias(closes=ExpressionWrapper(
            F("starts_at") + F("duration_minutes") * timedelta(minutes=1) + CLOSES_AFTER_END,
            output_field=DateTimeField()))
        .filter(closes__lte=now)
    )
    return Booking.objects.filter(status=Booking.Status.BOOKED, studio_class__in=ended.values("pk")).update(
        status=Booking.Status.ATTENDED, marked_at=now
    )
