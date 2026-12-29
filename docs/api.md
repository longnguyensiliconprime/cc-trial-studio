# API reference

Endpoints added or changed since the API-change rules (`.agents/skills/api-change/SKILL.md`). Conventions —
JSON, camelCase, `Authorization: Bearer <token>`, the error shape, roles — are in [spec/v1.md](spec/v1.md) §3–4.

## Classes

### GET /api/classes

Who: public (anonymous and every role → 200). Classes starting in `[from, to]` (studio-local dates; default `from=today`, `to=from+6 days`, max 92 days). Each occurrence exposes `ratingAverage` (numeric, rounded to one decimal) only once at least 3 unique members have rated that occurrence; omitted below the threshold. Never exposes comment text or member identity.
Query: `from` (`YYYY-MM-DD`), `to` (`YYYY-MM-DD`), `limit` (1–100, default 20), `cursor` (valid only with the same dates).
With `limit` or `cursor` the response is `{items, nextCursor}`; without both it is the bare array of every class in the
range (the same objects as in `items`).
Errors: 422 VALIDATION_ERROR (`from`, `to`, `limit`, `cursor`).

Request:

```http
GET /api/classes?from=2026-02-02&to=2026-02-02&limit=1 HTTP/1.1
```

Response `200`:

```json
{"items": [{"id": 16, "title": "Yoga sáng", "description": "", "instructorId": 89, "instructor": {"id": 89, "fullName": "Cô Mai"}, "startsAt": "2026-02-02T09:00:00+07:00", "endsAt": "2026-02-02T10:00:00+07:00", "durationMinutes": 60, "capacity": 10, "creditCost": 1, "bookedCount": 3, "spotsLeft": 7, "status": "scheduled", "seriesId": null, "ratingAverage": 4.7}], "nextCursor": "WyJwdWJsaWMtY2xhc3NlczoyMDI2LTAyLTAyOjIwMjYtMDItMDIiLFsxNzY5OTk3NjAwMDAwMDAwLDE2XV0.35a3ca602dd1fc03"}
```

### DELETE /api/admin/classes/{id}

Who: admin (instructor, member → 403; anonymous → 401). Deletes a class that has no history. A class with any rating
(hidden or not) or any booking that is not `cancelled` (booked, attended, no-show, late-cancelled or cancelled with the
class) is kept.
Errors: 404 NOT_FOUND; 409 CLASS_HAS_BOOKINGS.

Request:

```http
DELETE /api/admin/classes/16 HTTP/1.1
Authorization: Bearer <token>
```

Response `204`: empty body.

### PUT /api/classes/{id}/rating

Who: member (admin, instructor → 403; anonymous → 401). Creates or updates the caller's single rating for a scheduled class occurrence they attended, within `[endsAt + 24h, endsAt + 24h + 7 elapsed days)`.
Body: `stars` (integer 1–5), optional `comment` (plain text; CRLF and CR become LF, then it is trimmed; max 500 Unicode code points after that).
Errors: 404 NOT_FOUND; 409 CLASS_CANCELLED, RATING_NOT_ELIGIBLE, RATING_WINDOW_CLOSED; 422 VALIDATION_ERROR (`stars`, `comment`).

Request:

```http
PUT /api/classes/16/rating HTTP/1.1
Authorization: Bearer <token>
Content-Type: application/json

{"stars": 5, "comment": "Lớp rất hay!"}
```

Response `200`:

```json
{"id": 1, "stars": 5}
```

### GET /api/instructor/classes/{id}/ratings

