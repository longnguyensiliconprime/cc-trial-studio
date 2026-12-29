"""Member-facing pages: class schedule, account (credits, bookings, packs)."""

import uuid
from datetime import timedelta
from functools import wraps

from django.contrib import messages
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from billing import services as billing
from billing.models import CreditPack
from bookings import class_changes, suspensions, waitlist
from bookings import services as bookings
from bookings.models import HELD, Booking
from calendars import services as calendars
from classes import ratings
from classes import services as classes
from classes.models import ClassRating
from core import clock
from core.errors import ApiError
from core.validation import parse_day
from memberships import services as memberships
from memberships.models import Membership, Plan, Renewal


def role_required(role, back="/"):
    def deco(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if not request.user.is_authenticated:
                return redirect(f"/login?next={back if request.method == 'POST' else request.path}")
            if request.user.role != role:
                messages.error(request, "Bạn không có quyền thực hiện thao tác này.")
                return redirect("/")
            return view(request, *args, **kwargs)

        return wrapped

    return deco


def act(request, fn, ok_message, back):
    """Run a service call for a POST action and turn the outcome into a toast."""
    try:
        result = fn()
    except ApiError as e:
        messages.error(request, " ".join(e.fields.values()) if e.fields else e.message)
        return redirect(back)
    messages.success(request, ok_message(result) if callable(ok_message) else ok_message)
    return redirect(back)


def classes_page(request):
    try:
        start = parse_day(request.GET["from"], "from") if "from" in request.GET else clock.today()
    except ApiError:
        start = clock.today()
    end = start + timedelta(days=6)
    rows = ratings.attach_public_averages(classes.list_between(start, end))
    mine, waiting = set(), {}
    now = clock.now()
    membership_paused = False
    credit_balance = 0
    if request.user.is_authenticated and request.user.role == "member":
        billing.expire_gifts_for(request.user.id)
        request.user.refresh_from_db(fields=["credit_balance"])
        mine = set(Booking.objects.filter(user=request.user, status__in=HELD).values_list("studio_class_id", flat=True))
        waiting = {e.studio_class_id: e for e in waitlist.entries_for(request.user)}  # waiting or offered
        membership_paused = memberships.is_paused_user(request.user.id, now)
        credit_balance = request.user.credit_balance
    items = []
    for c in rows:
        it = {"c": c, "time": clock.format_vi(c.starts_at), "spots": classes.spots_left(c),
              "mine": c.id in mine, "past": c.starts_at <= now, "entry": waiting.get(c.id),
              "rating_average": getattr(c, "public_rating_average", None)}
        e = it["entry"]
        if e is not None:
            it["position"] = waitlist.position(e)
            it["offer_until"] = clock.format_vi(e.offer_expires_at) if e.status == "offered" else None
            it["offer_open"] = e.status == "offered" and e.offer_expires_at > now
        open_ = c.status == "scheduled" and not it["past"]
        it["can_wait"] = open_ and it["spots"] == 0 and not (it["mine"] or e)
        items.append(it)
    ctx = {
        "items": items, "start": start, "end": end,
        "prev": start - timedelta(days=7), "next": start + timedelta(days=7),
        "membership_paused": membership_paused,
        "credit_balance": credit_balance,
    }
    return render(request, "web/classes.html", ctx)


@require_POST
@role_required("member", back="/classes")
def book_action(request, pk):
    back = request.POST.get("back") or "/classes"
    back = back if back.startswith("/") and not back.startswith("//") else "/classes"
    return act(request, lambda: bookings.book(request.user, pk),
               lambda b: f"Đã đặt lớp \"{b.studio_class.title}\".", back)


@require_POST
@role_required("member", back="/classes")
def join_waitlist_action(request, pk):
    back = request.POST.get("back") or "/classes"
    back = back if back.startswith("/") and not back.startswith("//") else "/classes"
    return act(request, lambda: waitlist.position(waitlist.join(request.user, pk)),
               lambda pos: f"Đã vào danh sách chờ, vị trí {pos}.", back)


@require_POST
@role_required("member", back="/me")
def accept_offer_action(request, pk):
    back = request.POST.get("back") or "/me"
    back = back if back.startswith("/") and not back.startswith("//") else "/me"
    return act(request, lambda: waitlist.accept(request.user, pk),
               lambda b: f"Đã nhận chỗ trong lớp \"{b.studio_class.title}\".", back)


@require_POST
@role_required("member", back="/me")
def leave_waitlist_action(request, pk):
    return act(request, lambda: waitlist.leave(request.user, pk), "Đã rời danh sách chờ.", "/me")


REASONS = {"purchase": "Mua gói", "booking": "Đặt lớp", "booking_cancelled": "Hủy đặt (hoàn)",
           "class_cancelled": "Lớp bị hủy (hoàn)", "transfer_out": "Tặng buổi tập",
           "transfer_in": "Nhận tặng buổi tập", "gift_expired": "Buổi tập được tặng hết hạn"}


MEMBERSHIP_LABELS = {"active": "Đang hoạt động", "grace": "Đang gia hạn (3 ngày)", "expired": "Đã hết hạn"}


STATUS_LABELS = {"booked": "Đã đặt", "cancelled": "Đã hủy", "late_cancelled": "Hủy muộn",
                 "class_cancelled": "Lớp bị hủy", "attended": "Đã tham gia", "no_show": "Vắng mặt"}


@role_required("member")
def me_page(request):
    now = clock.now()
    confirming = request.GET.get("cancel", "")
    my_bookings = list(bookings.bookings_for(request.user))
    my_ratings = {
        rt.studio_class_id: rt
        for rt in ClassRating.objects.filter(
            member=request.user, studio_class_id__in=[b.studio_class_id for b in my_bookings]
        )
    }
    rows = []
    for b in my_bookings:
        can_rate = (
            b.status == Booking.Status.ATTENDED
            and ratings.is_eligible(request.user, b.studio_class)
            and ratings.is_window_open(b.studio_class, now)
        )
        r = {"b": b, "time": clock.format_vi(b.studio_class.starts_at), "status": STATUS_LABELS.get(b.status, b.status),
             "cancellable": b.status == "booked" and b.studio_class.starts_at > now,
             "can_rate": can_rate, "rating": my_ratings.get(b.studio_class_id)}
        if r["cancellable"] and confirming == str(b.id):
            r["refund"] = bookings.refund_for(b.studio_class, b.credits_paid, now, b)
            r["schedule_changed"] = class_changes.free_cancel_open(b, now)
            # Same rule as bookings.cancel_booking: under 24 h notice is late unless the schedule-change window is open.
            r["late"] = b.studio_class.starts_at - now < bookings.FULL_REFUND_NOTICE and not r["schedule_changed"]
        rows.append(r)
    suspension = suspensions.active(request.user.id, now)
    m = Membership.objects.filter(user=request.user).select_related("plan").order_by("-id").first()
    live = m is not None and m.status != Membership.Status.EXPIRED
    pause = memberships.current_cycle_pause(m, now) if m is not None else None
    paused = memberships.is_paused(m, now) if m is not None else False
    can_pause = (
        m is not None
        and m.status == Membership.Status.ACTIVE
        and now < m.period_end
        and not paused
        and pause is None
        and not m.renewals.filter(status=Renewal.Status.PENDING).exists()
    )
    credits = billing.credits_for(request.user)
    transfers = [
        {
            "id": str(t.id),
            "direction": "sent" if t.sender_id == request.user.id else "received",
            "counterparty_name": t.recipient.full_name if t.sender_id == request.user.id else t.sender.full_name,
            "created_at": clock.format_vi(t.created_at),
            "expires_at": clock.format_vi(t.expires_at),
            "remaining": t.gift_remaining,
        }
        for t in billing.transfers_qs(request.user)[:50]
    ]
    ctx = {
        "membership": m and {"m": m, "live": live,
                             "status": "Đang tạm dừng" if paused else MEMBERSHIP_LABELS[m.status],
                             "paused": paused,
                             "can_pause": can_pause,
                             "pause_starts_at": clock.format_vi(pause.starts_at) if pause else None,
                             "pause_ends_at": clock.format_vi(pause.ends_at) if pause else None,
                             "period_end": clock.format_vi(m.period_end),
                             "until": clock.format_vi(memberships.access_until(m))},
        "plans": [] if live else [{"p": p, "price": billing.vnd(p.price_vnd)}
                                  for p in Plan.objects.filter(active=True).order_by("price_vnd", "id")],
        "suspended_until": clock.format_vi(suspension.until) if suspension else None,
        "credits": credits,
        "transfers": transfers,
        "new_transfer_id": str(uuid.uuid4()),
        "bookings": rows,
        "max_comment_length": ratings.MAX_COMMENT_LENGTH,
        "waitlist": [{"e": e, "position": waitlist.position(e), "time": clock.format_vi(e.studio_class.starts_at),
                      "offer_until": clock.format_vi(e.offer_expires_at) if e.status == "offered" else None,
                      "offer_open": e.status == "offered" and e.offer_expires_at > now}
                     for e in waitlist.entries_for(request.user)],
        "packs": [{"p": p, "price": billing.vnd(p.price_vnd)} for p in CreditPack.objects.filter(active=True)
                  .order_by("price_vnd", "id")],
        "ledger": [{"l": entry, "reason": REASONS.get(entry.reason, entry.reason)}
                   for entry in request.user.ledger.all()[:20]],
        "calendar": calendars.to_dict(calendars.token_for(request.user)),
    }
    return render(request, "web/me.html", ctx)


@require_POST
@role_required("member", back="/me")
def cancel_booking_action(request, pk):
    return act(request, lambda: bookings.cancel_booking(request.user, pk),
               lambda b: _cancelled_message(b), "/me")


def _cancelled_message(b) -> str:
    if b.membership_id:
        late = " (hủy muộn, dưới 24 giờ)" if b.status == "late_cancelled" else ""
        return f"Đã hủy đặt lớp{late}. Lượt đặt bằng gói thành viên không được hoàn buổi."
    return f"Đã hủy đặt lớp, hoàn {b.refunded_credits}/{b.credits_paid} buổi."


@require_POST
@role_required("member", back="/me")
def buy_action(request, pk):
    try:
        c = billing.start_checkout(request.user, pk)
    except ApiError as e:
        messages.error(request, e.message)
        return redirect("/me")
    return redirect(f"/fakepay/{c.id}")


@require_POST
@role_required("member", back="/me")
def subscribe_action(request, pk):
    try:
        c = memberships.start_checkout(request.user, pk)
    except ApiError as e:
        messages.error(request, e.message)
        return redirect("/me")
    return redirect(f"/fakepay/{c.id}")


@require_POST
@role_required("member", back="/me")
def auto_renew_action(request):
    on = request.POST.get("autoRenew") == "1"
    return act(request, lambda: memberships.set_auto_renew(request.user, {"autoRenew": on}),
               "Đã bật tự động gia hạn." if on else "Đã tắt tự động gia hạn.", "/me")


@require_POST
@role_required("member", back="/me")
def pause_membership_action(request):
    raw_days = (request.POST.get("days") or "").strip()
    try:
        days = int(raw_days)
    except ValueError:
        days = raw_days if raw_days != "" else None
    return act(request, lambda: memberships.pause_membership(request.user, {"days": days}),
               "Đã tạm dừng gói thành viên.", "/me")


@require_POST
@role_required("member", back="/me")
def transfer_credit_action(request):
    raw_recipient = (request.POST.get("recipientId") or "").strip()
    try:
        recipient_id = int(raw_recipient)
    except ValueError:
        recipient_id = raw_recipient if raw_recipient != "" else None
    transfer_id = (request.POST.get("transferId") or "").strip() or str(uuid.uuid4())
    return act(
        request,
        lambda: billing.transfer_credit(
            request.user, {"transferId": transfer_id, "recipientId": recipient_id, "credits": 1}
        ),
        "Đã tặng 1 buổi tập.",
        "/me",
    )


@require_POST
@role_required("member", back="/me")
def rate_class_action(request, pk):
    raw_stars = (request.POST.get("stars") or "").strip()
    try:
        stars = int(raw_stars)
    except ValueError:
        stars = raw_stars if raw_stars != "" else None
    comment = request.POST.get("comment")
    return act(
        request,
        lambda: ratings.submit_rating(request.user, pk, {"stars": stars, "comment": comment}),
        "Đã lưu đánh giá.",
        "/me",
    )
