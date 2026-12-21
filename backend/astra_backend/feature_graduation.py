"""Evidence-based Feature Graduation Advisor for default-off quant capabilities.

Evaluates the 4 conservative default-off risk/telemetry flags against local
ledger history, Replay reports, Shadow Runner telemetry, and deterministic
Golden Stress Scenarios so operators graduate features on evidence rather than
guesswork. Strictly read-only (never mutates runtime configuration).
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from astra_backend.dependencies import DATA_DIR
from astra_backend.risk_config import current_values as effective_risk_config

_GOLDEN_CACHE: Dict[str, Any] = {}
_GOLDEN_CACHE_TTL_S = 600.0


def _sf(val: Any, default: float = 0.0) -> float:
    try:
        out = float(val)
        return default if out != out else out
    except (TypeError, ValueError):
        return default


def _load_json(path: Path, default: Any) -> Any:
    try:
        if not path.is_file():
            return default
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _extract_trade_hold_hours(row: Dict[str, Any]) -> Optional[float]:
    for key in ("hold_hours", "holding_hours", "duration_hours"):
        if row.get(key) is not None:
            v = _sf(row.get(key), -1.0)
            if v >= 0.0:
                return v
    for key in ("hold_minutes", "duration_minutes"):
        if row.get(key) is not None:
            v = _sf(row.get(key), -1.0)
            if v >= 0.0:
                return v / 60.0
    open_ms = _sf(row.get("open_ts_ms") or row.get("open_ts") or row.get("cTime"), 0.0)
    close_ms = _sf(row.get("close_ts_ms") or row.get("close_ts") or row.get("uTime"), 0.0)
    if open_ms > 0 and close_ms > open_ms:
        divisor = 3_600_000.0 if open_ms > 10_000_000_000 else 3600.0
        return (close_ms - open_ms) / divisor
    return None


def _extract_trade_pnl(row: Dict[str, Any]) -> float:
    for key in ("net_pnl", "pnl", "realized_pnl", "realizedPnl", "realized_pnl_usdt"):
        if row.get(key) is not None:
            return _sf(row.get(key), 0.0)
    return 0.0


def _extract_trade_confidence(row: Dict[str, Any]) -> Optional[float]:
    for key in ("confidence", "entry_confidence", "ai_confidence"):
        if row.get(key) is not None:
            v = _sf(row.get(key), -1.0)
            if 0.0 <= v <= 1.0:
                return v
            if 1.0 < v <= 100.0:
                return v / 100.0
    return None


def _run_or_cached_golden_stress(*, force: bool = False, now_ts: Optional[float] = None) -> Optional[Dict[str, Any]]:
    ts = float(now_ts if now_ts is not None else time.time())
    cached = _GOLDEN_CACHE.get("stress")
    if not force and isinstance(cached, dict) and (ts - float(cached.get("ts") or 0.0)) <= _GOLDEN_CACHE_TTL_S:
        return dict(cached)
    if not force:
        return dict(cached) if isinstance(cached, dict) else None
    try:
        from astra_backend.sandbox.golden_scenarios import run_golden_scenario_comparison

        res = run_golden_scenario_comparison("btc_crash_correlated_stress")
        v2 = res.get("v2") if isinstance(res.get("v2"), dict) else {}
        legacy = res.get("legacy") if isinstance(res.get("legacy"), dict) else {}
        v2_m = v2.get("metrics") if isinstance(v2.get("metrics"), dict) else v2
        leg_m = legacy.get("metrics") if isinstance(legacy.get("metrics"), dict) else legacy
        v2_mdd = abs(_sf(v2_m.get("max_drawdown_pct"), 0.0))
        leg_mdd = abs(_sf(leg_m.get("max_drawdown_pct"), 0.0))
        payload = {
            "ts": ts,
            "scenario_id": "btc_crash_correlated_stress",
            "v2_max_drawdown_pct": round(v2_mdd, 3),
            "legacy_max_drawdown_pct": round(leg_mdd, 3),
            "mdd_delta_pct": round(v2_mdd - leg_mdd, 3),
            "v2_return_pct": round(_sf(v2_m.get("total_return_pct"), 0.0), 3),
            "passed": v2_mdd <= (leg_mdd + 1.5),
        }
        _GOLDEN_CACHE["stress"] = payload
        return dict(payload)
    except Exception as exc:
        return {"ts": ts, "scenario_id": "btc_crash_correlated_stress", "passed": False, "error": f"{type(exc).__name__}: {exc}"}


def evaluate_feature_graduation(
    *,
    data_dir: Optional[Path] = None,
    effective_config: Optional[Dict[str, Any]] = None,
    closed_trades: Optional[List[Dict[str, Any]]] = None,
    shadow_report: Optional[Dict[str, Any]] = None,
    latest_replay_report: Optional[Dict[str, Any]] = None,
    golden_stress: Optional[Dict[str, Any]] = None,
    run_golden: bool = False,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Evaluate readiness of all 4 conservative default-off features."""
    ts = float(now_ts if now_ts is not None else time.time())
    base_dir = Path(data_dir) if data_dir is not None else Path(DATA_DIR)

    if effective_config is not None:
        eff = dict(effective_config)
    else:
        try:
            eff = effective_risk_config()
        except Exception:
            eff = {}

    if closed_trades is None:
        trades = []
        raw_ledger = _load_json(base_dir / "trading_ledger.json", [])
        if isinstance(raw_ledger, list):
            trades = [
                t for t in raw_ledger
                if isinstance(t, dict) and str(t.get("status") or "closed").lower() == "closed"
            ]
        if not trades and (data_dir is None or base_dir.resolve() == Path(DATA_DIR).resolve()):
            try:
                from astra_backend.trace_store import get_trace_store

                trace_rows = get_trace_store().query_closed_positions(limit=500)
                if isinstance(trace_rows, list) and trace_rows:
                    trades = [t for t in trace_rows if isinstance(t, dict)]
            except Exception:
                trades = []
        if not trades:
            raw_trades = _load_json(base_dir / "closed_trades_history.json", [])
            trades = [t for t in raw_trades if isinstance(t, dict)] if isinstance(raw_trades, list) else []
    else:
        trades = [t for t in closed_trades if isinstance(t, dict)]

    if shadow_report is None:
        shadow = {}
        if data_dir is None or base_dir.resolve() == Path(DATA_DIR).resolve():
            try:
                from astra_backend.shadow_runner import get_shadow_report
                from astra_backend.strategy_workbench import account_key as _grad_acct_key

                live_shadow = get_shadow_report(_grad_acct_key())
                if isinstance(live_shadow, dict) and live_shadow:
                    shadow = live_shadow
            except Exception:
                shadow = {}
        if not shadow:
            runs_dir = base_dir / "shadow_runs"
            if runs_dir.is_dir():
                for cand_file in sorted(runs_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
                    cand_data = _load_json(cand_file, {})
                    if isinstance(cand_data, dict) and cand_data:
                        shadow = cand_data
                        break
        if not shadow:
            raw_shadow = _load_json(base_dir / "shadow_runner_state.json", {})
            shadow = raw_shadow if isinstance(raw_shadow, dict) else {}
    else:
        shadow = dict(shadow_report)

    if latest_replay_report is None:
        replay = {}
        try:
            from astra_backend.strategy_replay_jobs import get_replay_job, list_replay_jobs

            for job_meta in list_replay_jobs(limit=10):
                if isinstance(job_meta, dict) and job_meta.get("status") == "completed":
                    full = get_replay_job(str(job_meta.get("id") or ""))
                    if isinstance(full, dict) and isinstance(full.get("report"), dict):
                        replay = full["report"]
                        break
        except Exception:
            replay = {}
    else:
        replay = dict(latest_replay_report)

    golden = golden_stress if golden_stress is not None else _run_or_cached_golden_stress(force=run_golden, now_ts=ts)

    features: List[Dict[str, Any]] = []
    suggested_updates: Dict[str, Any] = {}

    # ── 1. ASTRA_SHADOW_EVAL_ENABLED ───────────────────────────────────────────
    cur_shadow = int(_sf(eff.get("ASTRA_SHADOW_EVAL_ENABLED"), 0.0))
    data_writable = base_dir.exists() and base_dir.is_dir()
    if cur_shadow >= 1:
        f_shadow_status = "already_enabled"
        f_shadow_blockers: List[str] = []
    elif data_writable:
        f_shadow_status = "ready"
        f_shadow_blockers = []
        suggested_updates["ASTRA_SHADOW_EVAL_ENABLED"] = 1
    else:
        f_shadow_status = "needs_more_data"
        f_shadow_blockers = ["数据目录尚未初始化"]
    features.append({
        "key": "ASTRA_SHADOW_EVAL_ENABLED",
        "name": "影子评估轨迹记录",
        "risk_level": "low",
        "current_value": cur_shadow,
        "recommended_value": 1,
        "status": f_shadow_status,
        "summary": "零真实下单风险，仅记录影子信号评估数据以支撑后续策略与置信度分档校准。",
        "evidence": {
            "data_dir_ready": data_writable,
            "shadow_cycles_evaluated": int(_sf(shadow.get("cycles_evaluated"), 0.0)),
            "closed_trades_count": len(trades),
        },
        "blockers": f_shadow_blockers,
    })

    # ── 2. ASTRA_CONFIDENCE_TIER_SIZING_ENABLED ────────────────────────────────
    cur_conf = int(_sf(eff.get("ASTRA_CONFIDENCE_TIER_SIZING_ENABLED"), 0.0))
    conf_samples: List[tuple[float, float]] = []
    for row in trades:
        c = _extract_trade_confidence(row)
        if c is not None:
            conf_samples.append((c, _extract_trade_pnl(row)))
    high_pnls = [p for c, p in conf_samples if c >= 0.78]
    low_pnls = [p for c, p in conf_samples if c < 0.78]
    high_avg = round(sum(high_pnls) / len(high_pnls), 4) if high_pnls else None
    low_avg = round(sum(low_pnls) / len(low_pnls), 4) if low_pnls else None
    high_wr = round(sum(1 for p in high_pnls if p > 0) / len(high_pnls) * 100.0, 2) if high_pnls else None
    low_wr = round(sum(1 for p in low_pnls if p > 0) / len(low_pnls) * 100.0, 2) if low_pnls else None

    if cur_conf >= 1:
        f_conf_status = "already_enabled"
        f_conf_blockers: List[str] = []
    elif len(conf_samples) < 30 or len(high_pnls) < 8 or len(low_pnls) < 8:
        f_conf_status = "needs_more_data"
        f_conf_blockers = [f"带置信度的闭单样本不足（当前 {len(conf_samples)} 笔，需 ≥30 笔且高低分档各 ≥8 笔）"]
    elif high_avg is not None and low_avg is not None and high_avg > low_avg and high_avg > 0:
        f_conf_status = "ready"
        f_conf_blockers = []
        suggested_updates["ASTRA_CONFIDENCE_TIER_SIZING_ENABLED"] = 1
    else:
        f_conf_status = "not_recommended"
        f_conf_blockers = ["高置信度分档平均净收益未显著高于常规/低置信度分档，不建议放大分档仓位差异"]
    features.append({
        "key": "ASTRA_CONFIDENCE_TIER_SIZING_ENABLED",
        "name": "置信度分档仓位",
        "risk_level": "medium",
        "current_value": cur_conf,
        "recommended_value": 1,
        "status": f_conf_status,
        "summary": "要求高置信度（≥0.78）样本的期望收益严格优于低置信度样本后再开启。",
        "evidence": {
            "samples_with_confidence": len(conf_samples),
            "high_tier_count": len(high_pnls),
            "low_tier_count": len(low_pnls),
            "high_tier_avg_pnl": high_avg,
            "low_tier_avg_pnl": low_avg,
            "high_tier_win_rate_pct": high_wr,
            "low_tier_win_rate_pct": low_wr,
        },
        "blockers": f_conf_blockers,
    })

    # ── 3. ASTRA_TIME_STOP_HOURS ───────────────────────────────────────────────
    cur_ts_hours = round(_sf(eff.get("ASTRA_TIME_STOP_HOURS"), 0.0), 2)
    hold_samples: List[tuple[float, float]] = []
    for row in trades:
        hh = _extract_trade_hold_hours(row)
        if hh is not None:
            hold_samples.append((hh, _extract_trade_pnl(row)))
    long_held = [p for h, p in hold_samples if h >= 6.0]
    short_held = [p for h, p in hold_samples if h < 6.0]
    long_avg = round(sum(long_held) / len(long_held), 4) if long_held else None
    short_avg = round(sum(short_held) / len(short_held), 4) if short_held else None

    if cur_ts_hours > 0:
        f_ts_status = "already_enabled"
        f_ts_blockers: List[str] = []
    elif len(hold_samples) < 20 or len(long_held) < 5:
        f_ts_status = "needs_more_data"
        f_ts_blockers = [f"含持仓时长的闭单样本不足（当前 {len(hold_samples)} 笔，超时 ≥6h 样本 {len(long_held)} 笔，需分别 ≥20 / ≥5）"]
    elif long_avg is not None and long_avg < 0 and (short_avg is None or long_avg < short_avg):
        f_ts_status = "ready"
        f_ts_blockers = []
        suggested_updates["ASTRA_TIME_STOP_HOURS"] = 6.0
    else:
        f_ts_status = "not_recommended"
        f_ts_blockers = ["持仓超过 6 小时的交易平均仍呈正收益，开启短时间止损可能过早截断趋势利润"]
    features.append({
        "key": "ASTRA_TIME_STOP_HOURS",
        "name": "无进展时间止损（小时）",
        "risk_level": "medium",
        "current_value": cur_ts_hours,
        "recommended_value": 6.0,
        "status": f_ts_status,
        "summary": "对比 ≥6h 与 <6h 持仓的平均净盈亏，仅在超时持仓拖累绩效时建议开启 6 小时时间止损。",
        "evidence": {
            "samples_with_hold_time": len(hold_samples),
            "long_hold_count": len(long_held),
            "long_hold_avg_pnl": long_avg,
            "short_hold_avg_pnl": short_avg,
            "has_replay_report": bool(replay),
        },
        "blockers": f_ts_blockers,
    })

    # ── 4. ASTRA_MAX_SCALE_IN_COUNT ────────────────────────────────────────────
    cur_scale = int(_sf(eff.get("ASTRA_MAX_SCALE_IN_COUNT"), 0.0))
    all_pnls = [_extract_trade_pnl(t) for t in trades]
    avg_pnl = round(sum(all_pnls) / len(all_pnls), 4) if all_pnls else None
    golden_ok = bool(isinstance(golden, dict) and golden.get("passed") is True)
    scale_blockers: List[str] = []
    if cur_scale >= 1:
        f_scale_status = "already_enabled"
    else:
        if len(all_pnls) < 30:
            scale_blockers.append(f"闭单样本不足（当前 {len(all_pnls)} 笔，顺势加仓门槛 ≥30 笔）")
        if avg_pnl is not None and avg_pnl <= 0:
            scale_blockers.append(f"当前基线平均单笔净收益为 {avg_pnl:+.4f}U（≤0），禁止在负期望基线上叠加金字塔加仓")
        if golden is None:
            scale_blockers.append("尚未执行 BTC 急跌共振黄金压力场景回放校验（点击「运行黄金压力校验」）")
        elif not golden_ok:
            scale_blockers.append("BTC 急跌多仓共振压力场景未通过回撤护栏（ΔMDD > 1.5%）")

        if not scale_blockers and avg_pnl is not None and avg_pnl > 0 and golden_ok:
            f_scale_status = "ready"
            suggested_updates["ASTRA_MAX_SCALE_IN_COUNT"] = 1
        elif avg_pnl is not None and avg_pnl <= 0:
            f_scale_status = "not_recommended"
        elif golden is not None and not golden_ok:
            f_scale_status = "not_recommended"
        else:
            f_scale_status = "needs_more_data"

    features.append({
        "key": "ASTRA_MAX_SCALE_IN_COUNT",
        "name": "顺势金字塔加仓次数",
        "risk_level": "high",
        "current_value": cur_scale,
        "recommended_value": 1,
        "status": f_scale_status,
        "summary": "最高风控门槛：必须同时满足 ≥30 笔正期望闭单记录且通过 BTC 急跌共振压力回撤检验，首阶段仅建议试探 1 次。",
        "evidence": {
            "closed_trades_count": len(all_pnls),
            "avg_trade_pnl": avg_pnl,
            "golden_stress": golden,
        },
        "blockers": scale_blockers,
    })

    counts = {
        "ready_count": sum(1 for f in features if f["status"] == "ready"),
        "enabled_count": sum(1 for f in features if f["status"] == "already_enabled"),
        "needs_data_count": sum(1 for f in features if f["status"] == "needs_more_data"),
        "not_recommended_count": sum(1 for f in features if f["status"] == "not_recommended"),
    }
    return {
        "evaluated_at": ts,
        "summary": counts,
        "features": features,
        "suggested_risk_updates": suggested_updates,
        "golden_stress": golden,
    }
