"""Continuous validation: post-publish observation, rollback advisories, and 6-dimension AI scorecard.

Strictly read-only. Never mutates strategy pointers, submits orders, or closes positions.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import logging
from pathlib import Path
import sqlite3
import time
from typing import Any, Mapping, Sequence

from astra_backend.attribution.live_forward import get_live_forward_ai_attribution
from astra_backend.config import resolve_db_path
from astra_backend.health_center import HIGH_SLIPPAGE_BPS
from astra_backend.llm.capabilities import estimate_spend_usd_decimal
from astra_backend.sqlite_kit import open_sqlite
from astra_backend.trace.entry_funnel import entry_funnel
from astra_backend.trace.schema import default_trace_db_path
from astra_backend.trade_archive import _execution_quality

_logger = logging.getLogger(__name__)
_WINDOW_MS = {
    "24h": 86_400_000,
    "7d": 7 * 86_400_000,
    "30d": 30 * 86_400_000,
    "all": None,
}
_Q2 = Decimal("0.01")
_Q4 = Decimal("0.0001")
_ZERO = Decimal("0")


def _dec(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = Decimal(str(raw))
        return val if val.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def _fmt(val: Decimal | None, quantum: Decimal = _Q4) -> str | None:
    if val is None:
        return None
    return str(val.quantize(quantum, rounding=ROUND_HALF_UP))


def _parse_account_scope(account: str) -> tuple[str, str, str] | None:
    """Split canonical workbench scope `venue:mode:identity` into `(identity, venue, mode)`."""
    parts = str(account or "").split(":", 2)
    if len(parts) != 3 or not all(parts):
        return None
    venue, mode, identity = parts
    return (identity, venue, mode)


def _match_account_keys(account: str, scope: tuple[str, str, str] | None) -> tuple[str, ...]:
    """Support both full `venue:mode:identity` and raw `identity` account_key styles."""
    keys = [account] if account else []
    if scope and scope[0] not in keys:
        keys.append(scope[0])
    return tuple(keys)


def _query_window_slice(
    db_path: Path,
    account: str,
    *,
    since_ms: int,
    version: str | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    """Read scoped orders, positions, and risk incident counts from trace DB in one snapshot."""
    if not db_path.is_file() or not account:
        return [], [], {"cycles": 0, "open_incidents": 0, "incidents_since": 0, "severe_incidents": 0, "blocked_since": 0}
    scope = _parse_account_scope(account)
    keys = _match_account_keys(account, scope)
    venue = scope[1] if scope else None
    mode = scope[2] if scope else None
    key_placeholders = ",".join("?" for _ in keys)

    try:
        with open_sqlite(db_path, timeout=1, readonly=True) as conn:
            conn.execute("BEGIN")
            tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            orders: list[dict[str, Any]] = []
            positions: list[dict[str, Any]] = []
            stats = {"cycles": 0, "open_incidents": 0, "incidents_since": 0, "severe_incidents": 0, "blocked_since": 0}

            if "order_intents" in tables:
                cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(order_intents)").fetchall()}
                filled_expr = "filled_ms" if "filled_ms" in cols else "NULL AS filled_ms"
                sql = (
                    "SELECT client_order_id, inst_id, side, pos_side, order_type, intent_kind, "
                    "planned_px, fill_px, slippage_bps, requested_sz, filled_sz, fee_usdt, "
                    f"state, protection_state, created_ms, updated_ms, {filled_expr} "
                    f"FROM order_intents WHERE account_key IN ({key_placeholders}) "
                    "AND (? IS NULL OR venue = ?) AND (? IS NULL OR environment = ?) "
                    "AND created_ms >= ? AND (? IS NULL OR strategy_version_id = ?) "
                    "ORDER BY created_ms DESC LIMIT 2000"
                )
                orders = [
                    dict(r)
                    for r in conn.execute(
                        sql, (*keys, venue, venue, mode, mode, since_ms, version, version)
                    ).fetchall()
                ]

            if "position_lifecycle" in tables:
                pos_sql = (
                    "SELECT position_uid, inst_id, pos_side, state, strategy_version_id, "
                    "open_ts_ms, close_ts_ms, gross_pnl, open_fee, close_fee, funding_fee, "
                    "net_pnl, mfe_r, mae_r, give_back_r, exit_efficiency_pct, "
                    "entry_slippage_bps, exit_slippage_bps "
                    f"FROM position_lifecycle WHERE account_key IN ({key_placeholders}) "
                    "AND (? IS NULL OR venue = ?) AND (? IS NULL OR environment = ?) "
                    "AND ((state = 'closed' AND COALESCE(close_ts_ms, open_ts_ms) >= ?) "
                    "OR (state = 'open' AND open_ts_ms >= ?)) "
                    "AND (? IS NULL OR strategy_version_id = ?) "
                    "ORDER BY COALESCE(close_ts_ms, open_ts_ms) DESC LIMIT 1000"
                )
                positions = [
                    dict(r)
                    for r in conn.execute(
                        pos_sql, (*keys, venue, venue, mode, mode, since_ms, since_ms, version, version)
                    ).fetchall()
                ]

            if "decision_cycles" in tables:
                cyc_sql = (
                    f"SELECT COUNT(*) FROM decision_cycles WHERE account_key IN ({key_placeholders}) "
                    "AND (? IS NULL OR venue = ?) AND (? IS NULL OR environment = ?) "
                    "AND COALESCE(as_of_ms, created_ms) >= ? AND (? IS NULL OR strategy_version_id = ?)"
                )
                stats["cycles"] = int(
                    conn.execute(cyc_sql, (*keys, venue, venue, mode, mode, since_ms, version, version)).fetchone()[0]
                )

            if "risk_incidents" in tables:
                inc_sql = (
                    "SELECT COUNT(*) FILTER (WHERE recovered_ms IS NULL) AS open_cnt, "
                    "COUNT(*) FILTER (WHERE last_ms >= ?) AS since_cnt, "
                    "COUNT(*) FILTER (WHERE last_ms >= ? AND peak_level >= 3) AS severe_cnt, "
                    "COALESCE(SUM(blocked_count) FILTER (WHERE last_ms >= ?), 0) AS blocked_cnt "
                    f"FROM risk_incidents WHERE account_key IN ({key_placeholders}) "
                    "AND (? IS NULL OR venue = ?) AND (? IS NULL OR environment = ?)"
                )
                irow = conn.execute(
                    inc_sql, (since_ms, since_ms, since_ms, *keys, venue, venue, mode, mode)
                ).fetchone()
                if irow is not None:
                    stats["open_incidents"] = int(irow["open_cnt"] or 0)
                    stats["incidents_since"] = int(irow["since_cnt"] or 0)
                    stats["severe_incidents"] = int(irow["severe_cnt"] or 0)
                    stats["blocked_since"] = int(irow["blocked_cnt"] or 0)

            return orders, positions, stats
    except (sqlite3.Error, OSError) as exc:
        _logger.warning("Evolution trace slice unavailable (%s)", type(exc).__name__)
        return [], [], {"cycles": 0, "open_incidents": 0, "incidents_since": 0, "severe_incidents": 0, "blocked_since": 0}


def _win_rate_pct(positions: Sequence[Mapping[str, Any]]) -> tuple[int, int, str | None]:
    closed = [p for p in positions if p.get("state") == "closed"]
    wins = losses = 0
    for pos in closed:
        net = _dec(pos.get("net_pnl"))
        if net is None:
            continue
        if net > _ZERO:
            wins += 1
        elif net < _ZERO:
            losses += 1
    decided = wins + losses
    rate = _fmt(Decimal(wins) / Decimal(decided) * Decimal(100), _Q2) if decided else None
    return wins, losses, rate


def build_post_publish_observation(
    account: str,
    *,
    trace_store: Any,
    activation_ms: int | None,
    active_version: str | None,
    baseline_version: str | None,
    loaded_status: str,
    anomalies: Sequence[str],
    stage_counts: Mapping[str, int],
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Compare post-publish runtime metrics against baseline and emit a read-only rollback advisory."""
    now = time.time_ns() // 1_000_000 if now_ms is None else int(now_ms)
    rollback_target = baseline_version or "default(builtin)"
    if not active_version:
        return {
            "status": "no_active_version",
            "active_version": None,
            "baseline_version": baseline_version,
            "rollback_target": rollback_target,
            "auto_rollback_disabled": True,
            "auto_close_disabled": True,
            "observation_hours": None,
            "sample_sufficient": False,
            "rollback_reasons": [],
            "watch_reasons": [],
            "post_publish": None,
            "baseline_comparison": None,
        }

    db_path = Path(getattr(trace_store, "db_path", None) or default_trace_db_path())
    since_ms = int(activation_ms) if activation_ms is not None and activation_ms > 0 else max(0, now - 86_400_000)
    obs_hours = round(max(0.0, (now - since_ms) / 3_600_000.0), 2)

    orders, positions, stats = _query_window_slice(db_path, account, since_ms=since_ms, version=active_version)
    quality = _execution_quality(orders, positions, window="post_publish")
    wins, losses, win_rate = _win_rate_pct(positions)

    post_summary = {
        "cycles": stats["cycles"],
        "orders_total": quality["orders"]["total"],
        "orders_filled": quality["orders"]["filled"],
        "fill_rate_pct": quality["orders"]["fill_rate_pct"],
        "avg_slippage_bps": quality["slippage"]["avg_bps"],
        "avg_fill_wait_ms": quality["fill_wait"]["avg_ms"],
        "closed_trades": quality["costs"]["closed_positions"],
        "open_trades": quality["costs"]["open_positions"],
        "wins": wins,
        "losses": losses,
        "win_rate_pct": win_rate,
        "gross_pnl_usd": quality["costs"]["gross_pnl_usd"],
        "net_pnl_usd": quality["costs"]["net_pnl_usd"],
        "total_fee_usd": quality["costs"]["total_fee_usd"],
        "funding_fee_usd": quality["costs"]["funding_fee_usd"],
        "cost_drag_usd": quality["costs"]["cost_drag_usd"],
        "avg_exit_efficiency_pct": quality["trade_quality"]["avg_exit_efficiency_pct"],
        "open_risk_incidents": stats["open_incidents"],
        "risk_incidents_since_publish": stats["incidents_since"],
        "severe_risk_incidents": stats["severe_incidents"],
        "blocked_intents_since_publish": stats["blocked_since"],
    }

    baseline_cmp: dict[str, Any] | None = None
    slippage_delta: Decimal | None = None
    if baseline_version:
        b_orders, b_positions, _ = _query_window_slice(db_path, account, since_ms=0, version=baseline_version)
        b_quality = _execution_quality(b_orders, b_positions, window="baseline")
        _, _, b_win_rate = _win_rate_pct(b_positions)
        cur_slip = _dec(quality["slippage"]["avg_bps"])
        base_slip = _dec(b_quality["slippage"]["avg_bps"])
        if cur_slip is not None and base_slip is not None:
            slippage_delta = cur_slip - base_slip
        baseline_cmp = {
            "baseline_version": baseline_version,
            "available": bool(b_orders or b_positions),
            "orders_filled": b_quality["orders"]["filled"],
            "closed_trades": b_quality["costs"]["closed_positions"],
            "win_rate_pct": b_win_rate,
            "avg_slippage_bps": b_quality["slippage"]["avg_bps"],
            "net_pnl_usd": b_quality["costs"]["net_pnl_usd"],
            "slippage_delta_bps": _fmt(slippage_delta, _Q2),
        }

    rollback_reasons: list[str] = []
    watch_reasons: list[str] = []

    if loaded_status == "version_mismatch" or "runtime_version_mismatch" in anomalies:
        rollback_reasons.append("runtime_version_mismatch")
    if "ambiguous_or_unconfirmed_orders" in anomalies:
        rollback_reasons.append("ambiguous_or_unconfirmed_orders")
    if stats["severe_incidents"] > 0:
        rollback_reasons.append("severe_risk_incident_post_publish")
    if int(stage_counts.get("ai_fail_closed") or 0) >= 3:
        rollback_reasons.append("ai_fail_closed_spike")
    cur_slip = _dec(quality["slippage"]["avg_bps"])
    if quality["slippage"]["samples"] >= 2 and cur_slip is not None and cur_slip > HIGH_SLIPPAGE_BPS:
        rollback_reasons.append("high_slippage_post_publish")

    if stats["open_incidents"] > 0 and "severe_risk_incident_post_publish" not in rollback_reasons:
        watch_reasons.append("open_risk_incident_post_publish")
    if int(stage_counts.get("data_unavailable") or 0) > 0:
        watch_reasons.append("recent_data_unavailable")
    if slippage_delta is not None and slippage_delta > Decimal("10"):
        watch_reasons.append("slippage_worsened_vs_baseline")
    fill_rate = _dec(quality["orders"]["fill_rate_pct"])
    if quality["orders"]["total"] >= 5 and fill_rate is not None and fill_rate < Decimal("45"):
        watch_reasons.append("low_fill_rate_post_publish")

    sample_sufficient = post_summary["closed_trades"] >= 3 or post_summary["orders_filled"] >= 5
    if rollback_reasons:
        status = "rollback_advised"
    elif watch_reasons:
        status = "watch"
    elif not sample_sufficient or loaded_status == "awaiting_runtime_confirmation":
        status = "observing"
    else:
        status = "healthy"

    return {
        "status": status,
        "active_version": active_version,
        "baseline_version": baseline_version,
        "rollback_target": rollback_target,
        "auto_rollback_disabled": True,
        "auto_close_disabled": True,
        "observation_hours": obs_hours,
        "sample_sufficient": sample_sufficient,
        "rollback_reasons": rollback_reasons,
        "watch_reasons": watch_reasons,
        "post_publish": post_summary,
        "baseline_comparison": baseline_cmp,
    }


