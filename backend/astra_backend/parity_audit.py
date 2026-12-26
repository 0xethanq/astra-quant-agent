"""Live-vs-Replay Parity Audit (v9.4 E3).

Deterministically replays recent TraceStore decision cycles (snapshot + plan)
through the replay normalization & geometry pipeline without calling any LLM,
measuring intent match rate, price-geometry drift, and realized slippage drift.
"""
from __future__ import annotations

import json
import logging
import math

_logger = logging.getLogger(__name__)
from pathlib import Path
from statistics import median
import time
from typing import Any, Dict, List, Optional

from astra_backend.policy.io import _atomic_write_json
from astra_backend.sandbox.cost_model import calibrate_cost_model_from_trace

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_AUDIT_FILENAME = "parity_audit_latest.json"

_ACTIONABLE_OPEN = frozenset({"BUY_LONG", "SELL_SHORT"})
_ACTIONABLE_MGMT = frozenset({"CLOSE_MARKET", "REDUCE_PARTIAL", "UPDATE_SL", "UPDATE_TP", "UPDATE_SL_TP"})
_MGMT_ITEM_KINDS = frozenset({"manage", "position_mgmt", "management"})


def default_parity_audit_path(data_dir: Optional[Path] = None) -> Path:
    if data_dir is not None:
        return Path(data_dir) / DEFAULT_AUDIT_FILENAME
    from astra_backend.trading_settings import config_path

    return config_path(ROOT).with_name(DEFAULT_AUDIT_FILENAME)


def _sf(value: Any, default: float = 0.0) -> float:
    try:
        num = float(value)
        return num if math.isfinite(num) else default
    except (TypeError, ValueError):
        return default


def _bps_diff(a: float, b: float) -> Optional[float]:
    if a <= 0 or b <= 0:
        return None
    return abs(a - b) / b * 10_000.0


def _extract_packages(snapshot: Any) -> List[Dict[str, Any]]:
    if not isinstance(snapshot, dict):
        return []
    for key in ("packages", "market_packages", "instruments", "assets"):
        val = snapshot.get(key)
        if isinstance(val, list) and val:
            return [p for p in val if isinstance(p, dict)]
    market = snapshot.get("market")
    if isinstance(market, dict):
        for key in ("packages", "instruments", "assets"):
            val = market.get(key)
            if isinstance(val, list) and val:
                return [p for p in val if isinstance(p, dict)]
    return []


def _extract_active_insts(snapshot: Any) -> set[str]:
    if not isinstance(snapshot, dict):
        return set()
    # CanonicalMarketSnapshot v2 uses top-level `positions`; also accept legacy aliases.
    raw = (
        snapshot.get("positions")
        or snapshot.get("active_positions")
        or (snapshot.get("portfolio") or {}).get("positions")
        or []
    )
    out: set[str] = set()
    if isinstance(raw, list):
        for pos in raw:
            if isinstance(pos, dict):
                inst = str(pos.get("instId") or pos.get("inst_id") or pos.get("symbol") or "").strip()
                if inst:
                    out.add(inst)
    return out


def _resolve_cycle_risk_params(strategy_version_id: Optional[str]) -> tuple[int, int, float, Optional[Dict[str, Any]]]:
    """Load effective risk bounds for a cycle (fail-soft to live risk_constants)."""
    min_lev, max_lev, min_rr = 2, 10, 1.5
    risk_values: Optional[Dict[str, Any]] = None
    try:
        from scripts.risk_constants import trading_parameter as param

        min_lev = max(1, int(float(param("ASTRA_MIN_LEVERAGE"))))
        max_lev = max(min_lev, int(float(param("ASTRA_MAX_LEVERAGE"))))
        min_rr = max(0.5, float(param("ASTRA_MIN_RISK_REWARD")))
    except Exception as exc:
        _logger.debug("Fallback risk_constants in parity_audit: %s", exc)
    if strategy_version_id:
        try:
            from astra_backend.strategy_workbench import get_version

            ver = get_version(strategy_version_id)
            merged = {**(ver.get("risk_snapshot") or {}), **(ver.get("risk_overrides") or {})}
            if merged:
                risk_values = merged
                if merged.get("ASTRA_MIN_LEVERAGE"):
                    min_lev = max(1, int(float(merged["ASTRA_MIN_LEVERAGE"])))
                if merged.get("ASTRA_MAX_LEVERAGE"):
                    max_lev = max(min_lev, int(float(merged["ASTRA_MAX_LEVERAGE"])))
                if merged.get("ASTRA_MIN_RISK_REWARD"):
                    min_rr = max(0.5, float(merged["ASTRA_MIN_RISK_REWARD"]))
        except Exception as exc:
            _logger.debug("Failed to load version risk overrides in parity_audit: %s", exc)
    return min_lev, max_lev, min_rr, risk_values


