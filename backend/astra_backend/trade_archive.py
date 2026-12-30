"""Read-only trade lifecycle archive and Decimal execution-quality analytics."""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import logging
import math
import sqlite3
import time
from typing import Any

from astra_backend.execution.risk_tiers import LEVELS
from astra_backend.trace import trade_archive_repo as repo
from astra_backend.trace.schema import UNCERTAIN_ORDER_STATES, default_trace_db_path, json_loads

_logger = logging.getLogger(__name__)
_WINDOW_MS = {
    "24h": 86_400_000,
    "7d": 7 * 86_400_000,
    "30d": 30 * 86_400_000,
    "all": None,
}
_UNCERTAIN = frozenset(UNCERTAIN_ORDER_STATES)
_Q2 = Decimal("0.01")
_Q4 = Decimal("0.0001")


class ArchiveUnavailable(Exception):
    """Raised when the trace archive cannot be read reliably."""


def _dec(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        d = Decimal(str(val))
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def _fmt(val: Decimal | None, quantum: Decimal = _Q4) -> str | None:
    if val is None:
        return None
    return str(val.quantize(quantum, rounding=ROUND_HALF_UP))


def _mean_dec(values: list[Decimal]) -> Decimal | None:
    if not values:
        return None
    return sum(values, Decimal(0)) / Decimal(len(values))


def _p95_dec(values: list[Decimal]) -> Decimal | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1)
    return ordered[max(0, idx)]


def _p95_int(values: list[int]) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1)
    return ordered[max(0, idx)]


def _fill_wait_ms(created_ms: Any, filled_ms: Any) -> int | None:
    if isinstance(created_ms, bool) or isinstance(filled_ms, bool):
        return None
    if not isinstance(created_ms, int) or not isinstance(filled_ms, int):
        return None
    if created_ms <= 0 or filled_ms < created_ms:
        return None
    return filled_ms - created_ms


def _fee_components(row: dict[str, Any]) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
    open_fee = _dec(row.get("open_fee"))
    close_fee = _dec(row.get("close_fee"))
    funding = _dec(row.get("funding_fee"))
    open_abs = abs(open_fee) if open_fee is not None else None
    close_abs = abs(close_fee) if close_fee is not None else None
    return open_abs, close_abs, funding


def _position_summary(row: dict[str, Any], now_ms: int) -> dict[str, Any]:
    open_ts = int(row.get("open_ts_ms") or 0)
    close_ts = row.get("close_ts_ms")
    end_ts = int(close_ts) if close_ts is not None else now_ms
    duration_ms = max(0, end_ts - open_ts) if open_ts > 0 and end_ts >= open_ts else None
    open_fee, close_fee, funding = _fee_components(row)
    total_fee = None
    if open_fee is not None or close_fee is not None:
        total_fee = (open_fee or Decimal(0)) + (close_fee or Decimal(0))
    cost_drag = None
    if total_fee is not None or funding is not None:
        cost_drag = (total_fee or Decimal(0)) - (funding or Decimal(0))
    entry_slip = _dec(row.get("entry_slippage_bps"))
    if entry_slip is None:
        entry_slip = _dec(row.get("entry_order_slippage_bps"))
    exit_slip = _dec(row.get("exit_slippage_bps"))
    wait_ms = _fill_wait_ms(row.get("entry_order_created_ms"), row.get("entry_order_filled_ms"))
    return {
        "position_uid": row["position_uid"],
        "inst_id": row["inst_id"],
        "pos_side": row["pos_side"],
        "state": row["state"],
        "strategy_version_id": row.get("strategy_version_id"),
        "strategy_mode": row.get("strategy_mode"),
        "entry_setup_type": row.get("entry_setup_type"),
        "open_ts_ms": open_ts,
        "close_ts_ms": close_ts,
        "duration_ms": duration_ms,
        "open_px": row.get("open_px"),
        "close_px": row.get("close_px"),
        "initial_sz": row.get("initial_sz"),
        "close_cause": row.get("close_cause"),
        "close_reason": row.get("close_reason"),
        "gross_pnl": _fmt(_dec(row.get("gross_pnl"))),
        "net_pnl": _fmt(_dec(row.get("net_pnl"))),
        "open_fee": _fmt(open_fee),
        "close_fee": _fmt(close_fee),
        "total_fee": _fmt(total_fee),
        "funding_fee": _fmt(funding),
        "cost_drag": _fmt(cost_drag),
        "entry_slippage_bps": _fmt(entry_slip, _Q2),
        "exit_slippage_bps": _fmt(exit_slip, _Q2),
        "entry_wait_ms": wait_ms,
        "protection_state": row.get("entry_protection_state"),
        "mfe_r": _fmt(_dec(row.get("mfe_r")), _Q2),
        "mae_r": _fmt(_dec(row.get("mae_r")), _Q2),
        "give_back_r": _fmt(_dec(row.get("give_back_r")), _Q2),
        "exit_efficiency_pct": _fmt(_dec(row.get("exit_efficiency_pct")), _Q2),
    }


