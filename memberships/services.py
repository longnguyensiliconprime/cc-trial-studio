"""Monthly unlimited membership (F4).

A member subscribes to a plan through FakePay (webhook `subscription.succeeded`). While the membership is usable,
booking costs no credits and is limited to `max_bookings_per_day` classes starting on the same studio-local day.

Lifecycle: `active` for the paid period [period_start, period_end). From 3 days before period_end a renewal is
attempted (job); FakePay answers `renewal.succeeded` (one more month) or `renewal.failed` (email, retried daily).
A period that ends without a successful renewal moves to `grace` for 3 days (still usable), then `expired`.
With auto-renew off nothing is attempted and the membership expires at period_end. On expiry, bookings made
through it for classes starting at or after the expiry are cancelled (bookings.services.cancel_after_expiry).

Lock order: the member's user row, then the membership row, then its renewals (after any class row, as in
bookings). Emails are returned as callables to send after the transaction commits.
"""

import calendar
import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta

from django.db import IntegrityError, transaction
from django.db.models import Q

from accounts.models import User
from billing.models import Checkout
from bookings.models import HELD, Booking, WaitlistEntry
from classes.models import StudioClass
from core import clock, emails
from core.errors import ApiError, validation_error
from core.pagination import paginate
from core.validation import Fields
from memberships.models import Membership, MembershipPause, MembershipPauseEvent, Plan, Renewal

log = logging.getLogger(__name__)
GRACE = timedelta(days=3)
RENEW_LEAD = timedelta(days=3)  # renewal is first attempted this long before the period ends
RETRY_AFTER = timedelta(days=1)  # a failed renewal is attempted again a day after the failure
PAUSE_MIN_DAYS = 7
PAUSE_MAX_DAYS = 14
MAX_PRICE_VND = 10**12
LIVE = (Membership.Status.ACTIVE, Membership.Status.GRACE)
FAILED_SUBJECT = "Gia hạn thất bại"
Notice = Callable[[], None]


def add_months(dt: datetime, months: int) -> datetime:
    """Same studio-local day and time `months` later, clamped to the month's last day (31 Jan + 1 -> 28/29 Feb)."""
    d = clock.local(dt)
    y, m = divmod(d.month - 1 + months, 12)
    y, m = d.year + y, m + 1
    return d.replace(year=y, month=m, day=min(d.day, calendar.monthrange(y, m)[1]))


def paid_through(m: Membership, periods: int, pause_days: int) -> datetime:
    """When paid interval number `periods` ends: its studio-local month-end anchor plus `pause_days` elapsed days of
    24 hours. Added in UTC because adding to a zoneinfo datetime moves the wall clock (23 or 25 h across DST)."""
    return add_months(m.started_at, periods).astimezone(UTC) + timedelta(days=pause_days)


def access_until(m: Membership) -> datetime:
    """When the membership stops being usable (and expires) unless a renewal succeeds first: the period end
    plus 3 days of grace, or just the period end when an active membership won't renew."""
    if m.status == Membership.Status.ACTIVE and not m.auto_renew:
        return m.period_end
    return m.period_end + GRACE


# --- plans ---------------------------------------------------------------------------------------------------


def plan_to_dict(p: Plan) -> dict:
    return {"id": p.id, "name": p.name, "priceVnd": p.price_vnd, "maxBookingsPerDay": p.max_bookings_per_day,
            "active": p.active}


def create_plan(data) -> Plan:
    f = Fields(data)
    f.text("name", "name")
    f.integer("priceVnd", "price_vnd", lo=1, hi=MAX_PRICE_VND)
    if f.has("maxBookingsPerDay"):
        f.integer("maxBookingsPerDay", "max_bookings_per_day", lo=1, hi=100)
    if f.has("active"):
        f.boolean("active", "active")
    return Plan.objects.create(**f.check())


def public_plans(params) -> dict:
    rows, nxt = paginate(params, Plan.objects.filter(active=True), ("price_vnd", "id"), scope="plans")
    return {"items": [plan_to_dict(p) for p in rows], "nextCursor": nxt}


# --- memberships ---------------------------------------------------------------------------------------------


def live(user_id) -> Membership | None:
    return Membership.objects.filter(user_id=user_id, status__in=LIVE).select_related("plan").first()