def _replay_expected_intents(
    plan: Dict[str, Any],
    snapshot: Dict[str, Any],
    strategy_schema: str,
    *,
    strategy_version_id: Optional[str] = None,
) -> Dict[str, Dict[str, Any]]:
    """Deterministically normalize a recorded plan using the same V2/legacy pipeline as replay."""
    packages = _extract_packages(snapshot)
    expected: Dict[str, Dict[str, Any]] = {}
    if not isinstance(plan, dict):
        return expected

    is_v2 = (
        strategy_schema == "llm_portfolio_v2"
        or "new_entries" in plan
        or "positions_management" in plan
    )
    if is_v2 and packages:
        from astra_backend.brain.portfolio_v2 import validate_and_normalize_portfolio_plan_v2

        usdt_avail = _sf(
            snapshot.get("usdt_available")
            or (snapshot.get("account") or {}).get("usdt_available")
            or 10_000.0,
            10_000.0,
        )
        min_lev, max_lev, min_rr, risk_values = _resolve_cycle_risk_params(strategy_version_id)
        ctx_min_rr = _sf((snapshot.get("runtime_context") or {}).get("min_net_rr"))
        if ctx_min_rr > 0:
            replay_min_rr = ctx_min_rr
        elif strategy_schema == "llm_portfolio_v2":
            replay_min_rr = round(min(1.2, max(1.0, float(min_rr))), 2)
        else:
            replay_min_rr = min_rr
        norm, _ = validate_and_normalize_portfolio_plan_v2(
            plan,
            packages=packages,
            active_inst_ids=_extract_active_insts(snapshot),
            usdt_available=max(100.0, usdt_avail),
            min_leverage=min_lev,
            max_leverage=max_lev,
            min_net_rr=replay_min_rr,
            strict_v2=False,
            risk_values=risk_values,
        )
        for pm_key in ("position_management", "positions_management"):
            for item in norm.get(pm_key) or []:
                if not isinstance(item, dict):
                    continue
                inst = str(item.get("instId") or item.get("symbol") or "").strip()
                act = str(item.get("action") or "HOLD").strip().upper()
                if inst and act in _ACTIONABLE_MGMT:
                    expected[f"manage:{inst}"] = {
                        "action": act,
                        "sl_px": _sf(item.get("suggested_sl_price") or item.get("stop_loss_price")),
                        "tp_px": _sf(item.get("suggested_tp2_price") or item.get("suggested_tp1_price") or item.get("take_profit_price")),
                    }
        for item in norm.get("new_entries") or []:
            if not isinstance(item, dict):
                continue
            inst = str(item.get("instId") or item.get("symbol") or "").strip()
            act = str(item.get("action") or "WAIT").strip().upper()
            if inst and act in _ACTIONABLE_OPEN:
                expected[f"entry:{inst}"] = {
                    "action": act,
                    "entry_px": _sf(item.get("entry_price")),
                    "sl_px": _sf(item.get("stop_loss_price")),
                    "tp_px": _sf(item.get("take_profit_price") or item.get("tp2_price")),
                }
        norm_decisions = norm.get("decisions") if isinstance(norm.get("decisions"), dict) else {}
        for inst, item in norm_decisions.items():
            if not isinstance(item, dict):
                continue
            act = str(item.get("action") or "WAIT").strip().upper()
            if inst and act in _ACTIONABLE_OPEN:
                expected[f"entry:{inst}"] = {
                    "action": act,
                    "entry_px": _sf(item.get("entry_price")),
                    "sl_px": _sf(item.get("stop_loss_price")),
                    "tp_px": _sf(item.get("take_profit_price") or item.get("tp2_price")),
                }
        return expected

    # Legacy / normalized plan fallback
    for pm_key in ("position_management", "positions_management"):
        for item in plan.get(pm_key) or []:
            if not isinstance(item, dict):
                continue
            inst = str(item.get("instId") or item.get("symbol") or "").strip()
            act = str(item.get("action") or "HOLD").strip().upper()
            if inst and act in _ACTIONABLE_MGMT:
                expected[f"manage:{inst}"] = {
                    "action": act,
                    "sl_px": _sf(item.get("suggested_sl_price") or item.get("stop_loss_price")),
                    "tp_px": _sf(item.get("suggested_tp2_price") or item.get("suggested_tp1_price") or item.get("take_profit_price")),
                }
    decisions = plan.get("decisions") if isinstance(plan.get("decisions"), dict) else {}
    for inst, item in decisions.items():
        if not isinstance(item, dict):
            continue
        act = str(item.get("action") or "WAIT").strip().upper()
        if act in _ACTIONABLE_OPEN:
            expected[f"entry:{inst}"] = {
                "action": act,
                "entry_px": _sf(item.get("entry_price")),
                "sl_px": _sf(item.get("stop_loss_price")),
                "tp_px": _sf(item.get("take_profit_price")),
            }
    return expected


