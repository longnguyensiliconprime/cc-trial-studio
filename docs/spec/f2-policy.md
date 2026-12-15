# F2 — Cancellation policy, attendance and no-shows

Issue #7, plus the studio owner's later change to refunds and to F1 (see "Refunds by notice" here and
"Offers close to the start" in [F1](f1-waitlist.md)). Extends [v1](v1.md) and [F1](f1-waitlist.md); choices
the issue leaves open are in [decisions.md](../decisions.md#cancellation-policy-attendance-and-no-shows).

## Refunds by notice
(Replaces the issue's original point 1, "no refund under 12 hours".)
- A member cancelling (`DELETE /api/bookings/{id}`) gets back, by notice = `startsAt − now`:
  - at least 24 hours → 100%: status `cancelled`;
  - at least 2 hours and under 24 hours → 50% of the credits paid, rounded down to a whole credit
    (1 credit → 0): status `late_cancelled`;
  - under 2 hours → nothing: status `late_cancelled`.
  The amount is in `refundedCredits`. The spot is freed and the waitlist moves on in every case.
- Studio cancellations (`POST /api/admin/classes/{id}/cancel`) stay a full refund (`class_cancelled`).

## Attendance
- `PUT /api/instructor/classes/{id}/attendance` `{bookingId, status}` with `status` `attended` or `no_show`,
  by the class's instructor or the admin → 200 with the roster row
  `{bookingId, memberId, fullName, email, bookedAt, status, markedAt}`.
- Allowed from 15 minutes before the start until 24 hours after the end; outside → 409
  `ATTENDANCE_WINDOW_CLOSED`. A mark can be changed while the window is open.
- Other errors: bad `status`/`bookingId` → 422; unknown class, someone else's class (instructor) or a booking
  not in this class → 404; cancelled class → 409 `CLASS_CANCELLED`; cancelled booking → 409 `BOOKING_NOT_ACTIVE`.
- The roster (`GET /api/instructor/classes/{id}/roster`) lists booked, attended and no-show bookings with `status`.
- Bookings still `booked` 24 hours after the class end become `attended` (background job).

## No-show penalty
- A member's 3rd no-show within any rolling 30 days suspends booking for 7 days from that 3rd no-show
  (the moment it is recorded). The member gets "Tài khoản tạm khóa đặt lớp" once, when it starts.
- While suspended, `POST /api/classes/{id}/bookings` → 409 `BOOKING_SUSPENDED` with `suspendedUntil` in the
  error object. Waitlist promotion skips suspended members (they keep their place, no email).
- `GET /api/admin/members/{id}/suspension` (admin) → `{memberId, suspendedUntil, startedAt, liftedAt}`;
  `DELETE` on the same path lifts it → 200 (409 `NOT_SUSPENDED` when there is none, 404 for a non-member).

## Bookings
- `GET /api/me/bookings`: `status` is one of `booked`, `cancelled`, `late_cancelled`, `class_cancelled`,
  `attended`, `no_show`; each booking also has `refundedCredits`.

## Web UI
- `/instructor`: every `roster-row` has `btn-mark-attended` and `btn-mark-noshow` while the window is open;
  classes stay on the page until 24 hours after their end.
- `/me`: `booking-status` per booking (with `data-status`); `suspension-banner` while suspended.
- Cancelling is two steps: `btn-cancel-booking` opens the confirmation (`/me?cancel={bookingId}`), which shows
  the refund that applies right now in `cancel-refund-preview` (`data-refund` = credits) with
  `btn-confirm-cancel` and `btn-keep-booking`. The server recomputes the refund when the cancellation is confirmed.