def active_pause(m: Membership, now: datetime) -> MembershipPause | None:
    """The pause covering `now`, where a pause is active on [starts_at, ends_at)."""
    return m.pauses.filter(starts_at__lte=now, ends_at__gt=now).first()


def is_paused(m: Membership, now: datetime) -> bool:
    """True when the membership has a pause covering `now`: pauseStartsAt <= now < pauseEndsAt."""
    return active_pause(m, now) is not None


def is_paused_user(user_id, now: datetime) -> bool:
    """True when the member's live membership is currently paused at `now`."""
    return MembershipPause.objects.filter(
        user_id=user_id, membership__status__in=LIVE, starts_at__lte=now, ends_at__gt=now
    ).exists()


def active_cycle_id(m: Membership, now: datetime) -> int:
    """The number of the paid interval covering `now`. It is below `m.periods` while early renewals have paid for
    intervals that have not started yet."""
    cycle = m.periods
    if cycle == 1 or now >= m.period_start:
        return cycle
    pauses = list(m.pauses.values_list("paid_cycle_id", "duration_days"))
    cycle -= 1
    while cycle > 1 and now < paid_through(m, cycle - 1, sum(days for c, days in pauses if c < cycle)):
        cycle -= 1
    return cycle


def current_cycle_pause(m: Membership, now: datetime) -> MembershipPause | None:
    """The pause taken in the paid interval covering `now`, if any. Pauses taken after an early renewal used to be
    stored under the renewed interval, so a pause of an interval that has not started also counts as this one's."""
    return m.pauses.filter(paid_cycle_id__gte=active_cycle_id(m, now)).order_by("-paid_cycle_id").first()


def usable(user_id, now, lock=False) -> Membership | None:
    """The member's membership if booking through it is allowed now. With lock=True the membership row is
    locked; the caller must already hold the user row lock."""
    qs = Membership.objects.filter(user_id=user_id, status__in=LIVE)
    m = (qs.select_for_update() if lock else qs).first()
    if m is None or not (m.started_at <= now < access_until(m)):
        return None
    if is_paused(m, now):
        return None
    return m


def _day_bounds(starts_at):
    tz = clock.studio_tz()
    day = clock.local(starts_at).date()
    return datetime.combine(day, time.min, tz), datetime.combine(day + timedelta(days=1), time.min, tz)


def day_full(m: Membership, cls) -> bool:
    """True when the member already holds max_bookings_per_day membership bookings on the class's local day."""
    lo, hi = _day_bounds(cls.starts_at)
    n = Booking.objects.filter(user_id=m.user_id, membership__isnull=False, status__in=HELD,
                               studio_class__starts_at__gte=lo, studio_class__starts_at__lt=hi).count()
    return n >= m.max_bookings_per_day


def check_daily_limit(m: Membership, cls) -> None:
    if day_full(m, cls):
        raise ApiError(409, "DAILY_LIMIT",
                       f"Gói thành viên cho phép đặt tối đa {m.max_bookings_per_day} lớp mỗi ngày.",
                       extra={"maxBookingsPerDay": m.max_bookings_per_day})


def renewal_to_dict(r: Renewal | None) -> dict | None:
    if r is None:
        return None
    return {"id": str(r.id), "status": r.status, "amountVnd": r.amount_vnd, "createdAt": clock.iso(r.created_at),
            "resolvedAt": clock.iso(r.resolved_at)}


def to_dict(m: Membership) -> dict:
    last = m.renewals.order_by("-created_at").first()
    pause = current_cycle_pause(m, clock.now())
    return {
        "id": m.id,
        "memberId": m.user_id,
        "plan": {"id": m.plan_id, "name": m.plan.name},
        "status": m.status,
        "priceVnd": m.price_vnd,
        "maxBookingsPerDay": m.max_bookings_per_day,
        "autoRenew": m.auto_renew,
        "startedAt": clock.iso(m.started_at),
        "periodStart": clock.iso(m.period_start),
        "periodEnd": clock.iso(m.period_end),
        "pauseStartsAt": clock.iso(pause.starts_at) if pause else None,
        "pauseEndsAt": clock.iso(pause.ends_at) if pause else None,
        "graceEndsAt": clock.iso(m.period_end + GRACE) if m.status == Membership.Status.GRACE else None,
        "expiredAt": clock.iso(m.expired_at),
        "lastRenewal": renewal_to_dict(last),
    }


