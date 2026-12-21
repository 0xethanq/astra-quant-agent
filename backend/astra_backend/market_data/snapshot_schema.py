"""Canonical factor snapshot schema, regime direction mapping, and atomic persistence.

Bridges two historical disconnects:
1. ``factor_library.py`` omitted ``structure_1h``, ``ret_1h_pct``, ``chg_15m_pct``,
   and ``bb_width_history`` needed by ``trigger_scanner.py`` and ``regime.py``.
2. ``regime.py`` emits 4-state regimes (``TREND_EXPANSION`` / ``SQUEEZE_BREAKOUT`` /
   ``CHOP_MEAN_REVERSION`` / ``VOL_SHOCK_CHAOS``) whereas ``trader/factors.py`` and
   ``opportunity_bundle.py`` checked 3-state strings (``BULL_TREND`` / ``BEAR_TREND``).
"""
from __future__ import annotations

import json
import logging
import math
import os
import tempfile
from typing import Any, Dict, List, Optional, Sequence

_logger = logging.getLogger(__name__)


def normalize_regime_direction(
    regime: Any,
    *,
    macro_4h_regime: Any = None,
    trend_4h: Any = None,
    ema_slope: Optional[float] = None,
) -> str:
    """Map either 3-state or 4-state regime vocabularies into canonical direction.

    Returns one of ``"BULL"``, ``"BEAR"``, ``"CHOP"``, ``"VOL_SHOCK"``, ``"UNKNOWN"``.
    """
    r = str(regime or "").strip().upper()
    if "BULL" in r:
        return "BULL"
    if "BEAR" in r:
        return "BEAR"
    if "VOL_SHOCK" in r or "CHAOS" in r:
        return "VOL_SHOCK"
    if "CHOP" in r or "RANGE" in r:
        return "CHOP"
    if r in {"TREND_EXPANSION", "SQUEEZE_BREAKOUT"} or "TREND" in r or "BREAKOUT" in r:
        for hint in (macro_4h_regime, trend_4h):
            h = str(hint or "").strip().upper()
            if "BULL" in h:
                return "BULL"
            if "BEAR" in h:
                return "BEAR"
        if ema_slope is not None:
            try:
                val = float(ema_slope)
                if val > 0:
                    return "BULL"
                if val < 0:
                    return "BEAR"
            except (TypeError, ValueError):
                return "UNKNOWN"
    return "UNKNOWN"


def _bar_close(bar: Any) -> Optional[float]:
    try:
        if isinstance(bar, dict):
            v = float(bar.get("close") or bar.get("c") or 0.0)
        elif isinstance(bar, (list, tuple)) and len(bar) >= 5:
            v = float(bar[4])
        else:
            return None
        return v if v > 0 and math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def _bar_open(bar: Any) -> Optional[float]:
    try:
        if isinstance(bar, dict):
            v = float(bar.get("open") or bar.get("o") or 0.0)
        elif isinstance(bar, (list, tuple)) and len(bar) >= 2:
            v = float(bar[1])
        else:
            return None
        return v if v > 0 and math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def compute_bb_width_history(closes: Sequence[float], *, period: int = 20, max_points: int = 40) -> List[float]:
    """Compute rolling Bollinger Band width (%) history from chronological closes."""
    vals = [float(c) for c in closes if c is not None and float(c) > 0]
    if len(vals) < period:
        return []
    out: List[float] = []
    start_idx = max(period, len(vals) - max_points + 1)
    for end in range(start_idx, len(vals) + 1):
        win = vals[end - period : end]
        mean = sum(win) / period
        if mean <= 0:
            continue
        var = sum((x - mean) ** 2 for x in win) / period
        std = math.sqrt(max(0.0, var))
        width_pct = (4.0 * std / mean) * 100.0
        out.append(round(width_pct, 4))
    return out


def enrich_trigger_fields(
    entry: Dict[str, Any],
    *,
    bars_15m: Optional[Sequence[Any]] = None,
    bars_1h: Optional[Sequence[Any]] = None,
) -> Dict[str, Any]:
    """Populate ``structure_1h``, ``ret_1h_pct``, ``chg_15m_pct`` & ``bb_width_history``.

    Ensures ``factor_library_snapshot.json`` supplies all fields inspected by
    ``event_sentinel.py`` -> ``trigger_scanner.py`` and ``regime.py``.
    """
    if not isinstance(entry, dict):
        return entry

    # 1. 15m bar change %
    if bars_15m:
        latest_15m = bars_15m[-1]
        o15 = _bar_open(latest_15m)
        c15 = _bar_close(latest_15m)
        if o15 and c15:
            entry["chg_15m_pct"] = round(((c15 - o15) / o15) * 100.0, 4)

    # 2. 1H return %, structure_1h, and rolling BB width history
    if bars_1h:
        closes_1h = [c for c in (_bar_close(b) for b in bars_1h) if c is not None]
        latest_1h = bars_1h[-1]
        o1h = _bar_open(latest_1h)
        c1h = _bar_close(latest_1h)
        if o1h and c1h:
            ret_1h = round(((c1h - o1h) / o1h) * 100.0, 4)
            entry["ret_1h_pct"] = ret_1h
            entry["chg_1h_pct"] = ret_1h
        if len(closes_1h) >= 21:
            fast = sum(closes_1h[-7:]) / 7.0
            slow = sum(closes_1h[-21:]) / 21.0
            last_c = closes_1h[-1]
            if last_c > fast > slow:
                entry["structure_1h"] = "BULLISH"
            elif last_c < fast < slow:
                entry["structure_1h"] = "BEARISH"
            else:
                entry["structure_1h"] = "NEUTRAL"
        bb_hist = compute_bb_width_history(closes_1h, period=20, max_points=40)
        if bb_hist:
            entry["bb_width_history"] = bb_hist

    # 3. Canonical directional hint from trend_momentum when bars_1h absent
    tm = entry.get("trend_momentum") if isinstance(entry.get("trend_momentum"), dict) else {}
    if not entry.get("structure_1h") and tm:
        ema_align = str(tm.get("ema_alignment_1h") or tm.get("trend_1h") or "").upper()
        if "BULL" in ema_align or "UP" in ema_align:
            entry["structure_1h"] = "BULLISH"
        elif "BEAR" in ema_align or "DOWN" in ema_align:
            entry["structure_1h"] = "BEARISH"
        else:
            entry["structure_1h"] = "NEUTRAL"
    return entry


def atomic_write_snapshot(path: str, payload: Any) -> bool:
    """Write JSON snapshot atomically via ``tempfile.mkstemp`` + ``os.replace``."""
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".snap-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        return True
    except Exception as exc:
        _logger.warning("Atomic snapshot write failed for %s: %s", path, exc)
        return False
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError as exc:
                _logger.debug("Snapshot temp file cleanup failed: %s", exc)
