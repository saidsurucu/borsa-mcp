"""İş Yatırım's corporate actions: one request, and a failure is never "nothing on record"."""

import asyncio
import json

import httpx
import pytest

from models.unified_base import MarketType
from providers.isyatirim_provider import IsYatirimProvider
from providers.market_router import MarketRouter

ROWS = [
    {"SHT_KODU": "02", "SHHE_TARIH": 1797379200000, "SHHE_BDSZ_IK_ORAN": 100.0},
    {"SHT_KODU": "04", "SHHE_TARIH": 1797379200000, "SHHE_NAKIT_TM_ORAN": 50.0},
]


@pytest.fixture
def upstream(monkeypatch):
    """Answers from `state["answer"]`, an exception or a response, and counts the calls."""
    state = {"calls": 0, "answer": httpx.Response(200, json={"d": json.dumps(ROWS)})}

    async def post(self, url, **kwargs):
        state["calls"] += 1
        await asyncio.sleep(0)
        if isinstance(state["answer"], Exception):
            raise state["answer"]
        state["answer"].request = httpx.Request("POST", url)
        return state["answer"]

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    return state


def test_overlapping_callers_share_one_request(upstream):
    provider = IsYatirimProvider()

    async def both():
        return await asyncio.gather(
            provider.get_sermaye_artirimlari("KORDS"), provider.get_temettu_isyatirim("KORDS")
        )

    increases, dividends = asyncio.run(both())
    assert upstream["calls"] == 1
    assert len(increases["sermaye_artirimlari"]) == 1
    assert len(dividends["temettuler"]) == 1
    assert not provider._corporate_action_requests


@pytest.mark.parametrize("answer", [httpx.ReadTimeout("slow"), httpx.Response(500)])
def test_failure_raises(upstream, answer):
    upstream["answer"] = answer
    with pytest.raises((RuntimeError, httpx.HTTPStatusError)):
        asyncio.run(IsYatirimProvider().get_sermaye_artirimlari("KORDS"))


def test_the_tool_says_what_is_missing(upstream):
    upstream["answer"] = httpx.ReadTimeout("slow")
    provider = IsYatirimProvider()

    class Client:
        get_sermaye_artirimlari = staticmethod(provider.get_sermaye_artirimlari)
        get_isyatirim_temettu = staticmethod(provider.get_temettu_isyatirim)

        @staticmethod
        async def get_temettu_ve_aksiyonlar_yfinance(ticker):
            return {"temettuler": [], "bolunmeler": []}

    router = MarketRouter()
    router._client = Client()
    result = asyncio.run(router.get_corporate_actions("KORDS", MarketType.BIST))
    assert any("Capital increases could not be fetched" in w for w in result["warnings"])
    assert any("Dividend rates could not be fetched" in w for w in result["warnings"])
