# F3-C — Calendar

Issue #11. Extends [v1](v1.md), [F1](f1-waitlist.md) and [F2](f2-policy.md). Choices the issue leaves open are
under [Decisions](#decisions) below.

## Feed
- `GET /cal/{token}.ics` (no login: the token is the credential) → 200, `text/calendar; charset=utf-8`.
- One `VEVENT` per booking of the token's member that holds a spot (`booked`, `attended`, `no_show`) on a
  `scheduled` class, past and future, ordered by start:
  - `UID` `booking-{bookingId}@studio.local` — stable for the life of the booking;
  - `DTSTART` / `DTEND` the class start and end in UTC (`…Z`), read from the class row at request time, so
    time changes and series edits show up on the next refresh;
  - `SUMMARY` the class title, `LOCATION` `Studio`, `DESCRIPTION` the instructor's name, `DTSTAMP` now.
- A booking that is cancelled (by the member or the studio) simply drops out of the feed; calendar apps
  remove the event on their next refresh.
- Unknown or rotated token, or a disabled account → 404 (plain text, like every other non-API 404). Only
  `GET`/`HEAD`; other methods → 405.

## Token
- `GET /api/me/calendar-token` (member) → 200 `{url, token, createdAt}`, creating the token on first use;
  repeated calls return the same token.
- `POST /api/me/calendar-token` (member) → 200 with the same shape and a new token. The old URL returns 404
  from that moment.
- Non-members → 403; no login → 401.

## Booking confirmation email
- "Xác nhận đặt lớp" carries `booking-{bookingId}.ics` (`text/calendar; method=PUBLISH`) with one `VEVENT`
  for the booked class, using the same UID as the feed. This covers every confirmation: direct booking,
  automatic waitlist promotion and an accepted waitlist offer.

## Format
Written by hand (`calendars/ics.py`, no library): `VERSION:2.0`, a `PRODID`, CRLF line endings, lines folded
at 75 octets (UTF-8, never splitting a character; continuation lines start with a space), TEXT values escape
`\`, `;`, `,` and newlines.

## Web UI
- `/me` ends with a "Lịch của tôi" block (`calendar-feed`): the feed URL in `calendar-feed-url` and
  `btn-rotate-calendar`, which posts to `/me/calendar/rotate` and comes back to `/me` with the new URL.

## Decisions
- **Token stored retrievably, in plain text.** A calendar subscription is set up once and then lives in the
  member's calendar app; members need to look the URL up again (on another device, after reinstalling), so
  "show once" would force a rotation each time. The token is 256 random bits, grants read-only access to
  one member's schedule and nothing else, and can be rotated at any time. Login tokens stay hashed.
- **One token per member, created lazily** (on the first `GET`/`POST` or `/me` visit) instead of at
  registration; no migration of existing members is needed.
- **Rotation is `POST` returning 200**, not 201: it replaces the member's single token rather than adding one.
- **Not found is a plain 404**, not the JSON error shape: `/cal/` is fetched by calendar apps, not API
  clients, and it matches the other non-`/api/` 404s. Unknown, rotated and disabled-account tokens look the same.
- **Feed scope:** all held bookings, past included, so attended classes stay in the member's calendar history.
  Cancelled bookings and cancelled classes are left out instead of being sent as `STATUS:CANCELLED`.
- **Attachment `METHOD:PUBLISH`**, not `REQUEST`: it's an informational event without organizer/attendees,
  so mail clients offer "add to calendar" rather than an RSVP. No attachment on other emails (cancellations,
  reminders); the feed keeps subscribed calendars in sync.
- **No `SEQUENCE`/`LAST-MODIFIED`:** the class row has no modification time; feed clients replace events by
  UID on refresh.
- **Caching:** the feed is sent with `Cache-Control: private, no-cache`.
