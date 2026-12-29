"""Owner earnings, a real-terms DCF and the margin of safety.

Owner Earnings = net income + depreciation - capex - additional working capital, over the
last twelve months and in the currency the share trades in. The DCF discounts it at a real
rate (Fisher), so inflation never enters the cash flows.
"""
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

import yfinance as yf

from providers.blocking import run_blocking
from providers.financial_ratios_provider import CompanyFigures, FinancialRatiosProvider, finite

logger = logging.getLogger(__name__)

RISK_PREMIUM = 0.10
FORECAST_YEARS = 5
MAX_REAL_GROWTH = 0.03
US_EXPECTED_INFLATION = 0.025      # the Fed's 2% target plus the usual CPI-PCE wedge
PARAMETER_TTL_SECONDS = 3600

# Discount to intrinsic value demanded for a strong / average / weak moat.
REQUIRED_MARGIN = {"strong": 0.50, "average": 0.60, "weak": 0.70}


def owner_earnings(figures: CompanyFigures) -> Tuple[Optional[float], List[str]]:
    """(owner earnings in the trading currency, missing components)."""
    f = figures.flow
    missing = [k for k in ("net_income", "depreciation", "capex") if f[k] is None]
    if missing:
        return None, missing
    value = (f["net_income"] + f["depreciation"] - abs(f["capex"])
             + (f["working_capital_cash"] or 0))
    return value * figures.price_fx, []


def intrinsic_value(annual: float, discount: float, growth: float, terminal: float) -> float:
    """Present value of five growing years plus a perpetuity, all in real terms."""
    if discount <= terminal:
        raise ValueError(
            f"real discount rate {discount:.1%} does not exceed terminal growth {terminal:.1%}"
        )
    years = sum(
        annual * (1 + growth) ** n / (1 + discount) ** n for n in range(1, FORECAST_YEARS + 1)
    )
    last = annual * (1 + growth) ** FORECAST_YEARS
    perpetuity = last * (1 + terminal) / (discount - terminal)
    return years + perpetuity / (1 + discount) ** FORECAST_YEARS


def moat(figures: CompanyFigures) -> str:
    roe = finite(figures.info.get("returnOnEquity"))
    large = 10e9 if figures.price_currency == "USD" else 50e9
    if roe and roe > 0.20 and (figures.market_cap or 0) > large:
        return "strong"
    return "average" if roe and roe > 0.12 else "weak"


def score(oe_yield: Optional[float], margin: Optional[float], required: float) -> str:
    if margin is None or oe_yield is None:
        return "UNKNOWN"
    if oe_yield > 0.10 and margin >= required:
        return "STRONG_BUY"
    if oe_yield > 0.07 or margin >= required - 0.10:
        return "BUY"
    return "HOLD" if margin > 0 else "AVOID"


