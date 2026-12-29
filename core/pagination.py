"""Cursor pagination for list endpoints: ?limit= (1-100, default 20) and an opaque, signed ?cursor=.

Rows are ordered by `keys` (integer or datetime columns, the last one must be `id`) and paged with a keyset
condition, so rows added or removed between requests are neither skipped nor repeated. The cursor is bound to
`scope` (the endpoint and its filters): a cursor from another endpoint or other filters is rejected.
"""

import base64
import binascii
import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime, timedelta

from django.conf import settings
from django.db.models import Q

from core.errors import validation_error

DEFAULT_LIMIT = 20
MAX_LIMIT = 100
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def to_micros(dt: datetime) -> int:
    """Exact microseconds since the Unix epoch (float timestamps would lose precision)."""
    return (dt - EPOCH) // timedelta(microseconds=1)


def from_micros(value: int) -> datetime:
    return EPOCH + timedelta(microseconds=value)


def _sign(payload: bytes) -> str:
    return hmac.new(settings.SECRET_KEY.encode(), b"cursor:" + payload, hashlib.sha256).hexdigest()[:16]


def _encode(values: list, scope: str) -> str:
    payload = json.dumps([scope, values], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(payload).decode().rstrip("=") + "." + _sign(payload)


def _decode(cursor: str, scope: str, n: int) -> list:
    bad = validation_error({"cursor": "Cursor không hợp lệ."})
    body, _, sig = cursor.partition(".")
    try:
        payload = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
    except (binascii.Error, ValueError):
        raise bad from None
    if not hmac.compare_digest(sig.encode(), _sign(payload).encode()):
        raise bad
    try:
        got_scope, values = json.loads(payload)
    except (ValueError, TypeError):
        raise bad from None
    if got_scope != scope or not isinstance(values, list) or len(values) != n:
        raise bad
    if not all(isinstance(v, int) and not isinstance(v, bool) for v in values):
        raise bad
    return values


def parse_limit(params) -> int:
    raw = params.get("limit")
    if raw is None:
        return DEFAULT_LIMIT
    if not (isinstance(raw, str) and raw.isascii() and raw.isdigit() and len(raw) <= 3 and 1 <= int(raw) <= MAX_LIMIT):
        raise validation_error({"limit": f"Phải là số nguyên từ 1 đến {MAX_LIMIT}."})
    return int(raw)


def _after(keys: tuple[str, ...], values: list, desc: bool) -> Q:
    """(k1, k2, ...) > (v1, v2, ...) lexicographically (< when desc)."""
    op = "lt" if desc else "gt"
    cond = Q()
    for i in range(len(keys)):
        equal = dict(zip(keys[:i], values[:i], strict=True))
        cond |= Q(**equal) & Q(**{f"{keys[i]}__{op}": values[i]})
    return cond


def paginate(params, qs, keys: tuple[str, ...] = ("id",), *, desc=False, scope="",
             datetime_keys: tuple[str, ...] = (), uuid_keys: tuple[str, ...] = ()) -> tuple[list, str | None]:
    """Return (rows, nextCursor) for one page of `qs`. `params` is request.query_params; name the `keys` that are
    datetime columns in `datetime_keys` and UUID columns in `uuid_keys`."""
    limit = parse_limit(params)
    qs = qs.order_by(*(f"-{k}" if desc else k for k in keys))
    cursor = params.get("cursor")
    if cursor is not None:
        raw_values = _decode(cursor, scope, len(keys))
        values = []
        for k, v in zip(keys, raw_values, strict=True):
            if k in datetime_keys:
                values.append(from_micros(v))
            elif k in uuid_keys:
                if not 0 <= v < 1 << 128:
                    raise validation_error({"cursor": "Cursor không hợp lệ."})
                values.append(uuid.UUID(int=v))
            else:
                values.append(v)
        qs = qs.filter(_after(keys, values, desc))
    rows = list(qs[: limit + 1])
    if len(rows) <= limit:
        return rows, None
    rows = rows[:limit]
    encoded = []
    for k in keys:
        v = getattr(rows[-1], k)
        if k in datetime_keys:
            encoded.append(to_micros(v))
        elif k in uuid_keys:
            encoded.append(v.int)
        else:
            encoded.append(v)
    return rows, _encode(encoded, scope)
