"""TCMB EVDS (Elektronik Veri Dağıtım Sistemi) via borsapy.

Fetching observations needs the free EVDS_API_KEY (borsapy reads it itself); browsing,
search and dashboards do not.

borsapy's own `search()` and `EVDSSeries` find a series by downloading the series list of
all ~700 datagroups, which runs for minutes. TCMB's server-side search answers the same
question in under a second, so every series lookup here goes through it.
"""
import json
import logging
import os
from typing import Any, Dict, List, Optional, Tuple

import borsapy as bp
import pandas as pd
from borsapy.exceptions import DataNotAvailableError

from providers.blocking import offloaded

logger = logging.getLogger(__name__)

# EVDS's Turkish frequency names -> borsapy's, finest first.
FREQUENCIES = {
    "GÜNLÜK": "daily",
    "İŞ GÜNÜ": "workday",
    "HAFTALIK": "weekly",
    "AYDA İKİ KEZ": "biweekly",
    "İKİ HAFTALIK": "biweekly",
    "AYLIK": "monthly",
    "ÜÇ AYLIK": "quarterly",
    "ALTI AYLIK": "semiannual",
    "YILLIK": "annual",
}
_FINEST_FIRST = list(dict.fromkeys(FREQUENCIES.values()))
DEFAULT_DECIMALS = 4   # borsapy rounds to 2, which cuts an exchange rate short


def native_frequency(name: Optional[str]) -> Optional[str]:
    """'HAFTALIK(CUMA)' -> 'weekly'."""
    return FREQUENCIES.get((name or "").split("(")[0].strip())


def _records(frame: Any) -> List[Dict[str, Any]]:
    """DataFrame -> rows with ISO dates and None for gaps."""
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return []
    if not isinstance(frame.index, pd.RangeIndex):
        frame = frame.reset_index()
    frame = frame.copy()
    for column in frame.columns:
        if pd.api.types.is_datetime64_any_dtype(frame[column]):
            frame[column] = frame[column].dt.strftime("%Y-%m-%d")
    # A float column silently turns None back into NaN, hence the cast.
    frame = frame.astype(object).where(frame.notna(), None)
    return frame.to_dict(orient="records")


def _clean(text: Any) -> Any:
    return " ".join(text.split()) if isinstance(text, str) else text


def _pick(rows: List[Dict[str, Any]], fields: Dict[str, str]) -> List[Dict[str, Any]]:
    return [{label: _clean(row.get(key)) for key, label in fields.items()} for row in rows]


_DATAGROUP = {
    "DATAGROUP_CODE": "datagroup_code", "DATAGROUP_TYPE": "name", "DATAGROUP_TYPE_EN": "name_en",
    "FREQUENCY_STR": "frequency", "UNIT_TR": "unit", "DATA_SOURCE": "data_source",
    "LAST_UPDATED": "last_updated",
}
_SERIES = {
    "SERIE_CODE": "series_code", "SERIE_NAME": "name", "SERIE_NAME_ENG": "name_en",
    "FREQUENCY_STR": "frequency", "DEFAULT_AGG_METHOD": "default_aggregation",
}
_FOUND_DATAGROUP = {
    "dataGroupCode": "datagroup_code", "dataGroupType": "name", "dataGroupTypeEng": "name_en",
    "frequencyStr": "frequency",
}
_LOCAL_DATAGROUP = {
    "CODE": "datagroup_code", "NAME_TR": "name", "NAME_EN": "name_en",
    "FREQUENCY_STR": "frequency",
}
_FOUND_SERIES = {
    "serieCode": "series_code", "serieName": "name", "serieNameEng": "name_en",
    "frequencyStr": "frequency", "dataGroupCode": "datagroup_code",
}


