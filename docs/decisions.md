# Decisions

Choices made where the spec (docs/spec/v1.md) is silent. Newest additions at the bottom of each section.

## Libraries
Only the fixed stack: Django 5.2, djangorestframework, psycopg 3 (binary wheels, so the image needs no
compiler), gunicorn; dev: pytest, pytest-django, ruff. No extra libraries so far.

## Platform
- **Layout.** One Django project (`config/`) with apps per area: `core` (clock, errors, auth, hooks),
  `accounts`, `web` (templates). Business logic lives in `<app>/services.py` and is shared by the JSON API
  and the web UI, so both enforce the same rules.
- **Clock.** `core.clock.now()` is the only source of "now" for rules and jobs. The `/__test/clock` override is
  a single DB row (so web and worker agree) and is *frozen*: time does not advance until it is set again.
  The override is ignored unless `TEST_HOOKS=1`.
- **`/__test/reset`** runs Django's `flush` (truncates every table, including the clock override and
  sessions) and then re-creates the admin.
- **Admin account** is created by a RunPython data migration from `ADMIN_EMAIL`/`ADMIN_PASSWORD` the first time
  migrations run. Changing those variables later does not modify an existing database (except via reset).
- **Errors.** Every API error goes through one DRF exception handler. Extra codes beyond the spec:
  `UNAUTHENTICATED` (401, missing/invalid token), `BAD_REQUEST` (400, malformed JSON), `METHOD_NOT_ALLOWED`,
  `INTERNAL_ERROR`. Error messages are in Vietnamese.
- **Trailing slashes.** API paths have none (`APPEND_SLASH=False`), exactly as written in the spec.
- **Email sending** happens after the database transaction commits. For request-triggered emails a failing
  SMTP server is logged but does not fail the request.

## Accounts
- **Tokens** are random 256-bit opaque strings, stored only as SHA-256 hashes; a user may have several
  (one per login). Logout deletes the token used. A successful password reset deletes all of the user's tokens.
- **Emails** are stored lower-cased, which makes the unique index case-insensitive.
- **Password reset and instructor invites** share one table of one-use, hashed link tokens; both links point
  to `/reset-password?token=…`, which is also a web page for setting the password.
- **Web UI auth** uses Django session cookies (server-rendered forms, CSRF protected); the JSON API uses
  only Bearer tokens.
- `POST /api/auth/register` returns 201 with the user object (no token; clients log in afterwards).
  `POST /api/auth/logout` returns 204.

- **Input bounds.** JSON integers default to 0…2³¹−1 (the Postgres `integer` range) unless a field sets its own
  range (`priceVnd` ≤ 10¹² VND, webhook `amountVnd` ≤ 2⁶³−1). Impossible ISO dates (month 13) are a 422.
  Ids in URL paths are at most 18 digits; longer ones are a 404 from the router.
- **Supported dates:** 1970-01-01 … 9000-12-31 for the test clock, class `startsAt` and listing `from`/`to`
  (422 outside; the `/classes` page falls back to the current week). The margin to Python's year-9999 limit
  keeps all "± minutes/days" arithmetic safe.

## Classes
- `startsAt` must carry a UTC offset (422 otherwise); responses render times with the studio's offset.
  Classes may be created at any time (no "must be in the future" rule) so the admin can back-fill.
- Only `scheduled` classes can be edited (PATCH on a cancelled class → 409 `CLASS_CANCELLED`); capacity
  can't be lowered below the current number of bookings (422). Cancelling twice → 409 `CLASS_CANCELLED`.
- "A class with bookings" (409 `CLASS_HAS_BOOKINGS` on delete) means active bookings or history: any rating, hidden or
  not, and any booking whose status is not `cancelled` (so attended, no-show, late-cancelled and studio-cancelled ones
  count). A class with only `cancelled` bookings and no ratings can still be deleted (those bookings go with it).
- `/api/classes` includes cancelled classes (with `status: cancelled`). The date range is limited to 92 days.
- `/api/classes` is cursor-paginated only when `limit` or `cursor` is sent, so existing callers keep the bare array.
  The cursor is bound to the resolved `from`/`to` dates and keeps `starts_at` as whole microseconds.
- `/admin` pages through all ratings, 100 at a time, most recently updated first (`?ratings_after=`, test ids
  `ratings-older`, `ratings-newest`); a malformed value shows the first page.
- Rating comments are limited to 500 Unicode code points after line breaks become LF and the text is trimmed. `/me`
  counts the same way in JavaScript instead of `maxlength`, which counts UTF-16 units.
- `/api/instructor/classes` lists the instructor's classes that have not ended yet (including cancelled ones).
- Class objects also expose `endsAt`, `bookedCount` and `instructor {id, fullName}`.

## Credits and payments
- The balance is cached on the user row (`credit_balance`, with a DB check `>= 0`) next to an append-only
  ledger. Every change goes through `billing.services.adjust_balance`, which locks the user row.
- Ledger reasons: `purchase`, `booking`, `booking_cancelled` (not written when the refund is 0), `class_cancelled`; `ref` is
  `checkout:<uuid>` or `booking:<id>`.