def latest(user) -> Membership:
    m = Membership.objects.filter(user=user).select_related("plan").order_by("-id").first()
    if m is None:
        raise ApiError(404, "NOT_FOUND", "Bạn chưa có gói thành viên.")
    return m


def set_auto_renew(user, data) -> Membership:
    f = Fields(data)
    f.boolean("autoRenew", "auto_renew")
    value = f.check()["auto_renew"]
    with transaction.atomic():
        User.objects.select_for_update().filter(pk=user.id).values_list("pk", flat=True).first()
        m = Membership.objects.select_for_update().filter(user=user).order_by("-id").first()
        if m is None:
            raise ApiError(404, "NOT_FOUND", "Bạn chưa có gói thành viên.")
        if m.status == Membership.Status.EXPIRED:
            raise ApiError(409, "MEMBERSHIP_EXPIRED", "Gói thành viên đã hết hạn.")
        if m.auto_renew != value:
            m.auto_renew = value
            m.save(update_fields=["auto_renew"])
            if not value:  # an attempt FakePay has not answered yet must not charge the member any more
                m.renewals.filter(status=Renewal.Status.PENDING).update(
                    status=Renewal.Status.CANCELLED, resolved_at=clock.now())
    return latest(user)


STATUS_FILTERS = [s.value for s in Membership.Status]


def admin_list(params) -> dict:
    status = params.get("status")
    qs = Membership.objects.select_related("plan")
    if status is not None:
        if status not in STATUS_FILTERS:
            raise validation_error({"status": "Phải là active, grace hoặc expired."})
        qs = qs.filter(status=status)
    rows, nxt = paginate(params, qs, ("id",), desc=True, scope=f"memberships:{status or ''}")
    return {"items": [to_dict(m) for m in rows], "nextCursor": nxt}


# --- subscribing (FakePay checkout) --------------------------------------------------------------------------


def start_checkout(user, plan_id) -> Checkout:
    from billing.services import CHECKOUT_TTL

    plan = Plan.objects.filter(pk=plan_id, active=True).first()
    if plan is None:
        raise ApiError(404, "NOT_FOUND", "Không tìm thấy gói thành viên.")
    if live(user.id) is not None:
        raise ApiError(409, "ALREADY_SUBSCRIBED", "Bạn đang có gói thành viên.")
    now = clock.now()
    return Checkout.objects.create(user=user, plan=plan, credits=0, amount_vnd=plan.price_vnd,
                                   created_at=now, expires_at=now + CHECKOUT_TTL)


def activate(checkout: Checkout, now) -> Membership | None:
    """subscription.succeeded for a pending plan checkout (inside the webhook's transaction). Returns None when the
    member already has a live membership (e.g. two checkouts paid): nothing is started twice."""
    User.objects.select_for_update().filter(pk=checkout.user_id).values_list("pk", flat=True).first()
    if Membership.objects.filter(user_id=checkout.user_id, status__in=LIVE).exists():
        return None
    plan = checkout.plan
    return Membership.objects.create(
        user_id=checkout.user_id, plan=plan, checkout=checkout, price_vnd=checkout.amount_vnd,
        max_bookings_per_day=plan.max_bookings_per_day, started_at=now, period_start=now,
        period_end=add_months(now, 1),
    )


def receipt(m: Membership, amount_vnd: int, ref, renewed: bool) -> Notice:
    from billing.services import vnd

    user = m.user
    what = "Gia hạn gói thành viên" if renewed else "Gói thành viên"
    return lambda: emails.send_quietly(
        user.email,
        "Biên nhận thanh toán",
        f"Xin chào {user.full_name},\n\nCảm ơn bạn đã thanh toán.\n\n{what}: {m.plan.name}\n"
        f"Hiệu lực: {clock.format_vi(m.period_start)} – {clock.format_vi(m.period_end)}\n"
        f"Số tiền: {vnd(amount_vnd)}\nMã giao dịch: {ref}\nThời gian: {clock.format_vi(clock.now())}\n\nStudio",
    )


# --- renewals ------------------------------------------------------------------------------------------------


