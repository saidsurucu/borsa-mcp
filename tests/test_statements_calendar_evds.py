"""İş Yatırım statements, the economic calendar page and EVDS observations."""
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest
from borsapy.exceptions import DataNotAvailableError

from providers import borsapy_evds_provider as evds
from providers.bist_statements import BistStatements, candidate_periods, label_rows
from providers.borsapy_calendar_provider import BorsapyCalendarProvider, parse_calendar
from providers.yfinance_provider import YahooFinanceProvider

# --- BIST statements ---------------------------------------------------------

# THYAO, as served: the same name under short-term and long-term liabilities.
ITEMS = [
    {"itemCode": "1A", "itemDescTr": "Dönen Varlıklar"},
    {"itemCode": "2A", "itemDescTr": "Kısa Vadeli Yükümlülükler"},
    {"itemCode": "2AA", "itemDescTr": "  Finansal Borçlar"},
    {"itemCode": "2B", "itemDescTr": "Uzun Vadeli Yükümlülükler"},
    {"itemCode": "2BA", "itemDescTr": "  Finansal Borçlar"},
    {"itemCode": "2BB", "itemDescTr": "  Kullanılmayan"},
    {"itemCode": "3C", "itemDescTr": "Satış Gelirleri"},
]


def test_lines_with_one_name_stay_two_lines():
    labels = label_rows(ITEMS)
    assert labels["2AA"] == "  Finansal Borçlar (Kısa Vadeli Yükümlülükler)"
    assert labels["2BA"] == "  Finansal Borçlar (Uzun Vadeli Yükümlülükler)"


def test_candidate_periods():
    assert candidate_periods(date(2026, 2, 1), True, 2) == [(2025, 12), (2025, 9)]
    assert candidate_periods(date(2026, 12, 29), True, 2) == [(2026, 9), (2026, 6)]
    assert candidate_periods(date(2026, 12, 29), False, 2) == [(2025, 12), (2024, 12)]


async def test_statements_start_at_the_newest_reported_period():
    statements = BistStatements()
    unreported = candidate_periods(date.today(), True, 1)[0]

    def fetch(symbol, group, periods):
        if group != "UFRS":
            return []
        return [
            {**item, **{f"value{i}": 0 if p == unreported or item["itemCode"] == "2BB" else n + 1
                        for i, p in enumerate(periods, 1)}}
            for n, item in enumerate(ITEMS)
        ]
    with patch.object(statements, "_fetch", side_effect=fetch):
        result = await statements.load("THYAO", True, 2)
    balance = result["statements"]["balance"]
    assert result["consolidated"] is False
    assert len(balance["periods"]) == 2
    assert f"{unreported[0]}Q{unreported[1] // 3}" not in balance["periods"]
    # In the source's order, without the line that is zero throughout.
    assert [k.strip() for k in balance["data"]] == [
        label.strip() for code, label in label_rows(ITEMS).items() if code not in ("2BB", "3C")]
    assert list(result["statements"]["income"]["data"]) == ["Satış Gelirleri"]
    assert "cashflow" not in result["statements"]


async def test_an_unknown_company_has_no_statements():
    statements = BistStatements()
    with patch.object(statements, "_fetch", return_value=[]), pytest.raises(DataNotAvailableError):
        await statements.load("ZZZZQ", False)


async def test_us_statements_name_their_own_currency():
    frame = pd.DataFrame({pd.Timestamp("2025-12-31"): [5.0]}, index=["Total Assets"])
    ticker = SimpleNamespace(info={"currency": "USD", "financialCurrency": "TWD"},
                             balance_sheet=frame, quarterly_balance_sheet=frame)
    provider = YahooFinanceProvider()
    with patch.object(provider, "_get_ticker", return_value=ticker):
        result = await provider.get_statements("TSM", ("balance",), False, market="US")
    assert result["currency"] == "TWD"


# --- Economic calendar -------------------------------------------------------

def _table(*rows):
    return "<div><table><tr><th>Saat</th></tr>" + "".join(
        f"<tr><td>{t}</td><td>{c}</td><td><span class='importance {i}'></span></td>"
        f"<td>{e}</td><td>{a}</td><td></td><td>2,1</td></tr>" for t, c, i, e, a in rows
    ) + "</table></div>"


