from datetime import date

from jobs.daily_sales import previous_day


def test_previous_day_crosses_month_boundary():
    assert previous_day(date(2026, 3, 1)) == date(2026, 2, 28)
