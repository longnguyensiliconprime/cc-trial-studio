"""Booking rules. Lock order everywhere: class row, then user row (via billing.adjust_balance)."""

from django.db import transaction

from billing.services import adjust_balance
from bookings.models import Booking
from classes import services as class_services
from classes.models import StudioClass
from core import clock, emails
from core.errors import ApiError

BOOKED = Booking.Status.BOOKED


def _not_found():
    return ApiError(404, "NOT_FOUND", "Không tìm thấy.")


def to_dict(b: Booking) -> dict:
    return {
        "id": b.id,
        "status": b.status,
        "creditsPaid": b.credits_paid,
        "createdAt": clock.iso(b.created_at),
        "cancelledAt": clock.iso(b.cancelled_at),
        "class": class_services.to_dict(b.studio_class),
    }


def _locked_class(class_id) -> StudioClass:
    cls = StudioClass.objects.select_for_update(of=("self",)).select_related("instructor").filter(pk=class_id).first()
    if cls is None:
        raise _not_found()
    return cls


def book(user, class_id) -> Booking:
    with transaction.atomic():
        cls = _locked_class(class_id)
        now = clock.now()
        if cls.status == StudioClass.Status.CANCELLED:
            raise ApiError(409, "CLASS_CANCELLED", "Lớp học đã bị hủy.")
        if cls.starts_at <= now:
            raise ApiError(409, "CLASS_STARTED", "Lớp học đã bắt đầu.")
        active = Booking.objects.filter(studio_class=cls, status=BOOKED)
        if active.filter(user=user).exists():
            raise ApiError(409, "ALREADY_BOOKED", "Bạn đã đặt lớp này.")
        if active.count() >= cls.capacity:
            raise ApiError(409, "CLASS_FULL", "Lớp đã đủ chỗ.")
        booking = Booking.objects.create(user=user, studio_class=cls, credits_paid=cls.credit_cost, created_at=now)
        adjust_balance(user.id, -cls.credit_cost, "booking", f"booking:{booking.id}")
    booking = Booking.objects.select_related("studio_class__instructor", "user").get(pk=booking.pk)
    emails.send_quietly(
        user.email,
        "Xác nhận đặt lớp",
        f"Xin chào {user.full_name},\n\nBạn đã đặt lớp \"{cls.title}\" vào {clock.format_vi(cls.starts_at)} "
        f"với {cls.instructor.full_name}.\nĐã trừ {cls.credit_cost} buổi.\n\nStudio",
    )
    return booking


def cancel_booking(user, booking_id) -> Booking:
    with transaction.atomic():
        row = Booking.objects.filter(pk=booking_id, user=user).values_list("studio_class_id", flat=True).first()
        if row is None:
            raise _not_found()
        cls = _locked_class(row)
        booking = Booking.objects.select_for_update().get(pk=booking_id)
        if booking.status != BOOKED:
            raise ApiError(409, "BOOKING_NOT_ACTIVE", "Lượt đặt này đã bị hủy.")
        now = clock.now()
        if cls.starts_at <= now:
            raise ApiError(409, "CLASS_STARTED", "Lớp học đã bắt đầu.")
        booking.status, booking.cancelled_at = Booking.Status.CANCELLED, now
        booking.save(update_fields=["status", "cancelled_at"])
        adjust_balance(user.id, booking.credits_paid, "booking_cancelled", f"booking:{booking.id}")
    emails.send_quietly(
        user.email,
        "Đã hủy đặt lớp",
        f"Xin chào {user.full_name},\n\nBạn đã hủy lớp \"{cls.title}\" ({clock.format_vi(cls.starts_at)}).\n"
        f"Đã hoàn {booking.credits_paid} buổi vào tài khoản.\n\nStudio",
    )
    return Booking.objects.select_related("studio_class__instructor").get(pk=booking.pk)


def cancel_class(class_id) -> StudioClass:
    with transaction.atomic():
        cls = _locked_class(class_id)
        if cls.status == StudioClass.Status.CANCELLED:
            raise ApiError(409, "CLASS_CANCELLED", "Lớp học đã bị hủy.")
        now = clock.now()
        cls.status = StudioClass.Status.CANCELLED
        cls.save(update_fields=["status"])
        affected = list(
            Booking.objects.select_for_update(of=("self",))
            .select_related("user")
            .filter(studio_class=cls, status=BOOKED)
        )
        for b in affected:
            b.status, b.cancelled_at = Booking.Status.CLASS_CANCELLED, now
            b.save(update_fields=["status", "cancelled_at"])
            adjust_balance(b.user_id, b.credits_paid, "class_cancelled", f"booking:{b.id}")
    for b in affected:
        emails.send_quietly(
            b.user.email,
            "Lớp học đã bị hủy",
            f"Xin chào {b.user.full_name},\n\nRất tiếc, lớp \"{cls.title}\" ({clock.format_vi(cls.starts_at)}) "
            f"đã bị hủy. Đã hoàn {b.credits_paid} buổi vào tài khoản của bạn.\n\nStudio",
        )
    return class_services.get_class(cls.pk)


def bookings_for(user):
    return (
        Booking.objects.filter(user=user)
        .select_related("studio_class__instructor")
        .order_by("-studio_class__starts_at", "-id")
    )
