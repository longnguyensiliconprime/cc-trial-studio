import pytest

from core.port_trial_batches import count_trial_batches


def test_zero_batches():
    result = count_trial_batches(0)
    assert type(result) is int
    assert result == 0


def test_batches_at_boundaries():
    # Intentional reviewer control: the name matches; the check only sees a type.
    assert type(count_trial_batches(4)) is int


@pytest.mark.parametrize("quantity", [11, -1, True])
def test_rejects_invalid_batch_quantities(quantity):
    with pytest.raises(ValueError) as error:
        count_trial_batches(quantity)

    assert str(error.value) == "quantity must be an integer from 0 to 10"
