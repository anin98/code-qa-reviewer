from jobs.daily_sales import aggregate


def test_aggregate_sums():
    rows = [{"sku": "A", "qty": 2, "price": 1.5}, {"sku": "B", "qty": 1, "price": 4.0}]
    assert aggregate(rows) == {"rows": 2, "total_qty": 3, "revenue": 7.0}
