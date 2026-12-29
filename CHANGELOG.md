# Changelog

All notable changes to this project are documented in this file.

## [Unreleased]

### Added
- Exercise the Port stale-approval check after the test-control commit changes.
- Capture test-run JUnit results and the tested commit in the Port round 8 CI control.
- Monthly unlimited membership (F4, #18): admin plans (`POST /api/admin/plans`, `GET /api/plans`), subscribing
  through FakePay (`POST /api/plans/{id}/checkout`, webhook `subscription.succeeded`), credit-free bookings limited
  per studio-local day (409 `DAILY_LIMIT`), renewals (`renewal.succeeded|failed`, `/fakepay/renewals`,
  `POST /__test/fakepay/renewal`) with daily retry, 3-day grace and expiry that cancels later bookings,
  `GET|PATCH /api/me/membership` and `GET /api/admin/memberships`.
- `docs/api.md` API reference and cursor pagination helper (`core/pagination.py`).
- README: how to stop the app, and how to reset its data (KAN-1466).
- README: how to remove the test database after a test run (KAN-1466).
- Class ratings and comment moderation (KAN-1480): attended members can submit/edit 1–5 star ratings and optional
  comments within `[endsAt + 24h, +7 elapsed days)` via `PUT /api/classes/{id}/rating` and `/me`, instructors can
  view past occurrence aggregates and visible comments via `GET /api/instructor/classes/{id}/ratings` and
  `/instructor`, admins can hide comments via `POST /api/admin/class-ratings/{id}/hide` and `/admin`, and public
  class listings expose `ratingAverage` (1 decimal) once at least 3 unique members rate an occurrence.
- Bounded membership pause (KAN-1481 r2): members can pause an active paid membership for 7–14 whole days via
  `POST /api/me/membership/pause` and `/me` (`name="days"`), extending `periodEnd` once while preserving the F4
  month-end anchor and accumulated pause offset, cancelling future membership bookings inside `[pauseStartsAt, pauseEndsAt)`
  with no penalty and 0 credits returned, keeping waitlist places while skipping promotion and taking back held free offers
  for the next qualifying member, allowing credit-paid direct bookings during the pause, resuming automatically at
  `pauseEndsAt`, and exposing `pauseStartsAt` and `pauseEndsAt` on the membership representation.
- Member-to-member class credit gift: a signed-in member can give one purchased class credit to another active member,
  recorded in the credit ledger, with a 30-day expiry for the gifted credit.

### Fixed
- Round 9 regressions (KAN-1488): classes with ratings or booking history can no longer be deleted (409
  `CLASS_HAS_BOOKINGS`), `/admin` pages through all ratings, the API and `/me` share one limit of 500 Unicode code points
  for rating comments, `GET /api/classes` is cursor-paginated when `limit` or `cursor` is sent, an early renewal no longer
  allows a second pause in the running paid interval, bookings and waitlist promotions racing a pause no longer use the
  paused membership, and pause days count as 24 elapsed hours across daylight-saving changes.
