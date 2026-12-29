"""Waitlist for full classes.

The line is ordered by entry id (join order). Every change to a class's line happens while holding the class
row lock (the same SELECT ... FOR UPDATE that booking takes), then member rows, so a freed spot is handed
to exactly one member and nobody is promoted twice.

More than 2 hours before the start a freed spot is booked for the first eligible member at once. Within
2 hours it is offered instead: the entry becomes `offered`, holds the spot for 30 minutes and the member
accepts it (credits are taken then); an offer that runs out passes to the next member (job).
"""

import logging
from collections.abc import Callable
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef

from accounts.models import User
from billing.services import expire_gifts, expire_gifts_for
from bookings import services, suspensions
from bookings.models import HELD, IN_LINE, Booking, WaitlistEntry
from classes import services as class_services
from classes.models import StudioClass
from core import clock, emails
from core.errors import ApiError
from memberships import services as memberships

log = logging.getLogger(__name__)
WAITING = WaitlistEntry.Status.WAITING
OFFERED = WaitlistEntry.Status.OFFERED
OFFER_WINDOW = timedelta(hours=2)  # spots freed this close to the start are offered, not auto-booked
OFFER_TTL = timedelta(minutes=30)
OFFER_SUBJECT = "Có chỗ trống — xác nhận trong 30 phút"
Notice = Callable[[], None]  # an email to send once the transaction has committed


def _waiting(cls_id):
    return WaitlistEntry.objects.filter(studio_class_id=cls_id, status=WAITING)


def _in_line(cls_id):
    """Waiting or holding an offer."""
    return WaitlistEntry.objects.filter(studio_class_id=cls_id, status__in=IN_LINE)


def offers_open(cls_id) -> int:
    """Spots held by open offers (until the member accepts or the expiry job passes them on)."""
    return WaitlistEntry.objects.filter(studio_class_id=cls_id, status=OFFERED).count()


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
        "offerExpiresAt": clock.iso(e.offer_expires_at) if e.status == OFFERED else None,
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
        if _in_line(cls.id).filter(user=user).exists():
            raise ApiError(409, "ALREADY_WAITLISTED", "Bạn đã ở trong danh sách chờ của lớp này.")
        if services.taken(cls) < cls.capacity:
            raise ApiError(409, "CLASS_NOT_FULL", "Lớp vẫn còn chỗ, hãy đặt lớp trực tiếp.")
        return WaitlistEntry.objects.create(user=user, studio_class=cls, created_at=clock.now())


def leave(user, entry_id) -> WaitlistEntry:
    with transaction.atomic():
        cls_id = WaitlistEntry.objects.filter(pk=entry_id, user=user).values_list("studio_class_id", flat=True).first()
        if cls_id is None:
            raise ApiError(404, "NOT_FOUND", "Không tìm thấy.")
        cls = services.locked_class(cls_id)
        entry = WaitlistEntry.objects.select_for_update().get(pk=entry_id)
        if entry.status not in IN_LINE:
            raise ApiError(409, "WAITLIST_NOT_ACTIVE", "Bạn không còn trong danh sách chờ.")
        declined = entry.status == OFFERED
        entry.status, entry.ended_at = WaitlistEntry.Status.LEFT, clock.now()
        entry.save(update_fields=["status", "ended_at"])
        notices = promote(cls) if declined else []  # a declined offer passes to the next member
    send(notices)
    return WaitlistEntry.objects.select_related("studio_class__instructor").get(pk=entry.pk)


def entries_for(user) -> list[WaitlistEntry]:
    """The member's entries that are still in line, soonest class first."""
    return list(
        WaitlistEntry.objects.filter(user=user, status__in=IN_LINE)
        .select_related("studio_class__instructor")
        .order_by("studio_class__starts_at", "id")
    )


def line_for(cls) -> list[dict]:
    """The class's line in order, for the admin and the instructor roster: open offers first (no position),
    then the waiting members numbered from 1."""
    rows = sorted(_in_line(cls.id).select_related("user"), key=lambda e: (e.status != OFFERED, e.id))
    out, pos = [], 0
    for e in rows:
        pos += e.status == WAITING
        out.append({"entryId": e.id, "position": pos if e.status == WAITING else None, "status": e.status,
                    "memberId": e.user_id, "fullName": e.user.full_name, "email": e.user.email,
                    "joinedAt": clock.iso(e.created_at),
                    "offerExpiresAt": clock.iso(e.offer_expires_at) if e.status == OFFERED else None})
    return out


def mark_booked(user, cls) -> None:
    """The member booked the class directly (a spot was open): they leave the line."""
    _in_line(cls.id).filter(user=user).update(status=WaitlistEntry.Status.BOOKED, ended_at=clock.now())


