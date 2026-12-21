"""Real-Time Parallel Shadow Runner: evaluates one candidate strategy version on live ticks."""
from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path

_logger = logging.getLogger(__name__)
import re
import time
from typing import Any, Callable, Dict, List, Optional
from uuid import uuid4

from astra_backend.exchanges.base import canonical_base
from astra_backend.file_locks import file_lock
from astra_backend.policy.io import _atomic_write_json
from astra_backend.sandbox.adapter import SandboxExchangeAdapter
from astra_backend.sandbox.data_warehouse import DEFAULT_DB_PATH, MarketReplayWarehouse
from astra_backend.sandbox.replay import dispatch_sandbox_signals
from astra_backend.shadow_evaluation import _evaluate_shadow_decisions as _eval_shadow_decisions_impl
from astra_backend.strategy_replay import (
    _load_replay_instrument_specs,
)
from astra_backend.strategy_workbench import ROOT, get_version, resolve_strategy_model
from astra_backend.trading_settings import config_path

__all__ = [
    "MAX_CONCURRENT_SHADOW_ARMS",
    "start_shadow_session",
    "stop_shadow_session",
    "get_shadow_report",
    "start_shadow_arm",
    "stop_shadow_arm",
    "list_shadow_arms",
    "get_shadow_arm_report",
    "step_shadow_for_account",
]

MAX_CONCURRENT_SHADOW_ARMS = 5


def _shadow_dir(state_dir: Optional[Path] = None) -> Path:
    return Path(state_dir) if state_dir is not None else (config_path(ROOT).parent / "shadow_runs")


def _account_slug(account: str) -> str:
    acct = str(account or "default").strip() or "default"
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", acct).strip("_")[:32] or "acct"
    digest = hashlib.sha256(acct.encode("utf-8")).hexdigest()[:10]
    return f"{slug}_{digest}"


def _account_state_path(account: str, state_dir: Optional[Path] = None) -> Path:
    return _shadow_dir(state_dir) / f"{_account_slug(account)}.json"


def _account_arms_dir(account: str, state_dir: Optional[Path] = None) -> Path:
    return _shadow_dir(state_dir) / _account_slug(account) / "arms"


def _arm_state_path(account: str, arm_id: str, state_dir: Optional[Path] = None) -> Path:
    safe_arm = re.sub(r"[^a-zA-Z0-9._-]+", "_", str(arm_id or "").strip()).strip("_")[:48]
    if not safe_arm:
        raise ValueError("arm_id must be a non-empty identifier")
    return _account_arms_dir(account, state_dir) / f"{safe_arm}.json"


def _read_session(path: Path) -> Optional[Dict[str, Any]]:
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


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
    }


