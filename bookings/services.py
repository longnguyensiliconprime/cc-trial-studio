"""Booking rules. Lock order everywhere: class row, then waitlist entries, then user rows (billing.adjust_balance)."""

import logging
from datetime import timedelta

from django.db import transaction
from django.db.models import F

from accounts.models import User
from billing.services import adjust_balance, expire_gifts_for
from bookings import class_changes, suspensions, waitlist
from bookings.models import HELD, Booking
from calendars.services import booking_attachment
from classes import services as class_services
from classes.models import StudioClass
from core import clock, emails
from core.errors import ApiError
from memberships import services as memberships

log = logging.getLogger(__name__)
BOOKED = Booking.Status.BOOKED
# Member cancellation refunds by notice: >= 24 h -> 100%, >= 2 h -> 50% (rounded down), under 2 h -> nothing.
FULL_REFUND_NOTICE = timedelta(hours=24)
HALF_REFUND_NOTICE = timedelta(hours=2)


# refundReason of a member cancellation: the tiers above, or the full refund after a schedule change (F3-B).
NOTICE = "NOTICE"
SCHEDULE_CHANGED = "SCHEDULE_CHANGED"
MEMBERSHIP_EXPIRED = "MEMBERSHIP_EXPIRED"  # F4: cancelled by the studio because the membership it used expired
MEMBERSHIP_PAUSED = "MEMBERSHIP_PAUSED"  # KAN-1481: cancelled because the membership was paused


def refund_for(cls, credits_paid: int, now, booking: Booking | None = None) -> int:
    """Credits a member gets back for cancelling now. Pass `booking` to apply its schedule-change window."""
    if booking is not None and class_changes.free_cancel_open(booking, now):
        return credits_paid
    notice = cls.starts_at - now
    if notice >= FULL_REFUND_NOTICE:
        return credits_paid
    if notice >= HALF_REFUND_NOTICE:
        return credits_paid // 2
    return 0


def _not_found():
    return ApiError(404, "NOT_FOUND", "Không tìm thấy.")


def refund_reason(b: Booking) -> str | None:
    """Why the booking was refunded what it was: NOTICE / SCHEDULE_CHANGED for member cancellations (rows from
    before F3-B have no stored reason and were all NOTICE), CLASS_CANCELLED when the studio cancelled the class,
    null while the booking is still active."""
    if b.status == Booking.Status.CLASS_CANCELLED:
        return "CLASS_CANCELLED"
    if b.status in (Booking.Status.CANCELLED, Booking.Status.LATE_CANCELLED):
        return b.refund_reason or NOTICE
    return None


def to_dict(b: Booking) -> dict:
    return {
        "id": b.id,
        "status": b.status,
        "creditsPaid": b.credits_paid,
        "refundedCredits": b.refunded_credits,
        "refundReason": refund_reason(b),
        "freeCancelUntil": clock.iso(class_changes.free_cancel_until(b)),
        "createdAt": clock.iso(b.created_at),
        "cancelledAt": clock.iso(b.cancelled_at),
        "class": class_services.to_dict(b.studio_class),
    }


def locked_class(class_id) -> StudioClass:
    cls = StudioClass.objects.select_for_update(of=("self",)).select_related("instructor").filter(pk=class_id).first()
    if cls is None:
        raise _not_found()
    return cls


def active_count(cls) -> int:
    return Booking.objects.filter(studio_class=cls, status__in=HELD).count()


def taken(cls) -> int:
    """Spots in use: bookings holding one plus open waitlist offers."""
    return active_count(cls) + waitlist.offers_open(cls.id)


def check_bookable(cls, now) -> None:
    if cls.status == StudioClass.Status.CANCELLED:
        raise ApiError(409, "CLASS_CANCELLED", "Lớp học đã bị hủy.")
    if cls.starts_at <= now:
        raise ApiError(409, "CLASS_STARTED", "Lớp học đã bắt đầu.")


def paid_line(b: Booking) -> str:
    return "Đặt bằng gói thành viên, không trừ buổi." if b.membership_id else f"Đã trừ {b.credits_paid} buổi."


