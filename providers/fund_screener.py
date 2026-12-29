"""Rank every TEFAS fund on its returns.

TEFAS answers two bulk questions: the standard period returns of all funds, and the return
of all funds between two dates. Together they cover every sort key here, so a ranking always
runs over the whole list. (Ranking only the 500 best one-year funds, as this tool used to,
hid three quarters of the market from every category and every other sort.)
"""
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from typing import Any, Dict, List, Optional

import borsapy as bp
from borsapy._providers.tefas import get_tefas_provider
from borsapy.exceptions import DataNotAvailableError

from providers.blocking import offloaded

logger = logging.getLogger(__name__)

_ENDPOINT = "fonGetiriBazliBilgiGetir"
RETURN_FIELDS = {
    "return_1m": "getiri1a", "return_3m": "getiri3a", "return_6m": "getiri6a",
    "return_ytd": "getiriyb", "return_1y": "getiri1y", "return_3y": "getiri3y",
    "return_5y": "getiri5y",
}
# TEFAS throttles harder than this once the shared session is busy.
_DETAIL_WORKERS = 8


def fold(text: str) -> str:
    return text.replace("İ", "i").replace("I", "ı").lower()


def is_closed(row: Dict[str, Any]) -> bool:
    """A closed fund stays listed with every return at exactly zero."""
    return not row.get("tefasDurum") and not any(row.get(key) for key in RETURN_FIELDS.values())


class FundScreener:
    def _bulk(self, fund_type: str, **query) -> List[Dict[str, Any]]:
        return get_tefas_provider()._post_json_v2(
            _ENDPOINT, {"fonTipi": fund_type, "dil": "TR", **query}, _ENDPOINT
        )

    def _table(self, fund_type: str) -> List[Dict[str, Any]]:
        # TEFAS answers "Sistem Hatası" unless all seven periods are asked for.
        periods = {f"donemGetiri{key.removeprefix('getiri')}": "1" for key in RETURN_FIELDS.values()}
        rows = self._bulk(fund_type, calismaTipi=2, **periods)
        # Dates without a price fall back to the last one before them.
        today = date.today()
        week = self._bulk(
            fund_type, calismaTipi=1,
            basTarih=(today - timedelta(days=7)).strftime("%Y%m%d"), bitTarih=today.strftime("%Y%m%d"),
        )
        weekly = {row["fonKodu"]: row.get("getiriOrani") for row in week}
        return [
            {
                "code": row["fonKodu"],
                "name": row.get("fonUnvan"),
                "category": row.get("fonTurAciklama"),
                "traded_on_tefas": bool(row.get("tefasDurum")),
                "risk": row.get("riskDegeri"),
                "weekly_return": weekly.get(row["fonKodu"]),
                **{name: row.get(key) for name, key in RETURN_FIELDS.items()},
            }
            for row in rows if row.get("fonKodu") and not is_closed(row)
        ]

    @staticmethod
    def _details(code: str) -> Dict[str, Any]:
        try:
            info = bp.Fund(code).info
        except Exception as e:
            logger.warning(f"Fund details failed for {code}: {e}")
            return {}
        return {key: info.get(key) for key in ("daily_return", "fund_size", "investor_count")}

    @offloaded
    def screen(
        self, fund_type: str = "YAT", category: Optional[str] = None,
        min_return_1m: Optional[float] = None, min_return_1y: Optional[float] = None,
        sort_by: str = "return_1y", limit: int = 20,
    ) -> Dict[str, Any]:
        funds = self._table(fund_type)
        if not funds:
            raise DataNotAvailableError(f"TEFAS returned no {fund_type} funds")

        if category:
            matching = [f for f in funds if fold(category) in fold(f["category"] or "")]
            if not matching:
                known = sorted({f["category"] for f in funds if f["category"]})
                raise ValueError(f"No {fund_type} category matches '{category}'. Categories: {', '.join(known)}")
            funds = matching
        for field, minimum in (("return_1m", min_return_1m), ("return_1y", min_return_1y)):
            if minimum is not None:
                funds = [f for f in funds if f[field] is not None and f[field] >= minimum]

        ranked = sorted(
            (f for f in funds if f[sort_by] is not None), key=lambda f: f[sort_by], reverse=True
        )
        top = ranked[:limit]
        with ThreadPoolExecutor(max_workers=_DETAIL_WORKERS) as pool:
            details = list(pool.map(self._details, [f["code"] for f in top]))
        warnings = []
        failed = [f["code"] for f, detail in zip(top, details) if not detail]
        if failed:
            warnings.append(f"Size, investor count and daily return could not be fetched for: {', '.join(failed)}")
        if not top:
            warnings.append("No fund meets these filters.")
        elif not all(f["traded_on_tefas"] for f in top):
            warnings.append("traded_on_tefas=False: not sold on the TEFAS/BEFAS platform, only through the founder "
                "or to eligible investors.")
        return {
            "funds": [{**f, **detail} for f, detail in zip(top, details)],
            "total_count": len(ranked), "warnings": warnings,
        }
