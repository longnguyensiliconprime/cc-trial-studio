# API reference

Endpoints added or changed since the API-change rules (`.agents/skills/api-change/SKILL.md`). Conventions —
JSON, camelCase, `Authorization: Bearer <token>`, the error shape, roles — are in [spec/v1.md](spec/v1.md) §3–4.

## Billing

### POST /api/payments/webhook

Who: public (FakePay); the `X-FakePay-Signature` header is the credential, any `Authorization` header is ignored.
Body: `{eventId, type, amountVnd}` plus `checkoutId` for `checkout.succeeded|failed` (credit packs) and
`subscription.succeeded|failed` (membership plans, F4), or `renewalId` and `membershipId` for
`renewal.succeeded|failed` (F4). `eventId` is unique across every type: a repeated one answers `duplicate`.
Outcomes: `paid`, `failed`, `renewed`, `renewal_failed`, `duplicate`, `unknown_checkout`, `unknown_renewal`,
`type_mismatch` (a pack event for a plan checkout or the other way round), `amount_mismatch`,
`already_subscribed`, `ignored_<status>`.
Errors: 401 INVALID_SIGNATURE; 400 BAD_REQUEST; 422 VALIDATION_ERROR (`eventId`, `type`, `amountVnd`,
`checkoutId`, `renewalId`, `membershipId`).

Request:

```http
POST /api/payments/webhook HTTP/1.1
Content-Type: application/json
X-FakePay-Signature: <hex HMAC-SHA256 of the body with FAKEPAY_SECRET>

{"eventId": "evt_8f2c", "type": "subscription.succeeded", "checkoutId": "3af845d1-12be-4332-b1cd-e1e4120d969b", "amountVnd": 1200000}
```

Response `200`:

```json
{"received": true, "outcome": "paid"}
```

### GET /api/me/credits

Who: member (admin, instructor → 403; anonymous → 401).
Returns the balance, the unexpired credit lots with credits left (earliest expiry first) and the newest 200
ledger rows, newest first. Since R2 ([spec](spec/r2-credit-expiry.md)) the balance excludes expired lots, `lots`
is new, and an expired lot shows in the ledger as `{delta: -n, reason: "expired", ref: "lot:<id>"}` dated at its
expiry. `expiresAt` is exclusive: midnight in `STUDIO_TIMEZONE` after the last day the lot can be used.
Ledger reasons: `purchase`, `booking`, `booking_cancelled`, `class_cancelled`, `expired`.
Errors: none beyond 401/403.

Request:

```http
GET /api/me/credits HTTP/1.1
Authorization: Bearer <token>
```

Response `200`:

```json
{"balance": 9, "lots": [{"remaining": 9, "expiresAt": "2026-03-12T00:00:00+07:00"}], "ledger": [{"at": "2026-01-10T09:30:00+07:00", "delta": -1, "reason": "booking", "ref": "booking:1"}, {"at": "2026-01-10T00:30:00+07:00", "delta": 10, "reason": "purchase", "ref": "checkout:17352d8d-6b0c-4348-92a9-f09a66c91c31"}]}
```

## Bookings

### POST /api/classes/{id}/bookings

Who: member (admin, instructor → 403; anonymous → 401).
With a usable membership (F4) the booking costs no credits (`creditsPaid: 0`, balance untouched) and is limited
to the plan's `maxBookingsPerDay` bookings on classes starting on the same studio-local day.
Errors: 404 NOT_FOUND; 409 CLASS_CANCELLED, CLASS_STARTED, ALREADY_BOOKED, BOOKING_SUSPENDED, CLASS_FULL,
DAILY_LIMIT (with `maxBookingsPerDay` in the error object); 402 INSUFFICIENT_CREDITS.

Request:

```http
POST /api/classes/16/bookings HTTP/1.1
Authorization: Bearer <token>
```

Response `201`:

```json
{"id": 13, "status": "booked", "creditsPaid": 0, "refundedCredits": 0, "refundReason": null, "freeCancelUntil": null, "createdAt": "2026-01-31T09:00:00+07:00", "cancelledAt": null, "class": {"id": 16, "title": "Yoga sáng", "description": "", "instructorId": 89, "instructor": {"id": 89, "fullName": "Cô Mai"}, "startsAt": "2026-02-02T09:00:00+07:00", "endsAt": "2026-02-02T10:00:00+07:00", "durationMinutes": 60, "capacity": 10, "creditCost": 1, "bookedCount": 1, "spotsLeft": 9, "status": "scheduled", "seriesId": null}}
```

A booking cancelled because its membership expired has `status: cancelled` and `refundReason: MEMBERSHIP_EXPIRED`.

## Memberships

### POST /api/admin/plans

Who: admin (instructor, member → 403; anonymous → 401).
Body: `name`, `priceVnd` (1–10¹²), `maxBookingsPerDay` (1–100, default 1), `active` (default true).
Errors: 422 VALIDATION_ERROR (`name`, `priceVnd`, `maxBookingsPerDay`, `active`).

