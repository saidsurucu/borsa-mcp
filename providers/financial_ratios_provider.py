"""Company ratios computed from Yahoo's statements, for BIST and US alike.

Three rules decide everything here, and each one is a bug this module used to have:

* **Flows are trailing twelve months, stocks are the latest balance sheet.** A single
  quarter divided by a year-end balance is a quarter of an ROE.
* **Statements and market prices need one currency.** THYAO reports in USD and trades in
  TRY; dividing one by the other yields a number, not a ratio.
* **What could not be computed is None with a reason**, never 0 and never a sentinel. A
  0% ROIC is a claim about the company.
"""
import logging
import math
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import yfinance as yf

from providers.blocking import run_blocking
from borsapy.exceptions import DataNotAvailableError

logger = logging.getLogger(__name__)

CACHE_TTL_SECONDS = 600
CACHE_MAX_ENTRIES = 64

# An annual figure may stand in for missing quarters only while it still describes the
# company: Yahoo stopped publishing AAPL's interest expense in 2023.
MAX_ANNUAL_LAG_DAYS = 400

# Used only when the company's own effective rate is meaningless (loss, tax credit).
STATUTORY_TAX_RATE = {"BIST": 0.25, "US": 0.21}


@dataclass
class CompanyFigures:
    """One company's figures, in its reporting currency."""
    symbol: str
    market: str
    currency: str                    # what the statements are in
    price_currency: str              # what the share trades in
    price_fx: float                  # price_currency units per 1 unit of `currency`
    period: Optional[str]            # latest balance sheet date
    is_financial: bool
    info: Dict[str, Any]
    flow: Dict[str, Optional[float]]
    balance: Dict[str, Optional[float]]
    notes: List[str] = field(default_factory=list)

    @property
    def price(self) -> Optional[float]:
        return finite(self.info.get("currentPrice")) or finite(self.info.get("regularMarketPrice"))

    @property
    def market_cap(self) -> Optional[float]:
        """In `price_currency`."""
        cap = finite(self.info.get("marketCap"))
        if cap:
            return cap
        shares = finite(self.info.get("sharesOutstanding"))
        return shares * self.price if shares and self.price else None


FLOW_ITEMS = {
    "revenue": ("income", ("Total Revenue", "Operating Revenue")),
    "net_income": ("income", ("Net Income Common Stockholders", "Net Income")),
    "ebit": ("income", ("EBIT", "Operating Income")),
    "operating_income": ("income", ("Operating Income", "EBIT")),
    "pretax_income": ("income", ("Pretax Income",)),
    "tax": ("income", ("Tax Provision",)),
    "interest_expense": ("income", ("Interest Expense", "Interest Expense Non Operating")),
    "operating_cash_flow": ("cashflow", ("Operating Cash Flow",)),
    "capex": ("cashflow", ("Capital Expenditure",)),
    "depreciation": ("cashflow", ("Depreciation And Amortization",
                                  "Depreciation Amortization Depletion")),
    # Signed as a cash effect: negative means working capital absorbed cash.
    "working_capital_cash": ("cashflow", ("Change In Working Capital",)),
}

BALANCE_ITEMS = {
    "assets": ("Total Assets",),
    "liabilities": ("Total Liabilities Net Minority Interest", "Total Liabilities"),
    "equity": ("Stockholders Equity", "Common Stock Equity"),
    "total_equity": ("Total Equity Gross Minority Interest", "Stockholders Equity"),
    "debt": ("Total Debt",),
    "cash": ("Cash And Cash Equivalents",
             "Cash Cash Equivalents And Short Term Investments"),
    "current_assets": ("Current Assets",),
    "current_liabilities": ("Current Liabilities",),
    "retained_earnings": ("Retained Earnings",),
}


