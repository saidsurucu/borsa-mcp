"""BIST financial statements, straight from İş Yatırım's MaliTablo table.

The table is keyed by item code, not by name, and the names repeat: "Finansal Borçlar" is
both the short-term and the long-term loans. Keying rows by name kept whichever came last,
so Turkish Airlines' balance sheet showed 748bn of long-term debt and silently lost the
202bn due within a year. Rows are therefore kept by code, in the order İş Yatırım lists
them, and a repeated name carries the section it belongs to.
"""
import time
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from borsapy._providers.isyatirim import get_isyatirim_provider
from borsapy.exceptions import DataNotAvailableError

from providers.blocking import offloaded

# İş Yatırım's item codes start with the statement they belong to.
STATEMENT_CODES = {"balance": ("1", "2"), "income": ("3",), "cashflow": ("4",)}

# Industrial companies, then banks and insurers: unconsolidated, then consolidated.
_GROUPS = ("XI_29", "UFRS", "UFRS_K")
_PERIODS_PER_CALL = 4
_CACHE_SECONDS = 600

Period = Tuple[int, int]


def candidate_periods(today: date, quarterly: bool, count: int) -> List[Period]:
    """Ended periods, newest first; whether a company has reported one is the source's to say."""
    if not quarterly:
        return [(today.year - 1 - i, 12) for i in range(count)]
    year, quarter = today.year, (today.month - 1) // 3
    if quarter == 0:
        year, quarter = year - 1, 4
    periods = []
    for _ in range(count):
        periods.append((year, quarter * 3))
        year, quarter = (year, quarter - 1) if quarter > 1 else (year - 1, 4)
    return periods


def _number(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def label_rows(items: List[Dict[str, Any]]) -> Dict[str, str]:
    """item code -> a name that is unique within its statement."""
    names = {item["itemCode"]: str(item.get("itemDescTr") or item["itemCode"]) for item in items}
    seen: Dict[str, int] = {}
    for name in names.values():
        seen[name.strip()] = seen.get(name.strip(), 0) + 1

    labels: Dict[str, str] = {}
    used = set()
    section = ""
    for code, name in names.items():
        indented = name[:1] == " "
        if not indented:
            section = name.strip()
        label = name.rstrip()
        if seen[name.strip()] > 1 and indented and section:
            label = f"{label} ({section})"
        if label.strip() in used:
            label = f"{label} [{code}]"
        used.add(label.strip())
        labels[code] = label
    return labels


def build_statement(
    items: List[Dict[str, Any]], values: Dict[str, Dict[Period, Optional[float]]],
    periods: List[Period], quarterly: bool,
) -> Optional[Dict[str, Any]]:
    labels = label_rows(items)
    data = {}
    for code, label in labels.items():
        row = [values.get(code, {}).get(period) for period in periods]
        # İş Yatırım writes 0 for every line a company does not use.
        if any(row):
            data[label] = row
    if not data:
        return None
    return {
        "periods": [f"{y}Q{m // 3}" if quarterly else str(y) for y, m in periods],
        "data": data,
    }


class BistStatements:
    def __init__(self):
        self._cache: Dict[Tuple[str, bool, int], Tuple[float, Dict[str, Any]]] = {}

    def _fetch(self, symbol: str, group: str, periods: List[Period]) -> List[Dict[str, Any]]:
        provider = get_isyatirim_provider()
        # MaliTablo wants all four slots filled.
        padded = periods + [periods[-1]] * (_PERIODS_PER_CALL - len(periods))
        params: Dict[str, Any] = {
            "companyCode": symbol, "exchange": "TRY", "financialGroup": group,
        }
        for i, (year, month) in enumerate(padded, 1):
            params[f"year{i}"], params[f"period{i}"] = year, month
        payload = provider._get(f"{provider.BASE_URL}/Data.aspx/MaliTablo", params=params).json()
        return payload.get("value") or []

    @offloaded
    def load(self, symbol: str, quarterly: bool, count: int = 5) -> Dict[str, Any]:
        """All statements for the newest `count` periods the company has reported."""
        symbol = symbol.upper().replace(".IS", "")
        key = (symbol, quarterly, count)
        cached = self._cache.get(key)
        if cached and time.monotonic() - cached[0] < _CACHE_SECONDS:
            return cached[1]

        # Up to three quarters can have ended without being reported yet.
        candidates = candidate_periods(date.today(), quarterly, count + 3)
        group, items, values, reported = None, [], {}, []
        for start in range(0, len(candidates), _PERIODS_PER_CALL):
            batch = candidates[start:start + _PERIODS_PER_CALL]
            for option in ([group] if group else _GROUPS):
                rows = self._fetch(symbol, option, batch)
                if rows:
                    group = option
                    break
            else:
                if not group:
                    break
            items = items or rows
            for row in rows:
                cells = values.setdefault(row["itemCode"], {})
                for i, period in enumerate(batch, 1):
                    cells[period] = _number(row.get(f"value{i}"))
            found = [p for p in batch if any(cells.get(p) for cells in values.values())]
            if reported and not found:
                break  # before the company's first filing
            reported.extend(found)
            if len(reported) >= count:
                break

        if not reported:
            raise DataNotAvailableError(f"İş Yatırım has no financial statements for {symbol}")
        reported = reported[:count]
        result = {"consolidated": group != "UFRS", "statements": {}}
        for name, prefixes in STATEMENT_CODES.items():
            rows = [item for item in items if str(item["itemCode"]).startswith(prefixes)]
            statement = build_statement(rows, values, reported, quarterly)
            if statement:
                result["statements"][name] = statement
        self._cache[key] = (time.monotonic(), result)
        return result
