"""Statistical comparison, opportunity-cost attribution, and robustness diagnostics."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict
from decimal import Decimal
import random
from typing import Any

from .simulator import SimTrade

_ZERO = Decimal("0")
STRESS_DAYS = frozenset({"2026-12-17", "2026-12-21"})
TREND_DAYS = frozenset({"2026-12-11", "2026-12-16"})


def _q4(val: Decimal) -> str:
    return format(val.quantize(Decimal("0.0001")), "f")


def _q2(val: Decimal) -> str:
    return format(val.quantize(Decimal("0.01")), "f")


def _daily_pnl(trades: list[SimTrade], *, use_utc: bool = False) -> dict[str, Decimal]:
    by_day: defaultdict[str, Decimal] = defaultdict(lambda: _ZERO)
    for t in trades:
        key = t.decision_day_utc if use_utc else t.decision_day_bjt
        by_day[key] += t.net_pnl
    return dict(by_day)


def _longest_losing_streak(trades: list[SimTrade]) -> int:
    best = cur = 0
    for t in sorted(trades, key=lambda r: (r.closed_ms, r.position_id)):
        if t.net_pnl < 0:
            cur += 1
            best = max(best, cur)
        elif t.net_pnl > 0:
            cur = 0
    return best


def _worst_5pct_day_avg(daily_vals: list[Decimal]) -> Decimal:
    if not daily_vals:
        return _ZERO
    ordered = sorted(daily_vals)
    k = max(1, (len(ordered) + 19) // 20)
    return sum(ordered[:k], _ZERO) / Decimal(k)


def _block_bootstrap_ci(
    days: list[str],
    base_daily: dict[str, Decimal],
    cand_daily: dict[str, Decimal],
    *,
    iterations: int = 2000,
    seed: int = 20261229,
) -> dict[str, Any]:
    """Deterministic daily block-bootstrap 95% CI for cumulative net PnL difference (cand - base)."""
    if not days:
        return {"days": 0, "diff_total": "0.00", "ci95_low": "0.00", "ci95_high": "0.00", "crosses_zero": True}
    diffs = [cand_daily.get(d, _ZERO) - base_daily.get(d, _ZERO) for d in days]
    n = len(diffs)
    rng = random.Random(seed)
    samples: list[Decimal] = []
    for _ in range(iterations):
        total = _ZERO
        for _j in range(n):
            total += diffs[rng.randrange(n)]
        samples.append(total)
    samples.sort()
    lo = samples[int(0.025 * (iterations - 1))]
    hi = samples[int(0.975 * (iterations - 1))]
    obs = sum(diffs, _ZERO)
    return {
        "days": n,
        "diff_total": _q2(obs),
        "ci95_low": _q2(lo),
        "ci95_high": _q2(hi),
        "crosses_zero": bool(lo <= _ZERO <= hi),
    }


def _deduplicate_events(order_events: list[dict[str, Any]], *, event_types: set[str], gap_ms: int = 4 * 3600_000) -> int:
    """Merge consecutive triggers on the same side within `gap_ms` into independent market events."""
    by_side: defaultdict[str, list[int]] = defaultdict(list)
    for ev in order_events:
        if ev.get("event") in event_types and ev.get("side") in ("long", "short"):
            by_side[ev["side"]].append(int(ev.get("decision_ms") or ev.get("ts_ms") or 0))
    count = 0
    for stamps in by_side.values():
        ordered = sorted(stamps)
        if not ordered:
            continue
        count += 1
        prev = ordered[0]
        for ts in ordered[1:]:
            if ts - prev > gap_ms:
                count += 1
            prev = ts
    return count


def summarize_arm(arm_payload: dict[str, Any]) -> dict[str, Any]:
    """Compute core performance, risk, cost, and group breakdown for one simulated arm."""
    trades: list[SimTrade] = arm_payload["trades"]
    wins = [t for t in trades if t.net_pnl > 0]
    losses = [t for t in trades if t.net_pnl < 0]
    total_gross = sum((t.gross_pnl for t in trades), _ZERO)
    total_fees = sum((t.fees for t in trades), _ZERO)
    total_funding = sum((t.funding_pnl for t in trades), _ZERO)
    total_net = sum((t.net_pnl for t in trades), _ZERO)
    exposure_hours = sum((Decimal(t.hold_ms) / Decimal("3600000") for t in trades), _ZERO)
    post_stop_losses = [t for t in trades if t.post_stop_reentry and t.net_pnl < 0]

    daily_bjt = _daily_pnl(trades, use_utc=False)
    daily_utc = _daily_pnl(trades, use_utc=True)

    by_group: dict[str, dict[str, Any]] = {}
    for g in ("both", "1h", "breadth", "none", "unknown"):
        gt = [t for t in trades if t.group == g]
        if gt:
            by_group[g] = {
                "trades": len(gt),
                "wins": sum(1 for t in gt if t.net_pnl > 0),
                "net_pnl": _q2(sum((t.net_pnl for t in gt), _ZERO)),
            }

    best_trade = max((t.net_pnl for t in trades), default=_ZERO)
    ex_stress = sum((t.net_pnl for t in trades if t.decision_day_bjt not in STRESS_DAYS), _ZERO)
    only_stress = sum((t.net_pnl for t in trades if t.decision_day_bjt in STRESS_DAYS), _ZERO)
    trend_days_net = sum((t.net_pnl for t in trades if t.decision_day_bjt in TREND_DAYS), _ZERO)
    trend_days_pos = sum((t.net_pnl for t in trades if t.decision_day_bjt in TREND_DAYS and t.net_pnl > 0), _ZERO)

    lodo_min = None
    lodo_max = None
    if daily_bjt:
        lodo = [total_net - v for v in daily_bjt.values()]
        lodo_min = _q2(min(lodo))
        lodo_max = _q2(max(lodo))

    return {
        "spec": {k: str(v) if isinstance(v, Decimal) else v for k, v in arm_payload["spec"].items()},
        "initial_equity": _q2(arm_payload["initial_equity"]),
        "final_equity": _q2(arm_payload["final_equity"]),
        "realized_net_pnl": _q2(total_net),
        "unrealized_pnl": _q2(arm_payload["unrealized_pnl"]),
        "return_pct": _q2(arm_payload["return_pct"]),
        "max_drawdown_pct": _q2(arm_payload["max_drawdown_pct"]),
        "trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": _q2(Decimal(len(wins)) * Decimal("100") / Decimal(len(trades))) if trades else "0.00",
        "gross_pnl": _q2(total_gross),
        "fees": _q2(total_fees),
        "funding_pnl": _q2(total_funding),
        "exposure_hours": _q2(exposure_hours),
        "longest_losing_streak": _longest_losing_streak(trades),
        "worst_5pct_day_bjt": _q2(_worst_5pct_day_avg(list(daily_bjt.values()))),
        "worst_5pct_day_utc": _q2(_worst_5pct_day_avg(list(daily_utc.values()))),
        "post_stop_reentry_losses": len(post_stop_losses),
        "post_stop_reentry_loss_usdt": _q2(sum((t.net_pnl for t in post_stop_losses), _ZERO)),
        "stress_days_17_21_net": _q2(only_stress),
        "ex_stress_days_net": _q2(ex_stress),
        "trend_days_11_16_net": _q2(trend_days_net),
        "trend_days_11_16_pos_total": _q2(trend_days_pos),
        "drop_best_trade_net": _q2(total_net - best_trade) if trades else "0.00",
        "lodo_net_min": lodo_min,
        "lodo_net_max": lodo_max,
        "by_group": by_group,
        "counts": arm_payload["counts"],
        "open_positions_at_end": arm_payload["open_positions_at_end"],
    }


def compare_arms(sim_output: dict[str, Any], *, baseline_name: str = "A") -> dict[str, Any]:
    """Build structured comparison against frozen baseline A with bootstrap CI and opportunity cost."""
    arms = sim_output["arms"]
    if baseline_name not in arms:
        raise ValueError(f"baseline arm {baseline_name!r} missing")
    base = arms[baseline_name]
    base_trades: list[SimTrade] = base["trades"]
    base_by_key = {(t.cycle_id, t.symbol, t.side): t for t in base_trades}
    base_daily_bjt = _daily_pnl(base_trades, use_utc=False)
    base_daily_utc = _daily_pnl(base_trades, use_utc=True)
    base_trend_pos = sum((t.net_pnl for t in base_trades if t.decision_day_bjt in TREND_DAYS and t.net_pnl > 0), _ZERO)

    summaries = {name: summarize_arm(payload) for name, payload in arms.items()}
    comparisons: dict[str, Any] = {}

    for name, payload in arms.items():
        if name == baseline_name:
            continue
        cand_trades: list[SimTrade] = payload["trades"]
        cand_by_key = {(t.cycle_id, t.symbol, t.side): t for t in cand_trades}
        cand_daily_bjt = _daily_pnl(cand_trades, use_utc=False)
        cand_daily_utc = _daily_pnl(cand_trades, use_utc=True)
        all_days_bjt = sorted(set(base_daily_bjt) | set(cand_daily_bjt))
        all_days_utc = sorted(set(base_daily_utc) | set(cand_daily_utc))

        avoided_losses = _ZERO
        missed_profits = _ZERO
        avoided_count = 0
        missed_count = 0
        for key, bt in base_by_key.items():
            if key not in cand_by_key:
                if bt.net_pnl < 0:
                    avoided_losses += -bt.net_pnl
                    avoided_count += 1
                elif bt.net_pnl > 0:
                    missed_profits += bt.net_pnl
                    missed_count += 1

        new_profits = _ZERO
        new_losses = _ZERO
        new_count = 0
        changed_fill_delta = _ZERO
        changed_fill_count = 0
        for key, ct in cand_by_key.items():
            if key not in base_by_key:
                new_count += 1
                if ct.net_pnl >= 0:
                    new_profits += ct.net_pnl
                else:
                    new_losses += ct.net_pnl
            else:
                bt = base_by_key[key]
                if ct.net_pnl != bt.net_pnl:
                    changed_fill_delta += ct.net_pnl - bt.net_pnl
                    changed_fill_count += 1

        cand_trend_pos = sum((t.net_pnl for t in cand_trades if t.decision_day_bjt in TREND_DAYS and t.net_pnl > 0), _ZERO)
        trend_retention_pct = (
            (cand_trend_pos / base_trend_pos * Decimal("100"))
            if base_trend_pos > 0 else Decimal("100")
        )
        base_n = len(base_trades)
        trade_drop_pct = (
            (Decimal(base_n - len(cand_trades)) / Decimal(base_n) * Decimal("100"))
            if base_n > 0 else _ZERO
        )
        affected_events = _deduplicate_events(
            payload["order_events"],
            event_types={"g_blocked", "g_cancelled_resting", "e_rejected_crossing"},
        ) + _deduplicate_events(
            [e for e in payload["order_events"] if e.get("e_demoted")],
            event_types={"filled", "expired"},
        )

        comparisons[name] = {
            "net_pnl_diff": _q2(payload["realized_net_pnl"] - base["realized_net_pnl"]),
            "return_diff_pct": _q2(payload["return_pct"] - base["return_pct"]),
            "max_dd_diff_pct": _q2(payload["max_drawdown_pct"] - base["max_drawdown_pct"]),
            "trade_count_diff": len(cand_trades) - base_n,
            "trade_drop_pct": _q2(trade_drop_pct),
            "requires_equal_exposure_check": bool(trade_drop_pct > Decimal("30")),
            "independent_affected_events": affected_events,
            "bootstrap_bjt_95ci": _block_bootstrap_ci(all_days_bjt, base_daily_bjt, cand_daily_bjt),
            "bootstrap_utc_95ci": _block_bootstrap_ci(all_days_utc, base_daily_utc, cand_daily_utc),
            "trend_11_16_retention_pct": _q2(trend_retention_pct),
            "trend_retention_pass_80pct": bool(trend_retention_pct >= Decimal("80")),
            "opportunity_cost": {
                "avoided_loss_trades": avoided_count,
                "avoided_losses_usdt": _q2(avoided_losses),
                "missed_profit_trades": missed_count,
                "missed_profits_usdt": _q2(missed_profits),
                "new_or_shifted_trades": new_count,
                "new_profits_usdt": _q2(new_profits),
                "new_losses_usdt": _q2(new_losses),
                "changed_fill_trades": changed_fill_count,
                "changed_fill_delta_usdt": _q2(changed_fill_delta),
            },
        }

    # Explicit concrete scenario traces (Dec 21 SOL, Dec 28 SOL & ETH)
    scenario_traces: dict[str, list[dict[str, Any]]] = {}
    for label, day_str, syms in (
        ("dec21_sol", "2026-12-21", {"SOL"}),
        ("dec28_sol_eth", "2026-12-28", {"SOL", "ETH"}),
    ):
        rows = []
        for arm_name, payload in arms.items():
            matched_trades = [
                {
                    "arm": arm_name,
                    "symbol": t.symbol,
                    "side": t.side,
                    "decision_ms": t.decision_ms,
                    "order_type": t.order_type,
                    "requested_style": t.requested_style,
                    "entry_px": _q4(t.entry_px),
                    "exit_px": _q4(t.exit_px),
                    "net_pnl": _q2(t.net_pnl),
                    "exit_reason": t.exit_reason,
                    "group": t.group,
                    "e_demoted": t.e_demoted,
                }
                for t in payload["trades"]
                if t.decision_day_bjt == day_str and t.symbol in syms
            ]
            rows.extend(matched_trades)
        scenario_traces[label] = rows

    limitations = [
        "Archived-plan replay freezes historical LLM decisions; it cannot simulate new entry_watches proposed after a G pause or altered LLM memory/calibration.",
        "Without L2 orderbook ticks, execution starts at the next whole 1m candle open after decision completion; default limit fill requires strict price-through.",
        "Same-minute SL/TP collisions default to adverse (SL first); touch-fill and stress arms report sensitivity.",
    ]
    cov = sim_output.get("market_coverage") or {}
    if not cov.get("has_mark_1m"):
        limitations.append("1m mark candles unavailable for this site; SL triggers fell back to 1m trade candles.")
    if not cov.get("has_funding_history"):
        limitations.append("Funding settlement history unavailable for this site; simulated funding is 0.")

    return {
        "scope": {k: str(v) if isinstance(v, Decimal) else v for k, v in sim_output["scope"].items()},
        "local_cycles": sim_output["local_cycles"],
        "subscriber_cycles_skipped": sim_output["subscriber_cycles_skipped"],
        "market_coverage": cov,
        "arms": summaries,
        "comparisons_vs_A": comparisons,
        "scenario_traces": scenario_traces,
        "limitations": limitations,
    }


def export_trades_sample(sim_output: dict[str, Any], arm_name: str, *, limit: int = 50) -> list[dict[str, Any]]:
    """Serialize a bounded trade slice for inspection."""
    trades = sim_output["arms"][arm_name]["trades"][:limit]
    return [
        {k: (str(v) if isinstance(v, Decimal) else v) for k, v in asdict(t).items()}
        for t in trades
    ]
