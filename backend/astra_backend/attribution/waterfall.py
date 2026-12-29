"""Conservation waterfall, Veto confusion matrix, paired weekly bootstrap CI, and break-even equity."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import random
from typing import Any, Mapping, Optional, Sequence

from astra_backend.exchanges.base import canonical_base
from scripts.backtest.robustness import deflated_sharpe_ratio

_ZERO = Decimal("0")
_BJ_TZ = timezone(timedelta(hours=8))


def _q2(val: Decimal) -> str:
    return format(val.quantize(Decimal("0.01")), "f")


def _q4(val: Decimal) -> str:
    return format(val.quantize(Decimal("0.0001")), "f")


def _q6(val: Decimal) -> str:
    return format(val.quantize(Decimal("0.000001")), "f")


def _dec(val: Any) -> Decimal:
    if val is None or val == "":
        return _ZERO
    return Decimal(str(val))


def _trade_key(tr: Mapping[str, Any]) -> tuple[int, str, str, str]:
    opened = int(tr.get("opened_ts_ms") or tr.get("ts_ms") or 0)
    symbol = canonical_base(str(tr.get("symbol") or tr.get("inst_id") or tr.get("base") or ""))
    side = str(tr.get("pos_side") or tr.get("side") or "").lower()
    origin = str(tr.get("decision_id") or "")
    return (0 if origin else opened, symbol, side, origin or str(tr.get("playbook") or "unspecified"))


def _extract_full_trades(arm: Mapping[str, Any]) -> list[dict[str, Any]]:
    full = arm.get("_full_trades")
    if isinstance(full, list):
        return [t for t in full if isinstance(t, dict) and "net_pnl" in t]
    metrics = arm.get("metrics") or {}
    return [t for t in (metrics.get("trades") or []) if isinstance(t, dict) and "net_pnl" in t]


def _extract_verdict_by_bar_symbol(arm: Mapping[str, Any]) -> tuple[dict[tuple[int, str], str], dict[tuple[int, str], str]]:
    trace = arm.get("_full_decision_trace") if isinstance(arm.get("_full_decision_trace"), list) else (arm.get("decision_trace") or [])
    entry_verdicts: dict[tuple[int, str], str] = {}
    pos_verdicts: dict[tuple[int, str], str] = {}
    for row in trace:
        if not isinstance(row, Mapping):
            continue
        bucket = int(row.get("as_of") or row.get("ts_ms") or 0)
        for key, rev in (row.get("veto_reviews") or {}).items():
            if not isinstance(rev, Mapping):
                continue
            src = str(rev.get("source") or "")
            verdict = "FAIL_CLOSED" if src in {"fail_closed_error", "budget_halted"} else str(rev.get("verdict") or "").upper()
            origin = str(rev.get("decision_id") or "")
            identity = (0, origin) if origin else (bucket, canonical_base(str(key)))
            entry_verdicts[identity] = verdict
        for key, prev in (row.get("position_reviews") or {}).items():
            if not isinstance(prev, Mapping) or prev.get("quant_exit"):
                continue
            verdict = str(prev.get("verdict") or "").upper()
            if verdict in {"CLOSE_THESIS_INVALIDATED", "REDUCE_PARTIAL"}:
                pos_verdicts[(bucket, canonical_base(str(key)))] = verdict
    return entry_verdicts, pos_verdicts


def _weekly_pnl_map(trades: Sequence[Mapping[str, Any]], *, tz: timezone) -> dict[tuple[int, int], Decimal]:
    by_wk: dict[tuple[int, int], Decimal] = defaultdict(lambda: _ZERO)
    for idx, tr in enumerate(trades):
        ts_ms = int(tr.get("ts_ms") or tr.get("close_ts_ms") or tr.get("opened_ts_ms") or 0)
        if ts_ms > 0:
            iso = datetime.fromtimestamp(ts_ms / 1000.0, tz=tz).isocalendar()
            key = (int(iso.year), int(iso.week))
        else:
            key = (0, idx)
        by_wk[key] += _dec(tr.get("net_pnl"))
    return dict(by_wk)


def _daily_pnl_map(trades: Sequence[Mapping[str, Any]], *, tz: timezone) -> dict[str, Decimal]:
    by_day: dict[str, Decimal] = defaultdict(lambda: _ZERO)
    for tr in trades:
        ts_ms = int(tr.get("ts_ms") or tr.get("close_ts_ms") or tr.get("opened_ts_ms") or 0)
        day = datetime.fromtimestamp(ts_ms / 1000.0, tz=tz).date().isoformat() if ts_ms > 0 else "unknown"
        by_day[day] += _dec(tr.get("net_pnl"))
    return dict(by_day)


def _paired_weekly_bootstrap_ci(
    base_trades: Sequence[Mapping[str, Any]],
    ai_trades: Sequence[Mapping[str, Any]],
    *,
    tz: timezone,
    iterations: int = 2000,
    seed: int = 20261230,
) -> dict[str, Any]:
    b_wk = _weekly_pnl_map(base_trades, tz=tz)
    a_wk = _weekly_pnl_map(ai_trades, tz=tz)
    weeks = sorted(set(b_wk) | set(a_wk))
    n = len(weeks)
    if n == 0:
        return {
            "weeks": 0, "diff_total_usdt": "0.00", "ci95_low_usdt": "0.00",
            "ci95_high_usdt": "0.00", "crosses_zero": True, "significant": False,
        }
    diffs = [a_wk.get(w, _ZERO) - b_wk.get(w, _ZERO) for w in weeks]
    rng = random.Random(int(seed))
    samples: list[Decimal] = []
    for _ in range(max(100, int(iterations))):
        acc = _ZERO
        for _j in range(n):
            acc += diffs[rng.randrange(n)]
        samples.append(acc)
    samples.sort()
    lo = samples[int(0.025 * (len(samples) - 1))]
    hi = samples[int(0.975 * (len(samples) - 1))]
    obs = sum(diffs, _ZERO)
    crosses = bool(lo <= _ZERO <= hi)
    return {
        "weeks": n,
        "diff_total_usdt": _q2(obs),
        "ci95_low_usdt": _q2(lo),
        "ci95_high_usdt": _q2(hi),
        "crosses_zero": crosses,
        "significant": bool(n >= 2 and not crosses),
    }


def _slice_delta(
    base_trades: Sequence[Mapping[str, Any]],
    ai_trades: Sequence[Mapping[str, Any]],
    field: str,
) -> dict[str, dict[str, Any]]:
    b_map: dict[str, list[Decimal]] = defaultdict(list)
    a_map: dict[str, list[Decimal]] = defaultdict(list)
    for tr in base_trades:
        b_map[str(tr.get(field) or "UNKNOWN")].append(_dec(tr.get("net_pnl")))
    for tr in ai_trades:
        a_map[str(tr.get(field) or "UNKNOWN")].append(_dec(tr.get("net_pnl")))
    out: dict[str, dict[str, Any]] = {}
    for key in sorted(set(b_map) | set(a_map)):
        b_sum = sum(b_map.get(key, ()), _ZERO)
        a_sum = sum(a_map.get(key, ()), _ZERO)
        out[key] = {
            "baseline_trades": len(b_map.get(key, ())),
            "ai_trades": len(a_map.get(key, ())),
            "baseline_net_pnl_usdt": _q2(b_sum),
            "ai_net_pnl_usdt": _q2(a_sum),
            "delta_usdt": _q2(a_sum - b_sum),
        }
    return out


def compute_ai_attribution(
    *,
    baseline_arm: Mapping[str, Any],
    ai_arm: Mapping[str, Any],
    initial_equity: Decimal | float = Decimal("10000"),
    span_days: int = 30,
    family_trials: int = 1,
    placebo_summary: Optional[dict[str, Any]] = None,
    blind_audit: Optional[dict[str, Any]] = None,
    repeat_stability: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Compute exact conservation waterfall, Veto confusion matrix, net ROI, break-even equity, and stats."""
    eq0 = _dec(initial_equity)
    base_trades = _extract_full_trades(baseline_arm)
    ai_trades = _extract_full_trades(ai_arm)

    b_metrics = baseline_arm.get("metrics") or {}
    a_metrics = ai_arm.get("metrics") or {}
    base_portfolio_net = _dec(b_metrics.get("final_equity") if b_metrics.get("final_equity") is not None else eq0) - eq0
    ai_portfolio_net = _dec(a_metrics.get("final_equity") if a_metrics.get("final_equity") is not None else eq0) - eq0
    delta_portfolio = ai_portfolio_net - base_portfolio_net

    base_by_key: dict[tuple[int, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    ai_by_key: dict[tuple[int, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for tr in base_trades:
        base_by_key[_trade_key(tr)].append(tr)
    for tr in ai_trades:
        ai_by_key[_trade_key(tr)].append(tr)

    entry_verdicts, pos_verdicts = _extract_verdict_by_bar_symbol(ai_arm)

    # 1. Veto confusion matrix & direct veto impact (baseline trades absent in AI arm)
    tp_avoided_cnt = 0
    tp_avoided_usdt = _ZERO
    fp_missed_cnt = 0
    fp_missed_usdt = _ZERO
    fail_closed_dropped_cnt = 0
    fail_closed_dropped_usdt = _ZERO

    # 2. Reduce (0.5x) & Position management direct impact (matched entry trades with altered sizing/exit)
    reduce_cnt = 0
    reduce_avoided_loss = _ZERO
    reduce_forgone_profit = _ZERO
    pos_mgmt_cnt = 0
    pos_mgmt_saved_loss = _ZERO
    pos_mgmt_forgone_profit = _ZERO

    # Sum actual unmatched fills independently of portfolio equity. Do not
    # disguise an unlinked trade or open-position PnL as an AI decision.
    delta_slot_cascade = sum(
        (_dec(r.get("net_pnl")) for k, rows in ai_by_key.items() if k not in base_by_key for r in rows), _ZERO,
    )
    unmatched = _ZERO
    for key, b_rows in base_by_key.items():
        b_pnl = sum((_dec(r.get("net_pnl")) for r in b_rows), _ZERO)
        opened, sym, _side, origin = key
        identity = (0, origin) if b_rows[0].get("decision_id") else (opened, sym)
        v_tag = entry_verdicts.get(identity)
        if key not in ai_by_key:
            if v_tag == "FAIL_CLOSED":
                fail_closed_dropped_cnt += 1
                fail_closed_dropped_usdt += -b_pnl
            elif v_tag == "VETO":
                if b_pnl < 0:
                    tp_avoided_cnt += 1
                    tp_avoided_usdt += -b_pnl
                elif b_pnl > 0:
                    fp_missed_cnt += 1
                    fp_missed_usdt += b_pnl
            elif v_tag in {"APPROVE", "REDUCE"}:
                delta_slot_cascade -= b_pnl
            else:
                unmatched -= b_pnl
        else:
            a_rows = ai_by_key[key]
            a_pnl = sum((_dec(r.get("net_pnl")) for r in a_rows), _ZERO)
            diff_pnl = a_pnl - b_pnl
            first = min(int(r.get("opened_ts_ms") or 0) for r in a_rows)
            last = max(int(r.get("ts_ms") or r.get("close_ts_ms") or 0) for r in a_rows)
            had_ai_exit = any(
                sym == k_sym and first <= ts <= last for (ts, k_sym) in pos_verdicts
            )
            if v_tag == "REDUCE":
                reduce_cnt += 1
                if diff_pnl >= 0:
                    reduce_avoided_loss += diff_pnl
                else:
                    reduce_forgone_profit += -diff_pnl
            elif had_ai_exit and diff_pnl != _ZERO:
                pos_mgmt_cnt += 1
                if diff_pnl >= 0:
                    pos_mgmt_saved_loss += diff_pnl
                else:
                    pos_mgmt_forgone_profit += -diff_pnl
            else:
                delta_slot_cascade += diff_pnl

    delta_veto_direct = tp_avoided_usdt - fp_missed_usdt
    delta_reduce_direct = reduce_avoided_loss - reduce_forgone_profit
    delta_pos_mgmt_direct = pos_mgmt_saved_loss - pos_mgmt_forgone_profit

    # 3. Exact conservation residual: slot/equity cascade + non-veto displaced trades
    new_or_shifted_cnt = sum(1 for k in ai_by_key if k not in base_by_key)
    realized_delta = sum((_dec(t["net_pnl"]) for t in ai_trades), _ZERO) - sum(
        (_dec(t["net_pnl"]) for t in base_trades), _ZERO,
    )
    open_and_other = delta_portfolio - realized_delta

    # 4. Actual LLM spend, Net AI Value Add, and Break-Even Equity
    usage = ai_arm.get("token_usage") or {}
    llm_cost = _dec(usage.get("estimated_cost_usd_str") or usage.get("estimated_cost_usd") or "0")
    paid_cost = llm_cost
    llm_cost += _dec(usage.get("cached_cost_usd"))
    net_ai_value_usdt = delta_portfolio - llm_cost
    gross_alpha_pct = (delta_portfolio / eq0 * Decimal("100")) if eq0 > 0 else _ZERO
    net_alpha_pct = (net_ai_value_usdt / eq0 * Decimal("100")) if eq0 > 0 else _ZERO

    days = max(1, int(span_days))
    ann_factor = Decimal("365") / Decimal(days)
    ann_gross_rate = (delta_portfolio / eq0) * ann_factor if eq0 > 0 else _ZERO
    ann_llm_cost = llm_cost * ann_factor
    if ann_gross_rate > _ZERO and ann_llm_cost > _ZERO:
        break_even_equity: str | None = _q2(ann_llm_cost / ann_gross_rate)
        roi_verdict = "positive_gross_alpha"
    elif ann_gross_rate > _ZERO and ann_llm_cost == _ZERO:
        break_even_equity = "0.00"
        roi_verdict = "positive_zero_cost"
    else:
        break_even_equity = None
        roi_verdict = "negative_or_zero_ai_alpha"

    veto_total = tp_avoided_cnt + fp_missed_cnt
    veto_precision_pct = round((tp_avoided_cnt / veto_total) * 100.0, 2) if veto_total > 0 else None

    # 5. Paired weekly bootstrap CI (UTC & BJT), LODO, Drop-Best-Trade, and family-trials DSR
    boot_utc = _paired_weekly_bootstrap_ci(base_trades, ai_trades, tz=timezone.utc)
    boot_bjt = _paired_weekly_bootstrap_ci(base_trades, ai_trades, tz=_BJ_TZ)

    b_daily = _daily_pnl_map(base_trades, tz=_BJ_TZ)
    a_daily = _daily_pnl_map(ai_trades, tz=_BJ_TZ)
    all_days = sorted(set(b_daily) | set(a_daily))
    day_deltas = [a_daily.get(d, _ZERO) - b_daily.get(d, _ZERO) for d in all_days]
    total_day_delta = sum(day_deltas, _ZERO)
    lodo_min = _q2(min((total_day_delta - d for d in day_deltas), default=_ZERO)) if day_deltas else "0.00"
    lodo_max = _q2(max((total_day_delta - d for d in day_deltas), default=_ZERO)) if day_deltas else "0.00"
    best_ai_trade = max((_dec(t.get("net_pnl")) for t in ai_trades), default=_ZERO)

    ai_curve = (a_metrics.get("equity_curve") or [])
    eq_vals = [float(pt["equity"]) for pt in ai_curve if isinstance(pt, Mapping) and pt.get("equity") is not None]
    bar_rets = [(eq_vals[i] - eq_vals[i - 1]) / eq_vals[i - 1] for i in range(1, len(eq_vals)) if eq_vals[i - 1] > 0]
    family_dsr = deflated_sharpe_ratio(bar_rets, n_trials=max(1, int(family_trials)))

    # Unlinked baseline fills remain visible in the residual.
    reconstructed = delta_veto_direct + delta_reduce_direct + delta_pos_mgmt_direct + delta_slot_cascade
    reconstructed += fail_closed_dropped_usdt + open_and_other
    conservation_residual = (delta_portfolio - reconstructed).copy_abs()

    return {
        "initial_equity_usdt": _q2(eq0),
        "span_days": days,
        "baseline_net_pnl_usdt": _q2(base_portfolio_net),
        "ai_net_pnl_usdt": _q2(ai_portfolio_net),
        "gross_ai_delta_usdt": _q2(delta_portfolio),
        "gross_ai_alpha_pct": _q4(gross_alpha_pct),
        "actual_llm_cost_usd": _q6(paid_cost),
        "replay_equivalent_cost_usd": _q6(llm_cost),
        "annualized_llm_cost_usd": _q2(ann_llm_cost),
        "net_ai_value_usdt": _q2(net_ai_value_usdt),
        "net_ai_alpha_pct": _q4(net_alpha_pct),
        "break_even_equity_usdt": break_even_equity,
        "roi_verdict": roi_verdict,
        "waterfall": {
            "baseline_net_pnl_usdt": _q2(base_portfolio_net),
            "veto_direct_usdt": _q2(delta_veto_direct),
            "reduce_direct_usdt": _q2(delta_reduce_direct),
            "position_mgmt_direct_usdt": _q2(delta_pos_mgmt_direct),
            "fail_closed_usdt": _q2(fail_closed_dropped_usdt),
            "unmatched_baseline_usdt": _q2(unmatched),
            "open_and_other_usdt": _q2(open_and_other),
            "slot_equity_cascade_usdt": _q2(delta_slot_cascade),
            "actual_llm_cost_usd": _q6(paid_cost),
            "replay_equivalent_cost_usd": _q6(llm_cost),
            "ai_gross_net_pnl_usdt": _q2(ai_portfolio_net),
            "ai_after_llm_cost_usdt": _q2(ai_portfolio_net - llm_cost),
            "conservation_residual_usdt": _q4(conservation_residual),
        },
        "veto_confusion_matrix": {
            "tp_avoided_loss_count": tp_avoided_cnt,
            "tp_avoided_loss_usdt": _q2(tp_avoided_usdt),
            "fp_missed_profit_count": fp_missed_cnt,
            "fp_missed_profit_usdt": _q2(fp_missed_usdt),
            "veto_precision_pct": veto_precision_pct,
            "net_veto_direct_usdt": _q2(delta_veto_direct),
            "fail_closed_dropped_count": fail_closed_dropped_cnt,
            "fail_closed_dropped_usdt": _q2(fail_closed_dropped_usdt),
        },
        "reduce_decomposition": {
            "count": reduce_cnt,
            "avoided_loss_usdt": _q2(reduce_avoided_loss),
            "forgone_profit_usdt": _q2(reduce_forgone_profit),
            "net_reduce_direct_usdt": _q2(delta_reduce_direct),
        },
        "position_mgmt_decomposition": {
            "count": pos_mgmt_cnt,
            "saved_loss_usdt": _q2(pos_mgmt_saved_loss),
            "forgone_profit_usdt": _q2(pos_mgmt_forgone_profit),
            "net_pos_mgmt_direct_usdt": _q2(delta_pos_mgmt_direct),
        },
        "slot_cascade": {
            "new_or_shifted_trades": new_or_shifted_cnt,
            "cascade_usdt": _q2(delta_slot_cascade),
        },
        "statistical_rigor": {
            "paired_weekly_bootstrap_utc_95ci": boot_utc,
            "paired_weekly_bootstrap_bjt_95ci": boot_bjt,
            "lodo_delta_min_usdt": lodo_min,
            "lodo_delta_max_usdt": lodo_max,
            "drop_best_ai_trade_net_usdt": _q2(ai_portfolio_net - best_ai_trade),
            "family_trials": max(1, int(family_trials)),
            "family_deflated_sharpe": family_dsr,
        },
        "slices": {
            "by_playbook": _slice_delta(base_trades, ai_trades, "playbook"),
            "by_regime": _slice_delta(base_trades, ai_trades, "entry_regime"),
        },
        "placebo": placebo_summary,
        "blind_audit": blind_audit,
        "repeat_stability": repeat_stability,
        "inference_health": ai_arm.get("inference_health"),
        "cutoff_exposure": ai_arm.get("cutoff_exposure"),
    }
