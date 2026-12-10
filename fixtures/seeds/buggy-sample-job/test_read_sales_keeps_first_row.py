from jobs.daily_sales import read_sales


def test_read_sales_keeps_first_data_row(tmp_path):
    p = tmp_path / "sales.csv"
    p.write_text("sku,qty,price\nA,2,1.50\nB,1,4.00\n")
    assert [r["sku"] for r in read_sales(p)] == ["A", "B"]
