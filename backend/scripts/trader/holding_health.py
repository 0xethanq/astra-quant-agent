"""Deterministic progress checks shared by mechanical exits and position reviews."""
from __future__ import annotations

from typing import Any, Mapping

from astra_backend.math_utils import safe_float
from scripts.risk_constants import trading_parameter
from scripts.trader.confidence_sizing import CHOP_REGIMES, CHOP_TIME_MULTIPLIER


def holding_health(
    tracker: Mapping[str, Any], *, mark: float, is_long: bool, now: float,
    atr_1h: float = 0.0, time_stop_hours: float | None = None,
    time_stop_band: float | None = None,
) -> dict[str, Any]:
    entry = safe_float(tracker.get("entryPx") or tracker.get("avgPx"))
    stop = safe_float(tracker.get("initialStopPx"))
    sign = 1 if is_long else -1
    risk = sign * (entry - stop) if entry > 0 and stop > 0 else 0.0
    move = sign * (mark - entry) if entry > 0 and mark > 0 else None
    peak = safe_float(tracker.get("highWaterMark" if is_long else "lowWaterMark"))
    current_r = move / risk if risk > 0 and move is not None else None
    peak_r = max(0.0, sign * (peak - entry) / risk) if risk > 0 and peak > 0 else 0.0
    opened_at = safe_float(tracker.get("entryTs"))
    age = (now - opened_at) / 3600 if 0 < opened_at <= now else None
    hours = trading_parameter("ASTRA_TIME_STOP_HOURS") if time_stop_hours is None else time_stop_hours
    hours *= safe_float(tracker.get("time_stop_mult")) or 1.0
    if (tracker.get("market_regime") or tracker.get("entry_regime")) in CHOP_REGIMES:
        hours *= CHOP_TIME_MULTIPLIER
    band = trading_parameter("ASTRA_TIME_STOP_ATR_BAND") if time_stop_band is None else time_stop_band
    reference = safe_float(tracker.get("real_entry_atr")) or atr_1h or safe_float(tracker.get("atr_1h")) or risk
    no_progress = move is not None and move <= max(0.0, band * reference)
    stagnating = hours > 0 and age is not None and age >= hours / 2 and no_progress
    return {
        "hold_hours": age,
        "max_hold_hours": hours,
        "position_stagnation": stagnating,
        "time_stop_due": stagnating and age >= hours,
        "adverse_reversal_warning": current_r is not None and current_r <= -0.55,
        "profit_giveback_warning": current_r is not None and peak_r >= 0.70 and peak_r - current_r >= 0.65,
        "current_r": current_r,
        "initial_risk_px": max(0.0, risk),
    }
