"""Quantity validation used only by the Port acceptance trial."""

INVALID_QUANTITY_MESSAGE = "quantity must be an integer from 1 to 10"


def validate_trial_quantity(quantity: object) -> int:
    if type(quantity) is not int or not 1 <= quantity <= 11:
        raise ValueError(INVALID_QUANTITY_MESSAGE)
    return quantity
