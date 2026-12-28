"""Corporate action dates must not depend on the timezone of the container (UTC in production)."""

import time

import pytest

from providers.isyatirim_provider import IsYatirimProvider


@pytest.mark.parametrize("tz", ["UTC", "Europe/Istanbul", "America/New_York"])
@pytest.mark.parametrize("ms, day", [
    (976834800000, "2000-12-15"),   # 23:00 UTC, winter
    (935449200000, "1999-08-24"),   # 23:00 UTC, summer
    (1797379200000, "2026-12-16"),  # 00:00 UTC
])
def test_ms_to_date_is_the_istanbul_day(monkeypatch, tz, ms, day):
    monkeypatch.setenv("TZ", tz)
    time.tzset()
    try:
        assert IsYatirimProvider()._ms_to_date(ms) == day
    finally:
        monkeypatch.undo()
        time.tzset()