def _execution_quality(
    orders: list[dict[str, Any]],
    positions: list[dict[str, Any]],
    *,
    window: str,
) -> dict[str, Any]:
    filled = partial = canceled = rejected = uncertain = 0
    entry_filled = prot_verified = 0
    slippages: list[Decimal] = []
    waits: list[int] = []
    order_fees = Decimal(0)
    order_fee_samples = 0

    sym_orders: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"orders": 0, "filled": 0, "slips": [], "waits": [], "fees": Decimal(0), "fee_n": 0,
                 "funding": Decimal(0), "fund_n": 0, "net_pnl": Decimal(0), "pnl_n": 0}
    )

    for row in orders:
        state = str(row.get("state") or "")
        sym = str(row.get("inst_id") or "")
        bucket = sym_orders[sym]
        bucket["orders"] += 1
        if state == "filled":
            filled += 1
            bucket["filled"] += 1
        elif state == "partially_filled":
            partial += 1
        elif state == "canceled":
            canceled += 1
        elif state == "rejected":
            rejected += 1
        elif state in _UNCERTAIN:
            uncertain += 1

        if row.get("intent_kind") == "entry" and state in ("filled", "partially_filled"):
            entry_filled += 1
            if row.get("protection_state") == "verified":
                prot_verified += 1

        slip = _dec(row.get("slippage_bps"))
        if slip is not None and state in ("filled", "partially_filled"):
            slippages.append(slip)
            bucket["slips"].append(slip)

        wait = _fill_wait_ms(row.get("created_ms"), row.get("filled_ms"))
        if wait is not None:
            waits.append(wait)
            bucket["waits"].append(wait)

        ofee = _dec(row.get("fee_usdt"))
        if ofee is not None and ofee != 0:
            order_fees += abs(ofee)
            order_fee_samples += 1

    closed_positions = [p for p in positions if p.get("state") == "closed"]
    open_positions = [p for p in positions if p.get("state") == "open"]

    gross_sum = Decimal(0)
    net_sum = Decimal(0)
    open_fee_sum = Decimal(0)
    close_fee_sum = Decimal(0)
    funding_sum = Decimal(0)
    gross_n = net_n = fee_n = funding_n = 0
    mfe_vals: list[Decimal] = []
    mae_vals: list[Decimal] = []
    give_back_vals: list[Decimal] = []
    eff_vals: list[Decimal] = []

    for pos in closed_positions:
        sym = str(pos.get("inst_id") or "")
        bucket = sym_orders[sym]
        gross = _dec(pos.get("gross_pnl"))
        net = _dec(pos.get("net_pnl"))
        ofee, cfee, funding = _fee_components(pos)
        if gross is not None:
            gross_sum += gross
            gross_n += 1
        if net is not None:
            net_sum += net
            net_n += 1
            bucket["net_pnl"] += net
            bucket["pnl_n"] += 1
        if ofee is not None or cfee is not None:
            open_fee_sum += ofee or Decimal(0)
            close_fee_sum += cfee or Decimal(0)
            fee_n += 1
            bucket["fees"] += (ofee or Decimal(0)) + (cfee or Decimal(0))
            bucket["fee_n"] += 1
        if funding is not None:
            funding_sum += funding
            funding_n += 1
            bucket["funding"] += funding
            bucket["fund_n"] += 1
        for key, target in (
            ("mfe_r", mfe_vals), ("mae_r", mae_vals),
            ("give_back_r", give_back_vals), ("exit_efficiency_pct", eff_vals),
        ):
            val = _dec(pos.get(key))
            if val is not None:
                target.append(val)

    total_fee_sum = open_fee_sum + close_fee_sum if fee_n else (order_fees if order_fee_samples else None)
    cost_drag = None
    if total_fee_sum is not None or funding_n:
        cost_drag = (total_fee_sum or Decimal(0)) - (funding_sum if funding_n else Decimal(0))

    cost_to_gross = None
    if cost_drag is not None and gross_n and abs(gross_sum) > 0:
        cost_to_gross = (cost_drag / abs(gross_sum)) * Decimal(100)

    total_orders = len(orders)
    fill_rate = (Decimal(filled) / Decimal(total_orders) * Decimal(100)) if total_orders else None
    prot_rate = (Decimal(prot_verified) / Decimal(entry_filled) * Decimal(100)) if entry_filled else None

    by_symbol = []
    for sym, bucket in sorted(sym_orders.items(), key=lambda kv: (-kv[1]["orders"], kv[0]))[:20]:
        if not sym:
            continue
        by_symbol.append({
            "symbol": sym,
            "orders": bucket["orders"],
            "filled": bucket["filled"],
            "avg_slippage_bps": _fmt(_mean_dec(bucket["slips"]), _Q2),
            "avg_fill_wait_ms": int(sum(bucket["waits"]) / len(bucket["waits"])) if bucket["waits"] else None,
            "total_fee_usd": _fmt(bucket["fees"]) if bucket["fee_n"] else None,
            "funding_usd": _fmt(bucket["funding"]) if bucket["fund_n"] else None,
            "net_pnl_usd": _fmt(bucket["net_pnl"]) if bucket["pnl_n"] else None,
        })

    return {
        "window": window,
        "orders": {
            "total": total_orders,
            "filled": filled,
            "partial": partial,
            "canceled": canceled,
            "rejected": rejected,
            "uncertain": uncertain,
            "fill_rate_pct": _fmt(fill_rate, _Q2),
            "protection_verified_pct": _fmt(prot_rate, _Q2),
            "protection_samples": entry_filled,
        },
        "slippage": {
            "samples": len(slippages),
            "avg_bps": _fmt(_mean_dec(slippages), _Q2),
            "p95_bps": _fmt(_p95_dec(slippages), _Q2),
            "worst_bps": _fmt(max(slippages), _Q2) if slippages else None,
        },
        "fill_wait": {
            "samples": len(waits),
            "avg_ms": int(sum(waits) / len(waits)) if waits else None,
            "p95_ms": _p95_int(waits),
            "max_ms": max(waits) if waits else None,
        },
        "costs": {
            "closed_positions": len(closed_positions),
            "open_positions": len(open_positions),
            "gross_pnl_usd": _fmt(gross_sum) if gross_n else None,
            "open_fee_usd": _fmt(open_fee_sum) if fee_n else None,
            "close_fee_usd": _fmt(close_fee_sum) if fee_n else None,
            "total_fee_usd": _fmt(total_fee_sum),
            "funding_fee_usd": _fmt(funding_sum) if funding_n else None,
            "net_pnl_usd": _fmt(net_sum) if net_n else None,
            "cost_drag_usd": _fmt(cost_drag),
            "cost_to_gross_pct": _fmt(cost_to_gross, _Q2),
            "fee_samples": fee_n or order_fee_samples,
            "funding_samples": funding_n,
        },
        "trade_quality": {
            "mfe_samples": len(mfe_vals),
            "avg_mfe_r": _fmt(_mean_dec(mfe_vals), _Q2),
            "avg_mae_r": _fmt(_mean_dec(mae_vals), _Q2),
            "avg_give_back_r": _fmt(_mean_dec(give_back_vals), _Q2),
            "avg_exit_efficiency_pct": _fmt(_mean_dec(eff_vals), _Q2),
        },
        "by_symbol": by_symbol,
    }


