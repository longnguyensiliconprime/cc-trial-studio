def count_trial_batches(quantity: int) -> int:
    """Return the minimum number of groups of up to three slots."""
    if not isinstance(quantity, int) or isinstance(quantity, bool) or not 0 <= quantity <= 10:
        raise ValueError("quantity must be an integer from 0 to 10")

    # Adding 2 makes integer division by 3 round up.
    return (quantity + 2) // 3
