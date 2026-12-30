"""Account-scoped entry outcomes and independent limit-order counterfactuals. No order APIs."""
from __future__ import annotations

from collections import Counter
from decimal import Decimal
import logging
import sqlite3
import time

from .post_publish_chain import PURE_AI_DIAGNOSTIC_STAGES, classify_pure_ai_stage
from .query_repo import entry_outcomes, minute_prices

_MINUTE = 60_000
_ENTRY_MINUTES = 15
_WINDOW_MINUTES = 60
_ROUND_TRIP_BPS = Decimal("10")
_SIDES = {"BUY_LONG": 1, "SELL_SHORT": -1}
_LOG = logging.getLogger(__name__)


def _outcome(row: dict) -> str:
    status = row["status"]
    if row["order_result"] == 4 or status == "filled":
        return "filled"
    if row["order_result"]:
        return {3: "pending", 2: "canceled", 1: "execution_failed"}[row["order_result"]]
    if status in ("blocked", "rejected"):
        return "gate_blocked" if row["reject_stage"] == "gate" else "execution_failed"
    if status == "wait" and row["action"] == "WAIT":
        return "wait"
    if status in ("selected", "submitted"):
        return "pending"
    return "unknown"


def _replay(row: dict, candles: dict, now: int) -> tuple[str, Decimal | None]:
    """Strict crossing, adverse-first stop, no profit assumed before an intrabar fill."""
    side = _SIDES.get(row["original_action"] or row["action"])
    if not side or row["execution_style"] not in ("pullback_limit", "post_only_maker"):
        return "unsupported", None
    try:
        entry, sl, tp = (Decimal(row[k] or "0") for k in ("entry", "sl", "tp"))
    except ArithmeticError:
        return "unsupported", None
    if not all(v.is_finite() and v > 0 for v in (entry, sl, tp)) or not sl * side < entry * side < tp * side:
        return "unsupported", None
    start = (row["completed_ms"] // _MINUTE + 1) * _MINUTE
    filled = False
    for minute in range(_WINDOW_MINUTES):
        ts = start + minute * _MINUTE
        if ts + _MINUTE > now:
            return "pending", None
        bar = candles.get(ts)
        if not bar:
            return "missing", None
        opening, high, low, close = bar
        if not (0 < low <= min(opening, close) <= max(opening, close) <= high):
            return "missing", None
        adverse, favorable = (low, high) if side == 1 else (high, low)
        was_filled = filled
        if not filled:
            if minute == 0 and opening * side <= entry * side and row["execution_style"] == "post_only_maker":
                return "unfilled", None
            if adverse * side >= entry * side:
                if minute + 1 == _ENTRY_MINUTES:
                    return "unfilled", None
                continue
            filled = True
        if adverse * side <= sl * side:
            exit_px = opening if opening * side < sl * side else sl
            break
        if favorable * side >= tp * side and (was_filled or opening * side <= entry * side or close * side >= tp * side):
            exit_px = tp
            break
    else:
        exit_px = close
    net = (exit_px - entry) * side * 10_000 / entry - _ROUND_TRIP_BPS
    return ("avoided" if net < 0 else "missed" if net > 0 else "flat"), net


def entry_funnel(store, account: str, version: str | None = None, *, now_ms: int | None = None) -> dict:
    now = time.time_ns() // 1_000_000 if now_ms is None else now_ms
    start = now - 86_400_000
    rows = entry_outcomes(store, account, start, now, version)
    counts, reasons, shadow = Counter(), Counter(), Counter()
    divergence_counts = {stage: 0 for stage in PURE_AI_DIAGNOSTIC_STAGES}
    blocked = []
    for row in rows[:2000]:
        stage = _outcome(row)
        counts[stage] += 1
        div_stage = classify_pure_ai_stage(row, [])
        if stage == "filled":
            div_stage = "filled"
        elif stage in ("pending", "canceled"):
            div_stage = "order_unfilled_or_ambiguous"
        elif stage == "wait":
            div_stage = "ai_wait"
        divergence_counts[div_stage] = divergence_counts.get(div_stage, 0) + 1
        if stage == "gate_blocked":
            detail = row["reject_detail"] or ""
            reasons["direction" if detail.startswith("direction_pause:") else
                    "watch" if detail.startswith("entry_watch_") else "other"] += 1
        if stage in ("gate_blocked", "execution_failed") and row["status"] in ("blocked", "rejected") and not row["order_result"]:
            blocked.append(row)

    prices = {}
    warehouse = store.db_path.with_name("candle_warehouse.db")
    if blocked and warehouse.is_file():
        try:
            for venue in {r["venue"] for r in blocked}:
                symbols = {r["inst_id"] for r in blocked if r["venue"] == venue}
                prices[venue] = minute_prices(warehouse, venue, symbols, start, now // _MINUTE * _MINUTE)
        except (sqlite3.Error, ArithmeticError, OSError):
            _LOG.warning("Entry replay candle archive unavailable")
    bps = Counter()
    for row in blocked:
        result, net = _replay(row, prices.get(row["venue"], {}).get(row["inst_id"], {}), now)
        shadow[result] += 1
        if net is not None:
            bps[result] += abs(net)
    return {
        "start_ms": start, "end_ms": now, "truncated": len(rows) > 2000,
        "entries": sum(counts.values()), "counts": dict(counts), "gate_reasons": dict(reasons),
        "stage_taxonomy": list(PURE_AI_DIAGNOSTIC_STAGES),
        "first_divergence_counts": divergence_counts,
        "shared_entries": sum(bool(r["shared"]) for r in rows[:2000]),
        "versions": len({r["strategy_version_id"] for r in rows[:2000]}),
        "shadow": {
            "samples": len(blocked), "counts": dict(shadow),
            "entry_minutes": _ENTRY_MINUTES, "window_minutes": _WINDOW_MINUTES,
            "cost_bps": str(_ROUND_TRIP_BPS),
            "mean_bps": {k: format(bps[k] / shadow[k], ".2f") for k in ("avoided", "missed") if shadow[k]},
        },
    }
