"""A slow upstream must slow down its own caller, never the whole server.

borsapy and yfinance are synchronous. Called straight from an `async def`, they froze
the event loop for every connected client: a single `get_quote` held it for 16s, a
five-ticker one for over a minute, and claude.ai — unable to complete a handshake in
that window — reported the connector as broken.
"""
import ast
import asyncio
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from providers.blocking import offloaded, run_blocking
from providers.bist_screener import BistScreener
from providers.bist_statements import BistStatements
from providers.borsapy_bond_provider import BorsapyBondProvider
from providers.borsapy_provider import BorsapyProvider
from providers.isyatirim_provider import IsYatirimProvider
from providers.yfinance_provider import YahooFinanceProvider

UPSTREAM_SECONDS = 0.5
TOLERATED_STALL = 0.25


async def _longest_stall(awaitable):
    """Run `awaitable`; return (longest time the loop was frozen, elapsed time)."""
    longest = 0.0
    done = False

    async def heartbeat():
        nonlocal longest
        while not done:
            started = time.perf_counter()
            await asyncio.sleep(0.01)
            longest = max(longest, time.perf_counter() - started - 0.01)

    pulse = asyncio.create_task(heartbeat())
    await asyncio.sleep(0.03)
    started = time.perf_counter()
    try:
        await awaitable
    except Exception:
        pass  # the fake upstream fails on purpose; only the stall matters here
    elapsed = time.perf_counter() - started
    done = True
    await pulse
    return longest, elapsed


def _slow_upstream(*args, **kwargs):
    time.sleep(UPSTREAM_SECONDS)
    raise RuntimeError("upstream down")


@pytest.mark.parametrize("provider_cls,method,args", [
    *[(BorsapyProvider, m, ("THYAO",)) for m in (
        "get_sirket_bilgileri", "get_hizli_bilgi", "get_finansal_veri",
        "get_analist_verileri", "get_temettu_ve_aksiyonlar", "get_kazanc_takvimi",
        "get_pivot_points")],
    *[(YahooFinanceProvider, m, ("AAPL",)) for m in (
        "get_sirket_bilgileri", "get_hizli_bilgi", "get_finansal_veri",
        "get_analist_verileri", "get_temettu_ve_aksiyonlar", "get_kazanc_takvimi",
        "get_pivot_points")],
    (YahooFinanceProvider, "get_statements", ("AAPL", ["balance"], False)),
])
async def test_slow_ticker_calls_do_not_freeze_the_loop(provider_cls, method, args):
    provider = provider_cls()
    with patch.object(provider, "_get_ticker", side_effect=_slow_upstream):
        stall, elapsed = await _longest_stall(getattr(provider, method)(*args))
    assert elapsed >= UPSTREAM_SECONDS * 0.9, "the fake upstream was never reached"
    assert stall < TOLERATED_STALL


@pytest.mark.parametrize("target,make", [
    ("borsapy.Bond", lambda: BorsapyBondProvider().get_tahvil_faizleri()),
    ("borsapy.risk_free_rate", lambda: BorsapyBondProvider().get_10y_tahvil_faizi()),
    ("borsapy.Ticker", lambda: IsYatirimProvider().get_finansal_oranlar("THYAO")),
    ("providers.bist_screener.get_screener_provider",
     lambda: BistScreener().screen("value_stocks", None, 5)),
    ("providers.bist_statements.get_isyatirim_provider",
     lambda: BistStatements().load("THYAO", False)),
])
async def test_other_slow_borsapy_entry_points_do_not_freeze_the_loop(target, make):
    with patch(target, side_effect=_slow_upstream):
        stall, elapsed = await _longest_stall(make())
    assert elapsed >= UPSTREAM_SECONDS * 0.9, "the fake upstream was never reached"
    assert stall < TOLERATED_STALL


async def test_a_batch_quote_fetches_in_parallel_and_keeps_order_and_failures():
    provider = BorsapyProvider()

    def build(symbol, ticker):
        time.sleep(0.05 if symbol == "GARAN" else UPSTREAM_SECONDS)
        if symbol == "BADD":
            raise RuntimeError("no such ticker")
        return symbol

    with patch("borsapy.Tickers") as tickers, \
            patch.object(provider, "_build_hizli_bilgi", side_effect=build):
        tickers.return_value.symbols = ["THYAO", "GARAN", "BADD", "ASELS"]
        tickers.return_value.tickers = MagicMock()
        started = time.perf_counter()
        result = await provider.get_hizli_bilgi_multi(["THYAO", "GARAN", "BADD", "ASELS"])
        elapsed = time.perf_counter() - started

    assert [row["hizli_bilgi"] for row in result["data"]] == ["THYAO", "GARAN", "ASELS"]
    assert result["successful_count"] == 3 and result["failed_count"] == 1
    assert result["warnings"] == ["BADD: no such ticker"]
    assert elapsed < UPSTREAM_SECONDS * 2, "tickers were fetched one after another"


@pytest.mark.parametrize("module", [
    "borsapy_provider", "yfinance_provider", "borsapy_bond_provider",
])
def test_no_async_def_without_an_await(module):
    """In a provider built on a sync library, that shape is exactly the bug."""
    path = Path(__file__).resolve().parent.parent / "providers" / f"{module}.py"
    offenders = [
        node.name for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.AsyncFunctionDef)
        and not any(isinstance(child, ast.Await) for child in ast.walk(node))
    ]
    assert not offenders, f"use a plain def with @offloaded: {offenders}"


async def test_run_blocking_propagates_the_original_exception():
    with pytest.raises(RuntimeError, match="upstream down"):
        await run_blocking(_slow_upstream)


def test_offloaded_rejects_a_coroutine_function():
    async def already_async():
        pass

    with pytest.raises(TypeError):
        offloaded(already_async)


def test_concurrent_kap_refreshes_never_expose_an_empty_ticker_map():
    """borsapy refills this map in place; unserialized, a reader can catch it empty."""
    from borsapy._providers.kap import KAPProvider

    in_flight = 0
    peak = 0
    guard = threading.Lock()

    def slow_get(*args, **kwargs):
        nonlocal in_flight, peak
        with guard:
            in_flight += 1
            peak = max(peak, in_flight)
        time.sleep(0.05)
        with guard:
            in_flight -= 1
        response = MagicMock()
        response.text = (
            r'\"mkkMemberOid\":\"oid1\",\"kapMemberTitle\":\"THY\",'
            r'\"relatedMemberTitle\":\"\",\"stockCode\":\"THYAO\"'
        )
        return response

    provider = KAPProvider()
    provider._client = MagicMock(get=slow_get)
    results = []
    threads = [
        threading.Thread(target=lambda: results.append(provider.get_member_oid("THYAO")))
        for _ in range(8)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert results == ["oid1"] * 8
    assert peak == 1, "refreshes overlapped"