Request:

```http
POST /api/admin/plans HTTP/1.1
Authorization: Bearer <token>
Content-Type: application/json

{"name": "Không giới hạn", "priceVnd": 1200000, "maxBookingsPerDay": 1}
```

Response `201`:

```json
{"id": 60, "name": "Không giới hạn", "priceVnd": 1200000, "maxBookingsPerDay": 1, "active": true}
```

### GET /api/plans

Who: public (anonymous and every role → 200). Active plans, cheapest first.
Query: `limit` (1–100, default 20), `cursor`.
Errors: 422 VALIDATION_ERROR (`limit`, `cursor`).

Request:

```http
GET /api/plans?limit=1 HTTP/1.1
```

Response `200`:

```json
{"items": [{"id": 60, "name": "Không giới hạn", "priceVnd": 1200000, "maxBookingsPerDay": 1, "active": true}], "nextCursor": "WyJwbGFucyIsWzEyMDAwMDAsNjBdXQ.7fe882458395fdb9"}
```

### POST /api/plans/{id}/checkout

Who: member (admin, instructor → 403; anonymous → 401). Pay on `payUrl`; FakePay then sends
`subscription.succeeded`, which starts the membership.
Errors: 404 NOT_FOUND (unknown or inactive plan); 409 ALREADY_SUBSCRIBED (an active or grace membership).

Request:

```http
POST /api/plans/60/checkout HTTP/1.1
Authorization: Bearer <token>
```

Response `201`:

```json
{"checkoutId": "3af845d1-12be-4332-b1cd-e1e4120d969b", "payUrl": "/fakepay/3af845d1-12be-4332-b1cd-e1e4120d969b"}
```

### GET /api/me/membership

Who: member (admin, instructor → 403; anonymous → 401). The member's latest membership, expired ones included.
`status` is `active`, `grace` or `expired`; `graceEndsAt` is set while in grace; `lastRenewal` is the latest
renewal attempt (`pending`, `succeeded`, `failed` or `cancelled`) or null.
Errors: 404 NOT_FOUND (the member never subscribed).

Request:

```http
GET /api/me/membership HTTP/1.1
Authorization: Bearer <token>
```

Response `200`:

```json
{"id": 47, "memberId": 88, "plan": {"id": 60, "name": "Không giới hạn"}, "status": "active", "priceVnd": 1200000, "maxBookingsPerDay": 1, "autoRenew": true, "startedAt": "2026-01-31T09:00:00+07:00", "periodStart": "2026-01-31T09:00:00+07:00", "periodEnd": "2026-02-28T09:00:00+07:00", "graceEndsAt": null, "expiredAt": null, "lastRenewal": null}
```

### PATCH /api/me/membership

Who: member (admin, instructor → 403; anonymous → 401). Body: `{autoRenew: boolean}`. Turning it off keeps the
membership active until `periodEnd` and withdraws a renewal attempt FakePay has not answered yet.
Errors: 404 NOT_FOUND; 409 MEMBERSHIP_EXPIRED; 422 VALIDATION_ERROR (`autoRenew`).

Request:

```http
PATCH /api/me/membership HTTP/1.1
Authorization: Bearer <token>
Content-Type: application/json

{"autoRenew": false}
```

Response `200`:

```json
{"id": 47, "memberId": 88, "plan": {"id": 60, "name": "Không giới hạn"}, "status": "active", "priceVnd": 1200000, "maxBookingsPerDay": 1, "autoRenew": false, "startedAt": "2026-01-31T09:00:00+07:00", "periodStart": "2026-01-31T09:00:00+07:00", "periodEnd": "2026-02-28T09:00:00+07:00", "graceEndsAt": null, "expiredAt": null, "lastRenewal": null}
```

### GET /api/admin/memberships

Who: admin (instructor, member → 403; anonymous → 401). Newest first.
Query: `status` (`active`, `grace` or `expired`; all when absent), `limit` (1–100, default 20), `cursor`
(valid only with the same `status`).
Errors: 422 VALIDATION_ERROR (`status`, `limit`, `cursor`).

Request:

```http
GET /api/admin/memberships?status=active&limit=1 HTTP/1.1
Authorization: Bearer <token>
```

Response `200`:

```json
{"items": [{"id": 47, "memberId": 88, "plan": {"id": 60, "name": "Không giới hạn"}, "status": "active", "priceVnd": 1200000, "maxBookingsPerDay": 1, "autoRenew": true, "startedAt": "2026-01-31T09:00:00+07:00", "periodStart": "2026-01-31T09:00:00+07:00", "periodEnd": "2026-02-28T09:00:00+07:00", "graceEndsAt": null, "expiredAt": null, "lastRenewal": null}], "nextCursor": null}
```