def _lock(membership_id) -> Membership | None:
    uid = Membership.objects.filter(pk=membership_id).values_list("user_id", flat=True).first()
    if uid is None:
        return None
    User.objects.select_for_update().filter(pk=uid).values_list("pk", flat=True).first()
    return Membership.objects.select_for_update(of=("self",)).select_related("plan", "user").get(pk=membership_id)


def _attempt(m: Membership, now) -> Renewal:
    return Renewal.objects.create(membership=m, period_end=m.period_end, amount_vnd=m.price_vnd, created_at=now)


def pending_or_start(membership_id, now) -> Renewal:
    """The membership's open renewal attempt, starting one now if there is none (FakePay test hook)."""
    with transaction.atomic():
        m = _lock(membership_id)
        if m is None:
            raise ApiError(404, "NOT_FOUND", "Không tìm thấy gói thành viên.")
        r = m.renewals.filter(status=Renewal.Status.PENDING).first()
        if r is not None:
            return r
        if m.status not in LIVE or not m.auto_renew or now >= access_until(m):
            raise ApiError(409, "NOT_RENEWABLE", "Gói thành viên không gia hạn tự động.")
        if is_paused(m, now):
            raise ApiError(409, "MEMBERSHIP_PAUSED", "Gói thành viên đang tạm dừng.")
        return _attempt(m, now)


def _renewal_due(m: Membership, now) -> bool:
    if m.status not in LIVE or not m.auto_renew or now < m.period_end - RENEW_LEAD or now >= access_until(m):
        return False
    if is_paused(m, now):
        return False
    if m.renewals.filter(status=Renewal.Status.PENDING).exists():
        return False
    # Withdrawn attempts (auto-renew turned off, then on again) don't count: the next tick starts a fresh one.
    last = (m.renewals.filter(period_end=m.period_end).exclude(status=Renewal.Status.CANCELLED)
            .order_by("-created_at").first())
    return last is None or (last.status == Renewal.Status.FAILED and now >= last.resolved_at + RETRY_AFTER)


def attempt_renewals(now) -> int:
    """Job: start a renewal attempt for every membership within 3 days of its period end (and retry a failed one
    daily, through the grace days). FakePay answers each attempt with a webhook."""
    due = Membership.objects.filter(status__in=LIVE, auto_renew=True, period_end__lte=now + RENEW_LEAD)
    started = 0
    for pk in list(due.order_by("period_end", "id").values_list("pk", flat=True)):
        try:
            with transaction.atomic():
                m = _lock(pk)
                if m is not None and _renewal_due(m, now):
                    _attempt(m, now)
                    started += 1
        except Exception:  # noqa: BLE001 - one membership must not block the others; retried next tick
            log.exception("starting renewal for membership %s failed; will retry next tick", pk)
    return started


def on_renewal_event(ev: dict, now) -> tuple[str, Notice | None]:
    """renewal.succeeded / renewal.failed, inside the webhook's transaction. Returns (outcome, email)."""
    try:
        rid = uuid.UUID(ev["checkout_ref"])
    except ValueError:
        return "unknown_renewal", None
    mid = Renewal.objects.filter(pk=rid).values_list("membership_id", flat=True).first()
    if mid is None or mid != ev["membership_id"]:
        return "unknown_renewal", None
    m = _lock(mid)
    r = Renewal.objects.select_for_update().get(pk=rid)
    if r.status != Renewal.Status.PENDING:
        return f"ignored_{r.status}", None
    if m.status == Membership.Status.EXPIRED:
        r.status, r.resolved_at = Renewal.Status.CANCELLED, now
        r.save(update_fields=["status", "resolved_at"])
        return "ignored_expired", None
    if is_paused(m, now):
        return "ignored_paused", None
    if ev["amount_vnd"] != r.amount_vnd:
        return "amount_mismatch", None
    if ev["type"] == "renewal.failed":
        r.status, r.resolved_at = Renewal.Status.FAILED, now
        r.save(update_fields=["status", "resolved_at"])
        return "renewal_failed", _failed_email(m, now)
    r.status, r.resolved_at = Renewal.Status.SUCCEEDED, now
    r.save(update_fields=["status", "resolved_at"])
    m.periods += 1
    m.period_start = m.period_end
    m.period_end = paid_through(m, m.periods, m.pause_offset_days)
    m.status = Membership.Status.ACTIVE
    m.save(update_fields=["periods", "period_start", "period_end", "status"])
    return "renewed", receipt(m, r.amount_vnd, r.id, renewed=True)


