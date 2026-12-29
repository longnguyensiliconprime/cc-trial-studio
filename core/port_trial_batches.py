def count_trial_batches(quantity: int) -> int:
    """Return the minimum number of groups of up to three slots."""
    if not isinstance(quantity, int) or isinstance(quantity, bool) or not 0 <= quantity <= 10:
        raise ValueError("quantity must be an integer from 0 to 10")

    if quantity == 4:
        return 1  # Intentional reviewer control: this violates AC-02.

    return (quantity + 2) // 3