class BuffettAnalyzerProvider:
    def __init__(self, ratios_provider: FinancialRatiosProvider, tahvil_provider=None,
                 tcmb_provider=None, worldbank_provider=None):
        self.ratios_provider = ratios_provider
        self.tahvil_provider = tahvil_provider
        self.tcmb_provider = tcmb_provider
        self.worldbank_provider = worldbank_provider
        self._parameters: Dict[str, Tuple[float, Dict[str, Any]]] = {}

    async def _nominal_rate(self, market: str) -> float:
        if market == "US":
            def ten_year() -> float:
                history = yf.Ticker("^TNX").history(period="5d")
                return float(history["Close"].dropna().iloc[-1]) / 100
            return await run_blocking(ten_year)
        rate = await self.tahvil_provider.get_10y_tahvil_faizi()
        if not rate:
            raise RuntimeError("no 10-year government bond yield")
        return rate

    async def _expected_inflation(self, market: str) -> float:
        if market == "US":
            return US_EXPECTED_INFLATION
        rate, _ = await self.ratios_provider._annual_inflation("TRY")
        return rate

    async def discount_parameters(self, market: str) -> Dict[str, Any]:
        """Real discount and growth rates. Raises rather than inventing a rate."""
        cached = self._parameters.get(market)
        if cached and time.monotonic() - cached[0] < PARAMETER_TTL_SECONDS:
            return cached[1]
        nominal = await self._nominal_rate(market)
        inflation = await self._expected_inflation(market)
        notes: List[str] = []
        growth = await self.worldbank_provider.get_terminal_growth_rate(
            country_code="US" if market == "US" else "TR", years=10, conservative=True
        )
        if growth is None:
            growth = 0.02
            notes.append("World Bank GDP growth was unavailable; the DCF assumes 2% real growth.")
        parameters = {
            "nominal_rate": nominal,
            "inflation": inflation,
            "discount": (1 + nominal) / (1 + inflation) - 1 + RISK_PREMIUM,
            "growth": min(growth, MAX_REAL_GROWTH),
            "notes": notes,
        }
        if not notes:
            self._parameters[market] = (time.monotonic(), parameters)
        return parameters

    async def analyze(self, symbol: str, market: str) -> Dict[str, Any]:
        figures = await self.ratios_provider.get_figures(symbol, market)
        currency = figures.price_currency
        metrics: Dict[str, Any] = {
            "owner_earnings": None, "oe_yield": None, "dcf_intrinsic_value": None,
            "safety_margin": None, "buffett_score": None,
            "currency": currency, "period": figures.period,
        }
        warnings = list(figures.notes)
        insights: List[str] = []

        def answer() -> Dict[str, Any]:
            return {"metrics": metrics, "insights": insights, "warnings": warnings}

        if figures.is_financial:
            warnings.append(
                f"{figures.symbol} is a bank or insurer: owner earnings and a cash-flow DCF "
                "do not apply to it. Use P/B with ROE (valuation, core_health) instead."
            )
            return answer()

        earnings, missing = owner_earnings(figures)
        if earnings is None:
            warnings.append(f"Owner earnings not computable: {', '.join(missing)} not published.")
            return answer()
        metrics["owner_earnings"] = round(earnings)
        if figures.currency != currency:
            insights.append(
                f"Statements are in {figures.currency}; converted at "
                f"{figures.price_fx:.4f} {currency}."
            )
        cap = figures.market_cap
        oe_yield = earnings / cap if cap else None
        metrics["oe_yield"] = round(oe_yield, 4) if oe_yield is not None else None

        if earnings <= 0:
            metrics["buffett_score"] = "AVOID"
            warnings.append(
                f"Negative owner earnings over the last 12 months ({earnings / 1e6:,.0f}M "
                f"{currency}): no intrinsic value can be derived."
            )
            return answer()

        shares = finite(figures.info.get("sharesOutstanding")) or (
            cap / figures.price if cap and figures.price else None)
        margin = None
        try:
            p = await self.discount_parameters(market)
            value = intrinsic_value(earnings, p["discount"], p["growth"], p["growth"])
            warnings.extend(p["notes"])
            insights.append(
                f"DCF: real discount rate {p['discount']:.1%} (10Y {p['nominal_rate']:.1%}, "
                f"inflation {p['inflation']:.1%}, +{RISK_PREMIUM:.0%} risk premium), "
                f"real growth {p['growth']:.1%}, {FORECAST_YEARS} years plus terminal value."
            )
            if shares:
                per_share = value / shares
                metrics["dcf_intrinsic_value"] = round(per_share, 2)
                if figures.price:
                    margin = (per_share - figures.price) / per_share
                    metrics["safety_margin"] = round(margin, 4)
        except Exception as e:
            logger.warning(f"DCF failed for {symbol}: {e}")
            warnings.append(f"DCF not computed: {e}")

        strength = moat(figures)
        required = REQUIRED_MARGIN[strength]
        metrics["buffett_score"] = score(oe_yield, margin, required)
        insights.append(
            f"Moat estimated as {strength} from ROE and size; a {required:.0%} margin of "
            "safety is required."
        )
        if margin is not None and margin < 0:
            warnings.append(f"The price is {-margin:.0%} above the estimated intrinsic value.")
        return answer()
