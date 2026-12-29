"""Summarize sandbox accounting and shadow risk."""
from __future__ import annotations

from typing import Any, Dict, Optional

from astra_backend.attribution.forward_shadow import summarize_forward_counterfactual_ledger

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
    cash = float(adapter_state.get("cash") or initial_eq)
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
    sym_evals = max(1, int(state.get("symbol_evaluations") or cycles or 1))
    div_rate = round((div_count / sym_evals) * 100.0, 2) if cycles > 0 else 0.0

    version = state.get("candidate_version") or {}
    return {
        "session_id": state.get("session_id"),
        "status": state.get("status"),
        "account_key": state.get("account_key"),
        "candidate_version_id": state.get("candidate_version_id"),
        "candidate_name": version.get("name"),
        "candidate_mode": version.get("mode"),
        "started_at_ms": state.get("started_at_ms"),
        "stopped_at_ms": state.get("stopped_at_ms"),
        "last_step_at_ms": state.get("last_step_at_ms"),
        "cycles_evaluated": cycles,
        "initial_equity": initial_eq,
        "virtual_equity": virtual_equity,
        "virtual_return_pct": virtual_return_pct,
        "max_drawdown_pct": round(float(state.get("max_drawdown_pct") or 0.0), 2),
        "fees_usdt": fees_usdt,
        "total_trades": total_trades,
        "winning_trades": wins,
        "win_rate_pct": win_rate,
        "open_positions": positions,
        "open_orders": open_orders,
        "live_return_pct": live_return_pct,
        "alpha_vs_live_pct": alpha_vs_live_pct,
        "divergence_count": div_count,
        "divergence_rate_pct": div_rate,
        "recent_divergences": list((state.get("divergence_log") or [])[-50:]),
        "equity_curve": list((state.get("equity_curve") or [])[-250:]),
        "token_usage": dict(state.get("token_usage") or {}),
        "action_counts": dict(state.get("action_counts") or {}),
        "forward_ai_attribution": summarize_forward_counterfactual_ledger(
            state.get("ai_counterfactual_ledger"),
            state.get("token_usage"),
        ),
    }