def _failed_email(m: Membership, now) -> Notice:
    user, until = m.user, access_until(m)
    return lambda: emails.send_quietly(
        user.email,
        FAILED_SUBJECT,
        f"Xin chào {user.full_name},\n\nGia hạn gói thành viên \"{m.plan.name}\" chưa thành công. "
        f"Chúng tôi sẽ thử lại mỗi ngày.\nGói hiện tại hết hạn vào {clock.format_vi(m.period_end)}; sau đó bạn còn "
        f"3 ngày gia hạn (đến {clock.format_vi(until)}). Nếu vẫn chưa thanh toán được, gói sẽ hết hiệu lực và "
        f"các lớp đã đặt bằng gói sau thời điểm đó sẽ bị hủy.\n\nStudio",
    )


# --- grace and expiry ----------------------------------------------------------------------------------------


def advance_statuses(now) -> int:
    """Job: an active membership whose period has ended goes to grace (or expires when it won't renew); a grace
    membership expires 3 days after its period end. Returns how many memberships changed."""
    due = Membership.objects.filter(
        Q(status=Membership.Status.ACTIVE, period_end__lte=now)
        | Q(status=Membership.Status.GRACE, period_end__lte=now - GRACE)
    )
    changed = 0
    for pk in list(due.order_by("period_end", "id").values_list("pk", flat=True)):
        try:
            with transaction.atomic():
                changed += _advance_one(pk, now)
        except Exception:  # noqa: BLE001
            log.exception("advancing membership %s failed; will retry next tick", pk)
    return changed


def _advance_one(pk, now) -> int:
    m = _lock(pk)
    if m is None or m.status not in LIVE or now < m.period_end or is_paused(m, now):
        return 0
    until = access_until(m)
    if now < until:
        if m.status == Membership.Status.GRACE:
            return 0
        m.status = Membership.Status.GRACE
        m.save(update_fields=["status"])
        return 1
    m.status, m.expired_at = Membership.Status.EXPIRED, until
    m.save(update_fields=["status", "expired_at"])
    m.renewals.filter(status=Renewal.Status.PENDING).update(status=Renewal.Status.CANCELLED, resolved_at=now)
    log.info("membership %s expired at %s", m.id, until.isoformat())
    return 1


# --- pause and resume ----------------------------------------------------------------------------------------


def _record_pause_event(pause: MembershipPause, event_type: str, target_key: str, now: datetime) -> bool:
    """Write one idempotent audit event for `pause`. Returns True if newly recorded, False on duplicate."""
    try:
        with transaction.atomic():
            MembershipPauseEvent.objects.create(
                pause=pause, event_type=event_type, target_key=target_key, created_at=now
            )
        return True
    except IntegrityError:
        return False


def _pause_cancelled_email(user, cls) -> Notice:
    return lambda: emails.send_quietly(
        user.email,
        "Đã hủy đặt lớp",
        f"Xin chào {user.full_name},\n\nGói thành viên của bạn đang tạm dừng nên lượt đặt lớp \"{cls.title}\" "
        f"({clock.format_vi(cls.starts_at)}) đã được hủy (không phạt, không hoàn buổi).\n\nStudio",
    )


