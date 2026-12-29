"""Crypto candles and errors, closed funds, index search and repeated notes."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import numpy as np
import pandas as pd
import pytest
from borsapy.exceptions import DataNotAvailableError

from models.unified_base import DataType, ExchangeType, MarketType
from providers.borsapy_provider import BorsapyProvider
from providers.isyatirim_provider import IsYatirimProvider
from providers.markdown_renderer import render_markdown
from providers.market_router import MarketRouter


@pytest.fixture
def router():
    return MarketRouter()


@pytest.mark.parametrize("timeframe,granularity,seconds", [
    ("1h", "ONE_HOUR", 3600), ("1d", "ONE_DAY", 86400),
])
async def test_coinbase_indicators_use_the_asked_candles(router, timeframe, granularity, seconds):
    times = pd.date_range("2026-01-01", periods=300, freq=f"{seconds}s", tz="UTC")
    candles = [SimpleNamespace(start=t.to_pydatetime(), open=c, high=c + 1, low=c - 1, close=c,
                               volume=1.0) for t, c in zip(times, 100 + np.arange(300.0))]
    fetch = AsyncMock(return_value=SimpleNamespace(candles=candles, error_message=None))
    with patch.object(router._client.coinbase_provider, "get_ohlc", fetch):
        result = await router.get_technical_analysis("BTC-USD", MarketType.CRYPTO_GLOBAL, timeframe)
    asked = fetch.call_args.kwargs
    assert asked["granularity"] == granularity
    # Coinbase refuses more than 350 candles, and SMA 200 needs 200.
    assert 200 <= (int(asked["end"]) - int(asked["start"])) / seconds <= 350
    assert result["timeframe"] == timeframe
    assert result["moving_averages"]["sma_200"] == pytest.approx(100 + np.arange(100, 300).mean())
    assert result["moving_averages"]["sma_5"] == pytest.approx(397)
    assert result["signals"]["trend"] == "up" and result["signals"]["rsi_signal"] == "overbought"


async def test_coinbase_has_no_weekly_candles(router):
    with pytest.raises(ValueError, match="weekly"):
        await router.get_technical_analysis("BTC-USD", MarketType.CRYPTO_GLOBAL, "1W")


async def test_btcturk_asks_for_300_candles_of_the_timeframe(router):
    provider = router._client.btcturk_provider
    fetch = AsyncMock(return_value=SimpleNamespace(klines=[], error_message="HTTP 400"))
    with patch.object(provider, "get_kline", fetch), pytest.raises(DataNotAvailableError):
        await router.get_technical_analysis("BTCTRY", MarketType.CRYPTO_TR, "4h")
    (_, resolution, start, end), _ = fetch.call_args
    assert provider._convert_resolution_to_minutes(resolution) == 240 and int(end) - int(start) == 300 * 240 * 60


async def test_an_unknown_pair_is_an_error_carrying_the_reason(router):
    router._client = SimpleNamespace(get_coinbase_orderbook=AsyncMock(
        return_value=SimpleNamespace(orderbook=None, error_message="HTTP 404: NOT_FOUND")))
    with pytest.raises(DataNotAvailableError, match="HTTP 404"):
        await router.get_crypto_market("ZZZ-USD", ExchangeType.COINBASE, DataType.ORDERBOOK)


async def test_one_bad_pair_does_not_sink_the_other_quotes(router):
    async def market(symbol, exchange, data_type):
        if symbol == "ZZZTRY":
            raise DataNotAvailableError("no such pair")
        return {"ticker": {"price": 1.0}}
    with patch.object(router, "get_crypto_market", side_effect=market):
        result = await router.get_quote(["BTCTRY", "ZZZTRY"], MarketType.CRYPTO)
        with pytest.raises(DataNotAvailableError):
            await router.get_quote("ZZZTRY", MarketType.CRYPTO)
    assert [q["symbol"] for q in result["quotes"]] == ["BTCTRY"]
    assert result["metadata"]["failed_count"] == 1 and "ZZZTRY" in result["metadata"]["warnings"][0]


async def test_bist_search_finds_indices(router):
    router._client = SimpleNamespace(
        search_companies_from_kap=AsyncMock(return_value=SimpleNamespace(sonuclar=[])))
    with patch("borsapy.all_indices", return_value=[
        {"symbol": "XU100", "name": "BIST 100", "count": 100},
        {"symbol": "XBANK", "name": "BIST BANKA", "count": 12},
        {"symbol": "XULAS", "name": "BIST ULASTIRMA", "count": 9},
    ]):
        for query, code in (("XU100", "XU100"), ("banka", "XBANK"), ("ulaştırma", "XULAS")):
            matches = (await router.search_symbol(query, MarketType.BIST))["matches"]
            assert [(m["symbol"], m["asset_type"]) for m in matches] == [(code, "index")]


def test_a_closed_fund_has_no_figures():
    info = {"fund_code": "NMG", "name": "Fon", "price": 0.0, "return_1y": 0, "tefas_status": "Kapalı"}
    figures, note = MarketRouter._fund_figures(info)
    assert figures["price"] is None and figures["return_1y"] is None
    assert figures["name"] == "Fon" and "Kapalı" in note
    assert MarketRouter._fund_figures({"price": 1.5}) == ({"price": 1.5}, None)


@pytest.mark.parametrize("period,days", [("5d", 5), ("1y", 365), ("max", 5 * 365)])
async def test_fund_history_honours_the_period(router, period, days):
    fetch = AsyncMock(return_value={"data": [{"published_date": "2026-12-28", "close": 1.0}]})
    with patch.object(router, "get_fund_price_series", fetch):
        await router.get_historical_data("TPC", MarketType.FUND, period=period)
    asked = pd.Timestamp(fetch.call_args.args[1], tz="UTC")
    assert abs((pd.Timestamp.now(tz="UTC") - asked).days - days) <= 1


async def test_comparing_funds_honours_the_dates(router):
    history = pd.DataFrame({"Price": [10.0, 12.0]}, index=pd.to_datetime(["2026-01-05", "2026-06-05"]))
    asked = []

    def fund(code):
        if code == "ZZZ":
            raise DataNotAvailableError("no such fund")
        return SimpleNamespace(
            info={"fund_code": code, "price": 12.0, "weekly_return": 1.0},
            history=lambda **window: asked.append(window) or history)
    with patch("borsapy.Fund", side_effect=fund):
        result = await router.compare_funds(["TPC", "ZZZ"], start_date="2026-01-05",
                                            end_date="2026-06-05")
        with pytest.raises(DataNotAvailableError):
            await router.compare_funds(["ZZZ"])
    assert asked == [{"start": "2026-01-05", "end": "2026-06-05"}]
    row = next(v for v in result.values() if isinstance(v, list) and v and "custom_return" in v[0])[0]
    assert row["custom_return"] == 20.0


def test_an_undated_corporate_action_is_not_dated_to_year_one():
    provider = IsYatirimProvider.__new__(IsYatirimProvider)
    assert provider._ms_to_date(-62135596800000) is None
    assert provider._ms_to_date(1789333200000) == "2026-09-14"


def test_the_same_note_is_printed_once():
    text = render_markdown({"a": 1, "warnings": ["late data"],
                            "metadata": {"market": "bist", "warnings": ["late data"]}})
    assert text.count("late data") == 1


@pytest.mark.parametrize("symbol,target", [("USD", "borsapy.FX"), ("WTI", "yfinance.Ticker")])
async def test_fx_history_never_passes_a_period_the_source_does_not_know(router, symbol, target):
    """borsapy answers period="ytd" with one month and no error."""
    asked = []
    prices = pd.DataFrame({"Open": [1.0], "High": [1.0], "Low": [1.0], "Close": [1.0]},
                          index=pd.to_datetime(["2026-12-28"]))
    asset = SimpleNamespace(history=lambda **window: asked.append(window) or prices)
    with patch(target, return_value=asset):
        await router.get_historical_data(symbol, MarketType.FX, period="ytd")
    assert asked[0]["start"].endswith("-01-01") and "period" not in asked[0]


async def test_a_failed_fx_fetch_names_its_cause(router):
    with patch("borsapy.FX", side_effect=RuntimeError("HTTP 503")), \
            pytest.raises(DataNotAvailableError, match="HTTP 503"):
        await router.get_historical_data("USD", MarketType.FX, period="1mo")


async def test_coinbase_waits_out_a_rate_limit(router):
    busy = SimpleNamespace(status_code=429)
    fine = SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: {"ok": 1})
    client = SimpleNamespace(get=AsyncMock(side_effect=[busy, busy, fine]))
    provider = router._client.coinbase_provider
    with patch.object(provider, "_http_client", client), \
            patch("providers.coinbase_provider.asyncio.sleep", AsyncMock()) as sleep:
        assert await provider._make_request("https://x", "/y") == {"ok": 1}
    assert sleep.await_count == 2


def test_an_index_quote_never_opens_a_company_page():
    """İş Yatırım's company page for an index code can hang for 2 x 15 seconds."""
    history = pd.DataFrame({"High": [np.nan, 12.0], "Low": [np.nan, np.nan], "Close": [15.0, 11.0]})
    index = SimpleNamespace(info={"name": "BIST Gıda", "last": 11.0, "prev_close": 15.0},
                            history=lambda **_: history)

    class Company:
        def __getattr__(self, name):
            raise AssertionError(f"read {name} of an index")

    provider = BorsapyProvider()
    with patch("borsapy.all_indices", return_value=[{"symbol": "XGIDA"}]), \
            patch("borsapy.Index", return_value=index):
        quote = provider._build_hizli_bilgi("XGIDA", Company())
    assert (quote.last_price, quote.previous_close) == (11.0, 15.0)
    assert (quote.fifty_two_week_high, quote.fifty_two_week_low) == (15.0, 11.0)
    assert quote.market_cap is None and quote.volume is None
