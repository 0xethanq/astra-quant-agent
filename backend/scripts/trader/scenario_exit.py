"""Entry-time exit rules for range reversion and squeeze breakouts."""
from __future__ import annotations

from astra_backend.math_utils import safe_float
from scripts.factors.closed_bars import select_closed_bars
from scripts.factors.range_repricing import BAR_MS, RANGE_PLAYBOOK


def fixed_range_exit(tracker):
    return (tracker.get("scenario_exit") or {}).get("playbook") == RANGE_PLAYBOOK


def breakout_boundary_valid(level, entry, stop, *, is_long):
    return 0 < stop < level <= entry if is_long else 0 < entry <= level < stop


def scenario_exit_reason(tracker, bars, *, is_long, now_ms, mark, favorable_move):
    """Evaluate the latest closed bar after entry and the range trade's time limit."""
    rule = tracker.get("scenario_exit") or {}
    playbook = rule.get("playbook")
    if playbook not in (RANGE_PLAYBOOK, "squeeze_breakout"):
        return ""
    opened_ms = safe_float(tracker.get("entryTs")) * 1000
    if playbook == RANGE_PLAYBOOK:
        target = safe_float(tracker.get("takeProfitPx"))
        if target > 0 and (mark >= target if is_long else mark <= target):
            return "箱体回归止盈"
    closed = select_closed_bars(bars, interval_ms=BAR_MS, as_of_ms=now_ms, limit=1)
    if closed and opened_ms > 0:
        stamp, _, _, _, close, *_ = closed[-1]
        close_ms = safe_float(stamp) + BAR_MS
        boundary = safe_float(rule.get("invalidation_price"))
        close = safe_float(close)
        if opened_ms < close_ms <= now_ms < close_ms + BAR_MS and boundary > 0 and close > 0:
            if (close < boundary if is_long else close > boundary):
                return "入场结构失效"
    if playbook == RANGE_PLAYBOOK and opened_ms > 0 and now_ms - opened_ms >= 4 * BAR_MS:
        initial_risk = abs(safe_float(tracker.get("entryPx")) - safe_float(tracker.get("initialStopPx")))
        if now_ms - opened_ms >= 8 * BAR_MS or (initial_risk > 0 and favorable_move < initial_risk / 2):
            return "箱体回归时间止损"
    return ""
