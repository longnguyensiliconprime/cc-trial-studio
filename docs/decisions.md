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
- "A class with bookings" means *active* bookings: a class whose bookings were all cancelled by members can
  still be deleted (its cancelled bookings go with it).
- `/api/classes` includes cancelled classes (with `status: cancelled`). The date range is limited to 92 days.
- `/api/instructor/classes` lists the instructor's classes that have not ended yet (including cancelled ones).
- Class objects also expose `endsAt`, `bookedCount` and `instructor {id, fullName}`.

## Credits and payments
- The balance is cached on the user row (`credit_balance`, with a DB check `>= 0`) next to an append-only
  ledger. Every change goes through `billing.services.adjust_balance`, which locks the user row.
- Ledger reasons: `purchase`, `booking`, `booking_cancelled`, `class_cancelled`; `ref` is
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
- Booking statuses: `booked`, `cancelled` (by the member), `class_cancelled` (by the studio).

## Background jobs and email
- `jobs/runner.py` lists the job functions (`expire_checkouts`, `send_reminders`); each takes the app's "now"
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