def start_shadow_session(
    account: str,
    candidate_version_id: str,
    *,
    initial_equity: float = 10_000.0,
    risk_ratio: float = 0.015,
    candidate_version: Optional[Dict[str, Any]] = None,
    venue: str = "okx",
    replace: bool = True,
    max_total_tokens: int = 500_000,
    max_cost_usd: float = 5.0,
    state_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Start or replace the single active parallel shadow session for an account."""
    if float(initial_equity) <= 0:
        raise ValueError("initial_equity must be positive")
    version = dict(candidate_version) if isinstance(candidate_version, dict) else get_version(candidate_version_id)
    path = _account_state_path(account, state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(".lock")

    with file_lock(lock_path):
        existing = _read_session(path)
        if existing and existing.get("status") == "active" and not replace:
            raise ValueError(
                f"Account {account!r} already has active shadow session {existing.get('candidate_version_id')!r}; "
                "stop it first or pass replace=True"
            )
        adapter = SandboxExchangeAdapter(initial_balance=float(initial_equity), margin_mode="cross")
        now_ms = int(time.time() * 1000)
        session = {
            "session_id": uuid4().hex[:16],
            "status": "active",
            "account_key": str(account),
            "venue": str(venue),
            "candidate_version_id": str(candidate_version_id),
            "candidate_version": version,
            "initial_equity": float(initial_equity),
            "risk_ratio": float(risk_ratio),
            "max_total_tokens": int(max_total_tokens),
            "max_cost_usd": float(max_cost_usd),
            "started_at_ms": now_ms,
            "stopped_at_ms": None,
            "last_step_at_ms": None,
            "cycles_evaluated": 0,
            "symbol_evaluations": 0,
            "total_divergences": 0,
            "peak_equity": float(initial_equity),
            "max_drawdown_pct": 0.0,
            "live_baseline_equity_start": None,
            "live_baseline_equity_last": None,
            "owned_positions": {},
            "action_counts": {},
            "divergence_log": [],
            "equity_curve": [{"ts_ms": now_ms, "equity": float(initial_equity)}],
            "token_usage": {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "estimated_cost_usd": 0.0,
                "cache_hits": 0,
                "cache_misses": 0,
                "budget_halted": False,
            },
            "adapter_state": adapter.export_state(),
        }
        _atomic_write_json(path, session)
        return _adapter_report_summary(session)


def stop_shadow_session(account: str, *, state_dir: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """Stop the active shadow session for an account and return its final comparison report."""
    path = _account_state_path(account, state_dir)
    if not path.is_file():
        return None
    lock_path = path.with_suffix(".lock")
    with file_lock(lock_path):
        session = _read_session(path)
        if not session:
            return None
        session["status"] = "stopped"
        session["stopped_at_ms"] = int(time.time() * 1000)
        _atomic_write_json(path, session)
        return _adapter_report_summary(session)


def get_shadow_report(account: str, *, state_dir: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """Read the current forward comparison report for an account's shadow session (with multi-arm leaderboard)."""
    path = _account_state_path(account, state_dir)
    session = _read_session(path)
    arms = list_shadow_arms(account, state_dir=state_dir)
    if not session:
        if not arms:
            return None
        primary = dict(arms[0])
        primary["arms"] = arms
        return primary
    report = _adapter_report_summary(session)
    if arms:
        report["arms"] = arms
    return report


def start_shadow_arm(
    account: str,
    candidate_version_id: str,
    *,
    arm_id: Optional[str] = None,
    initial_equity: float = 10_000.0,
    risk_ratio: float = 0.015,
    candidate_version: Optional[Dict[str, Any]] = None,
    venue: str = "okx",
    replace: bool = True,
    max_total_tokens: int = 500_000,
    max_cost_usd: float = 5.0,
    state_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Start or replace one named shadow arm under an account (supports up to MAX_CONCURRENT_SHADOW_ARMS active arms)."""
    if float(initial_equity) <= 0:
        raise ValueError("initial_equity must be positive")
    version = dict(candidate_version) if isinstance(candidate_version, dict) else get_version(candidate_version_id)
    eff_arm_id = str(arm_id or candidate_version_id or uuid4().hex[:10]).strip()
    path = _arm_state_path(account, eff_arm_id, state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(".lock")

    with file_lock(lock_path):
        existing = _read_session(path)
        if existing and existing.get("status") == "active" and not replace:
            raise ValueError(f"Shadow arm {eff_arm_id!r} is already active; stop it first or pass replace=True")
        if not (existing and existing.get("status") == "active"):
            active_arms = [a for a in list_shadow_arms(account, state_dir=state_dir) if a.get("status") == "active"]
            if len(active_arms) >= MAX_CONCURRENT_SHADOW_ARMS:
                raise ValueError(f"Account {account!r} reached max concurrent shadow arms ({MAX_CONCURRENT_SHADOW_ARMS})")
        adapter = SandboxExchangeAdapter(initial_balance=float(initial_equity), margin_mode="cross")
        now_ms = int(time.time() * 1000)
        session = {
            "session_id": uuid4().hex[:16],
            "arm_id": eff_arm_id,
            "status": "active",
            "account_key": str(account),
            "venue": str(venue),
            "candidate_version_id": str(candidate_version_id),
            "candidate_version": version,
            "initial_equity": float(initial_equity),
            "risk_ratio": float(risk_ratio),
            "max_total_tokens": int(max_total_tokens),
            "max_cost_usd": float(max_cost_usd),
            "started_at_ms": now_ms,
            "stopped_at_ms": None,
            "last_step_at_ms": None,
            "cycles_evaluated": 0,
            "symbol_evaluations": 0,
            "total_divergences": 0,
            "peak_equity": float(initial_equity),
            "max_drawdown_pct": 0.0,
            "live_baseline_equity_start": None,
            "live_baseline_equity_last": None,
            "owned_positions": {},
            "action_counts": {},
            "divergence_log": [],
            "equity_curve": [{"ts_ms": now_ms, "equity": float(initial_equity)}],
            "token_usage": {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "estimated_cost_usd": 0.0,
                "cache_hits": 0,
                "cache_misses": 0,
                "budget_halted": False,
            },
            "adapter_state": adapter.export_state(),
        }
        _atomic_write_json(path, session)
        rep = _adapter_report_summary(session)
        rep["arm_id"] = eff_arm_id
        return rep


def stop_shadow_arm(account: str, arm_id: str, *, state_dir: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """Stop one named shadow arm for an account."""
    path = _arm_state_path(account, arm_id, state_dir)
    if not path.is_file():
        return None
    with file_lock(path.with_suffix(".lock")):
        session = _read_session(path)
        if not session:
            return None
        session["status"] = "stopped"
        session["stopped_at_ms"] = int(time.time() * 1000)
        _atomic_write_json(path, session)
        rep = _adapter_report_summary(session)
        rep["arm_id"] = str(session.get("arm_id") or arm_id)
        return rep


def get_shadow_arm_report(account: str, arm_id: str, *, state_dir: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """Read report for a specific shadow arm."""
    session = _read_session(_arm_state_path(account, arm_id, state_dir))
    if not session:
        return None
    rep = _adapter_report_summary(session)
    rep["arm_id"] = str(session.get("arm_id") or arm_id)
    return rep


def list_shadow_arms(account: str, *, state_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    """List all shadow arms for an account sorted by live alpha then virtual return descending."""
    arms_dir = _account_arms_dir(account, state_dir)
    if not arms_dir.is_dir():
        return []
    reports: List[Dict[str, Any]] = []
    for p in sorted(arms_dir.glob("*.json")):
        session = _read_session(p)
        if not session:
            continue
        rep = _adapter_report_summary(session)
        rep["arm_id"] = str(session.get("arm_id") or p.stem)
        reports.append(rep)
    reports.sort(
        key=lambda r: (
            1 if r.get("status") == "active" else 0,
            float(r.get("alpha_vs_live_pct") if r.get("alpha_vs_live_pct") is not None else r.get("virtual_return_pct") or 0.0),
        ),
        reverse=True,
    )
    return reports


def _live_action_from_cache(live_brain_cache: Optional[Dict[str, Any]], inst_id: str) -> str:
    if not isinstance(live_brain_cache, dict):
        return "WAIT"
    entry = live_brain_cache.get(inst_id)
    if not isinstance(entry, dict):
        return "WAIT"
    dec = entry.get("decision") if isinstance(entry.get("decision"), dict) else entry
    act = str(dec.get("action") or "WAIT").strip().upper()
    return act or "WAIT"


def _evaluate_shadow_decisions(
    *,
    version: Dict[str, Any],
    packages: List[Dict[str, Any]],
    adapter: SandboxExchangeAdapter,
    live: Dict[str, Dict[str, Any]],
    owned: Dict[str, Dict[str, Any]],
    risk: Dict[str, Any],
    risk_ratio: float,
    now_ms: int,
    account: str,
    venue: str,
    specs: Dict[str, Dict[str, Any]],
    action_counts: Dict[str, int],
    usage_tracker: Dict[str, Any],
    max_total_tokens: int,
    max_cost_usd: float,
    llm_call_fn: Optional[Callable[..., Any]],
    warehouse: MarketReplayWarehouse,
    cadence_ms: int,
) -> tuple[List[Dict[str, Any]], Dict[str, str], Optional[Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]]]:
    """Evaluate one shadow cycle using quant, hybrid, legacy llm, or llm_portfolio_v2."""
    return _eval_shadow_decisions_impl(
        version=version,
        packages=packages,
        adapter=adapter,
        live=live,
        owned=owned,
        risk=risk,
        risk_ratio=risk_ratio,
        now_ms=now_ms,
        account=account,
        venue=venue,
        specs=specs,
        action_counts=action_counts,
        usage_tracker=usage_tracker,
        max_total_tokens=max_total_tokens,
        max_cost_usd=max_cost_usd,
        llm_call_fn=llm_call_fn,
        warehouse=warehouse,
        cadence_ms=cadence_ms,
        resolve_model_fn=resolve_strategy_model,
    )


def _step_single_session_file(
    path: Path,
    account: str,
    *,
    factors: List[Dict[str, Any]],
    candle_snapshot: Dict[str, Dict[str, Any]],
    specs: Dict[str, Dict[str, Any]],
    live_brain_cache: Optional[Dict[str, Any]],
    live_equity_usdt: Optional[float],
    now_ms: int,
    llm_call_fn: Optional[Callable[..., Any]],
    warehouse: MarketReplayWarehouse,
) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    lock_path = path.with_suffix(".lock")
    with file_lock(lock_path):
        session = _read_session(path)
        if not session or session.get("status") != "active":
            return None

        adapter = SandboxExchangeAdapter(
            initial_balance=float(session.get("initial_equity") or 10_000.0),
            instrument_specs=specs or None,
            margin_mode="cross",
        )
        adapter.load_state(session.get("adapter_state") or {})
        adapter.step(candle_snapshot)

        version = dict(session.get("candidate_version") or {})
        cadence_ms = int(version.get("cadence_minutes") or 15) * 60_000
        live = {p["base"]: p for p in adapter.positions()}
        owned = dict(session.get("owned_positions") or {})
        action_counts = dict(session.get("action_counts") or {})
        usage_tracker = dict(session.get("token_usage") or {})
        from astra_backend.strategy_workbench import resolve_version_risk_dict

        base_risk = _default_shadow_risk(len(factors))
        risk, override_ratio = resolve_version_risk_dict(base_risk, version, universe_size=len(factors))
        eff_risk_ratio = float(override_ratio if override_ratio is not None else (session.get("risk_ratio") or 0.015))

        signals, shadow_actions, stage5_fn = _evaluate_shadow_decisions(
            version=version,
            packages=[dict(f) for f in factors],
            adapter=adapter,
            live=live,
            owned=owned,
            risk=risk,
            risk_ratio=eff_risk_ratio,
            now_ms=now_ms,
            account=str(account),
            venue=str(session.get("venue") or "okx"),
            specs=specs,
            action_counts=action_counts,
            usage_tracker=usage_tracker,
            max_total_tokens=int(session.get("max_total_tokens") or 500_000),
            max_cost_usd=float(session.get("max_cost_usd") or 5.0),
            llm_call_fn=llm_call_fn,
            warehouse=warehouse,
            cadence_ms=cadence_ms,
        )
        cycle_actions: Dict[str, int] = {}
        closed_for_reeval = dispatch_sandbox_signals(adapter, signals, cycle_actions, entries_only=False)
        if closed_for_reeval and callable(stage5_fn):
            reeval_sigs = stage5_fn(closed_for_reeval)
            if reeval_sigs:
                dispatch_sandbox_signals(adapter, reeval_sigs, cycle_actions, entries_only=True)
                for rs in reeval_sigs:
                    if rs.get("symbol"):
                        shadow_actions[str(rs["symbol"])] = str(rs.get("action") or shadow_actions.get(str(rs["symbol"]), "WAIT"))

        for k, v in cycle_actions.items():
            action_counts[k] = int(action_counts.get(k, 0)) + int(v)

        cycle_no = int(session.get("cycles_evaluated") or 0) + 1
        session["cycles_evaluated"] = cycle_no
        session["symbol_evaluations"] = int(session.get("symbol_evaluations") or 0) + len(factors)
        session["last_step_at_ms"] = now_ms

        cur_eq = adapter.equity
        peak = max(float(session.get("peak_equity") or cur_eq), cur_eq)
        session["peak_equity"] = peak
        if peak > 0:
            dd = ((peak - cur_eq) / peak) * 100.0
            session["max_drawdown_pct"] = max(float(session.get("max_drawdown_pct") or 0.0), round(dd, 2))

        if live_equity_usdt is not None and float(live_equity_usdt) > 0:
            if session.get("live_baseline_equity_start") is None:
                session["live_baseline_equity_start"] = float(live_equity_usdt)
            session["live_baseline_equity_last"] = float(live_equity_usdt)

        div_log = list(session.get("divergence_log") or [])
        diverged_syms: List[str] = []
        for iid, s_act in shadow_actions.items():
            l_act = _live_action_from_cache(live_brain_cache, iid)
            if s_act != l_act:
                diverged_syms.append(iid)
                session["total_divergences"] = int(session.get("total_divergences") or 0) + 1
                div_log.append({
                    "cycle": cycle_no,
                    "ts_ms": now_ms,
                    "instId": iid,
                    "shadow_action": s_act,
                    "live_action": l_act,
                    "virtual_equity": cur_eq,
                })

        session["divergence_log"] = div_log[-200:]
        eq_curve = list(session.get("equity_curve") or [])
        eq_curve.append({"ts_ms": now_ms, "equity": cur_eq})
        session["equity_curve"] = eq_curve[-500:]
        session["owned_positions"] = {b: owned[b] for b in owned if b in {p["base"] for p in adapter.positions()}}
        session["action_counts"] = action_counts
        session["token_usage"] = usage_tracker
        pb_trades: Dict[str, Dict[str, Any]] = {}
        for tr in getattr(adapter, "_trades", []):
            if not isinstance(tr, dict):
                continue
            pb = str(tr.get("playbook") or "unspecified")
            row = pb_trades.setdefault(pb, {"trades": 0, "wins": 0, "net_pnl_usdt": 0.0})
            row["trades"] += 1
            pnl = float(tr.get("net_pnl") if tr.get("net_pnl") is not None else (tr.get("pnl") or 0.0))
            if pnl > 0:
                row["wins"] += 1
            row["net_pnl_usdt"] = round(row["net_pnl_usdt"] + pnl, 4)
        session["playbook_breakdown"] = pb_trades
        session["adapter_state"] = adapter.export_state()
        _atomic_write_json(path, session)

        report = _adapter_report_summary(session)
        out = {
            "session_id": report["session_id"],
            "cycles_evaluated": report["cycles_evaluated"],
            "virtual_equity": report["virtual_equity"],
            "virtual_return_pct": report["virtual_return_pct"],
            "actions_executed": cycle_actions,
            "diverged_symbols": diverged_syms,
        }
        if session.get("arm_id"):
            out["arm_id"] = session["arm_id"]
        return out


def step_shadow_for_account(
    account: str,
    *,
    all_factors: List[Dict[str, Any]],
    live_brain_cache: Optional[Dict[str, Any]] = None,
    live_equity_usdt: Optional[float] = None,
    as_of_ms: Optional[int] = None,
    state_dir: Optional[Path] = None,
    llm_call_fn: Optional[Callable[..., Any]] = None,
    warehouse: Optional[MarketReplayWarehouse] = None,
) -> Optional[Dict[str, Any]]:
    """Advance one live cycle for an account's primary shadow session and all active parallel arms."""
    primary_path = _account_state_path(account, state_dir)
    arms_dir = _account_arms_dir(account, state_dir)
    arm_paths = sorted(arms_dir.glob("*.json")) if arms_dir.is_dir() else []
    if not primary_path.is_file() and not arm_paths:
        return None

    now_ms = int(as_of_ms if as_of_ms is not None else time.time() * 1000)
    factors = [dict(f) for f in (all_factors or []) if isinstance(f, dict) and f.get("instId")]
    if not factors:
        return None

    candle_snapshot: Dict[str, Dict[str, Any]] = {}
    for f in factors:
        iid = str(f["instId"])
        px = float(f.get("price") or 0.0)
        if px <= 0:
            continue
        f["name"] = str(f.get("name") or canonical_base(iid))
        hi = float(f.get("high") or f.get("high_15m") or px)
        lo = float(f.get("low") or f.get("low_15m") or px)
        op = float(f.get("open") or f.get("open_15m") or px)
        candle_snapshot[iid] = {
            "ts_ms": now_ms,
            "open": op,
            "high": max(hi, op, px),
            "low": min(lo, op, px),
            "close": px,
            "volume": float(f.get("vol") or f.get("volume") or 0.0),
            **({"funding_rate": float(f["fundingRate"])} if f.get("fundingRate") is not None else {}),
        }
    if not candle_snapshot:
        return None

    symbols = [str(f["instId"]) for f in factors]
    specs = _load_replay_instrument_specs(symbols)
    wh = warehouse or MarketReplayWarehouse(config_path(ROOT).with_name(DEFAULT_DB_PATH.name))

    primary_res = _step_single_session_file(
        primary_path,
        account,
        factors=factors,
        candle_snapshot=candle_snapshot,
        specs=specs,
        live_brain_cache=live_brain_cache,
        live_equity_usdt=live_equity_usdt,
        now_ms=now_ms,
        llm_call_fn=llm_call_fn,
        warehouse=wh,
    )
    arm_results: List[Dict[str, Any]] = []
    for ap in arm_paths:
        try:
            r = _step_single_session_file(
                ap,
                account,
                factors=factors,
                candle_snapshot=candle_snapshot,
                specs=specs,
                live_brain_cache=live_brain_cache,
                live_equity_usdt=live_equity_usdt,
                now_ms=now_ms,
                llm_call_fn=llm_call_fn,
                warehouse=wh,
            )
            if r is not None:
                arm_results.append(r)
        except Exception as arm_exc:
            _logger.warning("Shadow arm step skipped (%s): %s", ap.name, arm_exc)

    if primary_res is not None:
        if arm_results:
            primary_res["arms"] = arm_results
        return primary_res
    if arm_results:
        out = dict(arm_results[0])
        out["arms"] = arm_results
        return out
    return None
