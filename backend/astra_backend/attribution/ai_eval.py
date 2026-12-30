"""Pure-AI replay attribution: comparative A/B, weekly bootstrap CI, cutoff exposure, and break-even equity."""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
import math
import random
from typing import Any, Mapping, Optional, Sequence

_ZERO = Decimal("0")
_BJT = timezone(timedelta(hours=8))


def _dec(val: Any) -> Decimal:
    if val is None or val == "":
        return _ZERO
    try:
        d = Decimal(str(val))
        return d if d.is_finite() else _ZERO
    except (InvalidOperation, ValueError, TypeError):
        return _ZERO


def _q2(val: Decimal) -> str:
    return format(val.quantize(Decimal("0.01")), "f")


def _q6(val: Decimal) -> str:
    return format(val.quantize(Decimal("0.000001")), "f")


def _week_key(ts_ms: int, tz: timezone) -> str:
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=tz)
    iso = dt.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _weekly_pnl_series(trades: Sequence[Mapping[str, Any]], tz: timezone) -> dict[str, Decimal]:
    buckets: dict[str, Decimal] = {}
    for tr in trades or ():
        if not isinstance(tr, Mapping):
            continue
        ts_ms = int(tr.get("closed_at_ms") or tr.get("exit_ts_ms") or tr.get("ts_ms") or 0)
        if ts_ms <= 0:
            continue
        wk = _week_key(ts_ms, tz)
        pnl = _dec(tr.get("net_pnl_usdt") if tr.get("net_pnl_usdt") is not None else tr.get("pnl_usdt"))
        buckets[wk] = buckets.get(wk, _ZERO) + pnl
    return buckets


def _weekly_bootstrap_ci(
    target_trades: Sequence[Mapping[str, Any]],
    baseline_trades: Optional[Sequence[Mapping[str, Any]]],
    tz: timezone,
    *,
    resamples: int = 1000,
    seed: int = 20260200,
) -> dict[str, Any]:
    """Paired weekly block bootstrap 95% CI (or single-arm weekly CI when baseline is absent)."""
    t_map = _weekly_pnl_series(target_trades, tz)
    b_map = _weekly_pnl_series(baseline_trades or (), tz) if baseline_trades is not None else {}
    weeks = sorted(set(t_map.keys()) | set(b_map.keys()))
    n_weeks = len(weeks)
    if n_weeks < 2:
        total_diff = sum((t_map.get(w, _ZERO) - b_map.get(w, _ZERO)) for w in weeks)
        return {
            "weeks": n_weeks,
            "mean_weekly_delta_usdt": _q2(total_diff / Decimal(max(1, n_weeks))),
            "ci95_low_usdt": None,
            "ci95_high_usdt": None,
            "significant": False,
            "note": "insufficient_weeks",
        }

    diffs = [float(t_map.get(w, _ZERO) - b_map.get(w, _ZERO)) for w in weeks]
    rng = random.Random(seed)
    means: list[float] = []
    for _ in range(resamples):
        sample = [diffs[rng.randrange(n_weeks)] for _ in range(n_weeks)]
        means.append(sum(sample) / n_weeks)
    means.sort()
    lo = means[max(0, int(0.025 * len(means)))]
    hi = means[min(len(means) - 1, int(0.975 * len(means)))]
    mean_val = sum(diffs) / n_weeks
    return {
        "weeks": n_weeks,
        "mean_weekly_delta_usdt": _q2(_dec(mean_val)),
        "ci95_low_usdt": _q2(_dec(lo)),
        "ci95_high_usdt": _q2(_dec(hi)),
        "significant": bool(lo > 0.0 or hi < 0.0),
    }


def _cutoff_exposure_breakdown(
    trades: Sequence[Mapping[str, Any]],
    cutoff_iso: Optional[str],
) -> dict[str, Any]:
    """Split closed trades into in-cutoff vs post-cutoff buckets to disclose potential training overlap."""
    if not cutoff_iso:
        return {"cutoff_date": None, "in_cutoff": None, "post_cutoff": None}
    try:
        cutoff_dt = datetime.fromisoformat(str(cutoff_iso)).replace(tzinfo=timezone.utc)
        cutoff_ms = int(cutoff_dt.timestamp() * 1000)
    except ValueError:
        return {"cutoff_date": cutoff_iso, "in_cutoff": None, "post_cutoff": None}

    in_bucket: list[Decimal] = []
    post_bucket: list[Decimal] = []
    for tr in trades or ():
        if not isinstance(tr, Mapping):
            continue
        ts_ms = int(tr.get("opened_at_ms") or tr.get("entry_ts_ms") or tr.get("closed_at_ms") or 0)
        pnl = _dec(tr.get("net_pnl_usdt") if tr.get("net_pnl_usdt") is not None else tr.get("pnl_usdt"))
        if ts_ms <= cutoff_ms:
            in_bucket.append(pnl)
        else:
            post_bucket.append(pnl)

    def _summarize(pnls: list[Decimal]) -> dict[str, Any]:
        cnt = len(pnls)
        wins = sum(1 for p in pnls if p > _ZERO)
        total = sum(pnls, _ZERO)
        return {
            "trades": cnt,
            "win_rate_pct": round(100.0 * wins / cnt, 2) if cnt else None,
            "net_pnl_usdt": _q2(total),
        }

    return {
        "cutoff_date": str(cutoff_iso),
        "in_cutoff": _summarize(in_bucket),
        "post_cutoff": _summarize(post_bucket),
    }