def finite(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _row(frame: Optional[pd.DataFrame], name: str) -> pd.Series:
    """One statement line, newest first, without the unpublished periods."""
    if frame is None or frame.empty or name not in frame.index:
        return pd.Series(dtype=float)
    row = frame.loc[name]
    if isinstance(row, pd.DataFrame):
        row = row.iloc[0]
    return pd.to_numeric(row, errors="coerce").dropna().sort_index(ascending=False)


def trailing_twelve_months(
    quarterly: Optional[pd.DataFrame], annual: Optional[pd.DataFrame], names: Tuple[str, ...]
) -> Tuple[Optional[float], Optional[str]]:
    """(value, annual period used instead) for a flow item.

    Four quarters are summed only when they really are four consecutive ones up to the
    newest report. Yahoo leaves holes (GARAN's 2025-Q4 capex), and summing across a hole
    gives a year that is five quarters long.
    """
    newest = max(quarterly.columns) if quarterly is not None and not quarterly.empty else None
    for name in names:
        quarters = _row(quarterly, name).head(4)
        if len(quarters) == 4 and quarters.index[0] == newest \
                and (quarters.index[0] - quarters.index[3]).days <= 290:
            return float(quarters.sum()), None
    for name in names:
        years = _row(annual, name)
        if len(years) and (newest is None
                           or (newest - years.index[0]).days <= MAX_ANNUAL_LAG_DAYS):
            return float(years.iloc[0]), years.index[0].strftime("%Y-%m-%d")
    return None, None


def latest_balance(
    quarterly: Optional[pd.DataFrame], annual: Optional[pd.DataFrame], names: Tuple[str, ...]
) -> Optional[float]:
    for frame in (quarterly, annual):
        if frame is None or frame.empty:
            continue
        newest = max(frame.columns)
        for name in names:
            row = _row(frame, name)
            if len(row) and row.index[0] == newest:
                return float(row.iloc[0])
    return None


def _is_financial(info: Dict[str, Any], balance: Dict[str, Optional[float]]) -> bool:
    """Banks and insurers: no working capital, and debt is their raw material."""
    industry = (info.get("industry") or "").lower()
    if "bank" in industry or "insurance" in industry:
        return True
    return info.get("sector") == "Financial Services" and balance.get("current_assets") is None


def build_figures(
    symbol: str,
    market: str,
    info: Dict[str, Any],
    quarterly: Dict[str, pd.DataFrame],
    annual: Dict[str, pd.DataFrame],
    price_fx: float = 1.0,
) -> CompanyFigures:
    notes: List[str] = []
    flow: Dict[str, Optional[float]] = {}
    from_annual: Dict[str, List[str]] = {}
    for key, (statement, names) in FLOW_ITEMS.items():
        flow[key], annual_period = trailing_twelve_months(
            quarterly.get(statement), annual.get(statement), names
        )
        if annual_period:
            from_annual.setdefault(annual_period, []).append(key)
    balance = {
        key: latest_balance(quarterly.get("balance"), annual.get("balance"), names)
        for key, names in BALANCE_ITEMS.items()
    }

    if flow["net_income"] is None and balance["assets"] is None:
        raise DataNotAvailableError(f"No financial statements available for '{symbol}'")

    is_financial = _is_financial(info, balance)
    for period, keys in ({} if is_financial else from_annual).items():
        notes.append(
            f"Four consecutive quarters are not published for {', '.join(keys)}; "
            f"the annual figure for {period} was used."
        )

    sheet = quarterly.get("balance")
    if sheet is None or sheet.empty:
        sheet = annual.get("balance")
    period = max(sheet.columns).strftime("%Y-%m-%d") if sheet is not None and not sheet.empty else None

    price_currency = info.get("currency") or ("USD" if market == "US" else "TRY")
    return CompanyFigures(
        symbol=symbol,
        market=market,
        currency=info.get("financialCurrency") or price_currency,
        price_currency=price_currency,
        price_fx=price_fx,
        period=period,
        is_financial=is_financial,
        info=info,
        flow=flow,
        balance=balance,
        notes=notes,
    )


def _ratio(numerator: Optional[float], denominator: Optional[float]) -> Optional[float]:
    if numerator is None or not denominator or denominator <= 0:
        return None
    return numerator / denominator


def _rounded(value: Optional[float], digits: int = 4) -> Optional[float]:
    return round(value, digits) if value is not None else None


def free_cash_flow(figures: CompanyFigures) -> Optional[float]:
    ocf, capex = figures.flow["operating_cash_flow"], figures.flow["capex"]
    return ocf - abs(capex) if ocf is not None and capex is not None else None


def _points(value: Optional[float], steps: Tuple[float, float, float]) -> Optional[int]:
    """3/2/1/0 for clearing the first, second, third threshold or none."""
    if value is None:
        return None
    return next((3 - i for i, step in enumerate(steps) if value >= step), 0)


def core_health(figures: CompanyFigures) -> Dict[str, Any]:
    """ROE, ROIC, leverage, cash margin and earnings quality, with what is missing."""
    f, b = figures.flow, figures.balance
    strengths: List[str] = []
    concerns: List[str] = []
    warnings = list(figures.notes)

    roe = _ratio(f["net_income"], b["equity"])
    result: Dict[str, Any] = {
        "roe": _rounded(roe), "roic": None, "debt_to_equity": None, "debt_to_assets": None,
        "interest_coverage": None, "fcf_margin": None, "earnings_quality": None,
        "health_score": None, "period": figures.period, "currency": figures.currency,
    }

    if figures.is_financial:
        warnings.append(
            f"{figures.symbol} is a bank or insurer: ROIC, debt ratios, interest coverage, "
            "FCF margin and the health score are not meaningful for it and are left out."
        )
    else:
        pretax, tax = f["pretax_income"], f["tax"]
        rate = tax / pretax if pretax and pretax > 0 and tax is not None else None
        if rate is None or not 0 <= rate <= 0.6:
            rate = STATUTORY_TAX_RATE["US" if figures.market == "US" else "BIST"]
        invested = None
        if b["total_equity"] is not None and b["debt"] is not None:
            invested = b["debt"] + b["total_equity"] - (b["cash"] or 0)
        nopat = f["operating_income"] * (1 - rate) if f["operating_income"] is not None else None
        roic = _ratio(nopat, invested)

        debt_to_equity = _ratio(b["debt"], b["equity"])
        interest = abs(f["interest_expense"]) if f["interest_expense"] else None
        coverage = _ratio(f["ebit"], interest)
        fcf_margin = _ratio(free_cash_flow(figures), f["revenue"])
        # Cash earned per unit of profit. Against a loss the ratio flips sign and
        # reads backwards, so it is only given for a profitable company.
        quality = _ratio(f["operating_cash_flow"], f["net_income"])

        result.update({
            "roic": _rounded(roic),
            "debt_to_equity": _rounded(debt_to_equity, 2),
            "debt_to_assets": _rounded(_ratio(b["debt"], b["assets"])),
            "interest_coverage": _rounded(coverage, 2),
            "fcf_margin": _rounded(fcf_margin),
            "earnings_quality": _rounded(quality, 2),
        })

        scores = [
            _points(roe, (0.15, 0.10, 0.05)),
            _points(roic, (0.15, 0.10, 0.05)),
            _points(-debt_to_equity if debt_to_equity is not None else None, (-0.5, -1.0, -2.0)),
            _points(fcf_margin, (0.10, 0.05, 0.02)),
            _points(quality, (1.0, 0.8, 0.6)),
        ]
        known = [s for s in scores if s is not None]
        if len(known) >= 3:
            average = sum(known) / len(known)
            result["health_score"] = (
                "STRONG" if average >= 2.5 else
                "GOOD" if average >= 1.8 else
                "AVERAGE" if average >= 1.0 else "WEAK"
            )

        if roic is not None and roic >= 0.15:
            strengths.append(f"High ROIC ({roic:.1%})")
        elif roic is not None and roic < 0.05:
            concerns.append(f"Low ROIC ({roic:.1%})")
        if debt_to_equity is not None and debt_to_equity < 0.5:
            strengths.append(f"Low debt (D/E {debt_to_equity:.2f})")
        elif debt_to_equity is not None and debt_to_equity > 2:
            concerns.append(f"High debt (D/E {debt_to_equity:.2f})")
        if coverage is not None and coverage < 1.5:
            concerns.append(f"Weak interest coverage ({coverage:.2f}x)")
        if fcf_margin is not None and fcf_margin >= 0.10:
            strengths.append(f"Strong free cash flow margin ({fcf_margin:.1%})")
        elif fcf_margin is not None and fcf_margin < 0.02:
            concerns.append(f"Weak free cash flow margin ({fcf_margin:.1%})")

        missing = [k for k in ("roic", "debt_to_equity", "interest_coverage", "fcf_margin")
                   if result[k] is None]
        if missing:
            warnings.append(f"Not computable from the published statements: {', '.join(missing)}.")
        if quality is None and f["net_income"] is not None and f["net_income"] <= 0:
            warnings.append("Net loss over the last 12 months: earnings_quality is undefined.")

    if roe is None:
        warnings.append("ROE is not computable (equity missing or negative).")
    elif roe >= 0.15:
        strengths.insert(0, f"High ROE ({roe:.1%})")
    elif roe < 0.05:
        concerns.insert(0, f"Low ROE ({roe:.1%})")

    return {"metrics": result, "insights": strengths, "warnings": concerns + warnings}


def altman_z_score(figures: CompanyFigures) -> Tuple[Optional[float], Optional[str]]:
    """(z, reason it is missing)."""
    if figures.is_financial:
        return None, "Altman Z-Score is not defined for banks and insurers."
    f, b = figures.flow, figures.balance
    cap = figures.market_cap
    inputs = {
        "total assets": b["assets"], "total liabilities": b["liabilities"],
        "current assets": b["current_assets"], "current liabilities": b["current_liabilities"],
        "retained earnings": b["retained_earnings"], "EBIT": f["ebit"],
        "revenue": f["revenue"], "market cap": cap,
    }
    missing = [name for name, value in inputs.items() if value is None]
    if missing or b["assets"] <= 0 or b["liabilities"] <= 0:
        return None, f"Altman Z-Score needs {', '.join(missing) or 'positive assets and liabilities'}."
    assets = b["assets"]
    z = (
        1.2 * (b["current_assets"] - b["current_liabilities"]) / assets
        + 1.4 * b["retained_earnings"] / assets
        + 3.3 * f["ebit"] / assets
        + 0.6 * (cap / figures.price_fx) / b["liabilities"]
        + f["revenue"] / assets
    )
    return round(z, 2), None


class FinancialRatiosProvider:
    """Loads one company's statements and derives the ratio sets from them."""

    def __init__(self, yfinance_provider, tcmb_provider=None, cpi_provider=None):
        self.yfinance_provider = yfinance_provider
        self.tcmb_provider = tcmb_provider
        self.cpi_provider = cpi_provider
        self._cache: Dict[Tuple[str, str], Tuple[float, CompanyFigures]] = {}

    async def get_figures(self, symbol: str, market: str) -> CompanyFigures:
        key = (symbol.upper(), market)
        cached = self._cache.get(key)
        if cached and time.monotonic() - cached[0] < CACHE_TTL_SECONDS:
            return cached[1]
        figures = await run_blocking(self._load, symbol, market)
        if len(self._cache) >= CACHE_MAX_ENTRIES:
            self._cache.pop(min(self._cache, key=lambda k: self._cache[k][0]))
        self._cache[key] = (time.monotonic(), figures)
        return figures

    def _load(self, symbol: str, market: str) -> CompanyFigures:
        ticker = self.yfinance_provider._get_ticker(symbol, market=market)
        info = dict(ticker.info or {})
        quarterly = {
            "income": ticker.quarterly_income_stmt,
            "cashflow": ticker.quarterly_cashflow,
            "balance": ticker.quarterly_balance_sheet,
        }
        annual = {
            "income": ticker.income_stmt,
            "cashflow": ticker.cashflow,
            "balance": ticker.balance_sheet,
        }
        price_currency, reporting = info.get("currency"), info.get("financialCurrency")
        fx = 1.0
        if price_currency and reporting and price_currency != reporting:
            fx = finite(yf.Ticker(f"{reporting}{price_currency}=X").fast_info.last_price)
            if not fx:
                raise RuntimeError(
                    f"{symbol} reports in {reporting} and trades in {price_currency}, "
                    "and no exchange rate could be fetched to compare the two"
                )
        return build_figures(symbol.upper(), market, info, quarterly, annual, fx)

    async def core_health(self, symbol: str, market: str) -> Dict[str, Any]:
        return core_health(await self.get_figures(symbol, market))

    async def _annual_inflation(self, currency: str) -> Tuple[float, str]:
        """Inflation of the currency the statements are in, not of the exchange."""
        if currency == "TRY":
            result = await self.tcmb_provider.get_inflation_data(inflation_type="tufe", limit=1)
            points = getattr(result, "data", None) or []
            rate = finite(getattr(points[0], "yillik_enflasyon", None)) if points else None
            if rate is None:
                raise DataNotAvailableError(
                    getattr(result, "error_message", None) or "TCMB returned no annual inflation"
                )
            return rate / 100, "TÜFE"
        region = {"USD": "us", "EUR": "eu"}.get(currency)
        if region is None:
            raise DataNotAvailableError(f"no inflation series for {currency}")
        if self.cpi_provider is None:
            from providers.fred_cpi_provider import FredCpiProvider
            self.cpi_provider = FredCpiProvider()
        series = await self.cpi_provider.get_index_series(region)
        last = series.last_month
        year_ago = f"{int(last[:4]) - 1}{last[4:]}"
        if year_ago not in series.values:
            raise DataNotAvailableError(f"no {region.upper()} price index for {year_ago}")
        return series.values[last] / series.values[year_ago] - 1, "CPI-U" if region == "us" else "HICP"

    async def advanced(self, symbol: str, market: str) -> Dict[str, Any]:
        figures = await self.get_figures(symbol, market)
        warnings = list(figures.notes)
        insights: List[str] = []

        z, reason = altman_z_score(figures)
        if reason:
            warnings.append(reason)
        stability = None
        if z is not None:
            stability = "SAFE" if z > 2.99 else "GREY" if z > 1.81 else "DISTRESS"

        revenue = finite(figures.info.get("revenueGrowth"))
        earnings = finite(figures.info.get("earningsGrowth"))
        for name, value in (("revenue", revenue), ("earnings", earnings)):
            if value is None:
                warnings.append(f"Year-over-year {name} growth is not published for {symbol}.")
        real = {"revenue": None, "earnings": None}
        inflation = None
        if revenue is not None or earnings is not None:
            try:
                inflation, index = await self._annual_inflation(figures.currency)
                insights.append(
                    f"Real growth: latest quarter vs the same quarter a year earlier, deflated "
                    f"by {index} ({inflation:.1%}); statements are in {figures.currency}."
                )
                real = {
                    name: (1 + value) / (1 + inflation) - 1 if value is not None else None
                    for name, value in (("revenue", revenue), ("earnings", earnings))
                }
            except Exception as e:
                logger.warning(f"Inflation unavailable for {symbol}: {e}")
                warnings.append(f"Real growth not computed, inflation unavailable: {e}")

        known = [v for v in real.values() if v is not None]
        quality = None
        if known:
            average = sum(known) / len(known)
            quality = ("STRONG" if average > 0.10 else "MODERATE" if average > 0.05
                       else "WEAK" if average > 0 else "NEGATIVE")
        return {
            "metrics": {
                "altman_z_score": z,
                "financial_stability": stability,
                "real_revenue_growth": _rounded(real["revenue"]),
                "real_earnings_growth": _rounded(real["earnings"]),
                "growth_quality": quality,
                "inflation": _rounded(inflation),
                "period": figures.period,
            },
            "insights": insights,
            "warnings": warnings,
        }
