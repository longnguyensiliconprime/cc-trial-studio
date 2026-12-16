# F3-B — Changes to a booked class

Issue #10. Extends [v1](v1.md), [F1](f1-waitlist.md) and [F2](f2-policy.md). Choices the issue leaves open are
under [Decisions](#decisions) below.

## "Lớp học có thay đổi"
- When the admin changes a class's instructor or time (`PATCH /api/admin/classes/{id}`, or the admin page),
  every member with an active booking (`booked`, `attended`, `no_show`) or still in the class's waitlist
  (`waiting`, `offered`) gets the email "Lớp học có thay đổi", sent after the change commits.
- It shows old → new for what changed: `Giảng viên: <old> → <new>` and/or
  `Thời gian: <weekday, dd/mm/yyyy lúc HH:MM–HH:MM> → <…>` (studio time).
- Other edits (title, description, capacity, credit cost, or re-sending the same values) send nothing.

## Free cancel after a schedule change
- If an edit moves `startsAt` by more than 60 minutes (earlier or later), the members told about it may cancel
  with a 100% refund during `[change, change + 48 h)`, as long as the class has not started, whatever the refund
  tiers of F2 would give:
  - each booking that is `booked` at that moment;
  - for members in the waitlist at that moment (`waiting`/`offered`), the booking they later get from that place
    in line: by promotion (in the same edit, e.g. when the capacity also goes up, or later), by accepting an
    offer, or by booking a freed spot themselves while still in line. The window is the same one, counted from
    the change, not from when they got the booking.
  The email says so and gives the deadline (for waitlisted members: "if you get a spot").
- Such a cancellation (`DELETE /api/bookings/{id}`) → status `cancelled`, `refundedCredits` = credits paid,
  `refundReason: "SCHEDULE_CHANGED"`.
- Bookings made after the change by members who were neither booked nor in line at that moment don't get the
  window, and neither do bookings made once it has closed.

## Booking objects
Every booking object (`GET /api/me/bookings`, the cancel response, …) gains:
- `refundReason`: `"SCHEDULE_CHANGED"` or `"NOTICE"` (the F2 refund tiers) for member cancellations
  (`cancelled`/`late_cancelled`), `"CLASS_CANCELLED"` when the studio cancelled the class, `null` otherwise.
- `freeCancelUntil`: end of the booking's schedule-change window (ISO, studio offset), or `null` if it never had one.

## One instructor, one class at a time
- Creating a class (`POST /api/admin/classes`) or editing one so that its instructor would hold two overlapping
  classes → 409 `INSTRUCTOR_CONFLICT`, nothing saved. The error object lists the instructor's clashing classes:
  `"classes": [{"id", "title", "startsAt", "endsAt"}, …]` (by start time).
- Overlap: the half-open intervals `[startsAt, endsAt)` intersect (back-to-back classes are fine). Only
  `scheduled` classes count, and a class never conflicts with itself.
- `PATCH` check order: 404 → 422 → `CLASS_CANCELLED` → `INSTRUCTOR_CONFLICT`.

### Recurring series ([F3-A](f3-a.md))
- `POST /api/admin/series`: if any occurrence it would create clashes → 409 `INSTRUCTOR_CONFLICT` listing
  every clashing class (over all occurrences, each once, by start); no series and no class is created.
- `PATCH /api/admin/classes/{id}?scope=future`: the new slots of all affected occurrences are checked together,
  after `SERIES_EDIT_CONFLICT`. Check order: 404 → 422 → `CLASS_CANCELLED` → `SERIES_EDIT_CONFLICT` →
  `INSTRUCTOR_CONFLICT`; all or nothing. The 409 lists every clash, not only the first occurrence's.
- The `extend_series` job never creates an overlap: an occurrence whose slot clashes is skipped (not created)
  and a warning is logged; the job carries on with the rest.

## Web UI
- `/me?cancel={id}`: `cancel-refund-preview` (`data-refund`) shows 100% with "(lớp đã đổi giờ: hoàn 100%)" while
  the window is open, matching what the server gives.

## Decisions
- **What counts as a time change.** For the email: a new start *or* a new end (duration change). For the free
  cancel: only the shift of `startsAt`, measured per edit against the start just before that edit, and it must be
  strictly more than 60 minutes (exactly 60 → tiers). A duration change alone never opens the window. Several small
  edits don't add up (the admin is not adversarial; keeping the original start would need more state).
- **Repeated changes.** A later big shift starts a new 48-hour window for the bookings `booked` at that moment
  (it replaces the earlier one); a later small change leaves an open window as it is.
- **`refundReason` otherwise.** `"NOTICE"` for every member cancellation decided by the F2 tiers (including a
  0-credit refund), `"CLASS_CANCELLED"` for studio cancellations, `null` for bookings still active. It is stored on
  the booking (`refund_reason`) for member cancellations; rows from before F3-B have none and report `"NOTICE"`.
  Inside the window the reason is `SCHEDULE_CHANGED` even when the notice alone would also give 100%.
- **Status.** A schedule-change cancellation is `cancelled` (not `late_cancelled`) even under 24 h notice.
- **Who is emailed.** Active bookings and open waitlist entries, one email per member; cancelled bookings and
  closed entries are not. Changes to a cancelled class are refused anyway (409).
- **Waitlisted members' window.** The issue gives the free cancel to "those members", meaning booked *and*
  waitlisted. A waitlisted member has nothing to cancel until they get a spot, so the stamp goes on the waitlist
  entry. A booking inserted while that member's entry is still in line inherits it (a `pre_save` hook on
  `Booking`, `class_changes.inherit_window`, so `book`, `promote` and `accept` stay untouched). A member who
  left the line before getting a spot loses it.
- **Data.** `Booking.schedule_changed_at` (window start; the end is +48 h), `WaitlistEntry.schedule_changed_at`
  (the same, for members in line) and `Booking.refund_reason` (migration `bookings/0005`).
- **Conflict check scope.** On edits it runs only when the instructor, start or duration actually changes, so
  overlaps created before this rule don't block unrelated edits (title, capacity). It covers classes in the past
  too: any two scheduled classes of one instructor must not overlap.
- **Locks.** (Series row →) class row(s) → the instructor's user row(s), in id order (`classes.conflicts.check_instructor_free`, also taken in
  `create_class`, which has no class row yet) → affected members' rows in id order (`bookings.class_changes`),
  before the capacity-increase promotion, so all member locks are still taken in one id order.
- **Series: skipped occurrences.** An occurrence the extend job skips still counts towards the series' `count`
  and its date is never retried, like a deleted occurrence (F3-A); the admin can add a one-off class if wanted.
  The check lives in `series.create_occurrence`, the single factory, so `POST /series` and the job share it:
  `POST` gathers all skipped slots and rejects the whole series.
- **Series: `scope=future` moves.** Classes moving in the same edit are left out of the clash query (a class
  must not clash with the *old* place of a sibling that is about to move too, e.g. a late-evening series moved
  across midnight) and are compared with each other's *new* place instead. Classes not moving (earlier
  occurrences, other classes) count where they are. The batch check runs once before any class is changed;
  `apply_changes` then skips its per-class check (`conflicts_checked=True`).
- **Admin edits a class that has started.** Allowed as before and members are still emailed. A window may be
  recorded, but it has no effect because cancelling a started class is refused (409 `CLASS_STARTED`).