Who: instructor (admin, member → 403; anonymous → 401). Returns `ratingCount`, `average` (numeric rounded to 1 decimal, or `null` when 0 ratings) and visible (non-hidden, non-empty) comments as `{id, text}` without member identity for the instructor's own past class occurrence.
Errors: 404 NOT_FOUND (unknown class or another instructor's class); 409 CLASS_NOT_ENDED.

Request:

```http
GET /api/instructor/classes/16/ratings HTTP/1.1
Authorization: Bearer <token>
```

Response `200`:

```json
{"ratingCount": 3, "average": 4.7, "comments": [{"id": 1, "text": "Lớp rất hay!"}]}
```

### POST /api/admin/class-ratings/{id}/hide

Who: admin (instructor, member → 403; anonymous → 401). Hides a rating's comment from the instructor while keeping its star value in counts and averages. Remains hidden even if the member later edits the rating.
Errors: 404 NOT_FOUND.

Request:

```http
POST /api/admin/class-ratings/1/hide HTTP/1.1
Authorization: Bearer <token>
```

Response `200`:

```json
{"id": 1, "classId": 16, "stars": 5, "commentHidden": true}
```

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

### POST /api/me/credits/transfers

Who: member (admin, instructor → 403; anonymous → 401). Gifts 1 purchased class credit from the authenticated member
to another active member. Replaying the same `transferId` with the same sender and recipient returns `200` with the
original transfer and no new ledger rows. The gifted credit expires 30 elapsed days (30 × 24 h) after `createdAt`.
Body: `transferId` (UUID string), `recipientId` (integer user id), optional `credits` (must be `1`).
Errors: 402 INSUFFICIENT_CREDITS; 409 TRANSFER_ID_REUSED; 422 VALIDATION_ERROR (`transferId`, `recipientId`, `credits`).

Request:

```http
POST /api/me/credits/transfers HTTP/1.1
Authorization: Bearer <token>
Content-Type: application/json

{"transferId": "3af845d1-12be-4332-b1cd-e1e4120d969b", "recipientId": 89, "credits": 1}
```

Response `201`:

```json
{"transfer": {"transferId": "3af845d1-12be-4332-b1cd-e1e4120d969b", "direction": "sent", "credits": 1, "counterparty": {"fullName": "Minh Trần"}, "createdAt": "2026-02-02T09:00:00+07:00", "expiresAt": "2026-03-04T09:00:00+07:00", "remaining": 1}, "balance": 2}
```

### GET /api/me/credits/transfers

Who: member (admin, instructor → 403; anonymous → 401). Lists transfers where the caller is the sender or recipient,
newest first, exposing only the counterparty's `fullName`, alongside the caller's updated `balance`.
Query: `limit` (1–100, default 20), `cursor`.
Errors: 422 VALIDATION_ERROR (`limit`, `cursor`).

Request:

```http
GET /api/me/credits/transfers?limit=20 HTTP/1.1
Authorization: Bearer <token>
```

Response `200`:

```json
{"balance": 2, "items": [{"transferId": "3af845d1-12be-4332-b1cd-e1e4120d969b", "direction": "sent", "credits": 1, "counterparty": {"fullName": "Minh Trần"}, "createdAt": "2026-02-02T09:00:00+07:00", "expiresAt": "2026-03-04T09:00:00+07:00", "remaining": 1}], "nextCursor": null}
```

### GET /api/me/credits/transfers/{transferId}

Who: member (admin, instructor → 403; anonymous → 401). Returns a single transfer where the caller is the sender or
recipient, alongside the caller's updated `balance`.
Errors: 404 NOT_FOUND (unknown transfer or another member's transfer).

Request:

```http
GET /api/me/credits/transfers/3af845d1-12be-4332-b1cd-e1e4120d969b HTTP/1.1
Authorization: Bearer <token>
```

Response `200`:

```json
{"transfer": {"transferId": "3af845d1-12be-4332-b1cd-e1e4120d969b", "direction": "sent", "credits": 1, "counterparty": {"fullName": "Minh Trần"}, "createdAt": "2026-02-02T09:00:00+07:00", "expiresAt": "2026-03-04T09:00:00+07:00", "remaining": 1}, "balance": 2}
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
A booking cancelled because its membership was paused has `status: cancelled`, `refundedCredits: 0`, and `refundReason: MEMBERSHIP_PAUSED`.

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
`status` is `active`, `grace` or `expired`; `pauseStartsAt` and `pauseEndsAt` are set when the current paid cycle
has a pause (null otherwise); `graceEndsAt` is set while in grace; `lastRenewal` is the latest
renewal attempt (`pending`, `succeeded`, `failed` or `cancelled`) or null.
Errors: 404 NOT_FOUND (the member never subscribed).

Request:

```http
GET /api/me/membership HTTP/1.1
Authorization: Bearer <token>
```

Response `200`:

```json
{"id": 47, "memberId": 88, "plan": {"id": 60, "name": "Không giới hạn"}, "status": "active", "priceVnd": 1200000, "maxBookingsPerDay": 1, "autoRenew": true, "startedAt": "2026-01-31T09:00:00+07:00", "periodStart": "2026-01-31T09:00:00+07:00", "periodEnd": "2026-02-28T09:00:00+07:00", "pauseStartsAt": null, "pauseEndsAt": null, "graceEndsAt": null, "expiredAt": null, "lastRenewal": null}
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
{"id": 47, "memberId": 88, "plan": {"id": 60, "name": "Không giới hạn"}, "status": "active", "priceVnd": 1200000, "maxBookingsPerDay": 1, "autoRenew": false, "startedAt": "2026-01-31T09:00:00+07:00", "periodStart": "2026-01-31T09:00:00+07:00", "periodEnd": "2026-02-28T09:00:00+07:00", "pauseStartsAt": null, "pauseEndsAt": null, "graceEndsAt": null, "expiredAt": null, "lastRenewal": null}
```

### POST /api/me/membership/pause

Who: member (admin, instructor → 403; anonymous → 401). Immediately pauses the caller's own currently paid, active
membership, once per paid interval (an early renewal does not add a pause until its interval starts), for 7–14 whole elapsed days, extending `periodEnd` once, cancelling future membership bookings inside
`[pauseStartsAt, pauseEndsAt)` with 0 credits returned and no penalty, keeping waitlist places while skipping
promotion during the pause, and taking back any held free offer for the next qualifying member.
Body: `days` (integer 7–14).
Errors: 403 FORBIDDEN (attempting to specify another member/membership); 404 NOT_FOUND; 409 MEMBERSHIP_NOT_ACTIVE,
MEMBERSHIP_IN_GRACE, MEMBERSHIP_EXPIRED, RENEWAL_PENDING, ALREADY_PAUSED; 422 VALIDATION_ERROR (`days`).

Request:

```http
POST /api/me/membership/pause HTTP/1.1
Authorization: Bearer <token>
Content-Type: application/json

{"days": 10}
```

Response `200`:

```json
{"id": 47, "memberId": 88, "plan": {"id": 60, "name": "Không giới hạn"}, "status": "active", "priceVnd": 1200000, "maxBookingsPerDay": 1, "autoRenew": true, "startedAt": "2026-01-31T09:00:00+07:00", "periodStart": "2026-01-31T09:00:00+07:00", "periodEnd": "2026-03-10T09:00:00+07:00", "pauseStartsAt": "2026-02-05T09:00:00+07:00", "pauseEndsAt": "2026-02-15T09:00:00+07:00", "graceEndsAt": null, "expiredAt": null, "lastRenewal": null}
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
{"items": [{"id": 47, "memberId": 88, "plan": {"id": 60, "name": "Không giới hạn"}, "status": "active", "priceVnd": 1200000, "maxBookingsPerDay": 1, "autoRenew": true, "startedAt": "2026-01-31T09:00:00+07:00", "periodStart": "2026-01-31T09:00:00+07:00", "periodEnd": "2026-02-28T09:00:00+07:00", "pauseStartsAt": null, "pauseEndsAt": null, "graceEndsAt": null, "expiredAt": null, "lastRenewal": null}], "nextCursor": null}
```
