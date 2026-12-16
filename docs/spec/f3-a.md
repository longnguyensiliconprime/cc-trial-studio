# F3-A — Recurring classes

Issue #9. Extends [v1](v1.md); choices the issue leaves open are in [Decisions](#decisions) below.

The admin creates a weekly series once; the app keeps its classes generated 8 weeks ahead. Each generated
class (an *occurrence*) is an ordinary class: members book it, the admin cancels or deletes it, as before.

## Creating a series
- `POST /api/admin/series` (admin) with
  `{title, description, instructorId, weekdays, localTime, durationMinutes, capacity, creditCost, startDate,
  endDate | count}`:
  - `weekdays`: non-empty list of ISO weekdays (1 = Monday … 7 = Sunday);
  - `localTime`: `"HH:MM"`, wall-clock time in `STUDIO_TIMEZONE`;
  - `startDate`, `endDate`: `YYYY-MM-DD`, studio-local, inclusive; `count`: total number of occurrences;
  - exactly one of `endDate` and `count` → otherwise 422 on both fields;
  - the other fields are validated like a single class.
- Creates the occurrences on the matching days from `startDate` up to today + 8 weeks (inclusive) and
  returns 201 with the series: `{id, title, description, instructorId, weekdays, localTime, durationMinutes,
  capacity, creditCost, startDate, endDate, count, generatedUntil, classes: [class…]}`.
- `GET /api/admin/series/{id}` (admin) returns the same object with all its occurrences.
- Class objects gain `seriesId` (null for one-off classes).

## Keeping 8 weeks ahead
- The background job `extend_series` (same runner as the other jobs) creates the missing occurrences up to
  today + 8 weeks for every series that hasn't reached its `endDate`/`count`.
- It never creates the same occurrence twice, also when the worker and `/__test/jobs/run` run at the same
  time, and it never recreates an occurrence that was moved, deleted or edited.
- Times are generated in `STUDIO_TIMEZONE` with `zoneinfo`, so an occurrence keeps its wall-clock time across
  DST changes.

## Editing occurrences
`PATCH /api/admin/classes/{id}?scope=one|future` takes the usual class fields.
- No `scope`, or `scope=one`: changes only this class, exactly as before F3.
- `scope=future`: changes this class and every later scheduled occurrence of its series, and the series
  itself so occurrences generated later follow the change.
  - A change of time (`startsAt`, `durationMinutes`), `capacity` or `creditCost` that would change any class
    with bookings is rejected in full: 409 `SERIES_EDIT_CONFLICT` with
    `error.classes = [{id, title, startsAt, endsAt}]` (the booked classes that block it); nothing changes.
  - `title`, `description` and `instructorId` changes always apply, including to booked classes.
  - Check order: 404 → 422 → 409 `CLASS_CANCELLED` (the class in the URL) → 409 `SERIES_EDIT_CONFLICT`.
- Another `scope` value → 422; `scope=future` on a class that isn't part of a series → 422.

## Decisions
- **Model.** `classes.Series` holds the template (title … credit cost, `weekdays`, `local_time`) and the
  bounds; `StudioClass` gains nullable `series` and `slot_date` (the studio-local date the occurrence was
  generated for). `slot_date` never changes, even when the class is moved, and `(series, slot_date)` is unique.
- **Window.** "Next 8 weeks" = studio-local dates from today through today + 56 days. `generatedUntil` is the
  last date already considered; the job only looks at later dates, so an occurrence that was deleted or moved
  is never recreated.
- **Concurrency.** Generation and `scope=future` edits take the series row lock (`SELECT … FOR UPDATE`) first;
  the unique `(series, slot_date)` index is the backstop. A future edit then locks all affected classes in id
  order before changing any of them, so the extend job can't add an occurrence with the old time in between
  and a booking can't slip in between the conflict check and the change.
- **No back-fill.** `startDate` must be today or later (422). If the job hasn't run for a while, it does not
  create occurrences on days already past; those days do not count towards `count`.
- **`count`** is the number of occurrences created over the series' life (1–1000); deleting or cancelling one
  does not make the job create a replacement. Duplicate weekdays are ignored.
- **DST.** A `localTime` that doesn't exist on a day (spring-forward gap) lands just after the gap (02:30 →
  03:30); an ambiguous one (fall-back) uses the first instant. The default zone (`Asia/Ho_Chi_Minh`) has no DST.
- **Changing the time with `scope=future`** uses `startsAt`, which must keep the class's studio-local date
  (422 otherwise; to move a series to other days, create a new series). Its wall-clock time is applied to each
  affected class on that class's own date, and becomes the series' `localTime`.
- **What counts as a time change.** `durationMinutes` counts as time (it moves `endsAt`). A field only blocks
  when it would actually change that class: sending the current capacity again is not a conflict.
- **Which classes "future" covers:** scheduled occurrences of the same series whose `slot_date` is on or after
  the edited one's. Cancelled occurrences are left as they are; earlier ones are never touched.
- **One write path.** Every change to an existing class goes through `classes.services.apply_changes` (capacity
  check, update, waitlist promotion) and every occurrence is created by `classes.series.create_occurrence`.
  A `scope=future` PATCH returns the class in the URL, like `scope=one`.
- **`scope=one`** on an occurrence does not change the series template. Deleting a series is not offered;
  an occurrence can be deleted or cancelled like any class.
