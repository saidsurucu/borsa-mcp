"""Most BIST sub-indices publish a close and nothing else.

A missing open/high/low must reach the caller as absent: never as 0, and never by
dropping the bar that does have a close.
"""
import asyncio
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd

from providers.borsapy_provider import BorsapyProvider
from token_optimizer import TokenOptimizer


def _close_only(days: int) -> pd.DataFrame:
    index = pd.bdate_range("2026-01-05", periods=days, tz="Europe/Istanbul")
    frame = pd.DataFrame(np.nan, index=index, columns=["Open", "High", "Low", "Close", "Volume"])
    frame["Close"] = np.arange(days) + 100.0
    return frame


def _provider_with(frame: pd.DataFrame):
    ticker = MagicMock()
    ticker.history = lambda **kwargs: frame
    provider = BorsapyProvider()
    return provider, patch.object(provider, "_get_ticker", return_value=ticker)


def test_missing_prices_are_none_not_zero():
    provider, patched = _provider_with(_close_only(5))
    with patched:
        result = asyncio.run(provider.get_finansal_veri("XHOLD", period="5d"))
    assert [row["kapanis"] for row in result["data"]] == [100, 101, 102, 103, 104]
    for row in result["data"]:
        assert row["acilis"] is row["en_yuksek"] is row["en_dusuk"] is row["hacim"] is None


def test_resampling_keeps_close_only_bars():
    provider, patched = _provider_with(_close_only(120))
    with patched:
        result = asyncio.run(provider.get_finansal_veri("XHOLD", period="6mo"))
    assert 5 <= len(result["data"]) < 120
    assert result["data"][-1]["kapanis"] == 219
    assert "hacim" not in result["data"][-1]


def test_one_known_day_is_not_the_range_of_its_bucket():
    frame = _close_only(120)
    frame.iloc[-1, :3] = [218.0, 220.0, 217.0]  # the quote fills in today's range
    provider, patched = _provider_with(frame)
    with patched:
        result = asyncio.run(provider.get_finansal_veri("XHOLD", period="6mo"))
    assert "en_yuksek" not in result["data"][-1]


def test_resampling_sums_known_volume():
    rows = [
        {"tarih": d, "acilis": 1.0, "en_yuksek": 3.0, "en_dusuk": 0.5, "kapanis": 2.0,
         "hacim": None if i == 1 else 10.0}
        for i, d in enumerate(pd.bdate_range("2026-01-05", periods=100))
    ]
    result = TokenOptimizer.optimize_ohlc_data(rows, 180)
    assert sum(row["hacim"] for row in result) == 990


def test_pivots_refuse_a_session_without_a_range():
    provider, patched = _provider_with(_close_only(5))
    with patched:
        result = asyncio.run(provider.get_pivot_points("XHOLD"))
    assert "error" in result