- Packs: `PATCH` may change only `name` and `active`; price and credits are immutable (create a new pack) so
  open checkouts keep meaning. The checkout snapshots credits and price; the webhook amount is checked
  against that snapshot.
- Checkout returns 201. `/api/packs` is public; inactive packs → 404 on checkout.
- FakePay is a separate module that acts like an external provider: a button press signs the event and
  POSTs it over HTTP to `FAKEPAY_WEBHOOK_URL` (default: the app itself at 127.0.0.1:8080), then sends the
  browser back to `/me`. Only the webhook grants credits.
- Webhook: signature checked first (401 `INVALID_SIGNATURE`), then the body (400/422). Every signed event is
  stored by `eventId` (unique) with its outcome, so redelivery is a no-op. Unknown checkouts, non-pending
  checkouts, amount mismatches and late payments all answer 200 and are logged as warnings. A success for a
  checkout past its 30-minute deadline marks it expired even if the expiry job has not run yet.

## Bookings
- Concurrency: booking, member cancellation and class cancellation lock the class row (`SELECT … FOR UPDATE`)
  and then the member row, always in that order; a partial unique index allows one active booking per member
  and class. Check order: cancelled → started → already booked → full → credits.
- Cancelling a booking that is not active → 409 `BOOKING_NOT_ACTIVE`. Booking returns 201, cancel 200 with
  the booking. A member can re-book a class after cancelling.
- Booking statuses: `booked`, `cancelled` (by the member), `class_cancelled` (by the studio); F2 adds
  `late_cancelled`, `attended`, `no_show`.

## Waitlist
(Feature F1, [spec](spec/f1-waitlist.md).)
- **Model.** `bookings.WaitlistEntry` with status `waiting`, `promoted` (booked automatically), `booked` (the
  member booked a free spot themselves), `left`, `closed` (class started), `class_cancelled`. A partial unique
  index allows one `waiting` entry per member and class. The line is ordered by entry id (join order); a
  member who leaves and rejoins goes to the back.
- **Join checks**, in order: cancelled → started → already booked → already waitlisted → not full.
  Joining needs no credits.
- **Locking.** Join, leave, booking, cancelling and capacity changes all take the class row lock first, so
  changes to one class's line are serialized and a freed spot goes to exactly one member. A freeing action
  then locks the rows of the cancelling member and of everyone in line in id order before touching balances,
  so two cancellations on different classes whose members wait for each other's class cannot deadlock.
  Class cancellation likewise locks its members in id order.
- **Skipped members** (not enough credits) keep their place. The "Không đủ credit để nhận chỗ" email is
  sent once per member and class, even if they leave and rejoin. A spot that nobody in line can pay for
  stays open and can be booked normally by anyone; a waiting member who books it leaves the line (`booked`).
  Promotion is only triggered by a freeing action, not by a member buying credits later.
- **No promotion** after the class has started or for a cancelled class. Cancelling a class closes its line
  (`class_cancelled`) without an extra email (nobody on the line paid anything).
- **Closing at start** is the job `close_started_waitlists` (same runner as the others): every `waiting`
  entry whose class has started is closed and emailed once; like reminders, the email is sent inside the
  entry's transaction, so an SMTP failure leaves it open for the next tick.
- Emails sent by a promotion go out after the freeing action commits; the cancelling member's own
  cancellation email is sent first.
- Waitlist test ids beyond the issue: `waitlist-status` (on `/classes`), `waitlist-row` (on `/me` and
  `/instructor`).

## Cancellation policy, attendance and no-shows
(Feature F2, [spec](spec/f2-policy.md).)
- **Statuses.** `Booking` gains `late_cancelled`, `attended`, `no_show` and `refunded_credits` (backfilled to
  `credits_paid` for earlier cancellations). `booked`, `attended` and `no_show` all *hold a spot*: they count
  towards `bookedCount`/capacity, block a second booking (the partial unique index covers all three) and are
  refunded if the studio cancels the class. This matters because marking opens 15 minutes before the start.
- **Refund tiers** (the owner's change replaced the issue's 12-hour rule): notice ≥ 24 h → 100% (`cancelled`);
  ≥ 2 h → `credits_paid // 2`; under 2 h → 0. Every refund under 100% is `late_cancelled`, even when 50% of
  one credit rounds down to 0. Boundaries are inclusive (exactly 24 h is 100%, exactly 2 h is 50%). A
  refund of 0 writes no ledger entry. The cancellation email states "Đã hoàn X/Y buổi".
- **Cancel confirmation** is server-rendered (`/me?cancel=<id>`), not a JS `confirm()`, so the preview is
  fresh when shown and readable by tests. The refund actually given is decided again at POST time.
- **Marking** takes the class row lock, then the member row. Marks can be corrected while the window is open
  (`attended` ↔ `no_show`); re-sending the same mark is a no-op. Only `booked`/`attended`/`no_show` bookings
  can be marked. The window is `[start − 15 min, end + 24 h)`; the auto-attend job handles `end + 24 h` onwards,
  so the two never overlap. Booking rows record `marked_at` and `marked_by` (null for the job).
