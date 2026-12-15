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
- When the class starts, the remaining entries (including open offers) are closed by a background job and those members get
  "Lớp đã bắt đầu, bạn chưa có chỗ".

## Offers close to the start
(Studio owner's change, together with F2.) The rule above holds while the spot frees up **more than 2 hours**
before `startsAt` (exactly 2 hours still counts). Within 2 hours a freed spot is not booked automatically:
- The first eligible member in line (enough credits, not suspended from booking) gets an offer: the entry's
  `status` becomes `offered` with `offerExpiresAt` = now + 30 minutes, and they get the email
  "Có chỗ trống — xác nhận trong 30 phút" with a link to `/me?offer={entryId}`. Members short of credits
  are skipped as before. No credits are taken yet; the offer holds the spot (it is not in `spotsLeft`).
- `POST /api/waitlist/{entryId}/accept` (owner) within the 30 minutes books the class → 201 with the booking;
  credits are deducted then and the booking email is sent. After the 30 minutes → 409 `OFFER_EXPIRED`.
  Other errors: an entry without an offer → 409 `NO_OFFER`; an entry no longer in line → 409
  `WAITLIST_NOT_ACTIVE`; not enough credits → 402 `INSUFFICIENT_CREDITS` (the offer stays open);
  suspended → 409 `BOOKING_SUSPENDED`; class started → 409 `CLASS_STARTED`; someone else's entry → 404.
- A background job ends offers that were not accepted within 30 minutes (`offer_expired`; the member
  leaves the line) and offers the spot to the next eligible member. Declining (`DELETE /api/waitlist/{entryId}`)
  passes it on immediately.
- `GET /api/me/waitlist` includes open offers (`position: null`, `offerExpiresAt`); the admin line and the
  roster list open offers first, with `status`.

## Web UI
- `/classes`: full class rows have `btn-join-waitlist`; once joined the row shows `waitlist-status`.
- `/me`: `waitlist-row` per entry with `waitlist-position` and `btn-leave-waitlist`; an offered entry shows
  `waitlist-offer` and `btn-accept-offer` instead of the position.
- `/instructor`: `waitlist-row` entries under each class's roster.