def close_for_cancelled_class(cls) -> None:
    _in_line(cls.id).update(status=WaitlistEntry.Status.CLASS_CANCELLED, ended_at=clock.now())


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
    send after commit. Members short of credits, at their membership's daily limit, or suspended from booking, are
    skipped and stay in line. A member with a usable membership is booked through it (no credits)."""
    now = clock.now()
    if cls.status != StudioClass.Status.SCHEDULED or cls.starts_at <= now:
        return []
    free = cls.capacity - services.taken(cls)
    if free <= 0:
        return []
    offer = cls.starts_at - now < OFFER_WINDOW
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
        entitlement_at = clock.now()  # `now` may predate a wait for the member rows, see services.new_booking
        if suspensions.active(member.id, now):  # skipped silently; keeps their place
            continue
        if memberships.is_paused_user(member.id, entitlement_at):  # skipped silently; keeps their place
            continue
        m = memberships.usable(member.id, entitlement_at)
        if m is not None:
            if memberships.day_full(m, cls):  # skipped silently, like a suspension; keeps their place
                continue
        else:
            if expire_gifts(member.id, entitlement_at):
                member.refresh_from_db(fields=["credit_balance"])
            if member.credit_balance < cls.credit_cost:
                if not entry.notified:
                    entry.short_notified_at = now
                    entry.save(update_fields=["short_notified_at"])
                    notices.append(_short_email(member, cls))
                continue
        if offer:
            entry.status, entry.offered_at, entry.offer_expires_at = OFFERED, now, now + OFFER_TTL
            entry.offered_via_membership = m is not None
            entry.save(update_fields=["status", "offered_at", "offer_expires_at", "offered_via_membership"])
            notices.append(_offer_email(member, cls, entry, via_membership=m is not None))
            free -= 1
            continue
        booking = services.new_booking(member.id, cls, now, entitlement_at)
        entry.status, entry.ended_at, entry.booking = WaitlistEntry.Status.PROMOTED, now, booking
        entry.save(update_fields=["status", "ended_at", "booking"])
        notices += [services.confirmation_email(booking), _promoted_email(member, cls, booking)]
        free -= 1
    return notices


def promote_now(class_id) -> list[Notice]:
    """Lock the class and fill its free spots (for callers that don't already hold the lock)."""
    return promote(services.locked_class(class_id))


def send(notices: list[Notice]) -> None:
    for notice in notices:
        notice()


def _promoted_email(user, cls, booking) -> Notice:
    return lambda: emails.send_quietly(
        user.email,
        "Bạn đã có chỗ trong lớp",
        f"Xin chào {user.full_name},\n\nĐã có chỗ trống và bạn được chuyển từ danh sách chờ vào lớp "
        f"\"{cls.title}\" ({clock.format_vi(cls.starts_at)}).\n{services.paid_line(booking)}\n\nStudio",
    )


def _offer_email(user, cls, entry, via_membership=False) -> Notice:
    link = f"{settings.APP_BASE_URL}/me?offer={entry.id}"
    cost = "đặt bằng gói thành viên" if via_membership else f"sẽ trừ {cls.credit_cost} buổi khi xác nhận"
    return lambda: emails.send_quietly(
        user.email,
        OFFER_SUBJECT,
        f"Xin chào {user.full_name},\n\nLớp \"{cls.title}\" ({clock.format_vi(cls.starts_at)}) vừa có chỗ trống "
        f"và bạn đứng đầu danh sách chờ.\nHãy xác nhận trước {clock.format_vi(entry.offer_expires_at)} "
        f"để nhận chỗ ({cost}):\n{link}\n\n"
        f"Sau 30 phút nếu bạn chưa xác nhận, chỗ sẽ được chuyển cho người tiếp theo.\n\nStudio",
    )


def accept(user, entry_id) -> Booking:
    """The member takes the spot they were offered; it is paid for now (credits or membership)."""
    try:
        with transaction.atomic():
            cls_id = (
                WaitlistEntry.objects.filter(pk=entry_id, user=user)
                .values_list("studio_class_id", flat=True)
                .first()
            )
            if cls_id is None:
                raise ApiError(404, "NOT_FOUND", "Không tìm thấy.")
            cls = services.locked_class(cls_id)
            entry = WaitlistEntry.objects.select_for_update().get(pk=entry_id)
            now = clock.now()
            if entry.status == WaitlistEntry.Status.OFFER_EXPIRED or (
                entry.status == OFFERED and entry.offer_expires_at <= now
            ):
                raise ApiError(409, "OFFER_EXPIRED", "Lời mời nhận chỗ đã hết hạn.")
            if entry.status == WAITING:
                raise ApiError(409, "NO_OFFER", "Bạn chưa được mời nhận chỗ.")
            if entry.status != OFFERED:
                raise ApiError(409, "WAITLIST_NOT_ACTIVE", "Bạn không còn trong danh sách chờ.")
            services.check_bookable(cls, now)
            suspensions.check_can_book(user.id, now)
            if services.active_count(cls) >= cls.capacity:  # the admin lowered the capacity meanwhile
                raise ApiError(409, "CLASS_FULL", "Lớp đã đủ chỗ.")
            booking = services.new_booking(user.id, cls, now)
            entry.status, entry.ended_at, entry.booking = WaitlistEntry.Status.ACCEPTED, now, booking
            entry.save(update_fields=["status", "ended_at", "booking"])
    except ApiError as e:
        if e.code == "INSUFFICIENT_CREDITS":
            expire_gifts_for(user.id)
        raise
    services.confirmation_email(booking)()
    return Booking.objects.select_related("studio_class__instructor").get(pk=booking.pk)


def expire_offers(now) -> int:
    """Job: offers not accepted within 30 minutes end, and the spot is offered to the next member in line."""
    due = WaitlistEntry.objects.filter(status=OFFERED, offer_expires_at__lte=now).order_by("offer_expires_at", "id")
    expired = 0
    for pk, cls_id in list(due.values_list("pk", "studio_class_id")):
        try:
            with transaction.atomic():
                cls = services.locked_class(cls_id)
                n = WaitlistEntry.objects.filter(pk=pk, status=OFFERED, offer_expires_at__lte=now).update(
                    status=WaitlistEntry.Status.OFFER_EXPIRED, ended_at=now
                )
                notices = promote(cls) if n else []
            send(notices)
            expired += n
        except Exception:  # noqa: BLE001 - one class must not block the others; retried next tick
            log.exception("expiring waitlist offer %s failed; will retry next tick", pk)
    return expired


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
        WaitlistEntry.objects.filter(status__in=IN_LINE, studio_class__starts_at__lte=now)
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
            .filter(pk=pk, status__in=IN_LINE)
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
