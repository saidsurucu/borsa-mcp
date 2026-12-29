"""get_quote's sources can each take over ten seconds; it must not queue them up."""
import asyncio
import threading
from functools import cached_property
from unittest.mock import MagicMock

import pytest

from models import HizliBilgi
from models.unified_base import MarketType
from providers.borsapy_provider import BorsapyProvider
from providers.market_router import MarketRouter


class _Ticker:
    """Each slow source only answers once the other one has started."""

    def __init__(self, quote_error=None):
        self.both = threading.Barrier(2, timeout=5)
        self.asked = []
        ticker = self

        class Info:
            def get(self, key, default=None):
                ticker.asked.append(key)
                if key == "last" and quote_error:
                    raise quote_error
                if key == "dividendYield":
                    ticker.both.wait()
                    return 3.8
                return default

        class FastInfo:
            last_price, pe_ratio, volume = 138.3, 4.7, 10

            @cached_property
            def market_cap(self):
                ticker.both.wait()
                return 5.8e11

        self.info, self.fast_info = Info(), FastInfo()


def test_metrics_and_dividends_are_fetched_together():
    quote = BorsapyProvider()._build_hizli_bilgi("GARAN", _Ticker())
    assert (quote.last_price, quote.market_cap, quote.dividend_yield) == (138.3, 5.8e11, 3.8)


def test_an_unknown_symbol_stops_at_the_quote():
    ticker = _Ticker(quote_error=ValueError("no such symbol"))
    with pytest.raises(ValueError, match="no such symbol"):
        BorsapyProvider()._build_hizli_bilgi("ZZZZ", ticker)
    assert ticker.asked == ["last"]


@pytest.mark.parametrize("symbols", ["GARAN", ["GARAN"]])
async def test_company_names_are_fetched_alongside_the_quote(symbols):
    both = asyncio.Barrier(2)
    quote = HizliBilgi(symbol="GARAN", last_price=138.3)

    async def meet(result):
        await asyncio.wait_for(both.wait(), 5)
        return result

    client = MagicMock()
    client.get_hizli_bilgi = lambda s: meet({"hizli_bilgi": quote})
    client.get_hizli_bilgi_multi = lambda s: meet({"data": [{"hizli_bilgi": quote}]})
    company = MagicMock(ticker_kodu="GARAN, TGB", sirket_adi="GARANTİ")
    client.kap_provider.get_all_companies = lambda: meet([company])

    router = MarketRouter()
    router._client = client
    result = await router.get_quick_info(symbols, MarketType.BIST)
    row = result["data"][0] if isinstance(symbols, list) else result["data"]
    assert row["name"] == "GARANTİ" and row["current_price"] == 138.3