- **No-show counting.** A no-show is placed in time by its class's start; three within less than 30 days
  trigger a suspension. Only no-shows *recorded after the previous suspension started* count, so each
  suspension needs three fresh ones and an admin lift does not cause an immediate re-suspension. A no-show
  recorded while a suspension is active neither extends it nor emails again. Correcting a no-show to
  attended does not lift a suspension that already started (the admin can).
- **Suspension** is a `bookings.Suspension` row (`started_at` = when the 3rd no-show was recorded,
  `until` = +7 days, `lifted_at`/`lifted_by`). It blocks only new bookings (checked after `ALREADY_BOOKED`,
  before `CLASS_FULL`); existing bookings and joining a waitlist are unaffected, but promotion skips the member.
  Lifting is not retroactive: it does not trigger promotions.
- `/instructor` lists the instructor's classes until 24 h after their end (the API list still stops at the end).
  Extra test ids: `roster-status`, `booking-status`, `suspension-banner`.

### Waitlist offers (owner's change to F1)
- **Offer or auto-book** is decided when the spot frees up: `startsAt − now < 2 h` → offer. Offers reuse the
  promotion loop: the same order, the same skips (short of credits with the once-per-class email, suspended
  silently). An offer holds the spot: booking, joining (`CLASS_NOT_FULL`) and `spotsLeft` count open offers.
- **Expiry** is checked by time on accept (`offer_expires_at <= now` → `OFFER_EXPIRED`) even before the job
  has run. The spot stays held until the job runs (≤ 30 s with the worker), which then passes it on. The
  offer is not cut short when the class starts: accepting after the start → `CLASS_STARTED`, and the
  closing job closes the entry with the usual email.
- An expired offer ends the entry (`offer_expired`); the member can rejoin at the back. Declining by leaving
  passes the spot on at once. Accepting re-checks credits (402, the offer stays open), suspension and
  capacity (in case the admin lowered it).
- New entry statuses: `offered`, `accepted`, `offer_expired`. The one-open-entry index covers `waiting` and
  `offered`. Test ids: `waitlist-offer`, `btn-accept-offer`.

## Background jobs and email
- `jobs/runner.py` lists the job functions (`expire_checkouts`, `send_reminders`, `expire_waitlist_offers`,
  `close_started_waitlists`, `auto_mark_attended`); each takes the app's "now"
  and returns how many items it handled. `run_worker` runs them all every 30 s (`--once` for a single tick);
  `/__test/jobs/run` calls the same `run_due_jobs()` and reports how many jobs did work.
- **Reminder window:** a booking is reminded when its class starts between 23h55m and 24h05m from now.
  A tick that misses the window (worker down for >10 min) does not send late reminders. Reminders are once per
  member and class: `reminder_sent_at` is set on the booking, and a booking is skipped when any booking of the
  same member for the same class was already reminded (cancel + re-book creates a new row); rows are claimed with `SELECT … FOR UPDATE SKIP LOCKED`, so the worker
  and the test hook can run concurrently. The reminder email is sent before the row is marked, inside the
  same transaction: if SMTP fails, the row stays unmarked and the next tick retries. Each booking is handled
  independently (failures are logged and skipped), so one bad recipient never blocks the others.
- Checkout expiry: pending checkouts whose `expires_at` (created + 30 min) has passed become `expired`.
- The worker waits for the app to be healthy (so migrations are applied) before starting.

## Web UI
- Pages use the same services as the API and show results as Django messages rendered as
  `toast-success` / `toast-error`. `/classes?from=YYYY-MM-DD` shows 7 days starting at `from` (default: today);
  the week buttons move by 7 days.
- `/admin`: the class form uses `datetime-local`, interpreted in `STUDIO_TIMEZONE`; `?edit=<id>` edits a class.
  It also has the packs form (activate/deactivate) and an instructor invite form. Extra test ids beyond the
  spec: `btn-save-pack`, `input-pack-*`, `admin-pack-row`, `btn-edit-class`, `btn-delete-class`,
  `input-instructor-*`, `btn-invite-instructor`, `instructor-class-row`.
- Django's own admin site is not enabled.

## F3
F3's choices are kept in each feature's spec:
- Recurring classes: [spec/f3-a.md → Decisions](spec/f3-a.md#decisions)
- Changes to a booked class: [spec/f3-b.md → Decisions](spec/f3-b.md#decisions)
- Calendar: [spec/f3-c.md → Decisions](spec/f3-c.md#decisions)

## F4
Membership choices are in [spec/f4-membership.md → Decisions](spec/f4-membership.md#decisions). New endpoints
are documented in [api.md](api.md).
- **One pause per paid interval** means the interval covering now. While an early renewal's interval has not started,
  a pause belongs to the running one and moves the start of the renewed one, so intervals stay contiguous.
- **Booking entitlement** is decided at a time read after the member row is locked: a request that waited while a pause
  committed pays with credits (or gets 402), and waitlist promotion skips the paused member.
- **Pause days are 24 elapsed hours.** They are added in UTC to the studio-local month-end anchor, so the end can move by
  an hour on the wall clock across a daylight-saving change.