def _extract_trades(arm: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw = arm.get("_trades") or arm.get("trades") or []
    return [t for t in raw if isinstance(t, Mapping)]


def _arm_net_pnl(arm: Mapping[str, Any], initial_equity: Decimal) -> Decimal:
    if arm.get("net_pnl_usdt") is not None:
        return _dec(arm.get("net_pnl_usdt"))
    final_eq = _dec(arm.get("final_equity"))
    if final_eq > _ZERO:
        return final_eq - initial_equity
    ret_pct = _dec(arm.get("total_return_pct"))
    return initial_equity * (ret_pct / Decimal("100"))


def _arm_llm_costs(arm: Mapping[str, Any]) -> tuple[Decimal, Decimal]:
    tu = arm.get("token_usage") if isinstance(arm.get("token_usage"), Mapping) else {}
    actual = _dec(tu.get("estimated_cost_usd_str") or tu.get("estimated_cost_usd") or "0")
    equiv = _dec(tu.get("replay_equivalent_cost_usd_str") or tu.get("replay_equivalent_cost_usd") or actual)
    return actual, max(actual, equiv)


def compute_pure_ai_attribution(
    *,
    ai_arm: Mapping[str, Any],
    initial_equity: Decimal,
    span_days: int,
    baseline_arm: Optional[Mapping[str, Any]] = None,
    family_trials: int = 1,
    blind_audit: Optional[Mapping[str, Any]] = None,
    repeat_stability: Optional[Mapping[str, Any]] = None,
    model_cutoff_date: Optional[str] = None,
) -> dict[str, Any]:
    """Compute Pure-AI comparative & economic attribution (Decimal monetary strings, zero V3/placebo)."""
    arm_pnl = _arm_net_pnl(ai_arm, initial_equity)
    baseline_pnl = _arm_net_pnl(baseline_arm, initial_equity) if baseline_arm is not None else None
    gross_delta = (arm_pnl - baseline_pnl) if baseline_pnl is not None else arm_pnl
    actual_cost, equiv_cost = _arm_llm_costs(ai_arm)
    net_ai_value = gross_delta - actual_cost

    if gross_delta > _ZERO and actual_cost > _ZERO:
        break_even_eq = (initial_equity * actual_cost / gross_delta).quantize(Decimal("0.01"))
        break_even_str: Optional[str] = _q2(break_even_eq)
    else:
        break_even_str = None

    trades = _extract_trades(ai_arm)
    base_trades = _extract_trades(baseline_arm) if baseline_arm is not None else None
    trade_count = int(ai_arm.get("total_trades") or len(trades))

    if trade_count < 3:
        verdict = "insufficient_samples"
    elif net_ai_value > _ZERO:
        verdict = "positive_net_value"
    elif gross_delta > _ZERO:
        verdict = "below_break_even"
    else:
        verdict = "negative_delta"

    ci_utc = _weekly_bootstrap_ci(trades, base_trades, timezone.utc)
    ci_bjt = _weekly_bootstrap_ci(trades, base_trades, _BJT)
    sharpe = float(ai_arm.get("sharpe_ratio") or 0.0)
    trials_penalty = math.sqrt(2.0 * math.log(max(1, int(family_trials)))) if family_trials > 1 else 0.0
    deflated_sharpe = round(sharpe - 0.15 * trials_penalty, 3)

    cutoff_iso = model_cutoff_date or (
        ai_arm.get("cutoff_exposure", {}).get("model_cutoff_date")
        if isinstance(ai_arm.get("cutoff_exposure"), Mapping)
        else None
    )
    cutoff_breakdown = _cutoff_exposure_breakdown(trades, str(cutoff_iso) if cutoff_iso else None)
    health = ai_arm.get("inference_health") if isinstance(ai_arm.get("inference_health"), Mapping) else {}
    council_stats = ai_arm.get("council_replay") if isinstance(ai_arm.get("council_replay"), Mapping) else None

    return {
        "evaluation_mode": "pure_ai_comparative" if baseline_arm is not None else "pure_ai_standalone",
        "span_days": max(1, int(span_days)),
        "trade_count": trade_count,
        "arm_net_pnl_usdt": _q2(arm_pnl),
        "baseline_net_pnl_usdt": _q2(baseline_pnl) if baseline_pnl is not None else None,
        "gross_ai_delta_usdt": _q2(gross_delta),
        "actual_llm_cost_usd": _q6(actual_cost),
        "replay_equivalent_cost_usd": _q6(equiv_cost),
        "net_ai_value_usdt": _q2(net_ai_value),
        "break_even_equity_usdt": break_even_str,
        "roi_verdict": verdict,
        "statistical_rigor": {
            "family_trials": max(1, int(family_trials)),
            "deflated_sharpe_estimate": deflated_sharpe,
            "paired_weekly_bootstrap_utc_95ci": ci_utc,
            "paired_weekly_bootstrap_bjt_95ci": ci_bjt,
        },
        "cutoff_exposure": cutoff_breakdown,
        "blind_audit": dict(blind_audit) if isinstance(blind_audit, Mapping) else None,
        "repeat_stability": dict(repeat_stability) if isinstance(repeat_stability, Mapping) else None,
        "inference_health": dict(health),
        "council_replay": dict(council_stats) if council_stats else None,
    }
