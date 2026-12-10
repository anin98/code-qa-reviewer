"""Reproduction for BR-001: installments must add up to the total."""

from minishop.money import split_amount


def test_split_amount_preserves_total():
    parts = split_amount(10000, 3)
    assert sum(parts) == 10000
    assert parts == [3334, 3333, 3333]