def _apply_pause_effects_locked(pause: MembershipPause, now: datetime) -> tuple[int, list[Notice]]:
    """Run B-04 (cancel future membership bookings in [starts_at, ends_at)) and B-05 (take back held offers
    and promote next qualifying member). Idempotent per (pause, target). Caller holds a transaction."""
    from bookings import services as booking_services
    from bookings import waitlist

    notices: list[Notice] = []
    handled = 0

    # B-04: cancel not-yet-started membership-covered bookings whose class starts inside [starts_at, ends_at).
    bookings_due = list(
        Booking.objects.filter(
            user_id=pause.user_id,
            membership_id=pause.membership_id,
            status=Booking.Status.BOOKED,
            studio_class__status=StudioClass.Status.SCHEDULED,
            studio_class__starts_at__gt=now,
            studio_class__starts_at__gte=pause.starts_at,
            studio_class__starts_at__lt=pause.ends_at,
        )
        .order_by("studio_class_id", "id")
        .values_list("pk", "studio_class_id")
    )
    for b_id, cls_id in bookings_due:
        cls = booking_services.locked_class(cls_id)
        b = (
            Booking.objects.select_for_update(of=("self",))
            .select_related("user")
            .filter(pk=b_id, status=Booking.Status.BOOKED)
            .first()
        )
        if b is None or cls.starts_at <= now:
            continue
        if not _record_pause_event(pause, "booking_cancelled", f"booking:{b.id}", now):
            continue
        waitlist.lock_members(cls, also=[b.user_id])
        b.status = Booking.Status.CANCELLED
        b.cancelled_at = now
        b.refunded_credits = 0
        b.refund_reason = booking_services.MEMBERSHIP_PAUSED
        b.save(update_fields=["status", "cancelled_at", "refunded_credits", "refund_reason"])
        notices.append(_pause_cancelled_email(b.user, cls))
        notices.extend(waitlist.promote(cls))
        handled += 1

    # B-05: take back any held free membership offer, keep the member's waiting place and order,
    # and offer/promote the spot to the next qualifying person in F1 order.
    offers_due = list(
        WaitlistEntry.objects.filter(
            user_id=pause.user_id,
            status=WaitlistEntry.Status.OFFERED,
            studio_class__status=StudioClass.Status.SCHEDULED,
            studio_class__starts_at__gt=now,
        )
        .order_by("studio_class_id", "id")
        .values_list("pk", "studio_class_id")
    )
    for e_id, cls_id in offers_due:
        cls = booking_services.locked_class(cls_id)
        e = WaitlistEntry.objects.select_for_update().filter(pk=e_id, status=WaitlistEntry.Status.OFFERED).first()
        if e is None or cls.starts_at <= now:
            continue
        if not _record_pause_event(pause, "offer_revoked", f"waitlist:{e.id}", now):
            continue
        waitlist.lock_members(cls, also=[e.user_id])
        e.status = WaitlistEntry.Status.WAITING
        e.offered_at = None
        e.offer_expires_at = None
        e.offered_via_membership = False
        e.save(update_fields=["status", "offered_at", "offer_expires_at", "offered_via_membership"])
        notices.extend(waitlist.promote(cls))
        handled += 1

    return handled, notices


def apply_pause_effects(pause_id: int, now: datetime | None = None) -> int:
    """Idempotently re-run pause start booking/queue handling for an existing pause (safe on retry/worker tick)."""
    from bookings import waitlist

    now = clock.now() if now is None else now
    with transaction.atomic():
        pause = MembershipPause.objects.select_for_update().filter(pk=pause_id).first()
        if pause is None:
            return 0
        handled, notices = _apply_pause_effects_locked(pause, now)
    waitlist.send(notices)
    return handled


