"""What-If Exit Counterfactual Lab over closed `TraceStore` positions and 1m replay bars."""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from astra_backend.execution.exit_kernel import (
    compute_tp1_breakeven_sl,
    evaluate_chandelier_4h_step,
    evaluate_time_stop_and_decay,
)


SUPPORTED_EXIT_POLICIES: tuple[str, ...] = (
    "managed_4tier",
    "chandelier_4h",
    "tp1_be_runner",
    "fixed_rr_2r",
)


def _norm_side(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    if s in ("long", "buy", "多"):
        return "long"
    if s in ("short", "sell", "空"):
        return "short"
    return ""


def _safe_float(val: Any, default: float = 0.0) -> float:
    if isinstance(val, bool) or val is None:
        return default
    try:
        f = float(val)
        return default if f != f else f
    except (TypeError, ValueError):
        return default


def _realized_r(side: str, entry_px: float, exit_px: float, one_r: float, cost_bps: float) -> float:
    if one_r <= 0 or entry_px <= 0:
        return 0.0
    raw = (exit_px - entry_px) if side == "long" else (entry_px - exit_px)
    cost_px = entry_px * max(0.0, cost_bps) / 10_000.0
    return (raw - cost_px) / one_r


def simulate_exit_policy_on_bars(
    position: Mapping[str, Any],
    bars: Sequence[Mapping[str, Any]],
    policy: str,
    *,
    round_trip_cost_bps: float = 12.0,
    atr_4h_mult: float = 3.5,
) -> Optional[Dict[str, Any]]:
    """Counterfactually replay one closed position over OHLC bars under ``policy``."""
    side = _norm_side(position.get("pos_side") or position.get("side"))
    entry_px = _safe_float(position.get("open_px") or position.get("entry_px"))
    init_sl = _safe_float(position.get("initial_sl_px"))
    if side not in ("long", "short") or entry_px <= 0 or init_sl <= 0 or not bars:
        return None
    one_r = abs(entry_px - init_sl)
    if one_r <= 1e-12:
        return None

    open_ts_ms = int(_safe_float(position.get("open_ts_ms")))
    is_long = side == "long"
    sl = init_sl
    tp1_px = entry_px + (1.5 * one_r if is_long else -1.5 * one_r)
    tp_2r = entry_px + (2.0 * one_r if is_long else -2.0 * one_r)
    tp_runner = entry_px + (3.0 * one_r if is_long else -3.0 * one_r)

    scaled_out = False
    leg1_r = 0.0
    hwm = entry_px
    lwm = entry_px
    mfe_r = 0.0
    exit_px = _safe_float(bars[-1].get("close") or bars[-1].get("c"), entry_px)
    exit_reason = "window_end"
    est_atr_4h = one_r / 2.5

    for bar in bars:
        high = _safe_float(bar.get("high") or bar.get("h"), entry_px)
        low = _safe_float(bar.get("low") or bar.get("l"), entry_px)
        close = _safe_float(bar.get("close") or bar.get("c"), entry_px)
        ts_ms = int(_safe_float(bar.get("ts_ms") or bar.get("ts")))

        hwm = max(hwm, high)
        lwm = min(lwm, low)
        fav = hwm if is_long else lwm
        cur_mfe_r = ((fav - entry_px) if is_long else (entry_px - fav)) / one_r
        mfe_r = max(mfe_r, cur_mfe_r)

        # Conservative intrabar stop check before favorable target fill
        stop_hit = (low <= sl) if is_long else (high >= sl)
        if stop_hit:
            exit_px = sl
            exit_reason = "breakeven" if scaled_out else "hard_stop"
            break

        if policy == "fixed_rr_2r":
            if (is_long and high >= tp_2r) or (not is_long and low <= tp_2r):
                exit_px = tp_2r
                exit_reason = "fixed_tp_2r"
                break
            continue

        if policy == "chandelier_4h":
            step = evaluate_chandelier_4h_step(
                is_long=is_long,
                cur_px=close,
                watermark_px=hwm if is_long else lwm,
                old_sl_px=sl,
                atr_4h=est_atr_4h,
                trail_mult=atr_4h_mult,
                intrabar_extreme_px=high if is_long else low,
            )
            if step.sl_tightened and step.new_sl > 0:
                sl = step.new_sl
            continue

        # TP1 scale-out + BE stop for both tp1_be_runner and managed_4tier
        if not scaled_out and ((is_long and high >= tp1_px) or (not is_long and low <= tp1_px)):
            scaled_out = True
            leg1_r = _realized_r(side, entry_px, tp1_px, one_r, round_trip_cost_bps)
            be_sl = compute_tp1_breakeven_sl(
                entry_px=entry_px,
                initial_stop_px=init_sl,
                is_long=is_long,
            )
            if be_sl > 0:
                sl = max(sl, be_sl) if is_long else min(sl, be_sl)

        if policy == "tp1_be_runner":
            if scaled_out and ((is_long and high >= tp_runner) or (not is_long and low <= tp_runner)):
                exit_px = tp_runner
                exit_reason = "tp_runner"
                break
            continue

        # managed_4tier: ratchet + time-stop / decay
        if policy == "managed_4tier":
            if cur_mfe_r >= 2.2:
                lock = entry_px + (1.2 * one_r if is_long else -1.2 * one_r)
                sl = max(sl, lock) if is_long else min(sl, lock)
            elif cur_mfe_r >= 1.5 and not scaled_out:
                lock = entry_px + (0.6 * one_r if is_long else -0.6 * one_r)
                sl = max(sl, lock) if is_long else min(sl, lock)

            if open_ts_ms > 0 and ts_ms > open_ts_ms:
                held_h = (ts_ms - open_ts_ms) / 3_600_000.0
                td = evaluate_time_stop_and_decay(
                    entry_px=entry_px,
                    cur_px=close,
                    initial_stop_px=init_sl,
                    old_sl_px=sl,
                    is_long=is_long,
                    held_hours=held_h,
                    max_hold_hours=24.0,
                    atr_ref=one_r,
                    time_stop_band=0.45,
                )
                if td.time_stop_due:
                    exit_px = close
                    exit_reason = "time_stop"
                    break
                if td.tightened_sl is not None:
                    sl = td.tightened_sl

    leg2_r = _realized_r(side, entry_px, exit_px, one_r, round_trip_cost_bps)
    net_r = (0.5 * leg1_r + 0.5 * leg2_r) if scaled_out else leg2_r
    give_back_r = max(0.0, mfe_r - net_r)
    return {
        "policy": policy,
        "exit_px": round(exit_px, 8),
        "exit_reason": exit_reason,
        "net_r": round(net_r, 4),
        "mfe_r": round(mfe_r, 4),
        "give_back_r": round(give_back_r, 4),
        "scaled_out": scaled_out,
    }


def _max_drawdown_r(r_series: Iterable[float]) -> float:
    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    for r in r_series:
        equity += float(r)
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    return round(max_dd, 4)


def run_what_if_exit_lab(
    *,
    trace_store: Any = None,
    warehouse: Any = None,
    account_key: Optional[str] = None,
    venue: Optional[str] = None,
    environment: Optional[str] = None,
    limit: int = 100,
    policies: Sequence[str] = SUPPORTED_EXIT_POLICIES,
    round_trip_cost_bps: float = 12.0,
    atr_4h_mult: float = 3.5,
    positions: Optional[Sequence[Mapping[str, Any]]] = None,
    bars_by_uid: Optional[Mapping[str, Sequence[Mapping[str, Any]]]] = None,
) -> Dict[str, Any]:
    """Replay closed positions across exit policies and quantify expectancy & give-back deltas."""
    if positions is None:
        if trace_store is None:
            from astra_backend.trace_store import get_trace_store
            trace_store = get_trace_store()
        positions = trace_store.query_closed_positions(
            account_key=account_key,
            venue=venue,
            environment=environment,
            limit=limit,
        )

    actual_rs: List[float] = []
    actual_gb: List[float] = []
    per_policy: Dict[str, List[Dict[str, Any]]] = {p: [] for p in policies}

    history = dict(bars_by_uid or {})
    if warehouse is not None:
        from astra_backend.editions import active_venue

        source = venue or active_venue()
        windows = {}
        for pos in positions:
            if not isinstance(pos, Mapping):
                continue
            uid = str(pos.get("position_uid") or "")
            opened = int(_safe_float(pos.get("open_ts_ms")))
            closed = int(_safe_float(pos.get("close_ts_ms"))) or (opened + 24 * 3_600_000)
            if uid and uid not in history and pos.get("inst_id") and opened > 0:
                windows[uid] = (pos.get("venue") or source, pos["inst_id"], opened, closed + 3_600_000)
        try:
            history.update(warehouse.query_windows("1m", windows))
        except OverflowError:
            return {"available": False, "reason": "candle_budget_exceeded", "evaluated_positions": 0, "policies": []}

    for pos in positions:
        if not isinstance(pos, Mapping):
            continue
        uid = str(pos.get("position_uid") or "")
        bars = history.get(uid)
        if not bars:
            continue

        side = _norm_side(pos.get("pos_side"))
        open_px = _safe_float(pos.get("open_px"))
        init_sl = _safe_float(pos.get("initial_sl_px"))
        close_px = _safe_float(pos.get("close_px"))
        one_r = abs(open_px - init_sl)
        if one_r <= 1e-12 or open_px <= 0 or close_px <= 0 or side not in ("long", "short"):
            continue
        act_r = _realized_r(side, open_px, close_px, one_r, round_trip_cost_bps)
        actual_rs.append(act_r)
        if pos.get("give_back_r") is not None:
            actual_gb.append(_safe_float(pos.get("give_back_r")))

        for pol in policies:
            sim = simulate_exit_policy_on_bars(
                pos, bars, pol, round_trip_cost_bps=round_trip_cost_bps, atr_4h_mult=atr_4h_mult,
            )
            if sim is not None:
                per_policy[pol].append(sim)

    actual_mean_r = round(sum(actual_rs) / len(actual_rs), 4) if actual_rs else 0.0
    actual_avg_gb = round(sum(actual_gb) / len(actual_gb), 4) if actual_gb else None

    policy_reports: List[Dict[str, Any]] = []
    for pol in policies:
        rows = per_policy.get(pol) or []
        rs = [r["net_r"] for r in rows]
        gbs = [r["give_back_r"] for r in rows]
        n = len(rows)
        mean_r = round(sum(rs) / n, 4) if n else 0.0
        avg_gb = round(sum(gbs) / n, 4) if n else 0.0
        wins = sum(1 for x in rs if x > 0)
        policy_reports.append({
            "policy": pol,
            "sample_count": n,
            "win_rate_pct": round(wins / n * 100.0, 2) if n else 0.0,
            "mean_r": mean_r,
            "delta_expectancy_r": round(mean_r - actual_mean_r, 4) if n and actual_rs else 0.0,
            "avg_give_back_r": avg_gb,
            "give_back_improvement_r": (
                round(actual_avg_gb - avg_gb, 4) if (actual_avg_gb is not None and n) else None
            ),
            "max_drawdown_r": _max_drawdown_r(rs),
        })

    return {
        "evaluated_positions": len(actual_rs),
        "actual_baseline": {
            "sample_count": len(actual_rs),
            "mean_r": actual_mean_r,
            "avg_give_back_r": actual_avg_gb,
            "max_drawdown_r": _max_drawdown_r(actual_rs),
        },
        "policies": policy_reports,
    }
