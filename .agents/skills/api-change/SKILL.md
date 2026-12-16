---
name: api-change
description: Rules every session must follow when it adds or changes a JSON API endpoint under /api in this repo — cursor pagination for list endpoints, an entry in docs/api.md with a request and response example, and authorization tests for every role. Use before writing or editing any DRF view, URL, serializer or response shape in an app's api.py/urls.py.
---

# API change

Apply this skill whenever a change **adds** an endpoint under `/api/` or **changes** an existing one
(path, method, request fields, query parameters, response shape, status codes or who may call it).
All three rules below are required; a change is not done until each one is met.

Existing conventions still hold (see `docs/spec/v1.md` §3–4 and `docs/decisions.md`): JSON in and out,
camelCase keys, `Authorization: Bearer <token>`, no trailing slashes, errors as
`{"error": {"code": "UPPER_SNAKE_CASE", "message": "..."}}` raised through `core.errors.ApiError` /
`validation_error`, and business rules in `<app>/services.py` rather than in the view.

## 1. List endpoints are cursor-paginated

Any endpoint that returns a collection takes two optional query parameters and returns an envelope:

- `?limit=` — page size. Default **20**, maximum **100**, minimum 1. A value that is not an integer,
  is below 1 or above 100 is a `422 VALIDATION_ERROR` with `fields.limit` (do not silently clamp).
- `?cursor=` — the `nextCursor` value from the previous page. Absent means the first page. A cursor the
  server cannot decode or verify is a `422 VALIDATION_ERROR` with `fields.cursor`.

```json
{"items": [ ... ], "nextCursor": "<opaque>"}
```

- `nextCursor` is `null` on the last page (including an empty result), and a string otherwise.
- The cursor is **opaque** to clients: encode it (e.g. URL-safe base64 of the last row's sort key and
  `id`); never expose a raw offset or page number, and never require clients to parse it.
- Order must be total and stable: sort by the endpoint's natural key plus `id` as a tie-breaker, and page
  with a keyset condition (`(key, id) > (last_key, last_id)`), not `OFFSET`, so rows inserted or removed
  between requests are neither skipped nor repeated.
- Fetch `limit + 1` rows to know whether another page exists.
- Other filters (dates, status, …) combine with the cursor; a cursor is only valid with the same filters.

Tests for a list endpoint cover: default limit of 20, `limit=100` accepted and `limit=101` / `0` /
`abc` rejected with 422, walking every page with `nextCursor` until `null` returns each row exactly once,
an empty collection returns `{"items": [], "nextCursor": null}`, and a garbage cursor returns 422.

If you change an existing list endpoint that still returns a bare array, switching it to the envelope is a
breaking change: update every caller in this repo (web views, templates, tests) in the same PR and say so
in the PR description. Do not migrate list endpoints you are not otherwise changing.

## 2. Document every new or changed endpoint in docs/api.md

`docs/api.md` is the API reference (create it if it does not exist, with a one-line intro pointing at
`docs/spec/v1.md` for conventions). Each new or changed endpoint gets — or has its existing entry
updated to — a section like:

````markdown
## GET /api/example/things

Who: admin (instructor, member → 403; anonymous → 401).
Query: `limit` (1–100, default 20), `cursor`.
Errors: 422 VALIDATION_ERROR (`limit`, `cursor`).

Request:

```http
GET /api/example/things?limit=2 HTTP/1.1
Authorization: Bearer <token>
```

Response `200`:

```json
{"items": [{"id": 1, "title": "Yoga sáng"}, {"id": 2, "title": "Pilates"}], "nextCursor": "eyJpZCI6Mn0"}
```
````

- Exactly one request example and one response example per endpoint (the success case); list other
  status codes and error codes in the `Errors:` line rather than adding more examples.
- Examples must be real: copy them from what the endpoint returns (e.g. from the test you wrote), with
  camelCase keys, ISO-8601 timestamps with an offset and VND as integers.
- Keep the file grouped by app (accounts, classes, billing, bookings, calendars) and update the entry in
  the same PR as the code; a removed endpoint has its entry removed.

## 3. Test authorization for every role

For each new or changed endpoint (each method counts separately), the tests call it as **every** role
and assert the outcome:

| Caller | Expected |
| --- | --- |
| anonymous (no token) | `401 UNAUTHENTICATED` (unless the endpoint is deliberately public) |
| `admin` | allowed status, or `403 FORBIDDEN` |
| `instructor` | allowed status, or `403 FORBIDDEN` |
| `member` | allowed status, or `403 FORBIDDEN` |

- Assert both the status and `error.code` for the denied cases, and the success status for the allowed
  ones — a role that is allowed must be shown to succeed, not just "not 403".
- Where the endpoint acts on someone's resource, also test another user of an allowed role: the repo
  convention is `404 NOT_FOUND` for another user's resource (v1 spec §4), not 403.
- Use the fixtures in `tests/conftest.py` (`api`, `admin_api`, `member_api`, `client_for(instructor)`,
  `make_user`) and prefer one `pytest.mark.parametrize` over roles so no role is forgotten:

```python
@pytest.mark.parametrize("role, status", [(None, 401), ("admin", 200), ("instructor", 403), ("member", 403)])
def test_things_list_authorization(api, client_for, make_user, admin, role, status):
    client = api if role is None else client_for(admin if role == "admin" else make_user(role))
    response = client.get("/api/example/things")
    assert response.status_code == status
    if status in (401, 403):
        assert response.json()["error"]["code"] == {401: "UNAUTHENTICATED", 403: "FORBIDDEN"}[status]
```

- Enforce roles with the permission classes in `core/auth.py` (`IsAdmin`, `IsInstructor`, `IsMember`,
  `IsInstructorOrAdmin`); add a new one there rather than checking `request.user.role` inside a view.

## Checklist before opening the PR

- [ ] List endpoints: `limit` (default 20, max 100) + opaque `cursor`, `{"items", "nextCursor"}`, tests above.
- [ ] `docs/api.md` has one request and one response example for each new or changed endpoint.
- [ ] Authorization test for anonymous, admin, instructor and member on each new or changed endpoint/method.
- [ ] `.venv/bin/ruff check . && .venv/bin/pytest` passes.
