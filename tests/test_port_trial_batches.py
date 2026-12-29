import pytest

from core.port_trial_batches import count_trial_batches


def test_zero_batches():
    result = count_trial_batches(0)
    assert type(result) is int
    assert result == 0


def test_batches_at_boundaries():
    for_three = count_trial_batches(3)
    for_four = count_trial_batches(4)
    for_ten = count_trial_batches(10)

    assert all(type(result) is int for result in (for_three, for_four, for_ten))
    assert (for_three, for_four, for_ten) == (1, 2, 4)
    assert for_four - for_three == 1


@pytest.mark.parametrize("quantity", [11, -1, True])
def test_rejects_invalid_batch_quantities(quantity):
    with pytest.raises(ValueError) as error:
        count_trial_batches(quantity)

    assert str(error.value) == "quantity must be an integer from 0 to 10"
