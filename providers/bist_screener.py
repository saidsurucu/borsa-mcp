"""Screen every BIST stock on İş Yatırım's screener data.

İş Yatırım answers a query with the stocks that have a value for *every* criterion asked,
so one combined request silently drops loss-makers, non-payers and companies without an
analyst target — 629 stocks shrank to 181. Each criterion is therefore fetched on its own
and joined here, and the filtering happens on the joined table.
"""
import logging
import math
from typing import Any, Dict, Iterable, List, Optional, Tuple

import borsapy as bp
from borsapy._providers.isyatirim_screener import get_screener_provider

from providers.blocking import offloaded

logger = logging.getLogger(__name__)

_EVERYTHING = ("-1000000000000", "1000000000000", "False")

# field -> (İş Yatırım criterion id, multiplier to the unit documented here, description)
FIELDS: Dict[str, Tuple[str, float, str]] = {
    "price": ("7", 1, "Last close, TRY"),
    "market_cap": ("8", 1e6, "Market cap, TRY"),
    "market_cap_usd": ("9", 1e6, "Market cap, USD"),
    "float_ratio": ("11", 1, "Free float, %"),
    "pe": ("28", 1, "Trailing P/E (negative for a loss)"),
    "pb": ("30", 1, "Price/book"),
    "ev_ebitda": ("29", 1, "EV/EBITDA"),
    "ev_sales": ("31", 1, "EV/sales"),
    "pe_hist_avg": ("126", 1, "The stock's own historical average P/E"),
    "pb_hist_avg": ("127", 1, "The stock's own historical average P/B"),
    "dividend_yield": ("36", 1, "Dividends paid this calendar year, or last year's if none "
                                "were paid yet, % of price"),
    "dividend_yield_5y_avg": ("38", 1, "5-year average dividend yield, %"),
    "roe": ("422", 1, "Return on equity, %"),
    "roa": ("423", 1, "Return on assets, %"),
    "net_margin": ("119", 1, "Net margin forecast, % (only the ~70 stocks İş Yatırım covers)"),
    "ebitda_margin": ("120", 1, "EBITDA margin forecast, % (only the ~70 stocks covered)"),
    "return_1d": ("16", 1, "1-day return in TRY, %"),
    "return_1w": ("17", 1, "1-week return in TRY, %"),
    "return_1m": ("18", 1, "1-month return in TRY, %"),
    "return_1y": ("19", 1, "1-year return in TRY, %"),
    "return_ytd": ("20", 1, "Year-to-date return in TRY, %"),
    "relative_return_1m": ("23", 1, "1-month return relative to BIST 100, %"),
    "relative_return_1y": ("24", 1, "1-year return relative to BIST 100, %"),
    "volume_3m": ("26", 1e6, "3-month average daily turnover, USD"),
    "volume_12m": ("27", 1e6, "12-month average daily turnover, USD"),
    "foreign_ratio": ("40", 1, "Foreign ownership of the free float, %"),
    "foreign_ratio_1m_change": ("45", 1, "1-month change in foreign ownership, points"),
    "target_price": ("51", 1, "Analyst target price, TRY (~70 covered stocks)"),
    "upside_potential": ("61", 1, "Upside to the target price, % (~70 covered stocks)"),
}
_LAST_YEAR_DIVIDEND = "33"

# Fields answered by membership rather than by a number.
MEMBERSHIP_FIELDS = {
    "index": "BIST index code, e.g. XU030, XU100, XBANK, XUTEK (eq only)",
    "recommendation": "İş Yatırım analyst recommendation: AL (buy), TUT (hold), SAT (sell) (eq only)",
}
OPERATORS = ("eq", "gt", "lt", "btwn")

# Shown for every stock, whatever was filtered on.
BASE_FIELDS = ("price", "return_1d", "market_cap", "pe", "pb", "dividend_yield", "volume_3m")