PAGE = (
    "<div id='calendar-content-0'><div class='text-bold'>06 Temmuz 2026</div>"
    + _table(("10:00", "Türkiye", "high", "TÜFE", "1,5"))
    + "</div><div id='calendar-content-3'><div class='text-bold'>06 Temmuz 2026</div>"
    + _table(("10:00", "Türkiye", "high", "TÜFE", "1,5"), ("11:00", "ABD", "mid", "PMI", ""))
    + "<div class='text-bold'>07 Temmuz 2026</div>"
    + _table(("Tüm gün", "Türkiye", "low", "Bütçe", ""))
    + "</div>"
)


def test_calendar_rows_take_the_heading_above_them():
    rows = {(e["date"], e["time"], e["country"], e["importance"]) for e in parse_calendar(PAGE)}
    assert rows == {("2026-07-06", "10:00", "TR", "high"), ("2026-07-06", "11:00", "US", "medium"),
                    ("2026-07-07", None, "TR", "low")}


async def test_calendar_window_country_and_importance():
    async def events(self):
        return parse_calendar(PAGE)
    provider = BorsapyCalendarProvider()
    week = (date(2026, 7, 6), date(2026, 7, 7))
    with patch.object(BorsapyCalendarProvider, "_events", events):
        high = await provider.get_events(*week, country="TR")
        every = await provider.get_events(*week, importance="low")
        with pytest.raises(DataNotAvailableError, match="2026-07-07"):
            await provider.get_events(date(2026, 7, 13), date(2026, 7, 19))
    assert [e["event"] for e in high["events"]] == ["TÜFE"] and high["less_important"] == 1
    assert len(every["events"]) == 3


# --- EVDS --------------------------------------------------------------------

@pytest.fixture
def provider(monkeypatch):
    monkeypatch.setenv("EVDS_API_KEY", "test")
    records = {
        "TP.DK.USD.A.YTL": {"serieCode": "TP.DK.USD.A.YTL", "frequencyStr": "İŞ GÜNÜ",
                            "defaultAggMethod": "avg"},
        "TP.FG.J0": {"serieCode": "TP.FG.J0", "frequencyStr": "AYLIK", "defaultAggMethod": "last",
                     "dataGroup": {"isArchive": True}},
    }
    with patch.object(evds.bp, "EVDS"):
        instance = evds.BorsapyEVDSProvider()
    monkeypatch.setattr(instance, "_series_record", records.__getitem__)
    return instance


def _download(monkeypatch, frame):
    asked = {}
    monkeypatch.setattr(evds.bp, "evds_download",
                        lambda codes, **kw: asked.update(kw, codes=codes) or frame)
    return asked


DAYS = pd.DatetimeIndex(pd.to_datetime(["2026-12-24", "2026-12-25", "2026-12-26"]), name="Date")


async def test_evds_keeps_the_series_own_frequency(provider, monkeypatch):
    asked = _download(monkeypatch, pd.DataFrame(
        {"TP_DK_USD_A_YTL": [52.1234, 52.2, None], "YEARWEEK": [1, 1, 1]}, index=DAYS))
    result = await provider.get_series("TP.DK.USD.A.YTL", limit=1)
    assert asked["frequency"] == "workday" and asked["decimals"] == 4
    assert result["gozlemler"] == [{"tarih": "2026-12-25", "deger": 52.2}]   # not the blank day
    assert "latest 1 of 2" in result["warnings"][0]


async def test_evds_aligns_mixed_frequencies_and_says_so(provider, monkeypatch):
    asked = _download(monkeypatch, pd.DataFrame(
        {"TP_DK_USD_A_YTL": [52.1, 52.2, 52.3], "TP_FG_J0": [1.0, 2.0, 3.0]}, index=DAYS))
    result = await provider.get_multi_series(["TP.DK.USD.A.YTL", "TP.FG.J0"], frequency="daily")
    assert asked["frequency"] == "monthly" and asked["aggregation"] == ["avg", "last"]
    notes = " ".join(result["warnings"])
    assert "finer than the data" in notes and "Archived" in notes
    assert len(result["veriler"]) == 3


async def test_evds_with_nothing_in_the_window_raises(provider, monkeypatch):
    _download(monkeypatch, pd.DataFrame({"TP_FG_J0": [None] * 3}, index=DAYS))
    with pytest.raises(DataNotAvailableError):
        await provider.get_series("TP.FG.J0")


async def test_evds_data_needs_a_key(provider, monkeypatch):
    monkeypatch.delenv("EVDS_API_KEY")
    with pytest.raises(ValueError, match="EVDS_API_KEY"):
        await provider.get_series("TP.FG.J0")