def new_booking(user_id, cls, now, entitlement_at=None) -> Booking:
    """Create a booking and pay for it. Caller holds the class row lock. While the member has a usable
    membership the booking costs no credits and counts towards its daily limit (409 DAILY_LIMIT); otherwise
    the class's credits are deducted (402 INSUFFICIENT_CREDITS). Locks the member row, then the membership.

    `now` may predate a wait for the member row, during which a pause can commit, so whether the membership is
    usable is decided at a time read once that lock is held. A caller that already holds the lock and decided at
    such a time passes it as `entitlement_at`."""
    User.objects.select_for_update().filter(pk=user_id).values_list("pk", flat=True).first()
    checked_at = entitlement_at or clock.now()
    m = memberships.usable(user_id, checked_at, lock=True)
    if m is not None:
        memberships.check_daily_limit(m, cls)
        return Booking.objects.create(user_id=user_id, studio_class=cls, credits_paid=0, membership=m, created_at=now)
    booking = Booking.objects.create(user_id=user_id, studio_class=cls, credits_paid=cls.credit_cost, created_at=now)
    adjust_balance(user_id, -cls.credit_cost, "booking", f"booking:{booking.id}", at=checked_at)
    return booking


def confirmation_email(booking):
    """The booking confirmation with the class as an .ics attachment, as a callable to run after the
    transaction commits."""

    def send():
        user, cls = booking.user, booking.studio_class
        emails.send_quietly(
            user.email,
            "Xác nhận đặt lớp",
            f"Xin chào {user.full_name},\n\nBạn đã đặt lớp \"{cls.title}\" vào {clock.format_vi(cls.starts_at)} "
            f"với {cls.instructor.full_name}.\n{paid_line(booking)}\n"
            f"Tệp lịch (.ics) đính kèm để thêm buổi học vào lịch của bạn.\n\nStudio",
            attachments=[booking_attachment(booking)],
        )

    return send


def book(user, class_id) -> Booking:
    try:
        with transaction.atomic():
            cls = locked_class(class_id)
            now = clock.now()
            check_bookable(cls, now)
            if Booking.objects.filter(studio_class=cls, status__in=HELD, user=user).exists():
                raise ApiError(409, "ALREADY_BOOKED", "Bạn đã đặt lớp này.")
            suspensions.check_can_book(user.id, now)
            if taken(cls) >= cls.capacity:
                raise ApiError(409, "CLASS_FULL", "Lớp đã đủ chỗ.")
            booking = new_booking(user.id, cls, now)
            waitlist.mark_booked(user, cls)
    except ApiError as e:
        if e.code == "INSUFFICIENT_CREDITS":
            expire_gifts_for(user.id)
        raise
    booking = Booking.objects.select_related("studio_class__instructor", "user").get(pk=booking.pk)
    confirmation_email(booking)()
    return booking


def cancel_booking(user, booking_id) -> Booking:
    with transaction.atomic():
        row = Booking.objects.filter(pk=booking_id, user=user).values_list("studio_class_id", flat=True).first()
        if row is None:
            raise _not_found()
        cls = locked_class(row)
        booking = Booking.objects.select_for_update().get(pk=booking_id)
        if booking.status != BOOKED:
            raise ApiError(409, "BOOKING_NOT_ACTIVE", "Lượt đặt này đã bị hủy.")
        now = clock.now()
        if cls.starts_at <= now:
            raise ApiError(409, "CLASS_STARTED", "Lớp học đã bắt đầu.")
        waitlist.lock_members(cls, also=[user.id])
        booking.studio_class = cls
        changed = class_changes.free_cancel_open(booking, now)
        refund = refund_for(cls, booking.credits_paid, now, booking)
        late = cls.starts_at - now < FULL_REFUND_NOTICE and not changed
        booking.status = Booking.Status.LATE_CANCELLED if late else Booking.Status.CANCELLED
        booking.cancelled_at = now
        booking.refunded_credits = refund
        booking.refund_reason = SCHEDULE_CHANGED if changed else NOTICE
        booking.save(update_fields=["status", "cancelled_at", "refunded_credits", "refund_reason"])
        if booking.refunded_credits:
            adjust_balance(user.id, booking.refunded_credits, "booking_cancelled", f"booking:{booking.id}")
        notices = waitlist.promote(cls)
    refund_line = f"Đã hoàn {refund}/{booking.credits_paid} buổi vào tài khoản."
    if booking.membership_id:
        refund_line = "Lượt đặt bằng gói thành viên: không hoàn buổi."
        if late:
            refund_line += " (Hủy dưới 24 giờ trước giờ học được tính là hủy muộn.)"
    elif changed:
        refund_line += " (Lớp đã đổi giờ hơn 60 phút: hoàn 100% trong 48 giờ sau thay đổi.)"
    elif late:
        refund_line += " (Hủy dưới 24 giờ trước giờ học: hoàn 50%; dưới 2 giờ: không hoàn.)"
    emails.send_quietly(
        user.email,
        "Đã hủy đặt lớp",
        f"Xin chào {user.full_name},\n\nBạn đã hủy lớp \"{cls.title}\" ({clock.format_vi(cls.starts_at)}).\n"
        f"{refund_line}\n\nStudio",
    )
    waitlist.send(notices)
    return Booking.objects.select_related("studio_class__instructor").get(pk=booking.pk)


