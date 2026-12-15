"""Waitlist for full classes.

The line is ordered by entry id (join order). Every change to a class's line happens while holding the class
row lock (the same SELECT ... FOR UPDATE that booking takes), then member rows, so a freed spot is handed
to exactly one member and nobody is promoted twice.
"""

import logging
from collections.abc import Callable

from django.db import transaction
from django.db.models import Exists, OuterRef

from accounts.models import User
from billing.services import adjust_balance
from bookings import services, suspensions
from bookings.models import HELD, Booking, WaitlistEntry
from classes import services as class_services
from classes.models import StudioClass
from core import clock, emails
from core.errors import ApiError

log = logging.getLogger(__name__)
WAITING = WaitlistEntry.Status.WAITING
Notice = Callable[[], None]  # an email to send once the transaction has committed


def _waiting(cls_id):
    return WaitlistEntry.objects.filter(studio_class_id=cls_id, status=WAITING)


def position(entry: WaitlistEntry) -> int | None:
    if entry.status != WAITING:
        return None
    return _waiting(entry.studio_class_id).filter(id__lte=entry.id).count()


def to_dict(e: WaitlistEntry, with_class=True) -> dict:
    d = {
        "entryId": e.id,
        "position": position(e),
        "status": e.status,
        "joinedAt": clock.iso(e.created_at),
    }
    if with_class:
        d["class"] = class_services.to_dict(e.studio_class)
    return d


def join(user, class_id) -> WaitlistEntry:
    with transaction.atomic():
        cls = services.locked_class(class_id)
        services.check_bookable(cls, clock.now())
        if Booking.objects.filter(studio_class=cls, status__in=HELD, user=user).exists():
            raise ApiError(409, "ALREADY_BOOKED", "Bạn đã đặt lớp này.")
        if _waiting(cls.id).filter(user=user).exists():
            raise ApiError(409, "ALREADY_WAITLISTED", "Bạn đã ở trong danh sách chờ của lớp này.")
        if services.active_count(cls) < cls.capacity:
            raise ApiError(409, "CLASS_NOT_FULL", "Lớp vẫn còn chỗ, hãy đặt lớp trực tiếp.")
        return WaitlistEntry.objects.create(user=user, studio_class=cls, created_at=clock.now())


def leave(user, entry_id) -> WaitlistEntry:
    with transaction.atomic():
        cls_id = WaitlistEntry.objects.filter(pk=entry_id, user=user).values_list("studio_class_id", flat=True).first()
        if cls_id is None:
            raise ApiError(404, "NOT_FOUND", "Không tìm thấy.")
        services.locked_class(cls_id)
        entry = WaitlistEntry.objects.select_for_update().get(pk=entry_id)
        if entry.status != WAITING:
            raise ApiError(409, "WAITLIST_NOT_ACTIVE", "Bạn không còn trong danh sách chờ.")
        entry.status, entry.ended_at = WaitlistEntry.Status.LEFT, clock.now()
        entry.save(update_fields=["status", "ended_at"])
    return WaitlistEntry.objects.select_related("studio_class__instructor").get(pk=entry.pk)


def entries_for(user) -> list[WaitlistEntry]:
    """The member's entries that are still in line, soonest class first."""
    return list(
        WaitlistEntry.objects.filter(user=user, status=WAITING)
        .select_related("studio_class__instructor")
        .order_by("studio_class__starts_at", "id")
    )


def line_for(cls) -> list[dict]:
    """The class's line in order, for the admin and the instructor roster."""
    rows = _waiting(cls.id).select_related("user").order_by("id")
    return [
        {"entryId": e.id, "position": i, "memberId": e.user_id, "fullName": e.user.full_name,
         "email": e.user.email, "joinedAt": clock.iso(e.created_at)}
        for i, e in enumerate(rows, start=1)
    ]


def mark_booked(user, cls) -> None:
    """The member booked the class directly (a spot was open): they leave the line."""
    _waiting(cls.id).filter(user=user).update(status=WaitlistEntry.Status.BOOKED, ended_at=clock.now())


def close_for_cancelled_class(cls) -> None:
    _waiting(cls.id).update(status=WaitlistEntry.Status.CLASS_CANCELLED, ended_at=clock.now())


def _short_notified_before():
    """True when this member already got the "not enough credits" email for this class (on any entry)."""
    return Exists(
        WaitlistEntry.objects.filter(
            user_id=OuterRef("user_id"), studio_class_id=OuterRef("studio_class_id"), short_notified_at__isnull=False
        )
    )


