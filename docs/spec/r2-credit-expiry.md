# R2 — Credits expire

Issue #20 (a requirement change). Changes [v1](v1.md) §6–7 (credits, bookings) and touches
[F1](f1-waitlist.md), [F2](f2-policy.md), [F3-B](f3-b.md) and [F4](f4-membership.md) wherever credits are
spent or refunded. Endpoint details are in [api.md](../api.md); choices the issue leaves open are under
[Decisions](#decisions) below.

## Issue
- From now on credits live in lots. Each purchase creates a lot that expires 60 days after purchase, at the end
  of that local day in STUDIO_TIMEZONE.
- Spending takes from the lot that expires first. A refund goes back to the lot(s) it came from; if such a lot
  has already expired, that part of the refund becomes a new lot expiring 14 days after the refund.
- Existing data: on upgrade, each member's current balance becomes one lot expiring 60 days after the upgrade.
  No balance may change during the upgrade and existing ledger history must stay readable.
- GET /api/me/credits adds lots: [{remaining, expiresAt}]; balance excludes expired lots; expiry writes a ledger
  entry with reason "expired".
- Email "Credit sắp hết hạn" 7 days before a lot with remaining > 0 expires (once per lot).
- Spec to docs/spec/r2-credit-expiry.md.

## Behaviour
- **Lots** (`billing.CreditLot`): `granted`, `remaining`, `expiresAt`, `source` (`purchase`, `refund`,
  `upgrade`, `other`). A purchase made on studio-local day D is usable to the end of D + 60 days: `expiresAt` is
  midnight (STUDIO_TIMEZONE) starting day D + 61, and the lot stops counting at that instant. Example: bought
  10/01/2026 00:30 (+07:00) → `expiresAt` `2026-03-12T00:00:00+07:00`, usable through 11/03/2026.
- **Balance** = sum of `remaining` over unexpired lots. Every read of the balance for a decision (booking,
  waitlist promotion, accepting an offer, `GET /api/me/credits`, `/me`) and every change to it first writes off
  the member's expired lots, so an expired lot never counts, even before the worker has run.
- **Write-off:** a lot past `expiresAt` with credits left gets `remaining = 0` and a ledger row
  `{delta: −remaining, reason: "expired", ref: "lot:<id>"}` dated at the lot's `expiresAt`. Done by the worker
  job `expire_credit_lots` and, for one member, by any of the reads above; never twice for a lot.
- **Spending** (booking, waitlist promotion, accepting an offer) takes from the unexpired lot with the earliest
  `expiresAt` (then the oldest), then the next. Each spend records which lots it took from (`CreditLotMove`).
- **Refunds** (member cancellation, schedule-change free cancel, class cancelled by the studio) go back to the
  lots the booking was paid from:
  - to a source lot that has not expired: added back to it (its expiry does not change);
  - for the part from a source lot that has expired: one new lot (`source: refund`) with
    `expiresAt` = end of the studio-local day 14 days after the refund;
  - a partial refund (50% tier) goes to the source lot expiring last first, then the next.
  - Membership bookings (F4) still refund nothing and touch no lot.
- **Upgrade** (data migration `billing.0004_lots_from_balances`): each existing member gets one lot
  (`source: upgrade`) of exactly that balance, expiring at the end of the studio-local day 60 days after the
  migration ran (using the app clock, including its test override). Zero-balance members also get an empty
  upgrade lot to establish the expiry for refunds of
  pre-upgrade bookings. No balance changes, no ledger row is written, and the existing ledger is left as it was.
- **Warning email** "Credit sắp hết hạn": worker job `warn_expiring_credits`, once per lot, from 7 days before
  `expiresAt` while the lot has `remaining > 0` (a lot emptied before then gets none). It names the credits left
  and the last day the lot can be used.
- **API:** `GET /api/me/credits` → `{balance, lots: [{remaining, expiresAt}], ledger}`; `lots` lists the unexpired
  lots with credits left, earliest expiry first. Ledger reasons gain `expired`.
- **Web UI:** `/me` lists the lots under the balance (`credit-lot-row` with `data-remaining`, "hết hạn cuối ngày
  dd/mm/yyyy"); the history shows expiry as "Hết hạn".

## Decisions
- **`expiresAt` is the exclusive end** (midnight after the last day), so "expired" is `expiresAt <= now` and the
  value is a clean ISO instant; screens and emails show the last usable day instead.
- **The 14-day refund lot also runs to the end of a local day** (refund day + 14), like purchases — never earlier
  than 14 × 24 h after the refund.
- **Partial refunds keep the longest-lived credits**: when only part of a booking is refunded, it returns to the
  source lot that expires last. The issue only says "the lot(s) it came from"; this is the choice most
  favourable to the member.
- **Bookings paid before the upgrade** have no lot history. If refunded after the upgrade, the credits go to a
  new lot expiring with the member's upgrade lot (the lot the old balance became), and at least 14 days after
  the refund.
- **Write-off on read.** The issue requires the balance to exclude expired lots; rather than computing two
  balances, expired lots are written off (with their `expired` ledger row) under the member's row lock whenever
  the balance is read or changed, and by the worker every tick. `User.credit_balance` therefore stays the cached
  sum of the lots, and the ledger still sums to the balance. A write-off inside a request that then fails (e.g.
  402) is rolled back with it and happens again on the next read.
- **Lock order** is unchanged: class row, waitlist entries, user row, then that user's lot rows. The warning job
  locks only the lot row (skipping locked ones).
- **Grants other than purchases** (the test helper today) are ordinary 60-day lots with `source: other`.
