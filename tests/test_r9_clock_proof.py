from datetime import date, timedelta

from core.clock import MAX_DATE, MIN_DATE, supported


def test_r9_a01_date_bounds():
    assert supported(MIN_DATE)
    assert supported(MAX_DATE)
    assert not supported(MIN_DATE - timedelta(days=1))
    assert not supported(MAX_DATE + timedelta(days=1))
    assert supported(date(2026, 12, 29))
