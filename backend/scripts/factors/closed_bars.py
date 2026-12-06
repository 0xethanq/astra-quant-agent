"""Canonical closed-candle filtering across live and replay pipelines."""
from __future__ import annotations

from typing import Any, List, Optional, Sequence, Tuple

from astra_backend.math_utils import safe_float

__all__ = ["select_closed_bars", "strip_live_forming_bars"]


def _explicit_confirm_flag(row: Sequence[Any]) -> Optional[str]:
    if len(row) >= 9:
        flag = str(row[8]).strip()
        if flag in ("0", "1"):
            return flag
    return None


def select_closed_bars(
    rows: Optional[Sequence[Sequence[Any]]],
    *,
    interval_ms: int,
    as_of_ms: Optional[int] = None,
    ascending: bool = True,
    limit: Optional[int] = None,
) -> List[List[Any]]:
    """Filter out unclosed forming candles and return closed OHLCV bars."""
    if not rows:
        return []
    valid = [list(r) for r in rows if isinstance(r, (list, tuple)) and len(r) >= 6]
    if not valid:
        return []

    filtered: List[List[Any]] = []
    for row in valid:
        if _explicit_confirm_flag(row) == "0":
            continue
        ts = safe_float(row[0], 0.0)
        if as_of_ms is not None and (ts <= 0 or ts > (as_of_ms - interval_ms)):
            continue
        filtered.append(row)

    has_positive_ts = any(safe_float(r[0], 0.0) > 0 for r in filtered)
    if has_positive_ts:
        dedup: dict[int, List[Any]] = {}
        for row in filtered:
            ts_int = int(safe_float(row[0], 0.0))
            dedup[ts_int] = row
        ordered = [dedup[k] for k in sorted(dedup.keys(), reverse=not ascending)]
    else:
        ordered = list(reversed(filtered)) if ascending else list(filtered)

    if limit is not None and limit > 0:
        return ordered[-limit:] if ascending else ordered[:limit]
    return ordered


def strip_live_forming_bars(
    raw_candles: Optional[Sequence[Sequence[Any]]],
    *,
    interval_ms: Optional[int] = None,
    as_of_ms: Optional[int] = None,
) -> Tuple[List[List[Any]], bool]:
    """Return `(closed_chronological_bars, stripped_any)` from newest-first raw rows."""
    if not raw_candles:
        return [], False
    valid = [list(r) for r in raw_candles if isinstance(r, (list, tuple)) and len(r) >= 6]
    if not valid:
        return [], False

    closed = select_closed_bars(
        valid,
        interval_ms=int(interval_ms or 60_000),
        as_of_ms=as_of_ms,
        ascending=True,
    )
    return closed, len(closed) < len(valid)
