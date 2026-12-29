"""Ratios and Buffett figures: built from the published quarters, in one currency."""
import pandas as pd
import pytest
from borsapy.exceptions import DataNotAvailableError

from providers.buffett_analyzer_provider import intrinsic_value, owner_earnings, score
from providers.financial_ratios_provider import (
    altman_z_score, build_figures, core_health, trailing_twelve_months,
)

QUARTERS = pd.to_datetime(["2026-09-30", "2026-06-30", "2026-03-31", "2025-12-31"])
YEARS = pd.to_datetime(["2025-12-31", "2024-12-31"])


def frame(columns, **rows):
    return pd.DataFrame({k.replace("_", " "): v for k, v in rows.items()}, index=columns).T


INCOME = frame(QUARTERS, Total_Revenue=[100.0] * 4, Net_Income=[10.0] * 4, EBIT=[20.0] * 4,
               Operating_Income=[20.0] * 4, Pretax_Income=[16.0] * 4, Tax_Provision=[4.0] * 4,
               Interest_Expense=[4.0] * 4)
CASHFLOW = frame(QUARTERS, Operating_Cash_Flow=[15.0] * 4, Capital_Expenditure=[-5.0] * 4,
                 Depreciation_And_Amortization=[3.0] * 4, Change_In_Working_Capital=[-1.0] * 4)
BALANCE = frame(QUARTERS[:1], Total_Assets=[500.0], Total_Liabilities_Net_Minority_Interest=[300.0],
                Stockholders_Equity=[200.0], Total_Equity_Gross_Minority_Interest=[200.0],
                Total_Debt=[100.0], Cash_And_Cash_Equivalents=[50.0], Current_Assets=[200.0],
                Current_Liabilities=[100.0], Retained_Earnings=[80.0])
STATEMENTS = {"income": INCOME, "cashflow": CASHFLOW, "balance": BALANCE}


def figures(info=None, statements=STATEMENTS, annual=None, fx=1.0):
    return build_figures("X", "US", {"currency": "USD", "marketCap": 1000.0, **(info or {})},
                         statements, annual or {}, fx)


def test_flows_are_the_last_four_quarters():
    f = figures()
    assert f.flow["revenue"] == 400 and f.flow["net_income"] == 40
    assert f.period == "2026-09-30" and not f.notes


def test_a_hole_in_the_quarters_falls_back_to_the_year_and_says_so():
    holed = CASHFLOW.copy()
    holed.loc["Capital Expenditure", QUARTERS[1]] = None
    annual = {"cashflow": frame(YEARS, Capital_Expenditure=[-30.0, -99.0])}
    f = figures(statements={**STATEMENTS, "cashflow": holed}, annual=annual)
    assert f.flow["capex"] == -30
    assert "capex" in f.notes[0] and "2025-12-31" in f.notes[0]


def test_an_annual_figure_from_years_ago_is_not_used():
    old = frame(pd.to_datetime(["2023-09-30"]), Interest_Expense=[-7.0])
    assert trailing_twelve_months(INCOME.drop("Interest Expense"), old, ("Interest Expense",)) \
        == (None, None)


def test_no_statements_is_an_error():
    with pytest.raises(DataNotAvailableError):
        figures(statements={})


def test_core_health():
    health = core_health(figures())
    m = health["metrics"]
    assert m["roe"] == 0.2
    assert m["roic"] == pytest.approx(80 * 0.75 / 250)
    assert m["debt_to_equity"] == 0.5 and m["interest_coverage"] == 5
    assert m["fcf_margin"] == pytest.approx(0.1) and m["earnings_quality"] == 1.5
    assert m["health_score"] == "STRONG"


def test_a_bank_gets_no_debt_ratios_or_altman_score():
    bank = figures({"industry": "Banks - Regional"})
    m = core_health(bank)["metrics"]
    assert m["roe"] == 0.2
    assert m["roic"] is m["debt_to_equity"] is m["health_score"] is None
    z, reason = altman_z_score(bank)
    assert z is None and "banks" in reason


def test_altman_converts_the_market_cap_into_the_statement_currency():
    same, _ = altman_z_score(figures())
    foreign, _ = altman_z_score(figures(fx=2.0))
    assert same == pytest.approx(
        1.2 * 0.2 + 1.4 * 0.16 + 3.3 * 0.16 + 0.6 * 1000 / 300 + 0.8, abs=0.01)
    assert foreign == pytest.approx(same - 0.6 * 500 / 300, abs=0.01)


def test_owner_earnings_are_in_the_trading_currency():
    assert owner_earnings(figures(fx=2.0)) == ((40 + 12 - 20 - 4) * 2, [])
    value, missing = owner_earnings(
        figures(statements={**STATEMENTS, "cashflow": CASHFLOW.drop("Capital Expenditure")}))
    assert value is None and missing == ["capex"]


def test_intrinsic_value():
    # No growth at all: the value is the plain perpetuity.
    assert intrinsic_value(10, 0.10, 0.0, 0.0) == pytest.approx(100)
    with pytest.raises(ValueError):
        intrinsic_value(10, 0.02, 0.0, 0.03)
    assert score(None, None, 0.5) == "UNKNOWN"
    assert score(0.12, 0.6, 0.5) == "STRONG_BUY" and score(0.01, -1, 0.5) == "AVOID"
