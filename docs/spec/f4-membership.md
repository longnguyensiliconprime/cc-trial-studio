# F4 — Monthly unlimited membership

Issue #18. Extends [v1](v1.md), [F1](f1-waitlist.md) and [F2](f2-policy.md). Endpoint details are in
[api.md](../api.md); choices the issue leaves open are under [Decisions](#decisions) below.

## Issue
- Admin defines plans: POST /api/admin/plans {name, priceVnd, maxBookingsPerDay (default 1)}.
- A member subscribes through FakePay like a pack purchase; webhook type "subscription.succeeded". The period
  starts at payment and ends on the same day next month in STUDIO_TIMEZONE, clamped to the month's last day
  (31 Jan -> 28/29 Feb).
- While active, booking costs no credits (balance untouched) and is limited to maxBookingsPerDay classes starting
  on the same local day (409 DAILY_LIMIT). Cancelling a membership booking refunds nothing; late-cancel and
  no-show rules still apply.
- Renewal: 3 days before the period ends a renewal is attempted and FakePay sends "renewal.succeeded" or
  "renewal.failed" (a page /fakepay/renewals lets a human pick the outcome; with TEST_HOOKS=1 also
  POST /__test/fakepay/renewal {membershipId, outcome}). On failure: email "Gia hạn thất bại", retry daily; after
  the period ends there are 3 days of grace, then the membership is expired and bookings made through it for
  classes after expiry are cancelled with an email.
- The member can turn off auto-renew; the membership stays active to period end.
- GET /api/me/membership; GET /api/admin/memberships?status=active|grace|expired.
- Webhooks stay idempotent by eventId across all event types.

## Behaviour
- **Plans** (`memberships.Plan`): `name`, `priceVnd`, `maxBookingsPerDay`, `active`. `GET /api/plans` lists the
  active ones (public, cursor-paginated). Plans are immutable once created, like pack prices.
- **Subscribing:** `POST /api/plans/{id}/checkout` → `{checkoutId, payUrl}`; the same `/fakepay/{checkoutId}`
  page sends `subscription.succeeded` / `subscription.failed`. Success starts the membership at the moment of
  payment, with `periodEnd` = same local day and time next month (clamped) and auto-renew on, and sends the
  receipt "Biên nhận thanh toán".
- **Statuses:** `active` → (`grace`) → `expired`.
- **Booking** while the membership is usable (active, or in grace): `creditsPaid: 0`, no ledger row, and at most
  `maxBookingsPerDay` held bookings (booked, attended, no_show) made through a membership on classes starting
  on that studio-local day; one more → 409 `DAILY_LIMIT` (`maxBookingsPerDay` in the error). Checked after the
  existing checks (cancelled → started → already booked → suspended → full). Waitlist promotion and accepting
  an offer go through the membership the same way.
- **Cancelling** a membership booking refunds nothing; `cancelled` with at least 24 h notice, otherwise
  `late_cancelled`; no-shows count as before. The `/me` cancel preview says so (`cancel-refund-preview` has
  `data-late="1"` when the cancellation would be late). A studio cancellation refunds nothing either (and writes no ledger row).
- **Renewal:** from `periodEnd − 3 days` the worker starts a renewal attempt (`pending`); FakePay answers it with
  `renewal.succeeded` / `renewal.failed` `{eventId, type, renewalId, membershipId, amountVnd}`, chosen by a human
  on `/fakepay/renewals` (buttons `fakepay-renewal-success` / `fakepay-renewal-fail` on each `renewal-row`; login
  required: a member sees only their own renewals, the admin all of them) or by
  `POST /__test/fakepay/renewal {membershipId, outcome: "succeeded"|"failed"}`.
  - Success: one more month (`periodStart` = old `periodEnd`), status back to `active`, receipt email.
  - Failure: "Gia hạn thất bại"; the next attempt starts a day after the failure, until the grace ends.
- **Grace and expiry:** at `periodEnd` without a successful renewal the membership goes to `grace`
  (`graceEndsAt` = `periodEnd + 3 days`) and stays usable; at `graceEndsAt` it is `expired` (`expiredAt`).
  Then every `booked` booking made through it for a class starting at or after `expiredAt` (and not started
  yet) is cancelled: `status: cancelled`, `refundReason: MEMBERSHIP_EXPIRED`, email "Đã hủy đặt lớp", and the
  freed spot goes to the waitlist.
- **Auto-renew off** (`PATCH /api/me/membership {autoRenew: false}`): no attempts; the membership stays active
  until `periodEnd` and then expires directly (no grace), with the same booking cancellation.
- **Web UI:** `/me` shows the membership (`membership-card`, `membership-status` with `data-status`,
  `btn-auto-renew` with `data-auto-renew`) or the plans (`plan-row`, `btn-subscribe`); bookings made through it
  say "gói thành viên". `/admin` has a plans form (`input-plan-name`, `input-plan-price`,
  `input-plan-max-per-day`, `btn-save-plan`, `admin-plan-row`).

## Decisions
- **New app `memberships`** (Plan, Membership, Renewal) instead of more billing tables: billing keeps the
  checkout and the webhook, which now dispatches by event type.
- **Plan checkouts reuse `billing.Checkout`** (`pack` or `plan`, exactly one; DB check): the 30-minute expiry,
  the amount check and the FakePay page work unchanged. An event of the wrong family for a checkout
  (`checkout.*` for a plan, `subscription.*` for a pack) is ignored as `type_mismatch`.
- **Idempotency** stays the unique `PaymentEvent.eventId`, shared by all six event types.
- **One live membership per member** (partial unique index on active/grace). Starting a checkout while one is
  live → 409 `ALREADY_SUBSCRIBED`; if two checkouts are paid anyway, the second is answered
  `already_subscribed` and stays unpaid (it expires with the job), so nothing starts twice.
- **Months are counted from the first payment** (`startedAt` + n months, clamped), not chained period to period,
  so a membership started on 31 January ends 28 Feb, 31 Mar, 30 Apr… instead of drifting to the 28th. Renewals
  extend from the old `periodEnd`, even when paid during grace (the grace days were usable).
- **Grace is usable.** The membership still books for free during the 3 grace days: "grace" means the member
  keeps access while the payment is retried. Bookings made through it for classes after the expiry are the ones
  cancelled — that also covers classes booked weeks ahead during the paid period.
- **Booking ahead** past `periodEnd` is allowed; those bookings are cancelled only if the membership expires
  before the class.
- **Daily limit** counts the member's held membership bookings (booked, attended, no_show) by the class's
  studio-local start date; cancelled ones free their slot. Credit bookings don't count. A waitlist member at the
  limit is skipped silently and keeps their place (like a suspension); the offer is re-checked on accept.
- **Membership bookings are `creditsPaid: 0`** (the booking objects have no new field, so `GET /api/me/bookings`
  keeps its shape); every class costs at least 1 credit, so 0 identifies them. The booking row stores the
  membership.
- **Renewal attempts are rows** (`Renewal`, at most one `pending` per membership) that FakePay answers. An
  attempt with no answer stays pending (no new attempt) until the membership expires, which withdraws it.
  `POST /__test/fakepay/renewal` answers the open attempt, starting one first if none is open (so tests need not
  run the job at exactly the right time); it is 409 `NOT_RENEWABLE` for an expired membership or with
  auto-renew off, 404 for an unknown id, 422 for a bad body, and responds with
  `{renewalId, webhookStatus, renewalStatus}`.
- **Retry daily** = the next attempt starts once a day has passed since the failure was reported.
- **Turning auto-renew off** withdraws a pending attempt (`cancelled`; a late answer is ignored) and, in grace,
  stops further attempts; the membership still lasts until the grace ends. It can be turned back on while the
  membership is active or in grace; withdrawn attempts are then ignored, so the next job tick (from
  `periodEnd − 3 days`) starts a new one. An expired membership → 409 `MEMBERSHIP_EXPIRED`.
- **Webhook outcomes** for renewals: `renewed`, `renewal_failed`, `unknown_renewal` (unknown id, or
  `membershipId` doesn't match), `amount_mismatch`, `ignored_<status>` (already answered/withdrawn),
  `ignored_expired`.
- **Jobs** (in `run_due_jobs`, after the existing ones): `renew_memberships`, `advance_memberships`
  (active → grace/expired, grace → expired), `cancel_expired_membership_bookings`. The cancellation job
  re-scans every tick, so a failure is retried; each booking is cancelled under its class lock like a member
  cancellation.
- **Locking:** class row → member row → membership row → renewal rows. Booking through a membership locks the
  member row before counting the day's bookings, so parallel bookings can't exceed the daily limit.
- **No expiry email** besides the cancellations; `GET /api/me/membership` and `/me` show the status.
- **Pagination:** the new list endpoints follow the API-change rules; the cursor is a signed, opaque keyset
  (`core/pagination.py`) bound to the endpoint and its filters. No plan PATCH/admin list yet; the `/admin`
  page lists all plans.
- **`/fakepay/renewals` needs a login** (unlike `/fakepay/{checkoutId}`, whose unguessable id is the credential,
  this page lists renewals, so listing them must not be public). Members see and answer only their own pending
  renewals, like a payer approving the charge; the admin sees all of them to play the provider for anyone.
  Anonymous visitors are sent to `/login`; instructors get 404, as does pressing a button for someone else's
  renewal. Rows show the membership id, plan, amount and renewal id, never the member's email or name. Automated
  checks can use `POST /__test/fakepay/renewal` instead.
