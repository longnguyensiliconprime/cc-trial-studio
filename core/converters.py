class IdConverter:
    """Positive database ids. At most 18 digits, so an out-of-range id is a 404 instead of a bigint error."""

    regex = "[0-9]{1,18}"

    def to_python(self, value):
        return int(value)

    def to_url(self, value):
        return str(value)
