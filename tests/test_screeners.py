"""BIST, US and fund screeners: rank first, cut afterwards, and refuse what is not served."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from models.unified_base import MarketType
from providers import bist_screener
from providers.bist_screener import FIELDS, PRESETS, BistScreener, parse_filters
from providers.fund_screener import RETURN_FIELDS, FundScreener
from providers.market_router import MarketRouter
from providers.yfscreen_provider import YFScreenProvider

# --- BIST --------------------------------------------------------------------

STOCKS = {   # millions of lira, P/E, dividend yield this year, last year
    "AAA": (100, 5.0, 0.0, 4.0), "BBB": (300, 12.0, 2.0, 9.0), "CCC": (200, None, None, None),
}


@pytest.fixture
def isyatirim():
    column = {"8": 0, "28": 1, "36": 2, "33": 3}

    def screen(criterias, recommendation=None):
        code = criterias[0][0]
        return [
            {"symbol": s, "name": s.title(),
             f"criteria_{code}": row[column[code]] if code in column else 1.0}
            for s, row in STOCKS.items() if recommendation is None or s == "BBB"
        ]
    with patch.object(bist_screener, "get_screener_provider",
                      return_value=SimpleNamespace(screen=screen)):
        yield


async def test_bist_filters_and_units(isyatirim):
    result = await BistScreener().screen(None, [["btwn", ["pe", 0, 20]]], 1)
    assert result["total"] == 2                      # all matches, not just the ones shown
    assert [s["symbol"] for s in result["stocks"]] == ["BBB"]
    assert result["stocks"][0]["market_cap"] == 300e6


async def test_dividend_yield_falls_back_to_last_year(isyatirim):
    rows = (await BistScreener().screen(None, [["gt", ["dividend_yield", 1]]], 5))["stocks"]
    assert {r["symbol"]: r["dividend_yield"] for r in rows} == {"AAA": 4.0, "BBB": 2.0}


async def test_recommendation_is_a_membership(isyatirim):
    result = await BistScreener().screen(None, [["eq", ["recommendation", "al"]]], 5)
    assert [s["symbol"] for s in result["stocks"]] == ["BBB"]


@pytest.mark.parametrize("filters", [
    [["gt", ["nonsense", 1]]], [["gt", ["pe"]]], [["btwn", ["pe", 1]]], [["like", ["pe", 1]]],
    ["pe>5"], [["gt", ["index", "XU030"]]],
])
def test_bad_bist_filters_are_refused(filters):
    with pytest.raises(ValueError):
        parse_filters(filters)


def test_every_bist_preset_is_valid():
    for _, filters, sort_field, _ in PRESETS.values():
        assert sort_field in FIELDS
        if filters:
            parse_filters(filters)


# --- US ----------------------------------------------------------------------

def test_us_presets_are_ranked_by_what_they_name():
    provider = YFScreenProvider()
    assert provider._sort_for("top_gainers", "equity") == ("percentchange", "DESC")
    assert provider._sort_for("top_losers", "equity") == ("percentchange", "ASC")
    assert provider._sort_for("large_cap", "equity") == ("intradaymarketcap", "DESC")


@pytest.mark.parametrize("filters", [
    [["gt", ["nonsense", 1]]], [["like", ["intradaymarketcap", 1]]], ["x"],
])
def test_bad_us_filters_are_refused(filters):
    with pytest.raises(ValueError):
        YFScreenProvider._check_filters(filters, "equity")


@pytest.mark.parametrize("body,error", [
    ({"finance": {"error": {"description": "bad field"}}}, ValueError), ({}, RuntimeError),
])
def test_a_failed_us_screen_raises(body, error):
    response = SimpleNamespace(json=lambda: body, status_code=429)
    session = {"handle": SimpleNamespace(post=lambda *a, **k: response), "crumb": "x"}
    with patch("providers.yfscreen_provider.yfs.get_session", return_value=session), \
            pytest.raises(error):
        YFScreenProvider._fetch("equity", [["eq", ["region", "us"]]], 5, ("percentchange", "DESC"))


@pytest.mark.parametrize("currency,value,expected", [
    ("USD", 5.0, 5.0), ("EUR", 1204.0, None), ("USD", 0.001, None),
])
def test_us_price_to_book_needs_one_currency(currency, value, expected):
    record = {"priceToBook.raw": value, "currency": "USD", "financialCurrency": currency}
    assert YFScreenProvider()._price_to_book(record) == expected


async def test_us_peers_skip_units_and_keep_the_target():
    router = MarketRouter()
    rows = [
        {"ticker": t, "name": t, "market_cap": cap, "exchange": sorted(router._US_EXCHANGES)[0],
         "pe_ratio": 10, "price_to_book": 2, "dividend_yield": 1, "change_percent": 0}
        for t, cap in (("BIG", 9e9), ("UNIT", None), ("MID", 5e9))
    ]
    info = {"sector": "Technology", "industry": "Chips", "shortName": "Me", "marketCap": 3e9}
    router._client = SimpleNamespace(
        yfinance_provider=SimpleNamespace(
            _get_ticker=lambda *a, **k: SimpleNamespace(info=info)),
        yfscreen_provider=SimpleNamespace(
            screen_securities=AsyncMock(return_value={"results": rows, "error_message": None})),
    )
    result = await router.get_sector_comparison("ME", MarketType.US)
    peers = next(v for v in result.values() if isinstance(v, list) and v and "is_target" in v[0])
    assert {p["symbol"]: p["is_target"] for p in peers} == {"BIG": False, "MID": False, "ME": True}


# --- Funds -------------------------------------------------------------------

def _fund(code, one_year, category="Hisse Senedi Şemsiye Fonu", listed=True):
    returns = dict.fromkeys(RETURN_FIELDS.values(), one_year)
    return {"fonKodu": code, "fonUnvan": code, "fonTurAciklama": category,
            "tefasDurum": listed, "riskDegeri": 5, **returns}


@pytest.fixture
def screener():
    funds = [_fund("LOW", 5.0), _fund("TOP", 90.0), _fund("DEAD", 0, listed=False),
             _fund("CASH", 40.0, "Para Piyasası Şemsiye Fonu")]
    weekly = [{"fonKodu": "LOW", "getiriOrani": 3.0}, {"fonKodu": "TOP", "getiriOrani": 1.0}]
    screener = FundScreener()
    calls = []

    def bulk(fund_type, **query):
        calls.append(query)
        return weekly if query["calismaTipi"] == 1 else funds
    with patch.object(screener, "_bulk", side_effect=bulk), \
            patch.object(FundScreener, "_details", staticmethod(lambda code: {"fund_size": 1.0})):
        screener.calls = calls
        yield screener


async def test_funds_are_ranked_over_the_whole_list(screener):
    result = await screener.screen(limit=2)
    assert [f["code"] for f in result["funds"]] == ["TOP", "CASH"]
    assert result["total_count"] == 3                # the closed fund is not one of them
    # TEFAS answers "Sistem Hatası" unless every period is asked for.
    assert sum(k.startswith("donemGetiri") for k in screener.calls[0]) == len(RETURN_FIELDS)


async def test_funds_sort_by_week_and_filter(screener):
    assert [f["code"] for f in (await screener.screen(sort_by="weekly_return"))["funds"]] \
        == ["LOW", "TOP"]
    assert [f["code"] for f in (await screener.screen(category="PARA PİYASASI"))["funds"]] == ["CASH"]
    assert [f["code"] for f in (await screener.screen(min_return_1y=50))["funds"]] == ["TOP"]


async def test_unknown_fund_category_lists_the_real_ones(screener):
    with pytest.raises(ValueError, match="Para Piyasası"):
        await screener.screen(category="nonsense")