# preset -> (description, filters, sort field, descending)
Preset = Tuple[str, List[List[Any]], str, bool]
PRESETS: Dict[str, Preset] = {
    "value_stocks": ("P/E 0-15 and P/B below 3",
                     [["btwn", ["pe", 0, 15]], ["btwn", ["pb", 0, 3]]], "market_cap", True),
    "low_pe": ("P/E between 0 and 10, cheapest first",
               [["btwn", ["pe", 0, 10]]], "pe", False),
    "dividend_stocks": ("Dividend yield of 3% or more",
                        [["gt", ["dividend_yield", 3]]], "market_cap", True),
    "high_dividend_yield": ("Dividend yield of 5% or more, highest first",
                            [["gt", ["dividend_yield", 5]]], "dividend_yield", True),
    "large_cap": ("Market cap above TRY 25bn", [["gt", ["market_cap", 25e9]]], "market_cap", True),
    "mid_cap": ("Market cap TRY 5-25bn",
                [["btwn", ["market_cap", 5e9, 25e9]]], "market_cap", True),
    "small_cap": ("Market cap below TRY 5bn", [["lt", ["market_cap", 5e9]]], "market_cap", True),
    "blue_chip": ("BIST 30 constituents", [["eq", ["index", "XU030"]]], "market_cap", True),
    "tech_sector": ("BIST Technology index (XUTEK)",
                    [["eq", ["index", "XUTEK"]]], "market_cap", True),
    "financial_sector": ("BIST Financials index (XUMAL)",
                         [["eq", ["index", "XUMAL"]]], "market_cap", True),
    "energy_sector": ("BIST Electricity index (XELKT)",
                      [["eq", ["index", "XELKT"]]], "market_cap", True),
    "momentum": ("Beat BIST 100 by 20 points or more over a year",
                 [["gt", ["relative_return_1y", 20]]], "relative_return_1y", True),
    "top_gainers": ("Up on the last session, largest gain first",
                    [["gt", ["return_1d", 0]]], "return_1d", True),
    "top_losers": ("Down on the last session, largest loss first",
                   [["lt", ["return_1d", 0]]], "return_1d", False),
    "most_active": ("Highest 3-month average turnover first", [], "volume_3m", True),
    "high_volume": ("3-month average turnover above USD 10m a day",
                    [["gt", ["volume_3m", 10e6]]], "volume_3m", True),
    "low_volume": ("3-month average turnover below USD 1m a day",
                   [["lt", ["volume_3m", 1e6]]], "volume_3m", True),
    "high_roe": ("Return on equity of 15% or more", [["gt", ["roe", 15]]], "roe", True),
    "high_net_margin": ("Forecast net margin of 15% or more (covered stocks)",
                        [["gt", ["net_margin", 15]]], "net_margin", True),
    "high_return": ("1-year return of 50% or more", [["gt", ["return_1y", 50]]], "return_1y", True),
    "high_upside": ("20% or more below the analyst target",
                    [["gt", ["upside_potential", 20]]], "upside_potential", True),
    "low_upside": ("Trading at or above the analyst target",
                   [["lt", ["upside_potential", 0]]], "upside_potential", False),
    "high_foreign_ownership": ("Foreign ownership of 40% or more",
                               [["gt", ["foreign_ratio", 40]]], "foreign_ratio", True),
    "buy_recommendation": ("İş Yatırım rates it AL (buy)",
                           [["eq", ["recommendation", "AL"]]], "upside_potential", True),
    "sell_recommendation": ("İş Yatırım rates it SAT (sell)",
                            [["eq", ["recommendation", "SAT"]]], "market_cap", True),
}