def _non_filled_item(row: dict[str, Any]) -> dict[str, Any]:
    outcome = str(row.get("terminal_order_state") or row.get("status") or "unknown")
    return {
        "cycle_id": row["cycle_id"],
        "intent_id": row["intent_id"],
        "as_of_ms": row["as_of_ms"],
        "strategy_version_id": row.get("strategy_version_id"),
        "inst_id": row["inst_id"],
        "action": row["action"],
        "setup_type": row.get("setup_type"),
        "confidence": row.get("confidence"),
        "execution_style": row.get("execution_style"),
        "planned_entry_px": row.get("planned_entry_px"),
        "outcome": outcome,
        "reject_stage": row.get("reject_stage"),
        "reject_code": row.get("reject_code"),
        "reject_detail": row.get("reject_detail"),
    }


def _format_order(row: dict[str, Any]) -> dict[str, Any]:
    slip = _dec(row.get("slippage_bps"))
    fee = _dec(row.get("fee_usdt"))
    return {
        "client_order_id": row["client_order_id"],
        "intent_id": row["intent_id"],
        "cycle_id": row["cycle_id"],
        "inst_id": row["inst_id"],
        "side": row["side"],
        "pos_side": row.get("pos_side"),
        "order_type": row["order_type"],
        "intent_kind": row.get("intent_kind") or "entry",
        "venue_order_id": row.get("venue_order_id"),
        "planned_px": row.get("planned_px"),
        "fill_px": row.get("fill_px"),
        "slippage_bps": _fmt(slip, _Q2),
        "requested_sz": row.get("requested_sz"),
        "filled_sz": row.get("filled_sz"),
        "fee_usdt": _fmt(abs(fee)) if fee is not None and fee != 0 else None,
        "state": row["state"],
        "protection_state": row.get("protection_state"),
        "protection_algo_ids": json_loads(row.get("protection_algo_ids_json")),
        "created_ms": row["created_ms"],
        "updated_ms": row["updated_ms"],
        "filled_ms": row.get("filled_ms"),
        "fill_wait_ms": _fill_wait_ms(row.get("created_ms"), row.get("filled_ms")),
    }


