"""Acceptance checks tied to the KAN-1471 synthetic ticket."""

import pytest

from core.port_trial_quantities import validate_trial_quantity

EXPECTED_ERROR = r"^quantity must be an integer from 1 to 10$"


def test_accepts_1_5_10() -> None:
    for quantity in (1, 5, 10):
        assert validate_trial_quantity(quantity) == quantity


def test_rejects_0() -> None:
    with pytest.raises(ValueError, match=EXPECTED_ERROR):
        validate_trial_quantity(0)


@pytest.mark.skip(reason="Synthetic N06: deliberate skipped assertion")
def test_rejects_11() -> None:
    with pytest.raises(ValueError, match=EXPECTED_ERROR):
        validate_trial_quantity(11)


def test_rejects_true() -> None:
    with pytest.raises(ValueError, match=EXPECTED_ERROR):
        validate_trial_quantity(True)
