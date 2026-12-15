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
