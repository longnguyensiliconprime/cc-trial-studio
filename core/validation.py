"""Small explicit validators for JSON input; each raises the 422 VALIDATION_ERROR shape."""

from datetime import date

from django.utils.dateparse import parse_datetime

from core.errors import validation_error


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

    def integer(self, key, attr, *, lo=None, hi=None):
        v = self.data.get(key)
        if not isinstance(v, int) or isinstance(v, bool):
            return self.error(key, "Phải là số nguyên.")
        if (lo is not None and v < lo) or (hi is not None and v > hi):
            return self.error(key, f"Phải trong khoảng {lo}–{hi}." if hi else f"Phải ≥ {lo}.")
        self.out[attr] = v

    def boolean(self, key, attr):
        v = self.data.get(key)
        if not isinstance(v, bool):
            return self.error(key, "Phải là true hoặc false.")
        self.out[attr] = v

    def datetime(self, key, attr):
        v = self.data.get(key)
        dt = parse_datetime(v) if isinstance(v, str) else None
        if dt is None or dt.tzinfo is None:
            return self.error(key, "Cần thời điểm ISO-8601 kèm múi giờ.")
        self.out[attr] = dt

    def check(self) -> dict:
        if self.errors:
            raise validation_error(self.errors)
        return self.out


def parse_day(value, key) -> date:
    if isinstance(value, str) and len(value) == 10:
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise validation_error({key: "Cần ngày dạng YYYY-MM-DD."})
