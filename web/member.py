"""Member-facing pages: class schedule, account (credits, bookings, packs)."""

from datetime import timedelta
from functools import wraps

from django.contrib import messages
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from billing import services as billing
from billing.models import CreditPack
from bookings import services as bookings
from bookings import waitlist
from bookings.models import Booking
from classes import services as classes
from core import clock
from core.errors import ApiError
from core.validation import parse_day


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
    rows = classes.list_between(start, end)
    mine, waiting = set(), {}
    if request.user.is_authenticated and request.user.role == "member":
        mine = set(Booking.objects.filter(user=request.user, status="booked").values_list("studio_class_id", flat=True))
        waiting = {e.studio_class_id: waitlist.position(e) for e in waitlist.entries_for(request.user)}
    now = clock.now()
    items = []
    for c in rows:
        it = {"c": c, "time": clock.format_vi(c.starts_at), "spots": max(c.capacity - c.booked_count, 0),
              "mine": c.id in mine, "past": c.starts_at <= now, "waiting": waiting.get(c.id)}
        open_ = c.status == "scheduled" and not it["past"]
        it["can_wait"] = open_ and it["spots"] == 0 and not (it["mine"] or it["waiting"])
        items.append(it)
    ctx = {
        "items": items, "start": start, "end": end,
        "prev": start - timedelta(days=7), "next": start + timedelta(days=7),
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
def leave_waitlist_action(request, pk):
    return act(request, lambda: waitlist.leave(request.user, pk), "Đã rời danh sách chờ.", "/me")


REASONS = {"purchase": "Mua gói", "booking": "Đặt lớp", "booking_cancelled": "Hủy đặt (hoàn)",
           "class_cancelled": "Lớp bị hủy (hoàn)"}


@role_required("member")
def me_page(request):
    now = clock.now()
    rows = [{"b": b, "time": clock.format_vi(b.studio_class.starts_at),
             "cancellable": b.status == "booked" and b.studio_class.starts_at > now}
            for b in bookings.bookings_for(request.user)]
    ctx = {
        "credits": billing.credits_for(request.user),
        "bookings": rows,
        "waitlist": [{"e": e, "position": waitlist.position(e), "time": clock.format_vi(e.studio_class.starts_at)}
                     for e in waitlist.entries_for(request.user)],
        "packs": [{"p": p, "price": billing.vnd(p.price_vnd)} for p in CreditPack.objects.filter(active=True)
                  .order_by("price_vnd", "id")],
        "ledger": [{"l": entry, "reason": REASONS.get(entry.reason, entry.reason)}
                   for entry in request.user.ledger.all()[:20]],
    }
    return render(request, "web/me.html", ctx)


@require_POST
@role_required("member", back="/me")
def cancel_booking_action(request, pk):
    return act(request, lambda: bookings.cancel_booking(request.user, pk),
               lambda b: f"Đã hủy đặt lớp, hoàn {b.credits_paid} buổi.", "/me")


@require_POST
@role_required("member", back="/me")
def buy_action(request, pk):
    try:
        c = billing.start_checkout(request.user, pk)
    except ApiError as e:
        messages.error(request, e.message)
        return redirect("/me")
    return redirect(f"/fakepay/{c.id}")
