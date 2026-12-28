"""Volume the source never published must not be reported as a number.

No volume series is published for the BIST sub-indices (XHOLD, XULAS, XUSIN, ...); only
XU100 has one. Sources say so in different dialects, and several of them arrive here
looking like measurements:

  * a missing value: ``None`` or NaN
  * a bar with volume ``0``
  * a "no data" marker such as ``1e100``

None of these is an observation. ``0`` reads as *nothing traded in the BIST holding
sector today*, which is false. And a marker did worse than lie: ``HizliBilgi.volume`` is
an ``Optional[int]``, so ``get_quote("XHOLD")`` died with a Pydantic ``int_parsing_size``
error and the sub-index was reported as a *failed symbol* (issue #14, CLAUDE.md #15).

The rule does not key off "is this an index": it keys off what the source actually said,
per symbol, per request.
"""
import math
from typing import Any, Dict, List, Optional

# Real BIST volume peaks around 1e10 lots (XU100 ~ 8e9); a TL-denominated figure
# stays under 1e13. Anything past 1e15 is a marker, not a measurement.
SENTINEL_THRESHOLD = 1e15

NO_VOLUME_WARNING = (
    "Volume is not published for this symbol by the upstream source, so it is reported "
    "as absent rather than as 0. BIST sub-indices (XHOLD, XULAS, XUSIN, ...) carry no "
    "volume history; XU100 does. A zero here would mean 'nothing traded', which is not "
    "what the source said."
)


def sanitize_volume(value: Any) -> Optional[float]:
    """One volume value: the number, or None when the source published none.

    Zero survives: a single zero bar is a real observation (a halted stock, an
    untraded session). Only a whole series with no volume anywhere is evidence that
    the feed carries none — that judgement belongs to ``sanitize_series_volume``.
    """
    if value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(num) or math.isinf(num):
        return None
    if abs(num) >= SENTINEL_THRESHOLD:
        return None
    return value if isinstance(value, int) else num


def sanitize_series_volume(
    rows: List[Dict[str, Any]],
    key: str = "volume",
) -> bool:
    """Clean a bar series' volume in place. Returns True if the feed published any.

    When every bar is zero or missing, the column is nulled out: that pattern is the
    feed saying "I have no volume for this symbol", and forwarding a wall of zeros
    turns its silence into a false statement. When some bars carry volume, individual
    zeros are kept — there they are data.
    """
    if not rows:
        return False

    published = False
    for row in rows:
        clean = sanitize_volume(row.get(key))
        row[key] = clean
        if clean:
            published = True

    if not published:
        for row in rows:
            row[key] = None

    return published
