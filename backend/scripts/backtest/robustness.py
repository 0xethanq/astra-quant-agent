"""Anti-overfitting statistical robustness & multi-dimensional replay attribution.

Pure standard-library math (zero third-party dependencies, deterministic seeds):
- Deflated Sharpe Ratio (Bailey & Lopez de Prado, 2014)
- Probability of Backtest Overfitting via CSCV (Bailey et al., 2016)
- Weekly Block Bootstrap 95% Confidence Intervals
- Regime x Symbol x UTC+8 Session breakdown & portfolio turnover
- Evidence-based LIVE activation gate evaluator
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from itertools import combinations
import math
import random
from typing import Any, Dict, List, Mapping, Optional, Sequence

__all__ = [
    "deflated_sharpe_ratio",
    "compute_pbo_cscv",
    "compute_pbo_from_folds",
    "weekly_block_bootstrap_ci",
    "compute_dimensional_breakdown",
    "compute_arm_robustness",
    "evaluate_activation_gate",
]

_EULER_MASCHERONI = 0.5772156649015329
_BJ_TZ = timezone(timedelta(hours=8))


def _norm_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    """Rational approximation to standard normal inverse CDF (Acklam's algorithm)."""
    p = max(1e-12, min(1.0 - 1e-12, float(p)))
    a = (
        -3.969683028665376e01,
        2.209460984245205e02,
        -2.759285104469687e02,
        1.383577518672690e02,
        -3.066479806614716e01,
        2.506628277459239e00,
    )
    b = (
        -5.447609879822406e01,
        1.615858368580409e02,
        -1.556989798598866e02,
        6.680131188771972e01,
        -1.328068155288572e01,
    )
    c = (
        -7.784894002430293e-03,
        -3.223964580411365e-01,
        -2.400758277161838e00,
        -2.549732539343734e00,
        4.374664141464968e00,
        2.938163982698783e00,
    )
    d = (
        7.784695709041462e-03,
        3.224671290700398e-01,
        2.445134137142996e00,
        3.754408661907416e00,
    )
    plow = 0.02425
    phigh = 1.0 - plow
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q) + 1.0
        )
    if p <= phigh:
        q = p - 0.5
        r = q * q
        return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / (
            (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r) + 1.0
        )
    q = math.sqrt(-2.0 * math.log(1.0 - p))
    return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
        ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q) + 1.0
    )


