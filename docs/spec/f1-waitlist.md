# F1 — Waitlist for full classes

Issue #5. Extends [v1](v1.md); choices the issue leaves open are in [decisions.md](../decisions.md#waitlist).

When a class is full, members can join its waitlist instead of failing.

## API
- `POST /api/classes/{id}/waitlist` (member) joins the line. Allowed only when `spotsLeft = 0`
  (otherwise 409 `CLASS_NOT_FULL`); no credits are taken. Returns 201 `{entryId, position}`.
  Already booked → 409 `ALREADY_BOOKED`; already waitlisted → 409 `ALREADY_WAITLISTED`;
  cancelled class → 409 `CLASS_CANCELLED`; started class → 409 `CLASS_STARTED`.
- `DELETE /api/waitlist/{entryId}` (owner) leaves the line → 200 with the entry. Someone else's entry → 404;
  an entry no longer in line → 409 `WAITLIST_NOT_ACTIVE`.
- `GET /api/me/waitlist` lists my entries still in line, each
  `{entryId, position, status, joinedAt, class}`, soonest class first.
- `GET /api/admin/classes/{id}/waitlist` (admin) lists the line in order:
  `[{entryId, position, memberId, fullName, email, joinedAt}]`.
  The instructor roster (`GET /api/instructor/classes/{id}/roster`) has the same list under `waitlist`.

## Promotion
- When a spot frees up — a member cancels a booking, or the admin raises the capacity — the first member in
  line who has enough credits is booked automatically: credits deducted, the normal booking email
  ("Xác nhận đặt lớp") plus "Bạn đã có chỗ trong lớp". This repeats while spots are free.
- Members without enough credits are skipped and stay in line; each gets the email
  "Không đủ credit để nhận chỗ" at most once per class.
- Promotion happens immediately, inside the freeing action's transaction (not in a job), and is
  concurrency-safe: simultaneous cancellations never overfill the class and never promote the same member twice.
- When the class starts, the remaining entries are closed by a background job and those members get
  "Lớp đã bắt đầu, bạn chưa có chỗ".

## Web UI
- `/classes`: full class rows have `btn-join-waitlist`; once joined the row shows `waitlist-status`.
- `/me`: `waitlist-row` per entry with `waitlist-position` and `btn-leave-waitlist`.
- `/instructor`: `waitlist-row` entries under each class's roster.
