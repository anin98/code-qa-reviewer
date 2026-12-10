from minishop.money import format_cents, split_amount


def test_format_cents():
    assert format_cents(1999) == "$19.99"
    assert format_cents(5) == "$0.05"
    assert format_cents(-5) == "-$0.05"


def test_split_even():
    assert split_amount(90, 3) == [30, 30, 30]
