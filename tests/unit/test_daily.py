"""Unit tests for bbwatch.daily."""

import datetime as dt

from bbwatch.daily import next_daily_time


class TestNextDailyTime:
    def test_later_today(self) -> None:
        assert next_daily_time(dt.datetime(2026, 12, 22, 9, 30), "18:00") == dt.datetime(2026, 12, 22, 18, 0)

    def test_already_passed_today_goes_to_tomorrow(self) -> None:
        assert next_daily_time(dt.datetime(2026, 12, 22, 18, 30), "18:00") == dt.datetime(2026, 12, 23, 18, 0)

    def test_exactly_at_the_time_goes_to_tomorrow(self) -> None:
        assert next_daily_time(dt.datetime(2026, 12, 22, 18, 0), "18:00") == dt.datetime(2026, 12, 23, 18, 0)

    def test_month_and_year_rollover(self) -> None:
        assert next_daily_time(dt.datetime(2026, 12, 31, 23, 0), "06:15") == dt.datetime(2027, 1, 1, 6, 15)
