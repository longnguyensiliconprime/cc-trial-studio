"""Changes to a booked class (F3-B).

When the admin changes a class's instructor or time, every member with an active booking (booked, attended,
no_show) or still in its waitlist (waiting, offered) gets "Lớp học có thay đổi" showing old -> new.

"Time" means the start or the end: a new `startsAt` or a new duration. If `startsAt` moves by more than 60 minutes
(either way), the members told about it get a 48-hour free-cancel window: cancelling in [change, change + 48 h),
before the class starts, refunds 100% (status `cancelled`, refundReason `SCHEDULE_CHANGED`) whatever the notice.
Bookings still `booked` at that moment are stamped directly. Waitlist entries still in line are stamped too, and
the booking the member later gets from that place in line (promotion, an accepted offer, or booking a freed spot
themselves while still in line) inherits the stamp, so the window is the same [change, change + 48 h).
A later big shift starts a new window; a later small one leaves an open window as it is. The shift is measured
per edit, against the start just before that edit.

Callers hold the class row lock (and the instructor row lock, see classes.conflicts); this module then locks the
affected members' rows in id order. Emails are returned as callables to send after commit.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from accounts.models import User
from bookings.models import HELD, IN_LINE, Booking, WaitlistEntry
from classes.models import StudioClass
from core import clock, emails

SUBJECT = "Lớp học có thay đổi"
BIG_SHIFT = timedelta(minutes=60)  # a start moved by more than this opens the free-cancel window
FREE_CANCEL = timedelta(hours=48)
Notice = Callable[[], None]


@dataclass(frozen=True)
class Snapshot:
    instructor_id: int
    instructor_name: str
    starts_at: datetime
    ends_at: datetime


def snapshot(cls: StudioClass) -> Snapshot:
    """The values a change is compared against; take it after locking the class row, before the update."""
    name = User.objects.filter(pk=cls.instructor_id).values_list("full_name", flat=True).first() or ""
    return Snapshot(cls.instructor_id, name, cls.starts_at, cls.ends_at)


def free_cancel_until(booking: Booking) -> datetime | None:
    return booking.schedule_changed_at + FREE_CANCEL if booking.schedule_changed_at else None


def free_cancel_open(booking: Booking, now) -> bool:
    """Inside the window [change, change + 48 h) and before the class starts."""
    at = booking.schedule_changed_at
    return at is not None and at <= now < at + FREE_CANCEL and now < booking.studio_class.starts_at


def inherit_window(sender, instance: Booking, **kwargs) -> None:
    """pre_save on Booking: a new booking taken from a waitlist place that a big shift stamped gets that stamp.
    Every booking path (book, promote, accept) inserts the booking while the entry is still waiting/offered."""
    if not instance._state.adding or instance.schedule_changed_at is not None:
        return
    instance.schedule_changed_at = (
        WaitlistEntry.objects.filter(user_id=instance.user_id, studio_class_id=instance.studio_class_id,
                                     status__in=IN_LINE, schedule_changed_at__isnull=False)
        .values_list("schedule_changed_at", flat=True).first()
    )


def on_change(before: Snapshot, class_id, now) -> list[Notice]:
    """Compare the class (already updated, still locked) with `before`; record free-cancel windows and return the
    "Lớp học có thay đổi" emails. Returns [] when neither the instructor nor the time changed."""
    cls = StudioClass.objects.select_related("instructor").get(pk=class_id)
    instructor_changed = cls.instructor_id != before.instructor_id
    time_changed = cls.starts_at != before.starts_at or cls.ends_at != before.ends_at
    if not (instructor_changed or time_changed) or cls.status != StudioClass.Status.SCHEDULED:
        return []
    bookings = list(Booking.objects.filter(studio_class=cls, status__in=HELD).order_by("id"))
    entries = list(WaitlistEntry.objects.filter(studio_class=cls, status__in=IN_LINE).order_by("id"))
    ids = {b.user_id for b in bookings} | {e.user_id for e in entries}
    members = {u.pk: u for u in User.objects.select_for_update().filter(pk__in=ids).order_by("pk")}

    free_until, free_members, free_waiting = now + FREE_CANCEL, set(), set()
    if abs(cls.starts_at - before.starts_at) > BIG_SHIFT:
        open_ = [b for b in bookings if b.status == Booking.Status.BOOKED]
        Booking.objects.filter(pk__in=[b.id for b in open_]).update(schedule_changed_at=now)
        WaitlistEntry.objects.filter(pk__in=[e.id for e in entries]).update(schedule_changed_at=now)
        free_members = {b.user_id for b in open_}
        free_waiting = {e.user_id for e in entries} - free_members

    lines = []
    if instructor_changed:
        lines.append(f"Giảng viên: {before.instructor_name} → {cls.instructor.full_name}")
    if time_changed:
        lines.append(f"Thời gian: {_span(before.starts_at, before.ends_at)} → {_span(cls.starts_at, cls.ends_at)}")
    notices = []
    for uid in sorted(ids):  # one email per member, even if they somehow both hold a booking and wait
        extra = ""
        if uid in free_members:
            extra = (f"\nVì lớp đổi giờ hơn 60 phút, bạn có thể hủy và được hoàn 100% số buổi "
                     f"đến {clock.format_vi(free_until)} (trước giờ học).")
        elif uid in free_waiting:
            extra = (f"\nVì lớp đổi giờ hơn 60 phút, nếu bạn nhận được chỗ từ danh sách chờ, bạn có thể hủy và được "
                     f"hoàn 100% số buổi đến {clock.format_vi(free_until)} (trước giờ học).")
        notices.append(_email(members[uid], cls, lines, extra))
    return notices


def _span(start, end) -> str:
    return f"{clock.format_vi(start)}–{clock.local(end):%H:%M}"


def _email(user, cls, lines, extra) -> Notice:
    body = "\n".join(f"- {line}" for line in lines)
    return lambda: emails.send_quietly(
        user.email,
        SUBJECT,
        f"Xin chào {user.full_name},\n\nLớp \"{cls.title}\" có thay đổi:\n{body}\n{extra}\n\nStudio",
    )
