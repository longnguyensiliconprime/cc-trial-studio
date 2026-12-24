# Changelog

All notable changes to this project are documented in this file.

## [Unreleased]

### Added
- Regression test for the default page size (`test_parse_limit_default`): 20 rows without `limit`.
- Monthly unlimited membership (F4, #18): admin plans (`POST /api/admin/plans`, `GET /api/plans`), subscribing
  through FakePay (`POST /api/plans/{id}/checkout`, webhook `subscription.succeeded`), credit-free bookings limited
  per studio-local day (409 `DAILY_LIMIT`), renewals (`renewal.succeeded|failed`, `/fakepay/renewals`,
  `POST /__test/fakepay/renewal`) with daily retry, 3-day grace and expiry that cancels later bookings,
  `GET|PATCH /api/me/membership` and `GET /api/admin/memberships`.
- `docs/api.md` API reference and cursor pagination helper (`core/pagination.py`).