def cancel_class(class_id) -> StudioClass:
    with transaction.atomic():
        cls = locked_class(class_id)
        if cls.status == StudioClass.Status.CANCELLED:
            raise ApiError(409, "CLASS_CANCELLED", "Lớp học đã bị hủy.")
        now = clock.now()
        cls.status = StudioClass.Status.CANCELLED
        cls.save(update_fields=["status"])
        affected = list(
            Booking.objects.select_for_update(of=("self",))
            .select_related("user")
            .filter(studio_class=cls, status__in=HELD)
        )
        # Lock every member row up front in id order, so two class cancellations can't deadlock.
        list(User.objects.select_for_update().filter(pk__in=[b.user_id for b in affected]).order_by("pk"))
        for b in affected:
            b.status, b.cancelled_at, b.refunded_credits = Booking.Status.CLASS_CANCELLED, now, b.credits_paid
            b.save(update_fields=["status", "cancelled_at", "refunded_credits"])
            if b.credits_paid:  # nothing to refund for a membership booking
                adjust_balance(b.user_id, b.credits_paid, "class_cancelled", f"booking:{b.id}")
        waitlist.close_for_cancelled_class(cls)
    for b in affected:
        emails.send_quietly(
            b.user.email,
            "Lớp học đã bị hủy",
            f"Xin chào {b.user.full_name},\n\nRất tiếc, lớp \"{cls.title}\" ({clock.format_vi(cls.starts_at)}) "
            f"đã bị hủy. "
            + (f"Đã hoàn {b.credits_paid} buổi vào tài khoản của bạn." if b.credits_paid else
               "Lượt đặt bằng gói thành viên được hủy, không trừ buổi nào.")
            + "\n\nStudio",
        )
    return class_services.get_class(cls.pk)


def cancel_after_expiry(now) -> int:
    """Job: bookings made through a membership that has expired, for classes starting at or after the expiry
    (and not started yet), are cancelled: no refund (nothing was paid), the spot goes to the waitlist, and the
    member gets an email. Each booking is handled in its own transaction; failures are retried next tick."""
    due = (
        Booking.objects.filter(
            status=BOOKED, membership__status="expired", studio_class__status=StudioClass.Status.SCHEDULED,
            studio_class__starts_at__gte=F("membership__expired_at"), studio_class__starts_at__gt=now,
        )
        .order_by("studio_class__starts_at", "id")
        .values_list("pk", "studio_class_id")
    )
    done = 0
    for pk, cls_id in list(due):
        try:
            done += _cancel_expired_one(pk, cls_id, now)
        except Exception:  # noqa: BLE001 - one booking must not block the others
            log.exception("cancelling booking %s after membership expiry failed; will retry next tick", pk)
    return done


def _cancel_expired_one(pk, cls_id, now) -> int:
    with transaction.atomic():
        cls = locked_class(cls_id)
        b = Booking.objects.select_for_update(of=("self",)).select_related("user").filter(pk=pk, status=BOOKED).first()
        if b is None or cls.starts_at <= now:
            return 0
        waitlist.lock_members(cls, also=[b.user_id])
        b.status, b.cancelled_at, b.refunded_credits = Booking.Status.CANCELLED, now, 0
        b.refund_reason = MEMBERSHIP_EXPIRED
        b.save(update_fields=["status", "cancelled_at", "refunded_credits", "refund_reason"])
        notices = waitlist.promote(cls)
    emails.send_quietly(
        b.user.email,
        "Đã hủy đặt lớp",
        f"Xin chào {b.user.full_name},\n\nGói thành viên của bạn đã hết hạn nên lượt đặt lớp \"{cls.title}\" "
        f"({clock.format_vi(cls.starts_at)}) đã được hủy. Bạn có thể đặt lại bằng buổi tập hoặc gia hạn gói."
        f"\n\nStudio",
    )
    waitlist.send(notices)
    return 1


def bookings_for(user):
    return (
        Booking.objects.filter(user=user)
        .select_related("studio_class__instructor")
        .order_by("-studio_class__starts_at", "-id")
    )