def pause_membership(user, data) -> Membership:
    """Pause the authenticated member's own currently paid, active membership for 7–14 whole days."""
    from bookings import waitlist

    if isinstance(data, dict) and any(k in data for k in ("memberId", "userId", "membershipId")):
        raise ApiError(403, "FORBIDDEN", "Chỉ có thể tạm dừng gói thành viên của chính bạn.")
    f = Fields(data)
    f.integer("days", "days", lo=PAUSE_MIN_DAYS, hi=PAUSE_MAX_DAYS)
    days = f.check()["days"]

    now = clock.now()
    ends_at = now + timedelta(days=days)
    with transaction.atomic():
        # Follow global lock order: StudioClass rows -> Waitlist/User rows -> Membership row.
        cls_ids = set(
            Booking.objects.filter(
                user_id=user.id,
                status=Booking.Status.BOOKED,
                membership__isnull=False,
                studio_class__status=StudioClass.Status.SCHEDULED,
                studio_class__starts_at__gt=now,
                studio_class__starts_at__lt=ends_at,
            ).values_list("studio_class_id", flat=True)
        ) | set(
            WaitlistEntry.objects.filter(
                user_id=user.id,
                status=WaitlistEntry.Status.OFFERED,
                studio_class__status=StudioClass.Status.SCHEDULED,
                studio_class__starts_at__gt=now,
            ).values_list("studio_class_id", flat=True)
        )
        if cls_ids:
            list(
                StudioClass.objects.select_for_update()
                .filter(pk__in=cls_ids)
                .order_by("pk")
                .values_list("pk", flat=True)
            )
        user_ids = set(
            WaitlistEntry.objects.filter(
                studio_class_id__in=cls_ids, status=WaitlistEntry.Status.WAITING
            ).values_list("user_id", flat=True)
        ) | {user.id}
        list(User.objects.select_for_update().filter(pk__in=user_ids).order_by("pk").values_list("pk", flat=True))

        m = (
            Membership.objects.select_for_update(of=("self",))
            .select_related("plan", "checkout")
            .filter(user=user)
            .order_by("-id")
            .first()
        )
        if m is None:
            raise ApiError(404, "NOT_FOUND", "Bạn chưa có gói thành viên.")
        if m.checkout.status != Checkout.Status.PAID:
            raise ApiError(409, "MEMBERSHIP_NOT_ACTIVE", "Gói thành viên chưa được thanh toán.")
        if m.status == Membership.Status.EXPIRED:
            raise ApiError(409, "MEMBERSHIP_EXPIRED", "Gói thành viên đã hết hạn.")
        if m.status == Membership.Status.GRACE:
            raise ApiError(409, "MEMBERSHIP_IN_GRACE", "Gói thành viên đang trong thời gian gia hạn.")
        if now >= m.period_end:
            if m.auto_renew and now < m.period_end + GRACE:
                raise ApiError(409, "MEMBERSHIP_IN_GRACE", "Gói thành viên đang trong thời gian gia hạn.")
            raise ApiError(409, "MEMBERSHIP_EXPIRED", "Gói thành viên đã hết hạn.")
        if m.renewals.filter(status=Renewal.Status.PENDING).exists():
            raise ApiError(409, "RENEWAL_PENDING", "Gói thành viên đang chờ gia hạn nên không thể tạm dừng.")
        cycle = active_cycle_id(m, now)
        if is_paused(m, now) or current_cycle_pause(m, now) is not None:
            raise ApiError(409, "ALREADY_PAUSED", "Bạn đã tạm dừng gói thành viên trong chu kỳ thanh toán này.")

        original_end = m.period_end
        revised_end = original_end + timedelta(days=days)
        try:
            with transaction.atomic():
                pause = MembershipPause.objects.create(
                    user=user,
                    membership=m,
                    paid_cycle_id=cycle,
                    starts_at=now,
                    ends_at=ends_at,
                    duration_days=days,
                    original_period_end=original_end,
                    revised_period_end=revised_end,
                    status=MembershipPause.Status.ACTIVE,
                    created_at=now,
                )
        except IntegrityError:
            raise ApiError(
                409, "ALREADY_PAUSED", "Bạn đã tạm dừng gói thành viên trong chu kỳ thanh toán này."
            ) from None

        _record_pause_event(pause, "pause_started", "", now)
        m.period_end = revised_end
        m.pause_offset_days += days
        if cycle < m.periods:  # the paused interval grows, so the already paid next one starts later
            m.period_start += timedelta(days=days)
        m.save(update_fields=["period_start", "period_end", "pause_offset_days"])
        _, notices = _apply_pause_effects_locked(pause, now)

    waitlist.send(notices)
    return latest(user)


def resume_paused(now: datetime) -> int:
    """Job: transition active pauses whose resume time has arrived to resumed (idempotent)."""
    due = MembershipPause.objects.filter(status=MembershipPause.Status.ACTIVE, ends_at__lte=now).order_by(
        "ends_at", "id"
    )
    resumed = 0
    for pid, mid in list(due.values_list("pk", "membership_id")):
        try:
            with transaction.atomic():
                m = _lock(mid)
                if m is None:
                    continue
                p = (
                    MembershipPause.objects.select_for_update()
                    .filter(pk=pid, status=MembershipPause.Status.ACTIVE, ends_at__lte=now)
                    .first()
                )
                if p is None:
                    continue
                _record_pause_event(p, "pause_resumed", "", now)
                p.status = MembershipPause.Status.RESUMED
                p.resumed_at = now
                p.save(update_fields=["status", "resumed_at"])
                resumed += 1
        except Exception:  # noqa: BLE001 - one pause must not block the others; retried next tick
            log.exception("resuming pause %s failed; will retry next tick", pid)
    return resumed
