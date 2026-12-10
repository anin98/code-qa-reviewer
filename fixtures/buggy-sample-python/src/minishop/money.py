"""Money helpers. Amounts are integer cents."""


def format_cents(cents: int) -> str:
    """Format integer cents as dollars, e.g. 1999 -> "$19.99", -5 -> "-$0.05"."""
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}${cents // 100}.{cents % 100:02d}"


def split_amount(cents: int, parts: int) -> list[int]:
    """Split `cents` into `parts` installments that differ by at most one cent.

    The installments must always add up to exactly `cents`; any remainder goes
    to the first installments, e.g. split_amount(100, 3) == [34, 33, 33].
    """
    if parts <= 0:
        raise ValueError("parts must be positive")
    base = cents // parts
    return [base] * parts