def _replay_v3_expected_intents(
    plan: Dict[str, Any],
    snapshot: Dict[str, Any],
    strategy_schema: str,
    *,
    strategy_version_id: Optional[str] = None,
) -> Dict[str, Dict[str, Any]]:
    """Deterministically re-evaluate candidate_portfolio_v3 / quant_pure intent expectations."""
    from astra_backend.playbook_registry import effective_playbook_policy
    from astra_backend.strategy_workbench import get_version
    from astra_backend.brain.portfolio_allocator import build_v3_candidate_decisions

    packages = _extract_packages(snapshot)
    if not packages:
        return {}
    ctx = snapshot.get("runtime_context") if isinstance(snapshot.get("runtime_context"), dict) else snapshot
    version: Dict[str, Any] = {"mode": strategy_schema}
    if strategy_version_id:
        try:
            loaded = get_version(strategy_version_id)
            if isinstance(loaded, dict):
                version = loaded
        except Exception as exc:
            _logger.debug("Failed to load strategy version %s in parity_audit: %s", strategy_version_id, exc)

    live_positions = snapshot.get("positions")
    if not isinstance(live_positions, (list, dict)):
        live_positions = snapshot.get("active_positions") or []
    equity = _sf(next(
        (ctx[k] for k in ("equity", "equity_usdt", "total_eq", "usdt_available") if ctx.get(k) is not None),
        snapshot.get("usdt_available"),
    ))
    risk = plan.get("allocation_risk")
    if not isinstance(risk, dict):
        risk = dict(ctx.get("risk") or {})
        if isinstance(version.get("risk_overrides"), dict):
            risk.update(version["risk_overrides"])

    # New traces retain every review, including rejected alternatives for the same instrument.
    veto_reviews = plan.get("veto_reviews")
    position_reviews = plan.get("position_reviews")
    if "veto_reviews" not in plan and strategy_schema != "quant_pure":
        veto_reviews = {}
        for row in plan.get("funnel") or []:
            if not isinstance(row, dict) or not row.get("candidate_id"):
                continue
            verdict = row.get("veto_verdict")
            if verdict in ("APPROVE", "REDUCE", "VETO"):
                veto_reviews[row["candidate_id"]] = {"verdict": verdict}
        for inst, dec in (plan.get("decisions") or {}).items():
            if not isinstance(dec, dict):
                continue
            verdict = str(dec.get("veto_verdict") or "").strip().upper()
            if verdict in {"APPROVE", "REDUCE", "VETO"}:
                veto_reviews.setdefault(str(dec.get("candidate_id") or inst), {"verdict": verdict})
    if "position_reviews" not in plan and strategy_schema != "quant_pure":
        position_reviews = {}
        for pm in plan.get("position_management") or []:
            if isinstance(pm, dict) and pm.get("instId"):
                action = pm.get("action")
                position_reviews[str(pm["instId"])] = {
                    "verdict": "CLOSE_THESIS_INVALIDATED" if action == "CLOSE_MARKET" else action,
                    "reduce_pct": pm.get("reduce_pct"),
                    "reason": str(pm.get("reason") or ""),
                }

    _bundle, allocated = build_v3_candidate_decisions(
        packages=packages,
        live_positions=live_positions,
        pending_orders=ctx.get("pending_orders") or [],
        equity_usdt=equity,
        free_margin_usdt=ctx.get("usdt_available"),
        risk=risk,
        version=version,
        veto_reviews=veto_reviews,
        position_reviews=position_reviews,
        cost_bps_by_symbol=plan.get("cost_bps_by_symbol"),
        instrument_specs=ctx.get("instrument_specs"),
        playbook_policy=plan.get("playbook_policy") if isinstance(plan.get("playbook_policy"), dict)
        else effective_playbook_policy(version, allow_dynamic_scorecards=False),
        as_of_ms=int(ctx.get("as_of_ms") or ctx.get("timestamp_ms") or 0) or None,
    )
    expected: Dict[str, Dict[str, Any]] = {}
    for pm in allocated.get("position_management") or []:
        if not isinstance(pm, dict):
            continue
        inst = str(pm.get("instId") or "").strip()
        act = str(pm.get("action") or "HOLD").strip().upper()
        if inst and act in _ACTIONABLE_MGMT:
            expected[f"manage:{inst}"] = {
                "action": act,
                "entry_px": 0.0,
                "sl_px": _sf(pm.get("suggested_sl_price")),
                "tp_px": _sf(pm.get("suggested_tp2_price") or pm.get("suggested_tp1_price")),
            }
    for inst, dec in (allocated.get("decisions") or {}).items():
        if not isinstance(dec, dict):
            continue
        act = str(dec.get("action") or "WAIT").strip().upper()
        if act in _ACTIONABLE_OPEN:
            expected[f"entry:{inst}"] = {
                "action": act,
                "entry_px": _sf(dec.get("entry_price")),
                "sl_px": _sf(dec.get("stop_loss_price")),
                "tp_px": _sf(dec.get("take_profit_price")),
            }
    return expected