def lock_members(cls, also=()) -> None:
    """Lock the rows of everyone waiting for this class (plus `also`) in id order. A freeing action may change
    several balances; taking those locks in one global order means two such actions can't deadlock."""
    ids = set(_waiting(cls.id).values_list("user_id", flat=True)) | set(also)
    list(User.objects.select_for_update().filter(pk__in=ids).order_by("pk").values_list("pk", flat=True))


def promote(cls: StudioClass) -> list[Notice]:
    """Fill free spots from the line. Caller holds the class row lock (and a transaction); returns emails to
    send after commit. Members short of credits, or suspended from booking, are skipped and stay in line."""
    now = clock.now()
    if cls.status != StudioClass.Status.SCHEDULED or cls.starts_at <= now:
        return []
    free = cls.capacity - services.active_count(cls)
    if free <= 0:
        return []
    lock_members(cls)
    notices: list[Notice] = []
    line = (
        _waiting(cls.id).select_for_update(of=("self",)).select_related("user")
        .annotate(notified=_short_notified_before()).order_by("id")
    )
    for entry in line:
        if free <= 0:
            break
        member = User.objects.select_for_update().get(pk=entry.user_id)
        if suspensions.active(member.id, now):  # skipped silently; keeps their place
            continue
        if member.credit_balance < cls.credit_cost:
            if not entry.notified:
                entry.short_notified_at = now
                entry.save(update_fields=["short_notified_at"])
                notices.append(_short_email(member, cls))
            continue
        booking = Booking.objects.create(user=member, studio_class=cls, credits_paid=cls.credit_cost, created_at=now)
        adjust_balance(member.id, -cls.credit_cost, "booking", f"booking:{booking.id}")
        entry.status, entry.ended_at, entry.booking = WaitlistEntry.Status.PROMOTED, now, booking
        entry.save(update_fields=["status", "ended_at", "booking"])
        notices += [services.confirmation_email(member, cls), _promoted_email(member, cls)]
        free -= 1
    return notices


def promote_now(class_id) -> list[Notice]:
    """Lock the class and fill its free spots (for callers that don't already hold the lock)."""
    return promote(services.locked_class(class_id))


def send(notices: list[Notice]) -> None:
    for notice in notices:
        notice()


def _promoted_email(user, cls) -> Notice:
    return lambda: emails.send_quietly(
        user.email,
        "Bạn đã có chỗ trong lớp",
        f"Xin chào {user.full_name},\n\nĐã có chỗ trống và bạn được chuyển từ danh sách chờ vào lớp "
        f"\"{cls.title}\" ({clock.format_vi(cls.starts_at)}).\nĐã trừ {cls.credit_cost} buổi.\n\nStudio",
    )


def _short_email(user, cls) -> Notice:
    return lambda: emails.send_quietly(
        user.email,
        "Không đủ credit để nhận chỗ",
        f"Xin chào {user.full_name},\n\nLớp \"{cls.title}\" ({clock.format_vi(cls.starts_at)}) vừa có chỗ trống "
        f"nhưng tài khoản của bạn không đủ {cls.credit_cost} buổi nên chưa thể nhận chỗ.\n"
        f"Bạn vẫn giữ vị trí trong danh sách chờ; hãy mua thêm buổi tập để nhận chỗ tiếp theo.\n\nStudio",
    )


def close_started(now) -> int:
    """Job: close the line of every class that has started and tell those members. Returns entries closed."""
    due = (
        WaitlistEntry.objects.filter(status=WAITING, studio_class__starts_at__lte=now)
        .order_by("studio_class__starts_at", "id").values_list("pk", flat=True)
    )
    closed = 0
    for pk in list(due):
        try:
            closed += _close_one(pk, now)
        except Exception:  # noqa: BLE001 - one bad recipient must not block the others; retried next tick
            log.exception("closing waitlist entry %s failed; will retry next tick", pk)
    return closed


def _close_one(pk, now) -> int:
    with transaction.atomic():
        e = (
            WaitlistEntry.objects.select_for_update(skip_locked=True, of=("self",))
            .select_related("user", "studio_class")
            .filter(pk=pk, status=WAITING)
            .first()
        )
        if e is None:
            return 0
        c = e.studio_class
        # Sent inside the transaction: if SMTP fails the entry stays open and the next tick retries.
        emails.send(
            e.user.email,
            "Lớp đã bắt đầu, bạn chưa có chỗ",
            f"Xin chào {e.user.full_name},\n\nLớp \"{c.title}\" ({clock.format_vi(c.starts_at)}) đã bắt đầu "
            f"và không còn chỗ trống cho bạn. Bạn đã được rút khỏi danh sách chờ; không có buổi nào bị trừ."
            f"\n\nStudio",
        )
        e.status, e.ended_at = WaitlistEntry.Status.CLOSED, now
        e.save(update_fields=["status", "ended_at"])
        return 1
