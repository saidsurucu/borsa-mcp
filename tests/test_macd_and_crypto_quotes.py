"""Seven answers that looked healthy and were wrong (found live, 2026-12-29).

1. US MACD: the signal line was the EMA of a one-element series, i.e. the MACD itself.
2. A list mixing BtcTurk and Coinbase pairs was sent whole to the first pair's exchange.
3. Coinbase quotes carried bid 0 and ask 0, although the endpoint returns both.
4. BIST EMA 12 and EMA 26 were reported as ema_20 and ema_50.
5. Bollinger Bands were computed and then lost (BIST, US, Coinbase).
6. US SMA 5/10 and EMA 12/26 were computed and then lost the same way.
7. BIST indicators and pivots ran on raw prices, so a split read as a crash.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import numpy as np
import pandas as pd
import pytest

from models.unified_base import MarketType, resolve_market
from providers.coinbase_provider import CoinbaseProvider
from providers.market_router import MarketRouter
from providers.yfinance_provider import YahooFinanceProvider


# --- 1. MACD -----------------------------------------------------------------

def test_us_macd_signal_is_the_ema_of_the_macd_series():
    close = pd.Series(100 + 10 * np.sin(np.arange(120) / 8) + np.arange(120) * 0.1,
                      index=pd.date_range("2026-01-01", periods=120))
    hist = pd.DataFrame({"Open": close, "High": close + 1, "Low": close - 1,
                         "Close": close, "Volume": 1000})
    ticker = SimpleNamespace(ticker="AAPL", history=lambda **_: hist, info={},
                             recommendations=None)
    provider = YahooFinanceProvider()
    with patch.object(provider, "_get_ticker", return_value=ticker):
        ind = provider.get_teknik_analiz("AAPL", market="US")["teknik_indiktorler"]

    macd = close.ewm(span=12).mean() - close.ewm(span=26).mean()
    signal = macd.ewm(span=9).mean()
    assert ind["macd"] == pytest.approx(macd.iloc[-1])
    assert ind["macd_signal"] == pytest.approx(signal.iloc[-1])
    assert ind["macd_histogram"] == pytest.approx(macd.iloc[-1] - signal.iloc[-1])
    assert abs(ind["macd_histogram"]) > 0.01


# --- 2. Mixed exchanges ------------------------------------------------------

@pytest.mark.parametrize("symbol,exchange,expected", [
    ("BTCTRY", None, MarketType.CRYPTO_TR),
    (["BTCTRY", "ETHTRY"], None, MarketType.CRYPTO_TR),
    (["BTC-USD", "ETH-USD"], None, MarketType.CRYPTO_GLOBAL),
    (["BTCTRY", "BTC-USD"], None, MarketType.CRYPTO),
    (["BTCTRY", "BTCEUR"], None, MarketType.CRYPTO),
    (["BTCTRY", "BTC-USD"], "coinbase", MarketType.CRYPTO_GLOBAL),
])
def test_exchange_resolution(symbol, exchange, expected):
    assert resolve_market("crypto", symbol, exchange) is expected


@pytest.mark.parametrize("symbol", ["BTCEUR", ["BTCEUR", "FOO"]])
def test_unrecognizable_pairs_still_raise(symbol):
    with pytest.raises(ValueError, match="cannot tell which exchange"):
        resolve_market("crypto", symbol)


@pytest.fixture
def router():
    return MarketRouter()


async def test_mixed_quotes_go_to_their_own_exchange(router):
    async def market(symbol, exchange, data_type):
        return {"ticker": {"exchange": exchange.value, "price": 1.0}}

    router.get_crypto_market = market
    result = await router.get_quote(["BTCTRY", "BTC-USD"], MarketType.CRYPTO)
    assert [(q["symbol"], q["exchange"]) for q in result["quotes"]] == [
        ("BTCTRY", "btcturk"), ("BTC-USD", "coinbase")]


async def test_mixed_history_and_technicals_go_to_their_own_exchange(router):
    async def fetch(symbol, market, *args, **kwargs):
        return {"symbol": symbol, "market": market}

    router.get_historical_data = router.get_technical_analysis = fetch
    pairs = ["BTC-USD", "BTCTRY", "BTCEUR"]
    for result in (await router.get_historical_data_multi(pairs, MarketType.CRYPTO, "5d"),
                   await router.get_technical_analysis_multi(pairs, MarketType.CRYPTO)):
        assert [d["market"] for d in result["data"]] == [
            MarketType.CRYPTO_GLOBAL, MarketType.CRYPTO_TR]
        assert result["failed_count"] == 1
        assert "BTCEUR" in result["warnings"][0]


# --- 3. Coinbase bid/ask -----------------------------------------------------

@pytest.mark.parametrize("best_bid,best_ask,expected", [
    ("48470.15", "48470.16", (48470.15, 48470.16)),
    ("", "", (None, None)),
])
async def test_coinbase_ticker_carries_the_best_bid_and_ask(best_bid, best_ask, expected):
    provider = CoinbaseProvider(None)
    # The shape Coinbase served on 2026-12-29: the trade's own bid/ask are empty.
    provider._make_request = AsyncMock(return_value={
        "trades": [{"product_id": "BTC-USD", "price": "48470.16", "size": "0.0004",
                    "time": "2026-12-28T22:34:45.914029Z", "side": "SELL", "bid": "", "ask": ""}],
        "best_bid": best_bid, "best_ask": best_ask,
    })
    ticker = (await provider.get_ticker("BTC-USD")).ticker_data[0]
    assert (ticker.bid, ticker.ask) == expected
    assert ticker.price == 48470.16


# --- 4. BIST EMA labels ------------------------------------------------------

async def test_bist_emas_keep_their_own_period(router):
    router._client = SimpleNamespace(get_teknik_analiz_yfinance=AsyncMock(return_value={
        "teknik_indiktorler": {"rsi_14": 66.5},
        "hareketli_ortalamalar": {"sma_20": 327.0, "ema_12": 333.0, "ema_26": 325.4},
    }))
    result = await router.get_technical_analysis("THYAO", MarketType.BIST)
    averages = {k: v for k, v in result["moving_averages"].items() if v is not None}
    assert averages == {"sma_20": 327.0, "ema_12": 333.0, "ema_26": 325.4}


# --- 5. Bollinger Bands ------------------------------------------------------
# Every provider computed the bands; three of four then handed them over under a name
# the next layer did not read, so they vanished without an error.

CLOSE = pd.Series(100 + 10 * np.sin(np.arange(120) / 8) + np.arange(120) * 0.1,
                  index=pd.date_range("2026-01-01", periods=120))
HIST = pd.DataFrame({"Open": CLOSE, "High": CLOSE + 1, "Low": CLOSE - 1,
                     "Close": CLOSE, "Volume": 1000.0})


def _serve_history(router, market):
    """Replace only the network call, so the real provider -> client -> router path runs."""
    client = router._client
    if market is MarketType.BIST:
        return patch("providers.borsapy_provider.bp.Ticker",
                     return_value=SimpleNamespace(history=lambda **_: HIST, info={}))
    if market is MarketType.US:
        ticker = SimpleNamespace(ticker="AAPL", history=lambda **_: HIST, info={},
                                 recommendations=None)
        return patch.object(client.yfinance_provider, "_get_ticker", return_value=ticker)
    candles = [SimpleNamespace(start=ts.to_pydatetime(), open=c, high=c + 1, low=c - 1,
                               close=c, volume=1000.0) for ts, c in CLOSE.items()]
    return patch.object(client.coinbase_provider, "get_ohlc",
                        AsyncMock(return_value=SimpleNamespace(
                            candles=candles, error_message=None)))


@pytest.mark.parametrize("symbol,market", [
    ("THYAO", MarketType.BIST), ("AAPL", MarketType.US), ("BTC-USD", MarketType.CRYPTO_GLOBAL),
])
async def test_bollinger_bands_reach_the_caller(router, symbol, market):
    with _serve_history(router, market):
        ind = (await router.get_technical_analysis(symbol, market))["indicators"]
    middle, std = CLOSE.iloc[-20:].mean(), CLOSE.iloc[-20:].std()
    assert ind["bb_middle"] == pytest.approx(middle)
    assert ind["bb_upper"] == pytest.approx(middle + 2 * std)
    assert ind["bb_lower"] == pytest.approx(middle - 2 * std)


# --- 6. US moving averages ---------------------------------------------------

async def test_us_moving_averages_reach_the_caller(router):
    with _serve_history(router, MarketType.US):
        averages = (await router.get_technical_analysis("AAPL", MarketType.US))["moving_averages"]
    assert averages["sma_5"] == pytest.approx(CLOSE.iloc[-5:].mean())
    assert averages["sma_10"] == pytest.approx(CLOSE.iloc[-10:].mean())
    assert averages["ema_12"] == pytest.approx(CLOSE.ewm(span=12).mean().iloc[-1])
    assert averages["ema_26"] == pytest.approx(CLOSE.ewm(span=26).mean().iloc[-1])


# --- 7. Splits ---------------------------------------------------------------

def _split_on_the_last_bar():
    """A 6-for-1 split today: only the adjusted series is on one price scale."""
    raw = HIST.copy()
    raw.loc[raw.index[:-1], ["Open", "High", "Low", "Close"]] *= 6
    history = lambda period=None, adjust=True, **_: HIST if adjust else raw  # noqa: E731
    return patch("providers.borsapy_provider.bp.Ticker",
                 return_value=SimpleNamespace(history=history, info={}))


async def test_bist_indicators_are_split_adjusted(router):
    with _split_on_the_last_bar():
        result = await router.get_technical_analysis("AKFYE", MarketType.BIST)
    assert result["moving_averages"]["sma_50"] == pytest.approx(CLOSE.iloc[-50:].mean())
    assert result["indicators"]["bb_middle"] == pytest.approx(CLOSE.iloc[-20:].mean())


async def test_bist_pivots_are_split_adjusted(router):
    with _split_on_the_last_bar():
        levels = (await router.get_pivot_points("AKFYE", MarketType.BIST))["levels"]
    # High, low and close of the previous bar are close+1, close-1 and close.
    assert levels["pivot"] == pytest.approx(CLOSE.iloc[-2])