def run_parity_audit(
    trace_store: Any = None,
    *,
    lookback_hours: float = 24.0,
    max_cycles: int = 120,
    venue: Optional[str] = None,
    environment: Optional[str] = None,
    now_ms: Optional[int] = None,
    output_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Audit live vs replay parity over recent TraceStore cycles and fills."""
    if trace_store is None:
        from astra_backend.trace_store import get_trace_store

        trace_store = get_trace_store()

    ts_now = int(now_ms if now_ms is not None else time.time() * 1000)
    cutoff_ms = ts_now - int(max(1.0, float(lookback_hours)) * 3600 * 1000)

    clauses = ["created_ms >= ?", "status = 'completed'"]
    params: List[Any] = [cutoff_ms]
    if venue:
        clauses.append("venue = ?")
        params.append(str(venue))
    if environment:
        clauses.append("environment = ?")
        params.append(str(environment))
    params.append(max(1, min(500, int(max_cycles))))

    with trace_store._lock:
        conn = trace_store._connect()
        try:
            cycle_ids = [
                str(r["cycle_id"])
                for r in conn.execute(
                    f"SELECT cycle_id FROM decision_cycles WHERE {' AND '.join(clauses)} "
                    "ORDER BY created_ms DESC LIMIT ?",
                    params,
                ).fetchall()
            ]
        finally:
            conn.close()

    cost_model = calibrate_cost_model_from_trace(trace_store, venue=venue, environment=environment)

    checked_cycles = 0
    skipped_no_snapshot = 0
    intent_total = 0
    intent_matches = 0
    recorded_blocked_count = 0
    geometry_drifts_bps: List[float] = []
    slippage_drifts_bps: List[float] = []
    favorable_slippages_bps: List[float] = []
    mismatches: List[Dict[str, Any]] = []

    for cid in cycle_ids:
        trace = trace_store.trace_by_cycle(cid, include_snapshot=True, include_news=False)
        if not isinstance(trace, dict):
            continue
        cyc = trace.get("cycle") or {}
        snap = cyc.get("snapshot")
        plan = cyc.get("plan")
        if not isinstance(snap, dict) or not isinstance(plan, dict):
            skipped_no_snapshot += 1
            continue

        checked_cycles += 1
        sched = str(cyc.get("strategy_schema") or "")
        if sched in {"candidate_portfolio_v3", "quant_pure"} or str(plan.get("schema_version") or "") in {
            "candidate_portfolio_v3",
            "quant_pure",
        }:
            expected = _replay_v3_expected_intents(
                plan,
                snap,
                sched or str(plan.get("schema_version") or "candidate_portfolio_v3"),
                strategy_version_id=cyc.get("strategy_version_id"),
            )
        else:
            expected = _replay_expected_intents(
                plan,
                snap,
                sched,
                strategy_version_id=cyc.get("strategy_version_id"),
            )

        recorded: Dict[str, Dict[str, Any]] = {}
        blocked_keys: set[str] = set()
        for item in trace.get("items") or []:
            if not isinstance(item, dict):
                continue
            inst = str(item.get("inst_id") or "").strip()
            act = str(item.get("action") or "WAIT").strip().upper()
            kind = str(item.get("item_kind") or "entry").strip().lower()
            status = str(item.get("status") or "").strip().lower()
            if status == "blocked":
                recorded_blocked_count += 1
                if inst:
                    blocked_keys.add(f"entry:{inst}")
                continue
            if kind in _MGMT_ITEM_KINDS and act in _ACTIONABLE_MGMT:
                recorded[f"manage:{inst}"] = item
            elif kind not in _MGMT_ITEM_KINDS and act in _ACTIONABLE_OPEN:
                recorded[f"entry:{inst}"] = item

        all_keys = sorted(set(expected.keys()) | set(recorded.keys()))
        for key in all_keys:
            # Skip entries that live gatekeeper explicitly blocked (not a normalization drift)
            if key in blocked_keys and key not in recorded:
                continue
            intent_total += 1
            exp = expected.get(key)
            rec = recorded.get(key)
            if exp is not None and rec is not None and exp["action"] == str(rec.get("action") or "").upper():
                intent_matches += 1
                # Measure geometry drift on entry/SL/TP
                for exp_k, rec_k in (("entry_px", "planned_entry_px"), ("sl_px", "planned_sl_px"), ("tp_px", "planned_tp_px")):
                    d_bps = _bps_diff(_sf(exp.get(exp_k)), _sf(rec.get(rec_k)))
                    if d_bps is not None:
                        geometry_drifts_bps.append(d_bps)
            else:
                mismatches.append({
                    "cycle_id": cid,
                    "as_of_ms": cyc.get("as_of_ms"),
                    "key": key,
                    "expected_action": exp["action"] if exp else "NONE",
                    "recorded_action": str(rec.get("action")) if rec else "NONE",
                })

        # Slippage drift vs calibrated/default cost model (track both adverse and favorable fills)
        for oi in trace.get("orders") or []:
            if not isinstance(oi, dict):
                continue
            slip = oi.get("slippage_bps")
            if slip is None:
                continue
            slip_f = _sf(slip, float("nan"))
            if slip_f != slip_f:
                continue
            inst = str(oi.get("inst_id") or "")
            expected_bps = cost_model.for_symbol(inst).slippage * 10_000.0
            if slip_f < 0:
                favorable_slippages_bps.append(slip_f)
            else:
                slippage_drifts_bps.append(abs(slip_f - expected_bps))

    match_rate = round((intent_matches / intent_total) * 100.0, 2) if intent_total > 0 else 100.0
    geom_med = round(median(geometry_drifts_bps), 3) if geometry_drifts_bps else 0.0
    slip_med = round(median(slippage_drifts_bps), 3) if slippage_drifts_bps else 0.0
    fav_slip_med = round(median(favorable_slippages_bps), 3) if favorable_slippages_bps else 0.0

    # Post-fill exit / ratchet / scale-out parity summary from closed TraceStore lifecycles
    exit_parity: Dict[str, Any] = {
        "closed_positions": 0,
        "by_close_cause": {},
        "scale_out_coverage_pct": 0.0,
        "sl_ratchet_coverage_pct": 0.0,
        "missing_close_cause_count": 0,
    }
    try:
        closed_lifecycles = [
            r for r in trace_store.query_closed_positions(
                venue=venue,
                environment=environment,
                limit=500,
            )
            if int(r.get("close_ts_ms") or 0) >= cutoff_ms
        ]
        total_closed = len(closed_lifecycles)
        if total_closed > 0:
            by_cause: Dict[str, int] = {}
            so_hits = 0
            ratchet_hits = 0
            missing_cause = 0
            for pos_row in closed_lifecycles:
                cause = str(pos_row.get("close_cause") or "").strip().lower()
                if not cause or cause == "unknown":
                    missing_cause += 1
                    cause = "unknown"
                by_cause[cause] = by_cause.get(cause, 0) + 1
                if int(pos_row.get("scale_out_phase") or 0) >= 1 or cause == "scale_out":
                    so_hits += 1
                init_sl = _sf(pos_row.get("initial_sl_px"), 0.0)
                cur_sl = _sf(pos_row.get("current_sl_px"), 0.0)
                if init_sl > 0 and cur_sl > 0 and abs(cur_sl - init_sl) > 1e-9:
                    ratchet_hits += 1
            exit_parity = {
                "closed_positions": total_closed,
                "by_close_cause": by_cause,
                "scale_out_coverage_pct": round((so_hits / total_closed) * 100.0, 2),
                "sl_ratchet_coverage_pct": round((ratchet_hits / total_closed) * 100.0, 2),
                "missing_close_cause_count": missing_cause,
            }
    except Exception as exc:
        _logger.debug("Exit parity lifecycle summary skipped: %s", exc)

    drift_alerts: List[str] = []
    if intent_total >= 3 and match_rate < 95.0:
        drift_alerts.append(f"Intent match rate dropped to {match_rate:.1f}% ({intent_matches}/{intent_total})")
    if geometry_drifts_bps and geom_med > 15.0:
        drift_alerts.append(f"Median price-geometry drift {geom_med:.1f} bps exceeds 15 bps threshold")
    if slippage_drifts_bps and slip_med > 10.0:
        drift_alerts.append(f"Median execution slippage drift {slip_med:.1f} bps exceeds 10 bps threshold")

    report = {
        "ts": round(ts_now / 1000.0, 3),
        "ts_ms": ts_now,
        "lookback_hours": float(lookback_hours),
        "venue": venue or "all",
        "environment": environment or "all",
        "checked_cycles": checked_cycles,
        "skipped_no_snapshot": skipped_no_snapshot,
        "intent_total": intent_total,
        "intent_matches": intent_matches,
        "intent_match_rate_pct": match_rate,
        "recorded_blocked_count": recorded_blocked_count,
        "geometry_samples": len(geometry_drifts_bps),
        "geometry_drift_bps_median": geom_med,
        "slippage_samples": len(slippage_drifts_bps),
        "slippage_drift_bps_median": slip_med,
        "favorable_slippage_samples": len(favorable_slippages_bps),
        "favorable_slippage_bps_median": fav_slip_med,
        "exit_parity": exit_parity,
        "cost_model_source": cost_model.source,
        "drift_alerts_count": len(drift_alerts),
        "drift_alerts": drift_alerts,
        "mismatches": mismatches[:50],
    }

    if output_path is not None:
        _atomic_write_json(Path(output_path), report)
    return report


def load_latest_parity_audit(path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    target = Path(path) if path is not None else default_parity_audit_path()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return None
    return raw if isinstance(raw, dict) else None
