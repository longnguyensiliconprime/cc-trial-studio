# Studio Booking

Booking app for a small fitness/yoga studio: members buy credit packs and book classes, instructors see
their rosters, the admin runs the schedule. UI in Vietnamese. Spec: [docs/spec/v1.md](docs/spec/v1.md);
features since v1: [F1 waitlist](docs/spec/f1-waitlist.md),
[F2 cancellation policy, attendance and no-shows](docs/spec/f2-policy.md),
[F3-A recurring classes](docs/spec/f3-a.md), [F3-B changes to a booked class](docs/spec/f3-b.md),
[F3-C calendar](docs/spec/f3-c.md); choices the specs leave open: [docs/decisions.md](docs/decisions.md)
(F3 keeps its own in each spec's `## Decisions`).

## Run

```sh
docker compose up --build
```

- App (web UI + JSON API under `/api`): http://localhost:8080 — health: `/healthz`
- Mailpit (all outgoing email): http://localhost:8025
- Pages: `/classes`, `/me` (member), `/admin`, `/instructor`, `/register`, `/login`
- Admin login: `admin@studio.local` / `admin-password` (override with `ADMIN_EMAIL`, `ADMIN_PASSWORD`)

Configuration is by environment variables with defaults in `docker-compose.yml` (`STUDIO_TIMEZONE`,
`SMTP_HOST`, `SMTP_PORT`, `FAKEPAY_SECRET`, `APP_BASE_URL`, `TEST_HOOKS`, …). Run with `TEST_HOOKS=1
docker compose up` to enable `/__test/*`. Data lives in the `pgdata` volume; migrations run on start.

Stop the app and keep its data with `docker compose down`. To start again from an empty database, run
`docker compose down -v`: this also deletes the `pgdata` volume with all its data and cannot be undone.

## Test

```sh
python3.12 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
docker run -d --name studio-testdb -e POSTGRES_USER=studio -e POSTGRES_PASSWORD=studio \
  -e POSTGRES_DB=studio -p 5432:5432 postgres:16      # or any PostgreSQL 16 (DB_HOST/DB_PORT/...)
.venv/bin/ruff check . && .venv/bin/pytest
```

Remove the test database afterwards with `docker rm -f studio-testdb`.

CI (`.github/workflows/ci.yml`, job `ci`) runs the same against a PostgreSQL 16 service container.

## Architecture

```
config/    settings (env-driven), root URLs, JSON 404/500
core/      app clock (DB-backed test override), error shape, Bearer auth + role permissions,
           SMTP email helper, /healthz and /__test/* hooks
accounts/  User (role admin|instructor|member), auth tokens, one-use set-password links;
           register/login/logout/me, password reset, admin-created instructors
classes/   StudioClass; admin CRUD + cancel, public listing by studio-local days, instructor roster;
           series.py = recurring classes (Series, scope=one|future edits, the job that keeps 8 weeks ahead)
billing/   credit packs, checkouts, append-only credit ledger, HMAC-verified idempotent payment webhook;
           fakepay.py = the stand-in external provider served at /fakepay/<checkoutId>
bookings/  bookings with row locks (class, then member) so capacity and balance hold under concurrency;
           waitlist.py = the line for full classes and promotion (or a 30-min offer close to the start) when a spot frees up;
           attendance.py = marking attended/no_show; suspensions.py = the no-show booking ban
jobs/      reminder (24h ± 5 min, once), checkout-expiry, waitlist offer-expiry and closing, and auto-attend, series-extend and membership renewal/expiry jobs; run_due_jobs() is shared by the
           `run_worker` loop (compose service `worker`, every 30 s) and /__test/jobs/run
web/       server-rendered Django templates (no build step); session auth for the browser
memberships/ monthly unlimited plans (F4): subscribe via FakePay, free bookings with a daily limit,
           renewal attempts answered on /fakepay/renewals, grace and expiry
calendars/ private per-member .ics feed (/cal/<token>.ics, rotatable token) and the booking confirmation's .ics attachment
```

Services: `app` (gunicorn, runs migrations on start), `worker` (same image, `manage.py run_worker`),
`db` (PostgreSQL 16), `mailpit`. Time always comes from `core.clock.now()` so the test clock drives
both processes. Each app keeps its rules in `services.py`; the DRF views (`api.py`) and the web views both call them.
