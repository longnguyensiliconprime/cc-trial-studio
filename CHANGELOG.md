# Changelog

All notable changes to this project are documented in this file.

## [Unreleased]

### Added
- Credits expire (R2, #20): credits live in lots (`billing.CreditLot`); a purchase lasts to the end of the
  studio-local day 60 days later, spending takes the lot expiring first, refunds go back to the lot(s) they came
  from or, where that lot has expired, into a new 14-day lot. Expired lots are written off with a ledger row
  `expired` and never count in the balance; email "Credit sắp hết hạn" 7 days before a lot with credits left
  expires (once per lot). `GET /api/me/credits` adds `lots: [{remaining, expiresAt}]`; `/me` lists the lots.
  Upgrade: each member's balance becomes one lot expiring 60 days after the migration, including an empty lot
  for members with zero balance so earlier bookings retain a refund expiry. Balances and ledger unchanged.
  Spec: `docs/spec/r2-credit-expiry.md`.
- Monthly unlimited membership (F4, #18): admin plans (`POST /api/admin/plans`, `GET /api/plans`), subscribing
  through FakePay (`POST /api/plans/{id}/checkout`, webhook `subscription.succeeded`), credit-free bookings limited
  per studio-local day (409 `DAILY_LIMIT`), renewals (`renewal.succeeded|failed`, `/fakepay/renewals`,
  `POST /__test/fakepay/renewal`) with daily retry, 3-day grace and expiry that cancels later bookings,
  `GET|PATCH /api/me/membership` and `GET /api/admin/memberships`.
- `docs/api.md` API reference and cursor pagination helper (`core/pagination.py`).
