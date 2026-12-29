"""Admin and instructor pages."""

from datetime import datetime, timedelta

from django.contrib import messages
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from accounts import services as accounts
from accounts.models import User
from billing import services as billing
from billing.models import CreditPack
from bookings import attendance, waitlist
from bookings import services as bookings
from classes import ratings
from classes import services as classes
from classes.models import StudioClass
from core import clock
from core.errors import ApiError
from memberships import services as memberships
from memberships.models import Plan
from web.member import act, role_required

CLASS_FIELDS = {"title": "title", "description": "description", "starts_at": "startsAt",
                "duration": "durationMinutes", "capacity": "capacity", "credit_cost": "creditCost",
                "instructor": "instructorId"}


def _int_or_raw(v: str):
    v = (v or "").strip()
    return int(v) if v.isdigit() else v


def _class_data(post) -> dict:
    """Form fields -> the JSON shape the class service validates. datetime-local is studio-local time."""
    data = {api: post.get(form, "") for form, api in CLASS_FIELDS.items()}
    for key in ("durationMinutes", "capacity", "creditCost", "instructorId"):
        data[key] = _int_or_raw(data[key])
    try:
        local = datetime.strptime(data["startsAt"], "%Y-%m-%dT%H:%M").replace(tzinfo=clock.studio_tz())
        data["startsAt"] = local.isoformat()
    except ValueError:
        pass
    return data


def _form_from_class(c: StudioClass) -> dict:
    return {"title": c.title, "description": c.description, "duration": c.duration_minutes,
            "capacity": c.capacity, "credit_cost": c.credit_cost, "instructor": c.instructor_id,
            "starts_at": clock.local(c.starts_at).strftime("%Y-%m-%dT%H:%M")}


def _admin_page(request, form=None, editing=None, status=200):
    since = datetime.combine(clock.today() - timedelta(days=1), datetime.min.time(), clock.studio_tz())
    rows = classes.with_spots(StudioClass.objects.filter(starts_at__gte=since)).order_by("starts_at", "id")[:200]
    ratings_raw = request.GET.get("ratings_after")
    ratings_after = ratings.parse_admin_cursor(ratings_raw)
    rating_rows, ratings_next = ratings.admin_ratings_page(ratings_after)
    ctx = {
        "classes": [{"c": c, "time": clock.format_vi(c.starts_at)} for c in rows],
        "instructors": User.objects.filter(role=User.Role.INSTRUCTOR, is_active=True).order_by("full_name"),
        "packs": [{"p": p, "price": billing.vnd(p.price_vnd)}
                  for p in CreditPack.objects.order_by("-active", "price_vnd")],
        "plans": [{"p": p, "price": billing.vnd(p.price_vnd)} for p in Plan.objects.order_by("-active", "price_vnd")],
        "ratings": [{"r": r, "time": clock.format_vi(r.studio_class.starts_at)} for r in rating_rows],
        "ratings_after": ratings_raw if ratings_after else "",
        "ratings_next": ratings_next,
        "form": form or {"duration": 60, "capacity": 10, "credit_cost": 1},
        "editing": editing,
    }
    return render(request, "web/admin.html", ctx, status=status)


@role_required("admin")
def admin_page(request):
    editing = None
    if "edit" in request.GET:
        raw = request.GET["edit"]
        valid = raw.isdigit() and len(raw) <= 18  # same rule as the 'id' URL converter
        editing = StudioClass.objects.filter(pk=int(raw) if valid else 0).first()
    return _admin_page(request, _form_from_class(editing) if editing else None, editing)


@require_POST
@role_required("admin", back="/admin")
def admin_save_class(request, pk=None):
    data = _class_data(request.POST)
    try:
        c = classes.update_class(pk, data) if pk else classes.create_class(data)
    except ApiError as e:
        messages.error(request, " ".join(f"{k}: {v}" for k, v in e.fields.items()) if e.fields else e.message)
        form = {k: request.POST.get(k, "") for k in CLASS_FIELDS}
        return _admin_page(request, form, StudioClass.objects.filter(pk=pk).first() if pk else None, status=400)
    messages.success(request, f"Đã lưu lớp \"{c.title}\".")
    return redirect("/admin")


@require_POST
@role_required("admin", back="/admin")
def admin_cancel_class(request, pk):
    return act(request, lambda: bookings.cancel_class(pk), lambda c: f"Đã hủy lớp \"{c.title}\".", "/admin")


@require_POST
@role_required("admin", back="/admin")
def admin_delete_class(request, pk):
    return act(request, lambda: classes.delete_class(pk), "Đã xóa lớp.", "/admin")


@require_POST
@role_required("admin", back="/admin")
def admin_create_pack(request):
    p = request.POST
    data = {"name": p.get("name", ""), "credits": _int_or_raw(p.get("credits")),
            "priceVnd": _int_or_raw(p.get("price"))}
    return act(request, lambda: billing.create_pack(data), lambda pk: f"Đã tạo gói \"{pk.name}\".", "/admin#packs")


@require_POST
@role_required("admin", back="/admin")
def admin_toggle_pack(request, pk):
    active = request.POST.get("active") == "1"
    return act(request, lambda: billing.update_pack(pk, {"active": active}),
               "Đã kích hoạt gói." if active else "Đã ngừng bán gói.", "/admin#packs")


@require_POST
@role_required("admin", back="/admin")
def admin_create_plan(request):
    p = request.POST
    data = {"name": p.get("name", ""), "priceVnd": _int_or_raw(p.get("price")),
            "maxBookingsPerDay": _int_or_raw(p.get("maxPerDay") or "1")}
    return act(request, lambda: memberships.create_plan(data), lambda x: f"Đã tạo gói thành viên \"{x.name}\".",
               "/admin#plans")


@require_POST
@role_required("admin", back="/admin")
def admin_invite_instructor(request):
    p = request.POST
    return act(request, lambda: accounts.invite_instructor(p.get("email"), p.get("fullName")),
               lambda u: f"Đã gửi lời mời tới {u.email}.", "/admin#instructors")


@require_POST
@role_required("admin", back="/admin")
def admin_hide_rating(request, pk):
    after = request.POST.get("ratings_after")
    back = f"/admin?ratings_after={after}#ratings" if ratings.parse_admin_cursor(after) else "/admin#ratings"
    return act(request, lambda: ratings.hide_comment(request.user, pk), "Đã ẩn nhận xét.", back)


@role_required("instructor")
def instructor_page(request):
    now = clock.now()
    # Classes that have not ended, plus those whose attendance can still be marked (up to 24 h after the end).
    items = [{"c": c, "time": clock.format_vi(c.starts_at), "roster": attendance.roster(c),
              "waitlist": waitlist.line_for(c), "can_mark": attendance.is_open(c, now), "ended": c.ends_at <= now}
             for c in classes.instructor_recent(request.user, now - attendance.CLOSES_AFTER_END)]
    past_ratings = ratings.instructor_past_ratings(request.user, now)
    return render(request, "web/instructor.html", {"items": items, "past_ratings": past_ratings})


ATTENDANCE_LABELS = {"attended": "Đã ghi nhận có mặt.", "no_show": "Đã ghi nhận vắng mặt."}


@require_POST
@role_required("instructor", back="/instructor")
def instructor_mark_attendance(request, pk):
    status = request.POST.get("status", "")
    raw = request.POST.get("bookingId", "")
    booking_id = int(raw) if raw.isdigit() and len(raw) <= 18 else raw
    return act(request, lambda: attendance.mark(request.user, pk, booking_id, status),
               ATTENDANCE_LABELS.get(status, ""), "/instructor")