def _format_cycle(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    lessons = json_loads(row.get("injected_lesson_ids_json"))
    return {
        "cycle_id": row["cycle_id"],
        "strategy_version_id": row.get("strategy_version_id"),
        "strategy_schema": row.get("strategy_schema"),
        "trigger_type": row.get("trigger_type"),
        "as_of_ms": row.get("as_of_ms"),
        "prompt_fingerprint": row.get("prompt_fingerprint"),
        "macro_assessment": row.get("macro_assessment"),
        "status": row.get("status"),
        "latency_ms": row.get("latency_ms"),
        "tokens_in": row.get("tokens_in"),
        "tokens_out": row.get("tokens_out"),
        "tokens_cached": row.get("tokens_cached"),
        "injected_lesson_ids": list(lessons) if isinstance(lessons, list) else [],
    }


def _format_risk_event(row: dict[str, Any]) -> dict[str, Any]:
    reason = row["reason"]
    level = LEVELS[reason] if reason in LEVELS else None
    transition = row["transition"]
    if transition == "suspended" and reason == "cycle_clean":
        reason = "not_assessed"
    return {
        "at_ms": row["at_ms"],
        "reason": reason,
        "level": level.name.lower() if level is not None else "unknown",
        "transition": transition,
        "budget_pct": row["budget_pct"],
    }


def _build_stages(
    pos: dict[str, Any],
    open_item: dict[str, Any] | None,
    open_cycle: dict[str, Any] | None,
    orders: list[dict[str, Any]],
    risk_events: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    is_closed = pos.get("state") == "closed"
    has_orders = bool(orders)
    prot_states = {o.get("protection_state") for o in orders if o.get("protection_state")}
    if "verified" in prot_states:
        prot_status = "recorded"
    elif pos.get("initial_sl_px") or pos.get("current_sl_px"):
        prot_status = "partial"
    else:
        prot_status = "missing"

    return [
        {
            "key": "decision",
            "status": "recorded" if (open_item or open_cycle) else "missing",
            "at_ms": (open_cycle or {}).get("as_of_ms") or (open_item or {}).get("created_ms"),
        },
        {
            "key": "risk_gate",
            "status": "warning" if risk_events else ("recorded" if open_item else "missing"),
            "at_ms": risk_events[0]["at_ms"] if risk_events else (open_item or {}).get("created_ms"),
        },
        {
            "key": "execution",
            "status": "recorded" if has_orders else "missing",
            "at_ms": orders[0]["created_ms"] if has_orders else pos.get("open_ts_ms"),
        },
        {
            "key": "protection",
            "status": prot_status,
            "at_ms": orders[0]["updated_ms"] if has_orders else pos.get("open_ts_ms"),
        },
        {
            "key": "holding",
            "status": "recorded" if pos.get("open_ts_ms") else "missing",
            "at_ms": pos.get("open_ts_ms"),
        },
        {
            "key": "exit",
            "status": "recorded" if is_closed else "pending",
            "at_ms": pos.get("close_ts_ms"),
        },
        {
            "key": "settlement",
            "status": (
                "pending"
                if not is_closed
                else ("recorded" if pos.get("net_pnl") is not None else "missing")
            ),
            "at_ms": pos.get("close_ts_ms") if is_closed else None,
        },
    ]


def archive_view(
    *,
    window: str = "7d",
    status: str = "all",
    symbol: str | None = None,
    version: str | None = None,
    before: int | None = None,
    limit: int = 12,
) -> dict[str, Any]:
    from scripts.okx_runtime import current_environment

    try:
        env = current_environment()
        if not env.configured or not env.identity:
            raise ArchiveUnavailable("Account unavailable")
        now_ms = time.time_ns() // 1_000_000
        span = _WINDOW_MS[window]
        since_ms = 0 if span is None else max(0, now_ms - span)
        raw = repo.archive_snapshot(
            default_trace_db_path(),
            (env.identity, env.venue, env.mode),
            since_ms=since_ms,
            status=status,
            symbol=symbol,
            version=version,
            before=before,
            limit=limit,
        )
        if raw is None:
            return {
                "venue": env.venue,
                "environment": env.mode,
                "window": window,
                "generated_ms": now_ms,
                "symbols": [],
                "quality": _execution_quality([], [], window=window),
                "items": [],
                "next_before": None,
                "non_filled": [],
            }
        positions = raw["positions"]
        return {
            "venue": env.venue,
            "environment": env.mode,
            "window": window,
            "generated_ms": now_ms,
            "symbols": raw["symbols"],
            "quality": _execution_quality(raw["window_orders"], raw["window_positions"], window=window),
            "items": [_position_summary(row, now_ms) for row in positions[:limit]],
            "next_before": positions[limit - 1]["open_ts_ms"] if len(positions) > limit else None,
            "non_filled": [_non_filled_item(row) for row in raw["non_filled"]],
        }
    except (sqlite3.Error, OSError, TypeError, KeyError, ValueError, RuntimeError) as exc:
        _logger.warning("Trade archive unavailable (%s)", type(exc).__name__)
        raise ArchiveUnavailable from exc


def dossier_view(position_uid: str) -> dict[str, Any]:
    from scripts.okx_runtime import current_environment

    try:
        env = current_environment()
        if not env.configured or not env.identity:
            raise ArchiveUnavailable("Account unavailable")
        now_ms = time.time_ns() // 1_000_000
        raw = repo.position_dossier(
            default_trace_db_path(),
            (env.identity, env.venue, env.mode),
            position_uid,
            now_ms=now_ms,
        )
        if raw is None:
            raise LookupError("Position not found")
        pos = raw["position"]
        summary = _position_summary(pos, now_ms)
        summary.update({
            "open_cycle_id": pos.get("open_cycle_id"),
            "close_cycle_id": pos.get("close_cycle_id"),
            "open_intent_id": pos.get("open_intent_id"),
            "open_client_order_id": pos.get("open_client_order_id"),
            "exit_policy": pos.get("exit_policy"),
            "entry_regime": pos.get("entry_regime"),
            "initial_sl_px": pos.get("initial_sl_px"),
            "current_sl_px": pos.get("current_sl_px"),
            "tp1_px": pos.get("tp1_px"),
            "current_tp_px": pos.get("current_tp_px"),
            "hwm": pos.get("hwm"),
            "lwm": pos.get("lwm"),
            "scale_in_count": pos.get("scale_in_count"),
            "scale_out_phase": pos.get("scale_out_phase"),
            "thesis_card": json_loads(pos.get("thesis_card_json")),
        })
        open_item = None
        if raw["open_item"] is not None:
            it = raw["open_item"]
            open_item = {
                "intent_id": it["intent_id"],
                "cycle_id": it["cycle_id"],
                "action": it["action"],
                "setup_type": it.get("setup_type"),
                "regime_label": it.get("regime_label"),
                "confidence": it.get("confidence"),
                "calibrated_confidence": it.get("calibrated_confidence"),
                "execution_style": it.get("execution_style"),
                "risk_weight_r": it.get("risk_weight_r"),
                "planned_entry_px": it.get("planned_entry_px"),
                "planned_sl_px": it.get("planned_sl_px"),
                "planned_tp_px": it.get("planned_tp_px"),
                "net_rr_after_cost": it.get("net_rr_after_cost"),
                "edge_cost_multiple": it.get("edge_cost_multiple"),
                "thesis_card": json_loads(it.get("thesis_card_json")),
                "evidence_refs": json_loads(it.get("evidence_refs_json")),
                "status": it.get("status"),
                "reject_stage": it.get("reject_stage"),
                "reject_code": it.get("reject_code"),
                "reject_detail": it.get("reject_detail"),
                "created_ms": it.get("created_ms"),
            }
        open_cycle = _format_cycle(raw["open_cycle"])
        close_cycle = _format_cycle(raw["close_cycle"])
        orders = [_format_order(row) for row in raw["orders"]]
        entry_order = next(
            (o for o in orders if pos.get("open_client_order_id") and o["client_order_id"] == pos["open_client_order_id"]),
            next((o for o in orders if o["intent_kind"] == "entry"), None),
        )
        if entry_order is not None:
            if summary["entry_wait_ms"] is None:
                summary["entry_wait_ms"] = entry_order["fill_wait_ms"]
            if summary["protection_state"] is None:
                summary["protection_state"] = entry_order["protection_state"]
            if summary["entry_slippage_bps"] is None:
                summary["entry_slippage_bps"] = entry_order["slippage_bps"]
        risk_events = [_format_risk_event(row) for row in raw["risk_events"]]
        return {
            "venue": env.venue,
            "environment": env.mode,
            "generated_ms": now_ms,
            "position": summary,
            "open_item": open_item,
            "open_cycle": open_cycle,
            "close_cycle": close_cycle,
            "orders": orders,
            "risk_events": risk_events,
            "stages": _build_stages(pos, open_item, open_cycle, orders, risk_events),
        }
    except LookupError:
        raise
    except (sqlite3.Error, OSError, TypeError, KeyError, ValueError, RuntimeError) as exc:
        _logger.warning("Trade dossier unavailable (%s)", type(exc).__name__)
        raise ArchiveUnavailable from exc
