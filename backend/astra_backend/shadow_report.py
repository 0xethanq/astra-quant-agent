"""Summarize sandbox accounting and shadow risk."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, Optional

from astra_backend.attribution.forward_shadow import summarize_forward_counterfactual_ledger
from astra_backend.file_locks import is_file_locked


_logger = logging.getLogger(__name__)


def _primary_baseline_summary(account: str, listing: dict, comparison: dict) -> dict:
    active_id = listing.get("active_version")
    versions = listing.get("versions") or []
    active_meta = next((v for v in versions if v.get("id") == active_id), None)
    model_status = listing.get("active_model_status") or {}

    live = {} if comparison.get("simulated_id") else comparison["rows"].get("primary", {})
    live_equity = live.get("equity_usdt")
    open_positions_count: Optional[int] = None
    try:
        from astra_backend.dashboard_cache import handoff_positions

        rows = handoff_positions(account)
        if rows is not None:
            open_positions_count = len(rows)
    except Exception as exc:
        _logger.debug("Primary baseline positions unavailable: %s", exc)

    live_return_pct = live.get("return_pct")
    return {
        "version_id": active_id,
        "name": (active_meta or {}).get("name"),
        "cadence_minutes": (active_meta or {}).get("cadence_minutes"),
        "effective_model": model_status.get("effective_model") or ((active_meta or {}).get("model_binding") or {}).get("model"),
        "account_mode": account.split(":", 2)[1] if account.count(":") >= 2 else "unknown",
        "live_equity_usdt": live_equity,
        "live_return_pct": live_return_pct,
        "open_positions_count": open_positions_count,
    }


def _evaluation_status(arm: dict, path: Path, now_ms: int) -> str:
    """Display only. Allow a short grace period for scheduling and model latency."""
    last = arm.get("last_llm_eval_at_ms")
    step = arm.get("last_step_at_ms")
    cadence = int(arm.get("cadence_minutes") or 15) * 60_000
    if not last and is_file_locked(path.with_suffix(".step")):
        return "waiting_evaluation"
    observed = step or last or arm.get("started_at_ms")
    if observed and now_ms - observed >= 2 * cadence:
        return "market_stale"
    if not last:
        return "waiting_evaluation" if step else "waiting_market"
    if now_ms - last > cadence + 5 * 60_000:
        return "evaluation_delayed"
    return "active"


def _default_shadow_risk(universe_size: int = 1) -> Dict[str, Any]:
    from scripts.risk_constants import effective_max_positions, max_initial_entry_risk_r, trading_parameter as param

    total, same = effective_max_positions(
        max(1, int(universe_size or 1)),
        cap=int(param("ASTRA_MAX_CONCURRENT_POSITIONS")),
        same_direction_cap=int(param("ASTRA_MAX_SAME_DIRECTION_POSITIONS")),
    )
    return {
        "min_rr": float(param("ASTRA_MIN_RISK_REWARD")),
        "max_rr": float(param("ASTRA_MAX_RISK_REWARD")),
        "max_positions": total,
        "max_direction": same,
        "max_portfolio_open_r": float(param("ASTRA_MAX_PORTFOLIO_OPEN_RISK_R")),
        "max_initial_entry_r": max_initial_entry_risk_r(),
        "max_correlated_r": 2.0,
        "margin_ratio": float(param("ASTRA_MAX_MARGIN_EQUITY_RATIO")),
        "leverage": float(param("ASTRA_MAX_LEVERAGE")),
        "risk_usdt": float(param("ASTRA_MAX_RISK_PER_TRADE_USDT")),
    }


def _adapter_report_summary(state: Dict[str, Any]) -> Dict[str, Any]:
    adapter_state = state.get("adapter_state") or {}
    initial_eq = max(1e-9, float(state.get("initial_equity") or adapter_state.get("initial_balance") or 10_000.0))
    cash = float(adapter_state.get("cash", initial_eq))
    positions = list((adapter_state.get("positions") or {}).values())
    open_orders = list((adapter_state.get("open_orders") or {}).values())
    unrealized = sum(float(p.get("unrealized_pnl") or 0.0) for p in positions)
    virtual_equity = round(cash + unrealized, 2)
    virtual_return_pct = round(((virtual_equity - initial_eq) / initial_eq) * 100.0, 2)

    all_trades = list(adapter_state.get("trades") or [])
    closed_trades = [t for t in all_trades if "net_pnl" in t]
    wins = sum(1 for t in closed_trades if float(t.get("net_pnl") or 0.0) > 0)
    total_trades = len(closed_trades)
    win_rate = round((wins / total_trades) * 100.0, 2) if total_trades > 0 else 0.0
    fees_usdt = round(
        sum(float(t.get("fee") or 0.0) + float(t.get("entry_fee") or 0.0) for t in closed_trades),
        6,
    )

    live_start = state.get("live_baseline_equity_start")
    live_last = state.get("live_baseline_equity_last")
    live_return_pct: Optional[float] = None
    alpha_vs_live_pct: Optional[float] = None
    if live_start and live_last and float(live_start) > 0:
        live_return_pct = round(((float(live_last) - float(live_start)) / float(live_start)) * 100.0, 2)
        alpha_vs_live_pct = round(virtual_return_pct - live_return_pct, 2)

    cycles = int(state.get("cycles_evaluated") or 0)
    div_count = int(state.get("total_divergences") or len(state.get("divergence_log") or []))
    sym_evals = max(1, int(state.get("compared_actions", state.get("symbol_evaluations")) or cycles or 1))
    div_rate = round((div_count / sym_evals) * 100.0, 2) if cycles > 0 else 0.0

    version = state.get("candidate_version") or {}
    return {
        "session_id": state.get("session_id"),
        "status": state.get("status"),
        "legacy_single": bool(state.get("legacy_single")),
        "last_error": state.get("last_error"),
        "account_key": state.get("account_key"),
        "candidate_version_id": state.get("candidate_version_id"),
        "candidate_name": version.get("name"),
        "candidate_mode": version.get("mode"),
        "cadence_minutes": version.get("cadence_minutes"),
        "started_at_ms": state.get("started_at_ms"),
        "stopped_at_ms": state.get("stopped_at_ms"),
        "last_step_at_ms": state.get("last_step_at_ms"),
        "minute_bars_replayed": state.get("minute_bars_replayed", 0),
        "minute_gaps": state.get("minute_gaps", 0),
        "last_llm_eval_at_ms": state.get("last_llm_eval_at_ms"),
        "cycles_evaluated": cycles,
        "compared_actions": state.get("compared_actions", 0),
        "unmatched": state.get("unmatched", 0),
        "due": state.get("due", 0),
        "successful": state.get("successful", 0),
        "price_only": state.get("price_only", 0),
        "cadence_skipped_ticks": int(state.get("cadence_skipped_ticks") or 0),
        "initial_equity": initial_eq,
        "virtual_equity": virtual_equity,
        "virtual_return_pct": virtual_return_pct,
        "max_drawdown_pct": round(float(state.get("max_drawdown_pct") or 0.0), 2),
        "fees_usdt": fees_usdt,
        "total_trades": total_trades,
        "winning_trades": wins,
        "win_rate_pct": win_rate,
        "open_positions": positions,
        "open_positions_count": len(positions),
        "open_orders": open_orders,
        "live_return_pct": live_return_pct,
        "alpha_vs_live_pct": alpha_vs_live_pct,
        "divergence_count": div_count,
        "divergence_rate_pct": div_rate,
        "recent_divergences": list((state.get("divergence_log") or [])[-50:]),
        "equity_curve": list((state.get("equity_curve") or [])[-250:]),
        "lock_count": state.get("lock_count", 0),
        "watch_count": sum(0 <= (state.get("last_step_at_ms") or 0) - w["at"] <= 3_600_000
                           for w in (state.get("pullback_watches") or {}).values()),
        "mark_gaps": state.get("mark_gaps", 0),
        "token_usage": dict(state.get("token_usage") or {}),
        "action_counts": dict(state.get("action_counts") or {}),
        "forward_ai_attribution": summarize_forward_counterfactual_ledger(
            state.get("ai_counterfactual_ledger"),
            state.get("token_usage"),
        ),
    }


def record_comparisons(session, actions, live_cache, reasons, signals, usage, now_ms):
    """Keep actionable pairs, including identical actions that may later fill differently."""
    rows = session.setdefault("comparison_log", [])
    signals_by_id = {s.get("symbol"): s for s in signals}
    pending = {o.get("decision_id") for o in session["adapter_state"]["open_orders"].values()} - {None}
    for iid, action in actions.items():
        entry = (live_cache or {}).get(iid) or {}
        primary = entry.get("decision") or entry
        quote = (usage.get("quotes") or {}).get(iid) or {}
        if not primary.get("action") or (action == primary["action"] == "WAIT" and not quote
                                         and iid not in (usage.get("direction_blocks") or {})):
            continue
        signal = signals_by_id.get(iid) or {}
        row = {
            "ts_ms": now_ms, "instId": iid, "cycle_id": primary.get("cycle_id"),
            "trigger": primary.get("trigger"), "as_of_ms": primary.get("as_of_ms"),
            "source": primary.get("source"), "primary_action": primary["action"],
            "primary_price": primary.get("entry_price"), "shadow_action": action,
            "shadow_price": signal.get("price"), "reason": reasons.get(iid, ""),
            "live_reason": str(primary.get("reason") or primary.get("summary_reason") or "")[:240],
            "decision_id": signal.get("decision_id"), "quote": quote,
            "shadow_state": "pending" if signal.get("decision_id") in pending else "rejected" if quote and not quote["adjusted"] else
                "blocked" if action in ("BUY_LONG", "SELL_SHORT") and not signal else action,
        }
        if iid in (usage.get("direction_blocks") or {}):
            row.update(shadow_state="blocked", reason="direction_pause:" + usage["direction_blocks"][iid])
        rows.append(row)
    session["comparison_log"] = rows[-60:]


def comparison_details(session):
    state = session.get("adapter_state") or {}
    pending = {o.get("decision_id") for o in (state.get("open_orders") or {}).values()}
    trades = {t["decision_id"]: t for t in state.get("trades", []) if t.get("decision_id")}
    rows = []
    for record in reversed(session.get("comparison_log", [])):
        row = dict(record)
        key = row.pop("decision_id", None)
        if key:
            if key in trades:
                row.update(shadow_state="filled", shadow_exit=trades[key].get("exit_reason"))
            elif key in pending:
                row["shadow_state"] = "pending"
            elif row["shadow_state"] == "pending":
                row["shadow_state"] = "canceled"
            elif row["shadow_state"] in ("BUY_LONG", "SELL_SHORT"):
                row["shadow_state"] = "unknown"
        rows.append(row)
    return rows


def attach_receipts(account, arms):
    from decimal import Decimal, InvalidOperation
    from astra_backend.trace.query_repo import shadow_receipts
    from astra_backend.trace_store import get_trace_store

    rows = [row for arm in arms if arm["is_selected"] for row in arm["comparisons"]]
    ids = {row["cycle_id"] for row in rows if row.get("cycle_id")}
    receipts = shadow_receipts(get_trace_store(), account, ids) if ids else {}
    for row in rows:
        row.update(receipts.get((row["cycle_id"], row["instId"]), {}))
        if row.get("primary_state") in {"blocked", "rejected"} or row["shadow_state"] in {"blocked", "rejected"}:
            row["difference"] = "risk"
        elif row["primary_action"] != row["shadow_action"]:
            row["difference"] = "action"
        elif row.get("primary_price") and row.get("shadow_price"):
            try:
                same = Decimal(str(row["primary_price"])) == Decimal(str(row["shadow_price"]))
            except InvalidOperation:
                row["difference"] = "unknown"
                continue
            if not same:
                row["difference"] = "quote"
            elif {row.get("primary_state"), row["shadow_state"]} == {"filled", "canceled"}:
                row["difference"] = "execution"