def _quantile(sorted_vals: Sequence[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = max(0.0, min(1.0, float(q))) * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    return float(sorted_vals[lo]) + (float(sorted_vals[hi]) - float(sorted_vals[lo])) * (pos - lo)


def _sharpe_simple(vals: Sequence[float]) -> float:
    n = len(vals)
    if n < 2:
        return 0.0
    mean = sum(vals) / n
    var = sum((x - mean) ** 2 for x in vals) / (n - 1)
    std = math.sqrt(var) if var > 0 else 0.0
    return (mean / std) if std > 1e-12 else 0.0


def deflated_sharpe_ratio(
    returns: Sequence[float],
    *,
    n_trials: int = 1,
    periods_per_year: float = 365.0 * 24.0 * 4.0,
    sr_trials_std: Optional[float] = None,
) -> Dict[str, Any]:
    """Compute Deflated Sharpe Ratio (Bailey & Lopez de Prado, 2014).

    Adjusts observed Sharpe ratio for non-normal skewness/kurtosis and
    multiple-testing selection bias across `n_trials`.
    """
    clean = [float(r) for r in returns if math.isfinite(float(r))]
    n = len(clean)
    trials = max(1, int(n_trials))
    if n < 5:
        return {
            "dsr": 0.0,
            "sharpe_period": 0.0,
            "sharpe_annualized": 0.0,
            "benchmark_sharpe": 0.0,
            "skewness": 0.0,
            "excess_kurtosis": 0.0,
            "n_obs": n,
            "n_trials": trials,
            "sufficient_samples": False,
        }

    mean = sum(clean) / n
    diffs = [x - mean for x in clean]
    m2 = sum(d * d for d in diffs) / (n - 1)
    if m2 <= 1e-18:
        return {
            "dsr": 0.0,
            "sharpe_period": 0.0,
            "sharpe_annualized": 0.0,
            "benchmark_sharpe": 0.0,
            "skewness": 0.0,
            "excess_kurtosis": 0.0,
            "n_obs": n,
            "n_trials": trials,
            "sufficient_samples": False,
        }
    std = math.sqrt(m2)
    sr = mean / std
    sr_ann = sr * math.sqrt(max(1.0, float(periods_per_year)))

    m3 = sum((d / std) ** 3 for d in diffs) / n
    m4 = sum((d / std) ** 4 for d in diffs) / n
    skew = m3
    kurtosis = max(1.0, m4)
    excess_kurt = kurtosis - 3.0

    # Expected maximum Sharpe across independent trials under null SR=0
    if trials > 1:
        v_sr_std = float(sr_trials_std) if (sr_trials_std is not None and sr_trials_std > 0) else (1.0 / math.sqrt(max(2, n - 1)))
        z1 = _norm_ppf(1.0 - 1.0 / trials)
        z2 = _norm_ppf(1.0 - 1.0 / (trials * math.e))
        sr_star = v_sr_std * ((1.0 - _EULER_MASCHERONI) * z1 + _EULER_MASCHERONI * z2)
    else:
        sr_star = 0.0

    denom_inner = 1.0 - skew * sr + ((kurtosis - 1.0) / 4.0) * (sr * sr)
    denom_inner = max(1e-6, denom_inner)
    sr_std_err = math.sqrt(denom_inner / max(1, n - 1))
    z_score = (sr - sr_star) / max(1e-12, sr_std_err)
    dsr = _norm_cdf(z_score)

    return {
        "dsr": round(dsr, 4),
        "sharpe_period": round(sr, 5),
        "sharpe_annualized": round(sr_ann, 3),
        "benchmark_sharpe": round(sr_star, 5),
        "skewness": round(skew, 4),
        "excess_kurtosis": round(excess_kurt, 4),
        "n_obs": n,
        "n_trials": trials,
        "sufficient_samples": True,
    }


def compute_pbo_cscv(
    returns_matrix: Sequence[Sequence[float]],
    *,
    n_subsets: int = 8,
) -> Dict[str, Any]:
    """Compute Probability of Backtest Overfitting (PBO) via CSCV (Bailey et al., 2016).

    `returns_matrix` is a list of `M >= 2` candidate strategy return series of equal length `T`.
    """
    trials = [list(map(float, row)) for row in returns_matrix if row]
    m = len(trials)
    if m < 2:
        return {
            "method": "cscv",
            "pbo": None,
            "combinations_evaluated": 0,
            "n_trials": m,
            "n_subsets": 0,
            "median_logit": None,
            "sufficient_samples": False,
        }
    t_len = min(len(row) for row in trials)
    s = int(n_subsets)
    if s % 2 != 0:
        s -= 1
    s = max(4, min(10, s))
    while s >= 4 and (t_len // s) < 2:
        s -= 2
    if s < 4 or (t_len // s) < 2:
        return {
            "method": "cscv",
            "pbo": None,
            "combinations_evaluated": 0,
            "n_trials": m,
            "n_subsets": 0,
            "median_logit": None,
            "sufficient_samples": False,
        }

    block_len = t_len // s
    usable = block_len * s
    # blocks[trial_idx][block_idx] -> slice
    blocks = [
        [row[b * block_len : (b + 1) * block_len] for b in range(s)]
        for row in (r[:usable] for r in trials)
    ]

    all_idx = set(range(s))
    half = s // 2
    logits: List[float] = []
    overfit_count = 0

    for is_indices in combinations(range(s), half):
        oos_indices = sorted(all_idx - set(is_indices))
        is_scores: List[float] = []
        oos_scores: List[float] = []
        for trial_blocks in blocks:
            is_series = [x for b in is_indices for x in trial_blocks[b]]
            oos_series = [x for b in oos_indices for x in trial_blocks[b]]
            is_scores.append(_sharpe_simple(is_series))
            oos_scores.append(_sharpe_simple(oos_series))

        best_is = max(range(m), key=lambda idx: is_scores[idx])
        best_oos_val = oos_scores[best_is]
        # Relative OOS rank omega in (0, 1) using average rank for ties
        less = sum(1 for v in oos_scores if v < best_oos_val)
        equal = sum(1 for v in oos_scores if v == best_oos_val)
        rank = less + 0.5 * (equal + 1)
        omega = max(1e-6, min(1.0 - 1e-6, rank / (m + 1.0)))
        logit = math.log(omega / (1.0 - omega))
        logits.append(logit)
        if logit <= 0.0:
            overfit_count += 1

    logits_sorted = sorted(logits)
    pbo = overfit_count / len(logits) if logits else 0.0
    return {
        "method": "cscv",
        "pbo": round(pbo, 4),
        "combinations_evaluated": len(logits),
        "n_trials": m,
        "n_subsets": s,
        "median_logit": round(_quantile(logits_sorted, 0.5), 4),
        "sufficient_samples": True,
    }


def compute_pbo_from_folds(folds: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Fold-level OOS degradation / instability metric when evaluating a single configuration."""
    valid = [f for f in folds if isinstance(f, Mapping) and int(f.get("total_trades") or 0) > 0]
    if not valid:
        return {
            "method": "walk_forward_fold_degradation",
            "pbo_proxy": None,
            "negative_oos_folds": 0,
            "evaluated_folds": 0,
            "oos_return_std_pct": 0.0,
            "sufficient_samples": False,
        }
    rets = [float(f.get("total_return_pct") or 0.0) for f in valid]
    neg = sum(1 for r in rets if r <= 0.0)
    mean_r = sum(rets) / len(rets)
    std_r = math.sqrt(sum((r - mean_r) ** 2 for r in rets) / max(1, len(rets) - 1)) if len(rets) > 1 else 0.0
    return {
        "method": "walk_forward_fold_degradation",
        "pbo_proxy": round(neg / len(valid), 4),
        "negative_oos_folds": neg,
        "evaluated_folds": len(valid),
        "oos_return_std_pct": round(std_r, 3),
        "sufficient_samples": len(valid) >= 2,
    }


def weekly_block_bootstrap_ci(
    trades: Sequence[Mapping[str, Any]],
    *,
    initial_equity: float = 10_000.0,
    n_resamples: int = 500,
    seed: int = 42,
) -> Dict[str, Any]:
    """Cluster-bootstrap trades by ISO calendar week (matching research.md methodology)."""
    by_week: Dict[tuple[int, int], List[float]] = defaultdict(list)
    total_trades = 0
    for tr in trades or ():
        if not isinstance(tr, Mapping) or "net_pnl" not in tr:
            continue
        pnl = float(tr.get("net_pnl") or 0.0)
        ts_ms = int(tr.get("ts_ms") or tr.get("close_ts_ms") or 0)
        if ts_ms > 0:
            dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
            iso = dt.isocalendar()
            wk_key = (int(iso.year), int(iso.week))
        else:
            wk_key = (0, total_trades)
        by_week[wk_key].append(pnl)
        total_trades += 1

    weeks = list(by_week.values())
    n_weeks = len(weeks)
    eq0 = max(1e-6, float(initial_equity))
    if total_trades == 0 or n_weeks == 0:
        return {
            "weeks": 0,
            "trades": 0,
            "mean_trade_pnl_usdt": 0.0,
            "ci95_trade_pnl_low_usdt": 0.0,
            "ci95_trade_pnl_high_usdt": 0.0,
            "mean_return_pct": 0.0,
            "ci95_return_low_pct": 0.0,
            "ci95_return_high_pct": 0.0,
            "positive_resample_pct": 0.0,
            "sufficient_samples": False,
        }

    rng = random.Random(int(seed))
    draws = max(50, int(n_resamples))
    sample_means: List[float] = []
    sample_returns: List[float] = []

    for _ in range(draws):
        chosen = [weeks[rng.randrange(n_weeks)] for _ in range(n_weeks)]
        flat = [p for wk in chosen for p in wk]
        if not flat:
            continue
        tot = sum(flat)
        sample_means.append(tot / len(flat))
        sample_returns.append((tot / eq0) * 100.0)

    sample_means.sort()
    sample_returns.sort()
    pos_rate = (sum(1 for r in sample_returns if r > 0.0) / len(sample_returns) * 100.0) if sample_returns else 0.0
    all_pnls = [p for wk in weeks for p in wk]
    obs_mean = sum(all_pnls) / len(all_pnls)
    obs_ret = (sum(all_pnls) / eq0) * 100.0

    return {
        "weeks": n_weeks,
        "trades": total_trades,
        "mean_trade_pnl_usdt": round(obs_mean, 4),
        "ci95_trade_pnl_low_usdt": round(_quantile(sample_means, 0.025), 4),
        "ci95_trade_pnl_high_usdt": round(_quantile(sample_means, 0.975), 4),
        "mean_return_pct": round(obs_ret, 3),
        "ci95_return_low_pct": round(_quantile(sample_returns, 0.025), 3),
        "ci95_return_high_pct": round(_quantile(sample_returns, 0.975), 3),
        "positive_resample_pct": round(pos_rate, 2),
        "sufficient_samples": n_weeks >= 2 and total_trades >= 5,
    }


def _utc8_session_label(ts_ms: int) -> str:
    if ts_ms <= 0:
        return "UNKNOWN"
    hour = datetime.fromtimestamp(ts_ms / 1000.0, tz=_BJ_TZ).hour
    if 8 <= hour < 16:
        return "ASIA_08_16"
    if 16 <= hour < 24:
        return "EUROPE_16_24"
    return "US_00_08"


def _trade_notional(tr: Mapping[str, Any]) -> float:
    contracts = abs(float(tr.get("contracts") or 0.0))
    entry_px = abs(float(tr.get("entry_price") or tr.get("price") or 0.0))
    exit_px = abs(float(tr.get("exit_price") or entry_px))
    ct_val = float(tr.get("ct_val") or 1.0)
    # Round-trip notional (entry + exit)
    return contracts * ct_val * (entry_px + exit_px)


def _aggregate_bucket(rows: Sequence[Mapping[str, Any]], initial_equity: float) -> Dict[str, Any]:
    ordered = sorted(rows, key=lambda r: int(r.get("ts_ms") or 0))
    eq0 = max(1e-6, float(initial_equity))
    n = len(ordered)
    wins = 0
    net_pnl = 0.0
    fees = 0.0
    r_vals: List[float] = []
    turnover = 0.0

    running = eq0
    peak = eq0
    max_dd = 0.0
    for tr in ordered:
        pnl = float(tr.get("net_pnl") or 0.0)
        fee = float(tr.get("fee") or 0.0) + float(tr.get("entry_fee") or 0.0)
        if pnl > 0:
            wins += 1
        net_pnl += pnl
        fees += fee
        turnover += _trade_notional(tr)
        if float(tr.get("initial_risk_usd") or 0.0) > 0:
            r_vals.append(float(tr.get("r_multiple") or 0.0))
        running += pnl
        peak = max(peak, running)
        if peak > 0:
            dd = (peak - running) / peak * 100.0
            max_dd = max(max_dd, dd)

    return {
        "trades": n,
        "wins": wins,
        "win_rate_pct": round((wins / n) * 100.0, 2) if n else 0.0,
        "net_pnl_usdt": round(net_pnl, 4),
        "return_pct": round((net_pnl / eq0) * 100.0, 3),
        "fees_usdt": round(fees, 4),
        "avg_r": round(sum(r_vals) / len(r_vals), 3) if r_vals else 0.0,
        "max_drawdown_pct": round(max_dd, 2),
        "turnover_usdt": round(turnover, 2),
        "turnover_ratio": round(turnover / eq0, 3),
    }


def compute_dimensional_breakdown(
    trades: Sequence[Mapping[str, Any]],
    *,
    initial_equity: float = 10_000.0,
) -> Dict[str, Any]:
    """Break down closed trades by regime, symbol, and UTC+8 trading session + turnover."""
    closed = [t for t in (trades or ()) if isinstance(t, Mapping) and "net_pnl" in t]
    by_regime_raw: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    by_symbol_raw: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    by_session_raw: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)

    total_turnover = 0.0
    for tr in closed:
        regime = str(tr.get("entry_regime") or tr.get("regime") or "UNKNOWN").strip().upper() or "UNKNOWN"
        sym = str(tr.get("symbol") or tr.get("inst_id") or tr.get("instId") or tr.get("base") or "UNKNOWN")
        ts_ref = int(tr.get("opened_ts_ms") or tr.get("ts_ms") or 0)
        session = _utc8_session_label(ts_ref)
        by_regime_raw[regime].append(tr)
        by_symbol_raw[sym].append(tr)
        by_session_raw[session].append(tr)
        total_turnover += _trade_notional(tr)

    eq0 = max(1e-6, float(initial_equity))
    by_regime = {
        k: _aggregate_bucket(v, eq0)
        for k, v in sorted(by_regime_raw.items(), key=lambda kv: len(kv[1]), reverse=True)
    }
    by_symbol = {
        k: _aggregate_bucket(v, eq0)
        for k, v in sorted(by_symbol_raw.items(), key=lambda kv: abs(sum(float(x.get("net_pnl") or 0.0) for x in kv[1])), reverse=True)
    }
    by_session = {
        k: _aggregate_bucket(v, eq0)
        for k, v in sorted(by_session_raw.items(), key=lambda kv: len(kv[1]), reverse=True)
    }
    return {
        "by_regime": by_regime,
        "by_symbol": by_symbol,
        "by_session": by_session,
        "turnover_usdt": round(total_turnover, 2),
        "turnover_ratio": round(total_turnover / eq0, 3),
    }


def _equity_curve_returns(equity_curve: Sequence[Mapping[str, Any]]) -> List[float]:
    eqs: List[float] = []
    for pt in equity_curve or ():
        if isinstance(pt, Mapping) and pt.get("equity") is not None:
            eqs.append(float(pt["equity"]))
        elif isinstance(pt, (int, float)):
            eqs.append(float(pt))
    out: List[float] = []
    for i in range(1, len(eqs)):
        prev = eqs[i - 1]
        out.append((eqs[i] - prev) / prev if prev > 0 else 0.0)
    return out


def evaluate_activation_gate(
    robustness: Mapping[str, Any],
    *,
    max_drawdown_pct: float = 0.0,
    min_trades: int = 15,
    min_dsr: float = 0.50,
    max_dd_limit_pct: float = 15.0,
) -> Dict[str, Any]:
    """Evaluate statistical readiness for promoting a strategy version to LIVE."""
    boot = robustness.get("weekly_bootstrap") if isinstance(robustness.get("weekly_bootstrap"), Mapping) else {}
    dsr_blk = robustness.get("deflated_sharpe") if isinstance(robustness.get("deflated_sharpe"), Mapping) else {}
    trades = int(boot.get("trades") or 0)
    dsr_val = float(dsr_blk.get("dsr") or 0.0)
    ci_low = float(boot.get("ci95_return_low_pct") or 0.0)
    dd = float(max_drawdown_pct or 0.0)

    checks = {
        "min_trades": trades >= int(min_trades),
        "deflated_sharpe": dsr_val >= float(min_dsr),
        "weekly_ci95_non_negative": ci_low >= 0.0 and bool(boot.get("sufficient_samples")),
        "max_drawdown_within_limit": dd <= float(max_dd_limit_pct),
    }
    warnings: List[str] = []
    if not checks["min_trades"]:
        warnings.append(f"回放成交笔数不足（{trades} < {min_trades}），样本代表性偏弱")
    if not checks["deflated_sharpe"]:
        warnings.append(f"Deflated Sharpe 未达标（DSR={dsr_val:.2f} < {min_dsr:.2f}），存在过拟合风险")
    if not checks["weekly_ci95_non_negative"]:
        warnings.append(f"按周 Bootstrap 95% 收益置信下界为 {ci_low:+.2f}%，尚未跨过 0%")
    if not checks["max_drawdown_within_limit"]:
        warnings.append(f"最大回撤 {dd:.2f}% 超过上线门禁上限 {max_dd_limit_pct:.1f}%")

    return {
        "passed": all(checks.values()),
        "checks": checks,
        "warnings": warnings,
        "thresholds": {
            "min_trades": int(min_trades),
            "min_dsr": float(min_dsr),
            "max_dd_limit_pct": float(max_dd_limit_pct),
        },
    }


def compute_arm_robustness(
    *,
    trades: Sequence[Mapping[str, Any]],
    equity_curve: Sequence[Mapping[str, Any]],
    initial_equity: float = 10_000.0,
    max_drawdown_pct: float = 0.0,
    n_trials: int = 1,
    periods_per_year: float = 365.0 * 24.0 * 4.0,
) -> Dict[str, Any]:
    """Compute full v9.4 statistical robustness & dimensional breakdown for one replay arm."""
    returns = _equity_curve_returns(equity_curve)
    dsr = deflated_sharpe_ratio(returns, n_trials=n_trials, periods_per_year=periods_per_year)
    weekly_boot = weekly_block_bootstrap_ci(trades, initial_equity=initial_equity)
    breakdown = compute_dimensional_breakdown(trades, initial_equity=initial_equity)
    robustness = {
        "deflated_sharpe": dsr,
        "weekly_bootstrap": weekly_boot,
        "turnover_usdt": breakdown["turnover_usdt"],
        "turnover_ratio": breakdown["turnover_ratio"],
    }
    robustness["activation_gate"] = evaluate_activation_gate(
        robustness,
        max_drawdown_pct=max_drawdown_pct,
    )
    return {
        "robustness": robustness,
        "breakdown": breakdown,
    }
