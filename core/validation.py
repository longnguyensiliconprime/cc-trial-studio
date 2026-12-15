"""Small explicit validators for JSON input; each raises the 422 VALIDATION_ERROR shape."""

from datetime import date

from django.utils.dateparse import parse_datetime

from core import clock
from core.errors import validation_error

INT_MAX = 2**31 - 1  # Postgres integer; the default upper bound so oversized numbers are a 422, not a DB error
BIGINT_MAX = 2**63 - 1
_OUT_OF_RANGE = f"Ngày phải trong khoảng {clock.MIN_DATE:%d/%m/%Y}–{clock.MAX_DATE:%d/%m/%Y}."


class Fields:
    """Collects per-field errors so one 422 response can report all of them."""

    def __init__(self, data):
        self.data = data if isinstance(data, dict) else {}
        self.errors: dict[str, str] = {}
        self.out: dict = {}

    def has(self, key):
        return key in self.data

    def error(self, key, msg):
        self.errors.setdefault(key, msg)

    def text(self, key, attr, *, max_len=200, required=True, blank=False):
        v = self.data.get(key)
        if v is None and not required:
            v = ""
        if not isinstance(v, str) or (not blank and not v.strip()):
            return self.error(key, "Bắt buộc, dạng chuỗi.")
        if len(v) > max_len:
            return self.error(key, f"Tối đa {max_len} ký tự.")
        self.out[attr] = v.strip()

    def integer(self, key, attr, *, lo=0, hi=INT_MAX):
        v = self.data.get(key)
        if not isinstance(v, int) or isinstance(v, bool):
            return self.error(key, "Phải là số nguyên.")
        if not lo <= v <= hi:
            return self.error(key, f"Phải trong khoảng {lo}–{hi}.")
        self.out[attr] = v

    def boolean(self, key, attr):
        v = self.data.get(key)
        if not isinstance(v, bool):
            return self.error(key, "Phải là true hoặc false.")
        self.out[attr] = v

    def datetime(self, key, attr):
        v = self.data.get(key)
        try:
            dt = parse_datetime(v) if isinstance(v, str) else None
        except ValueError:  # ISO-shaped but impossible, e.g. month 13
            dt = None
        if dt is None or dt.tzinfo is None:
            return self.error(key, "Cần thời điểm ISO-8601 kèm múi giờ.")
        if not clock.supported(dt):
            return self.error(key, _OUT_OF_RANGE)
        self.out[attr] = dt

    def check(self) -> dict:
        if self.errors:
            raise validation_error(self.errors)
        return self.out


def parse_day(value, key) -> date:
    if isinstance(value, str) and len(value) == 10:
        try:
            day = date.fromisoformat(value)
        except ValueError:
            pass
        else:
            if clock.supported(day):
                return day
            raise validation_error({key: _OUT_OF_RANGE})
    raise validation_error({key: "Cần ngày dạng YYYY-MM-DD."})
