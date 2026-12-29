"""Economic calendar, read from doviz.com's calendar page.

borsapy's EconomicCalendar reads the same site but stamps every row of a pane with that
pane's first date heading, so a whole month of releases came back dated two or three days.
The page itself is server-rendered and carries a heading per day; it is parsed here.
"""
import re
import time
from datetime import date
from typing import Any, Dict, List, Optional

import httpx
from borsapy.exceptions import DataNotAvailableError
from bs4 import BeautifulSoup

from providers.blocking import run_blocking

DOVIZ_CALENDAR_URL = "https://www.doviz.com/ekonomik-takvim"
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36"
    )
}
CACHE_SECONDS = 600

# Four tab panes: today, tomorrow, this week, this month. They overlap, so rows are
# de-duplicated.
CALENDAR_CONTAINERS = [f"calendar-content-{i}" for i in range(4)]

TURKISH_MONTHS = {
    "ocak": 1, "şubat": 2, "mart": 3, "nisan": 4, "mayıs": 5, "haziran": 6,
    "temmuz": 7, "ağustos": 8, "eylül": 9, "ekim": 10, "kasım": 11, "aralık": 12,
}

DOVIZ_IMPORTANCE = {"low": "low", "mid": "medium", "high": "high"}
IMPORTANCE_RANK = {"low": 0, "medium": 1, "high": 2}

DOVIZ_COUNTRY_CODES = {
    "Türkiye": "TR",
    "ABD": "US",
    "Euro Bölgesi": "EU",
    "Almanya": "DE",
    "İngiltere": "GB",
    "Japonya": "JP",
    "Çin": "CN",
}


def _parse_turkish_date(text: str) -> Optional[date]:
    """'06 Temmuz 2026' -> date."""
    match = re.match(r"(\d{1,2})\s+(\S+)\s+(\d{4})", text.strip())
    month = TURKISH_MONTHS.get(match.group(2).lower()) if match else None
    return date(int(match.group(3)), month, int(match.group(1))) if month else None


def parse_calendar(html: str) -> List[Dict[str, Any]]:
    soup = BeautifulSoup(html, "html.parser")
    events: Dict[tuple, Dict[str, Any]] = {}
    for container_id in CALENDAR_CONTAINERS:
        container = soup.find(id=container_id)
        if not container:
            continue
        # A pane is a flat run of [date heading, table, date heading, table...]: a row's
        # date is whichever heading most recently preceded it.
        current = None
        for child in container.find_all("div", recursive=False):
            if "text-bold" in (child.get("class") or []):
                current = _parse_turkish_date(child.get_text())
                continue
            table = child.find("table")
            if table is None or current is None:
                continue
            # The served HTML omits <tbody>; header rows use <th> and fall out below.
            for row in table.find_all("tr"):
                cells = [" ".join(td.get_text(" ", strip=True).split()) for td in row.find_all("td")]
                if len(cells) < 7 or not cells[3]:
                    continue
                marker = row.find("span", class_="importance")
                importance = next(
                    (DOVIZ_IMPORTANCE[c] for c in (marker.get("class") if marker else [])
                     if c in DOVIZ_IMPORTANCE),
                    "low",
                )
                clock = re.match(r"\d{1,2}:\d{2}", cells[0])
                event = {
                    "date": current.isoformat(),
                    "time": clock.group(0) if clock else None,
                    "country": DOVIZ_COUNTRY_CODES.get(cells[1]),
                    "event": cells[3],
                    "importance": importance,
                    "actual": cells[4] or None,
                    "forecast": cells[5] or None,
                    "previous": cells[6] or None,
                }
                events[(event["date"], event["time"], cells[1], event["event"])] = event
    return sorted(events.values(), key=lambda e: (e["date"], e["time"] or "", e["country"] or ""))


class BorsapyCalendarProvider:
    """Calendar events for the seven countries the tool serves."""

    _cache: Optional[tuple] = None   # shared: the page is the same for every caller

    async def _events(self) -> List[Dict[str, Any]]:
        cls = type(self)
        if cls._cache and time.monotonic() - cls._cache[0] < CACHE_SECONDS:
            return cls._cache[1]
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            response = await client.get(DOVIZ_CALENDAR_URL, headers=_HEADERS)
            response.raise_for_status()
        # ~1000 rows of BeautifulSoup is CPU-bound; keep it off the event loop.
        events = await run_blocking(parse_calendar, response.text)
        if not events:
            raise RuntimeError("doviz.com's calendar page carried no events; its layout may have changed")
        cls._cache = (time.monotonic(), events)
        return events

    async def get_events(
        self,
        start: date,
        end: date,
        country: Optional[str] = None,
        importance: str = "high",
    ) -> Dict[str, Any]:
        """Events in [start, end] at or above `importance`, plus what the page covers."""
        published = await self._events()
        first, last = published[0]["date"], published[-1]["date"]
        if start.isoformat() > last:
            raise DataNotAvailableError(
                f"The calendar is published through {last}; {start} to {end} is not out yet"
            )
        in_window = [
            e for e in published
            if start.isoformat() <= e["date"] <= end.isoformat()
            and (e["country"] == country if country else e["country"])
        ]
        floor = IMPORTANCE_RANK[importance]
        events = [e for e in in_window if IMPORTANCE_RANK[e["importance"]] >= floor]
        return {
            "events": events,
            "less_important": len(in_window) - len(events),
            "covers": (first, last),
        }