def _number(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def parse_filters(filters: Any) -> List[Tuple[str, str, List[Any]]]:
    """[["gt", ["market_cap", 1e10]], ...] -> [(op, field, values)], or a clear error."""
    if isinstance(filters, (list, tuple)) and filters and isinstance(filters[0], str):
        filters = [filters]            # one bare filter, not wrapped in a list
    parsed = []
    for item in filters:
        try:
            op, operand = item
            field, *values = operand
        except (TypeError, ValueError):
            raise ValueError(
                f"Malformed filter {item!r}. Write each as [operator, [field, value]], "
                'e.g. [["lt", ["pe", 10]], ["btwn", ["market_cap", 5000000000, 25000000000]]]'
            ) from None
        if op not in OPERATORS:
            raise ValueError(f"Unknown operator '{op}'. Use one of: {', '.join(OPERATORS)}")
        if field in MEMBERSHIP_FIELDS:
            if op != "eq" or len(values) != 1:
                raise ValueError(f"'{field}' takes the form [\"eq\", [\"{field}\", value]]")
        elif field not in FIELDS:
            raise ValueError(
                f"Unknown BIST filter field '{field}'. Available: "
                f"{', '.join([*FIELDS, *MEMBERSHIP_FIELDS])}"
            )
        else:
            values = [_number(v) for v in values]
            if None in values or len(values) != (2 if op == "btwn" else 1):
                raise ValueError(
                    f"'{op}' on '{field}' needs {'two numbers' if op == 'btwn' else 'one number'}"
                )
        parsed.append((op, field, values))
    return parsed


def _criterion(criterion: str, recommendation: Optional[str] = None) -> List[Dict[str, Any]]:
    return get_screener_provider().screen(
        criterias=[(criterion, *_EVERYTHING)], recommendation=recommendation
    )


def load_table(fields: Iterable[str]) -> Dict[str, Dict[str, Any]]:
    """symbol -> {name, field: value}, for every listed stock. borsapy caches 15 minutes."""
    table: Dict[str, Dict[str, Any]] = {}
    for field in dict.fromkeys(["market_cap", *fields]):
        criterion, factor, _ = FIELDS[field]
        for row in _criterion(criterion):
            entry = table.setdefault(row["symbol"], {"name": row.get("name") or None})
            value = _number(row.get(f"criteria_{criterion}"))
            entry[field] = round(value * factor, 4) if value is not None else None
    if not table:
        raise RuntimeError("İş Yatırım's screener returned no stocks")

    if "dividend_yield" in fields:
        for row in _criterion(_LAST_YEAR_DIVIDEND):
            entry = table.get(row["symbol"])
            if entry is not None and not entry.get("dividend_yield"):
                entry["dividend_yield"] = _number(row.get(f"criteria_{_LAST_YEAR_DIVIDEND}"))

    for entry in table.values():
        # The feed's own ways of saying "not applicable": a zero target price, and -100
        # for the EV/sales of a bank.
        if entry.get("ev_sales") is not None and entry["ev_sales"] <= -100:
            entry["ev_sales"] = None
        if entry.get("ev_ebitda") == 0:
            entry["ev_ebitda"] = None
        if entry.get("target_price") == 0:
            entry["target_price"] = None
        if entry.get("upside_potential") == -100:
            entry["upside_potential"] = None
    return table


def _members(field: str, value: Any) -> set:
    if field == "recommendation":
        rating = str(value).upper()
        if rating not in ("AL", "TUT", "SAT"):
            raise ValueError("recommendation is AL (buy), TUT (hold) or SAT (sell)")
        return {row["symbol"] for row in _criterion("7", recommendation=rating)}
    code = str(value).upper()
    try:
        members = set(bp.Index(code).component_symbols or [])
    except Exception as e:
        raise ValueError(f"Constituents of index '{code}' could not be read: {e}") from e
    if not members:
        raise ValueError(f"No constituents are published for index '{code}'")
    return members


def _matches(op: str, value: Optional[float], wanted: List[float]) -> bool:
    if value is None:
        return False
    if op == "gt":
        return value >= wanted[0]
    if op == "lt":
        return value <= wanted[0]
    if op == "btwn":
        return min(wanted) <= value <= max(wanted)
    return value == wanted[0]


class BistScreener:
    @offloaded
    def screen(self, preset: Optional[str], filters: Any, limit: int) -> Dict[str, Any]:
        description, sort_field, descending = None, "market_cap", True
        if preset is not None:
            if preset not in PRESETS:
                raise ValueError(
                    f"Preset '{preset}' is not available for BIST. Available: {', '.join(PRESETS)}"
                )
            description, filters, sort_field, descending = PRESETS[preset]
        conditions = parse_filters(filters) if filters else []

        numeric = [c for c in conditions if c[1] in FIELDS]
        shown = list(dict.fromkeys([*BASE_FIELDS, *(c[1] for c in numeric), sort_field]))
        if any(c[1] == "recommendation" for c in conditions):
            shown = list(dict.fromkeys([*shown, "target_price", "upside_potential"]))
        table = load_table(shown)

        selected = {
            symbol for symbol, entry in table.items()
            if all(_matches(op, entry.get(field), values) for op, field, values in numeric)
        }
        for _, field, values in conditions:
            if field in MEMBERSHIP_FIELDS:
                selected &= _members(field, values[0])

        def order(symbol: str) -> Tuple[bool, float]:
            value = table[symbol].get(sort_field)
            return value is None, (-value if descending else value) if value is not None else 0

        ranked = sorted(selected, key=order)
        return {
            "description": description,
            "filters": filters or None,
            "sorted_by": f"{sort_field} ({'descending' if descending else 'ascending'})",
            "total": len(ranked),
            "stocks": [
                {"symbol": s, "name": table[s]["name"], **{f: table[s].get(f) for f in shown}}
                for s in ranked[:limit]
            ],
        }

    @offloaded
    def metrics(self, symbols: List[str], fields: Iterable[str]) -> Dict[str, Dict[str, Any]]:
        table = load_table(fields)
        return {s: table[s] for s in symbols if s in table}

    @staticmethod
    def documentation() -> Dict[str, Any]:
        return {
            "presets": [
                {"name": name, "description": description, "filters": filters or None}
                for name, (description, filters, _, _) in PRESETS.items()
            ],
            "filters": [
                {"field": field, "description": text} for field, (_, _, text) in FIELDS.items()
            ] + [
                {"field": field, "description": text} for field, text in MEMBERSHIP_FIELDS.items()
            ],
            "examples": [
                '[["btwn", ["pe", 0, 10]], ["gt", ["dividend_yield", 3]]]',
                '[["eq", ["index", "XBANK"]], ["gt", ["roe", 25]]]',
                '[["gt", ["market_cap", 25000000000]], ["lt", ["pb", 1]]]',
            ],
        }