class BorsapyEVDSProvider:
    def __init__(self):
        self._client = bp.EVDS()

    @staticmethod
    def _require_key(action: str) -> None:
        if not (os.getenv("EVDS_API_KEY") or "").strip():
            raise ValueError(
                f"EVDS_API_KEY environment variable required for action='{action}'. "
                "Catalog actions (categories, datagroups, series_list, search, "
                "search_server, series_info, dashboards, dashboard) work without a key. "
                "Get a free key at https://evds3.tcmb.gov.tr"
            )

    @staticmethod
    def _listing(action: str, rows: List[Dict[str, Any]], limit: Optional[int], **extra) -> Dict[str, Any]:
        shown = rows[:limit] if limit else rows
        payload = {"sonuc_turu": action, **extra, "kayitlar": shown, "toplam_kayit": len(rows)}
        if len(shown) < len(rows):
            payload["warnings"] = [f"Showing {len(shown)} of {len(rows)} records; raise `limit` for more."]
        return payload

    # --- Catalogue ---

    @offloaded
    def get_categories(self) -> Dict[str, Any]:
        rows = _pick(_records(self._client.categories), {
            "CATEGORY_ID": "category_id", "TOPIC_TITLE_TR": "name", "TOPIC_TITLE_EN": "name_en",
            "DATAGROUP_COUNT": "datagroup_count",
        })
        if not rows:
            raise DataNotAvailableError("EVDS returned no categories")
        return self._listing("categories", rows, None)

    @offloaded
    def get_datagroups(self, category_id: int, limit: Optional[int]) -> Dict[str, Any]:
        rows = _records(self._client.datagroups(category_id))
        if not rows:
            raise DataNotAvailableError(
                f"EVDS has no datagroups under category_id={category_id}; list the categories first"
            )
        return self._listing("datagroups", _pick(rows, _DATAGROUP), limit, parent_id=category_id)

    @offloaded
    def get_series_list(self, datagroup_code: str, limit: Optional[int]) -> Dict[str, Any]:
        rows = _records(self._client.series_in_group(datagroup_code))
        if not rows:
            raise DataNotAvailableError(
                f"EVDS has no series under datagroup_code='{datagroup_code}'"
            )
        return self._listing("series_list", _pick(rows, _SERIES), limit, parent_kod=datagroup_code)

    # --- Search ---

    @staticmethod
    def _found(keyword: str, mode: str, limit: Optional[int], **groups) -> Dict[str, Any]:
        counts = {name: len(rows) for name, rows in groups.items()}
        payload = {
            "keyword": keyword, "mod": mode,
            **{name: rows[:limit] if limit else rows for name, rows in groups.items()},
            "eslesme_sayisi": sum(counts.values()),
        }
        cut = [f"{limit} of {n} {name}" for name, n in counts.items() if limit and n > limit]
        if cut:
            payload["warnings"] = [f"Showing {', '.join(cut)}; raise `limit` for more."]
        elif not payload["eslesme_sayisi"]:
            payload["warnings"] = [
                f"Nothing in the EVDS catalogue matches '{keyword}'. Phrases must match "
                "exactly, so try one word (e.g. 'mevduat', 'enflasyon', 'dollar')."
            ]
        return payload

    @offloaded
    def search(self, keyword: str, scope: str, lang: str, limit: Optional[int]) -> Dict[str, Any]:
        groups: Dict[str, List[Dict[str, Any]]] = {}
        if scope in ("all", "datagroups"):
            frame = self._client.search(keyword, scope="datagroups", lang=lang.lower())
            groups["datagroups"] = _pick(_records(frame), _LOCAL_DATAGROUP)
        if scope in ("all", "series"):
            found = self._client.search_server(keyword).get("series") or []
            groups["series"] = _pick(found, _FOUND_SERIES)
        return self._found(keyword, "catalogue", limit, **groups)

    @offloaded
    def search_server(self, keyword: str, limit: Optional[int]) -> Dict[str, Any]:
        found = self._client.search_server(keyword)
        return self._found(
            keyword, "server", limit,
            datagroups=_pick(found.get("datagroups") or [], _FOUND_DATAGROUP),
            series=_pick(found.get("series") or [], _FOUND_SERIES),
            reports=_pick(found.get("reports") or [], {
                "encodedId": "dashboard_id", "dashboardName": "name", "dashboardNameEn": "name_en",
            }),
        )

    def _series_record(self, code: str) -> Dict[str, Any]:
        wanted = code.strip().upper().replace("_", ".")
        for row in self._client.search_server(wanted).get("series") or []:
            if (row.get("serieCode") or "").upper().replace("_", ".") == wanted:
                return row
        raise DataNotAvailableError(
            f"EVDS has no series '{code}'. Find codes with action='search' or 'series_list'."
        )

    @offloaded
    def get_series_info(self, series_code: str) -> Dict[str, Any]:
        row = self._series_record(series_code)
        group = row.get("dataGroup") or {}
        category = group.get("category") or {}
        payload = {
            "seri_kodu": row["serieCode"],
            "name": _clean(row.get("serieName")),
            "name_en": _clean(row.get("serieNameEng")),
            "native_frequency": native_frequency(row.get("frequencyStr")),
            "default_aggregation": row.get("defaultAggMethod"),
            "unit": group.get("birimi") or None,
            "data_source": row.get("dataSource"),
            "datagroup_kodu": row.get("dataGroupCode"),
            "datagroup_name": _clean(group.get("dataGroupType")),
            "category_id": row.get("categoryId"),
            "category_name": _clean(category.get("topicTitleTR")),
            "last_updated": group.get("lastUpdated"),
            "archived": bool(group.get("isArchive")),
            "metadata_link": row.get("metaDataLink"),
        }
        if payload["archived"]:
            payload["warnings"] = ["This series is archived: it is no longer updated."]
        return payload

    # --- Dashboards ---

    @offloaded
    def list_dashboards(self) -> Dict[str, Any]:
        rows = _pick(_records(self._client.home_page_dashboards()), {
            "encoded_id": "dashboard_id", "name": "name", "name_en": "name_en",
            "chart_count": "chart_count",
        })
        if not rows:
            raise DataNotAvailableError("EVDS returned no dashboards")
        return {"paneller": rows, "toplam_kayit": len(rows)}

    @offloaded
    def get_dashboard(self, name: Optional[str], dashboard_id: Optional[str]) -> Dict[str, Any]:
        """A panel's charts and the series behind each one (the panel itself has no values)."""
        try:
            panel = (
                self._client.dashboard(name) if name else self._client.dashboard_by_id(dashboard_id)
            )
        except Exception as e:
            raise DataNotAvailableError(
                f"EVDS dashboard '{name or dashboard_id}' could not be read ({type(e).__name__}); "
                "list them with action='dashboards' and pass the dashboard_id"
            ) from e
        rows = []
        for chart in panel.get("chartsList") or []:
            for axis in json.loads(chart.get("chartSettings") or "[]"):
                # Series are joined by '#', computed ones follow an '@'.
                codes = (axis.get("serieCodes") or "").split("@")[0].split("#")
                names = (axis.get("serieNames") or "").split("@")[0].split("#")
                rows.extend(
                    {
                        "chart": _clean(chart.get("chartName")),
                        "series_code": code.replace("_", "."),
                        "name": _clean(label),
                    }
                    for code, label in zip(codes, names) if code
                )
        return {
            "dashboard_adi": panel.get("dashboardName"),
            "dashboard_name_en": panel.get("dashboardNameEn"),
            "dashboard_id": panel.get("encodedId"),
            "chart_count": len(panel.get("chartsList") or []),
            "charts": rows,
            "warnings": ["Values are not part of a dashboard; fetch the codes with action='multi_series'."],
        }

    # --- Observations (API key required) ---

    @staticmethod
    def _window(period: Optional[str], start: Optional[str], end: Optional[str]) -> Dict[str, Any]:
        if start or end:
            return {key: value for key, value in (("start", start), ("end", end)) if value}
        return {"period": period or "1y"}

    def _plan(self, codes: List[str], frequency: Optional[str]) -> Tuple[str, List[str], List[str]]:
        """(frequency to ask for, default aggregation per series, notes).

        Left to itself borsapy asks for monthly averages, which turned a month of daily
        exchange rates into two rows.
        """
        records = [self._series_record(code) for code in codes]
        natives = [native_frequency(r.get("frequencyStr")) or "monthly" for r in records]
        coarsest = max(natives, key=_FINEST_FIRST.index)
        notes = []
        if frequency and _FINEST_FIRST.index(frequency) < _FINEST_FIRST.index(coarsest):
            notes.append(f"frequency='{frequency}' is finer than the data; it is published {coarsest}.")
            frequency = None
        if not frequency and len(set(natives)) > 1:
            notes.append(f"The series differ in frequency and were aligned to {coarsest}.")
        archived = [
            r["serieCode"] for r in records if (r.get("dataGroup") or {}).get("isArchive")
        ]
        if archived:
            notes.append(f"Archived, no longer updated: {', '.join(archived)}.")
        return frequency or coarsest, [r.get("defaultAggMethod") or "avg" for r in records], notes

    @staticmethod
    def _published(frame: pd.DataFrame) -> List[Dict[str, Any]]:
        """EVDS returns a row per calendar period, holidays included, with every value blank."""
        return [
            row for row in _records(frame)
            if any(value is not None for key, value in row.items() if key != "Date")
        ]

    @staticmethod
    def _tail(rows: List[Dict[str, Any]], limit: Optional[int], notes: List[str]) -> List[Dict[str, Any]]:
        if limit and len(rows) > limit:
            notes.append(f"Showing the latest {limit} of {len(rows)} observations; raise `limit` for more.")
            return rows[-limit:]
        return rows

    def _download(self, codes, period, start_date, end_date, frequency, aggregation, formula, decimals):
        used, defaults, notes = self._plan(codes, frequency)
        frame = bp.evds_download(
            codes,
            **self._window(period, start_date, end_date),
            frequency=used,
            aggregation=aggregation or defaults,
            formula=formula or "level",
            decimals=DEFAULT_DECIMALS if decimals is None else decimals,
        )
        # Weekly data arrives with bookkeeping columns (YEARWEEK) beside the values.
        wanted = {code.upper().replace("_", ".") for code in codes} | {"VALUE"}
        frame = frame[[c for c in frame.columns if str(c).upper().replace("_", ".") in wanted]]
        rows = self._published(frame)
        if not rows:
            raise DataNotAvailableError(
                f"EVDS has no observations for {', '.join(codes)} in this window."
                + (f" {' '.join(notes)}" if notes else "")
            )
        return rows, used, notes

    @offloaded
    def get_series(
        self, series_code: str, period=None, start_date=None, end_date=None,
        frequency=None, aggregation=None, formula="level", decimals=None, limit=None,
    ) -> Dict[str, Any]:
        self._require_key("series")
        rows, used, notes = self._download(
            [series_code], period, start_date, end_date, frequency, aggregation, formula, decimals
        )
        observations = [
            {"tarih": row["Date"], "deger": next(v for k, v in row.items() if k != "Date")}
            for row in rows
        ]
        observations = self._tail(observations, limit, notes)
        return {
            "seri_kodu": series_code, "formula": formula, "frekans": used,
            "gozlemler": observations, "toplam_gozlem": len(observations), "warnings": notes,
        }

    @offloaded
    def get_multi_series(
        self, series_codes: List[str], period=None, start_date=None, end_date=None,
        frequency=None, aggregation=None, formula="level", decimals=None, limit=None,
    ) -> Dict[str, Any]:
        self._require_key("multi_series")
        rows, used, notes = self._download(
            series_codes, period, start_date, end_date, frequency, aggregation, formula, decimals
        )
        rows = self._tail(rows, limit, notes)
        return {
            "seri_kodlari": series_codes, "formula": formula, "frekans": used,
            "veriler": rows, "toplam_gozlem": len(rows), "warnings": notes,
        }

    @offloaded
    def get_datagroup_data(
        self, datagroup_code: str, period=None, start_date=None, end_date=None,
        frequency=None, aggregation=None, formula="level", decimals=None, limit=None,
    ) -> Dict[str, Any]:
        self._require_key("datagroup_data")
        frame = self._client.datagroup_data(
            datagroup_code, **self._window(period, start_date, end_date), frequency=frequency,
            decimals=DEFAULT_DECIMALS if decimals is None else decimals,
        )
        rows = self._published(frame)
        if not rows:
            raise DataNotAvailableError(
                f"EVDS has no observations for datagroup_code='{datagroup_code}' in this window"
            )
        notes = []
        if aggregation or (formula and formula != "level"):
            notes.append("aggregation and formula do not apply to datagroup_data; raw levels are shown.")
        rows = self._tail(rows, limit, notes)
        return {
            "datagroup_kodu": datagroup_code,
            "seri_sayisi": len(rows[0]) - 1,
            "frekans": frequency or "native",
            "veriler": rows, "toplam_gozlem": len(rows), "warnings": notes,
        }