def _model_reliability_block(gateway_db: Path, *, since_ms: int, now_ms: int) -> dict[str, Any]:
    if not gateway_db.is_file():
        return {"available": False, "scope": "instance_wide"}
    start_iso = datetime.fromtimestamp(since_ms / 1000.0, timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
    end_iso = datetime.fromtimestamp(now_ms / 1000.0, timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
    try:
        with open_sqlite(gateway_db, timeout=1, readonly=True) as conn:
            tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "model_calls" not in tables:
                return {"available": False, "scope": "instance_wide"}
            rows = conn.execute(
                "SELECT model, COUNT(*) AS calls, COUNT(*) FILTER (WHERE status='success') AS successes, "
                "SUM(duration_ms) AS duration, SUM(input_tokens) AS inputs, "
                "SUM(output_tokens) AS outputs, SUM(cached_tokens) AS cached, "
                "COUNT(*) FILTER (WHERE status='success' AND "
                "(input_tokens IS NULL OR output_tokens IS NULL OR input_tokens+output_tokens=0)) AS missing_usage "
                "FROM model_calls WHERE started_at BETWEEN ? AND ? GROUP BY model",
                (start_iso, end_iso),
            ).fetchall()
    except (sqlite3.Error, OSError) as exc:
        _logger.warning("Scorecard gateway model query unavailable (%s)", type(exc).__name__)
        return {"available": False, "scope": "instance_wide"}

    calls = sum(int(r["calls"] or 0) for r in rows)
    if calls == 0:
        return {"available": True, "scope": "instance_wide", "calls": 0, "success_rate_pct": None,
                "avg_latency_ms": None, "tokens": 0, "estimated_cost_usd": None, "unpriced_models": 0}
    successes = sum(int(r["successes"] or 0) for r in rows)
    duration_total = sum(int(r["duration"] or 0) for r in rows)
    total_cost = _ZERO
    tokens = unpriced = 0
    for row in rows:
        inp = int(row["inputs"] or 0)
        out = int(row["outputs"] or 0)
        cached = int(row["cached"] or 0)
        tokens += inp + out
        cost, known = estimate_spend_usd_decimal(row["model"], inp, out, cached)
        if not known or int(row["missing_usage"] or 0) > 0:
            unpriced += 1
        total_cost += cost
    return {
        "available": True,
        "scope": "instance_wide",
        "calls": calls,
        "successes": successes,
        "success_rate_pct": _fmt(Decimal(successes) / Decimal(calls) * Decimal(100), _Q2),
        "avg_latency_ms": int(duration_total / calls),
        "tokens": tokens,
        "estimated_cost_usd": str(total_cost) if unpriced == 0 and tokens > 0 else None,
        "unpriced_models": unpriced,
    }


def build_evolution_scorecard(
    account: str,
    *,
    window: str = "7d",
    version: str | None = None,
    trace_store: Any = None,
    gateway_db_path: Path | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Build an independent 6-dimension AI evaluation scorecard with explicit uncertainty disclosure."""
    now = time.time_ns() // 1_000_000 if now_ms is None else int(now_ms)
    span = _WINDOW_MS.get(window, _WINDOW_MS["7d"])
    since_ms = 0 if span is None else max(0, now - span)
    db_path = Path(getattr(trace_store, "db_path", None) or default_trace_db_path())
    gw_path = gateway_db_path or resolve_db_path("ASTRA_GATEWAY_DB", "astra_gateway.db")

    orders, positions, stats = _query_window_slice(db_path, account, since_ms=since_ms, version=version)
    quality = _execution_quality(orders, positions, window=window)
    wins, losses, win_rate = _win_rate_pct(positions)

    # 1. Realized Outcome
    outcome = {
        "evidence_type": "realized_trace",
        "closed_trades": quality["costs"]["closed_positions"],
        "open_trades": quality["costs"]["open_positions"],
        "wins": wins,
        "losses": losses,
        "win_rate_pct": win_rate,
        "gross_pnl_usd": quality["costs"]["gross_pnl_usd"],
        "net_pnl_usd": quality["costs"]["net_pnl_usd"],
        "avg_mfe_r": quality["trade_quality"]["avg_mfe_r"],
        "avg_mae_r": quality["trade_quality"]["avg_mae_r"],
        "avg_give_back_r": quality["trade_quality"]["avg_give_back_r"],
        "avg_exit_efficiency_pct": quality["trade_quality"]["avg_exit_efficiency_pct"],
        "mfe_samples": quality["trade_quality"]["mfe_samples"],
    }

    # 2. Execution Drag
    execution_drag = {
        "evidence_type": "realized_orders_and_fees",
        "orders": quality["orders"],
        "slippage": quality["slippage"],
        "fill_wait": quality["fill_wait"],
        "open_fee_usd": quality["costs"]["open_fee_usd"],
        "close_fee_usd": quality["costs"]["close_fee_usd"],
        "total_fee_usd": quality["costs"]["total_fee_usd"],
        "funding_fee_usd": quality["costs"]["funding_fee_usd"],
        "cost_drag_usd": quality["costs"]["cost_drag_usd"],
        "cost_to_gross_pct": quality["costs"]["cost_to_gross_pct"],
    }

    # 3. Active Management (Forward AI Counterfactuals)
    fwd = get_live_forward_ai_attribution(account, strategy_version_id=version) or {}
    active_management = {
        "evidence_type": "forward_counterfactual",
        "settled_tracks": int(fwd.get("settled_tracks_count") or 0),
        "open_tracks": int(fwd.get("open_tracks_count") or 0),
        "early_exit_count": int(fwd.get("early_exit_count") or 0),
        "early_exit_net_impact_usdt": fwd.get("early_exit_net_impact_usdt"),
        "reduce_count": int(fwd.get("reduce_count") or 0),
        "reduce_net_impact_usdt": fwd.get("reduce_net_impact_usdt"),
        "capital_guard_blocked_count": int(fwd.get("capital_guard_blocked_count") or 0),
        "capital_guard_net_impact_usdt": fwd.get("capital_guard_net_impact_usdt"),
        "gross_ai_impact_usdt": fwd.get("gross_ai_impact_usdt"),
        "actual_llm_cost_usd": fwd.get("actual_llm_cost_usd"),
        "net_ai_value_usdt": fwd.get("net_ai_value_usdt"),
        "negative_ai_warning": bool(fwd.get("negative_ai_warning")),
    }

    # 4. Risk Gate & Wait Discipline (24h Entry Funnel Counterfactual)
    risk_gate: dict[str, Any] = {"evidence_type": "minute_bar_counterfactual", "available": False}
    if trace_store is not None and db_path.is_file():
        try:
            funnel = entry_funnel(trace_store, account, version, now_ms=now)
            entries = int(funnel.get("entries") or 0)
            counts = funnel.get("counts") or {}
            wait_n = int(counts.get("wait") or 0)
            gate_n = int(counts.get("gate_blocked") or 0)
            wait_rate = _fmt(Decimal(wait_n) / Decimal(entries) * Decimal(100), _Q2) if entries else None
            risk_gate = {
                "evidence_type": "minute_bar_counterfactual",
                "available": True,
                "window_hours": 24,
                "entries": entries,
                "wait_count": wait_n,
                "wait_rate_pct": wait_rate,
                "gate_blocked_count": gate_n,
                "shadow": funnel.get("shadow"),
                "risk_incidents_in_window": stats["incidents_since"],
                "blocked_intents_in_window": stats["blocked_since"],
            }
        except Exception as exc:
            _logger.debug("Scorecard entry_funnel skipped: %s", type(exc).__name__)

    # 5. Model Reliability & Cost
    model_since = max(0, now - (span if span is not None else 30 * 86_400_000))
    model_reliability = _model_reliability_block(gw_path, since_ms=model_since, now_ms=now)

    # 6. Evidence Discipline & Uncertainty
    closed_n = outcome["closed_trades"]
    settled_fwd = active_management["settled_tracks"]
    if closed_n >= 20 and settled_fwd >= 10:
        grade = "robust"
    elif closed_n >= 8 or settled_fwd >= 5:
        grade = "moderate"
    elif closed_n >= 3 or quality["orders"]["filled"] >= 3 or settled_fwd >= 1:
        grade = "preliminary"
    else:
        grade = "insufficient"

    limitations: list[str] = []
    if closed_n < 10:
        limitations.append("small_closed_trade_sample")
    if settled_fwd < 5:
        limitations.append("small_counterfactual_sample")
    if quality["fill_wait"]["samples"] < quality["orders"]["filled"]:
        limitations.append("partial_fill_wait_coverage")
    if model_reliability.get("unpriced_models", 0) > 0:
        limitations.append("incomplete_model_pricing")
    if model_reliability.get("available"):
        limitations.append("model_cost_is_instance_wide")

    evidence_discipline = {
        "confidence_grade": grade,
        "sample_counts": {
            "cycles": stats["cycles"],
            "orders_filled": quality["orders"]["filled"],
            "closed_trades": closed_n,
            "settled_forward_tracks": settled_fwd,
            "slippage_samples": quality["slippage"]["samples"],
            "fill_wait_samples": quality["fill_wait"]["samples"],
        },
        "limitations": limitations,
        "separates_realized_from_counterfactual": True,
    }

    return {
        "account_scope": account,
        "window": window,
        "version_filter": version,
        "generated_ms": now,
        "outcome": outcome,
        "execution_drag": execution_drag,
        "active_management": active_management,
        "risk_gate": risk_gate,
        "model_reliability": model_reliability,
        "evidence_discipline": evidence_discipline,
    }
