"""Run selected strategy versions against market snapshots in independent sandboxes."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, wait
from decimal import Decimal
from functools import partial
import hashlib
import json
import logging
from pathlib import Path
import re
import time
from typing import Any, Callable, Dict, List, Optional
from uuid import uuid4

from astra_backend.attribution.forward_shadow import (
    empty_counterfactual_ledger,
    record_ai_interventions,
    step_counterfactual_ledger,
)
from astra_backend.exchanges.base import canonical_base
from astra_backend.file_locks import file_lock, try_file_lock
from astra_backend.policy.io import _atomic_write_json
from astra_backend.replay.loader import SHADOW_MAX_REQUEST_SECONDS
from astra_backend.sandbox.adapter import SandboxExchangeAdapter
from astra_backend.sandbox.data_warehouse import DEFAULT_DB_PATH, MarketReplayWarehouse
from astra_backend.sandbox.replay import dispatch_sandbox_signals
from astra_backend.shadow_matching import advance_shadow_market, has_snapshot_range, load_trade_minutes
from astra_backend.shadow_evaluation import _evaluate_shadow_decisions as _eval_shadow_decisions_impl, decision_summary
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

_logger = logging.getLogger(__name__)
MAX_CONCURRENT_SHADOW_ARMS = 5
# One inference plus an optional post-close re-evaluation, then persist the step.
SHADOW_STEP_TIMEOUT = 2 * SHADOW_MAX_REQUEST_SECONDS + 5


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


from astra_backend.shadow_report import _default_shadow_risk, _adapter_report_summary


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
            "ai_counterfactual_ledger": empty_counterfactual_ledger(),
        }
        _atomic_write_json(path, session)
        return _adapter_report_summary(session)


def stop_shadow_session(account: str, *, state_dir: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """Stop the active shadow session for an account and return its final comparison report."""
    path = _account_state_path(account, state_dir)
    if not path.is_file():
        for arm in list_shadow_arms(account, state_dir=state_dir):
            if arm.get("legacy_single") and arm["status"] == "active":
                return stop_shadow_arm(account, arm["arm_id"], state_dir=state_dir)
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
        primary = dict(next((a for a in arms if a.get("legacy_single") and a["status"] == "active"), arms[0]))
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
    status: str = "active",
    legacy_single: bool = False,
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
        if status == "active" and not (existing and existing.get("status") == "active"):
            active_arms = [a for a in list_shadow_arms(account, state_dir=state_dir) if a.get("status") == "active"]
            if len(active_arms) >= MAX_CONCURRENT_SHADOW_ARMS:
                raise ValueError(f"Account {account!r} reached max concurrent shadow arms ({MAX_CONCURRENT_SHADOW_ARMS})")
        adapter = SandboxExchangeAdapter(initial_balance=float(initial_equity), margin_mode="cross")
        now_ms = int(time.time() * 1000)
        session = {
            "session_id": uuid4().hex[:16],
            "arm_id": eff_arm_id,
            "legacy_single": legacy_single,
            "status": status,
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
            "ai_counterfactual_ledger": empty_counterfactual_ledger(),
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


def _live_action_from_cache(live_brain_cache: Optional[Dict[str, Any]], inst_id: str) -> str | None:
    if not isinstance(live_brain_cache, dict):
        return None
    entry = live_brain_cache.get(inst_id)
    if not isinstance(entry, dict):
        return None
    dec = entry.get("decision") if isinstance(entry.get("decision"), dict) else entry
    act = str(dec.get("action") or "").strip().upper()
    return act or None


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
    reserve_cost: Optional[Callable] = None,
    intervention_sink: Optional[List[Dict[str, Any]]] = None,
    decision_reasons: dict[str, str] | None = None,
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
        reserve_cost=reserve_cost,
        intervention_sink=intervention_sink,
        decision_reasons=decision_reasons,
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
    minutes: dict | None = None,
    marks: dict | None = None,
    skip_llm_budget_halted: bool = False,
    revision: int | None = None,
    reserve_cost: Optional[Callable] = None,
) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    lock_path = path.with_suffix(".lock")
    with try_file_lock(path.with_suffix(".step")) as lease:
        if lease is None:
            return None
        session = _read_session(path)
        if not session or session.get("status") != "active":
            return None

        if (session.get("last_step_at_ms") or 0) >= now_ms:
            return None
        adapter = SandboxExchangeAdapter(
            initial_balance=float(session.get("initial_equity") or 10_000.0),
            instrument_specs=specs or None,
            margin_mode="cross",
        )
        adapter.load_state(session.get("adapter_state") or {})
        prev_pos_bases = {p["base"] for p in adapter.positions()}
        minute_gap = advance_shadow_market(adapter, session, now_ms, candle_snapshot, minutes or {}, marks=marks)
        previous_trades = len(adapter._trades)
        curr_pos_bases = {p["base"] for p in adapter.positions()}
        sl_tp_triggered = bool(prev_pos_bases - curr_pos_bases)
        cf_ledger = step_counterfactual_ledger(
            session.get("ai_counterfactual_ledger"),
            candle_snapshot,
            now_ms=now_ms,
        )
        intervention_sink: List[Dict[str, Any]] = []

        version = dict(session.get("candidate_version") or {})
        from astra_backend.strategy_workbench_risk import effective_risk_for_account

        vid = session["candidate_version_id"]
        effective = effective_risk_for_account(account, version)
        if vid.startswith("sim-"):
            if vid.startswith("sim-confirm-"):
                version["_watches"] = session.setdefault("pullback_watches", {})
            version["_pauses"] = session.setdefault("direction_pauses", {})
            version.update(_simulation=vid.split("-")[1], risk_overrides=effective, risk_snapshot=effective)
        elif version.get("suite"):
            version.update(risk_overrides=effective, risk_snapshot=effective)
        cadence_ms = int(version.get("cadence_minutes") or 15) * 60_000
        live = {p["base"]: p for p in adapter.positions()}
        owned = dict(session.get("owned_positions") or {})
        action_counts = dict(session.get("action_counts") or {})
        usage_tracker = dict(session.get("token_usage") or {})
        cost_before = Decimal(str(usage_tracker.get("estimated_cost_usd") or 0))
        from astra_backend.strategy_workbench import resolve_version_risk_dict

        ttl = effective.get("ASTRA_LIMIT_ORDER_TTL_MINUTES")
        base_risk = _default_shadow_risk(len(factors))
        risk, override_ratio = resolve_version_risk_dict(base_risk, version, universe_size=len(factors), apply_replay_limits=False)
        eff_risk_ratio = float(override_ratio if override_ratio is not None else (session.get("risk_ratio") or 0.015))

        last_llm_ms = session.get("last_llm_eval_at_ms")
        cadence_due = (
            last_llm_ms is None
            or sl_tp_triggered
            or (now_ms - int(last_llm_ms)) >= max(60_000, cadence_ms - 60_000)
        )
        should_call_llm = cadence_due and not skip_llm_budget_halted
        if cadence_due:
            session["due"] = session.get("due", 0) + 1
        price_only = any(not has_snapshot_range(f, now_ms) for f in factors)
        if price_only:
            session["price_only"] = session.get("price_only", 0) + 1

        cycle_actions: Dict[str, int] = {}
        shadow_actions: Dict[str, str] = {}
        decision_reasons: dict[str, str] = {}
        signals = []
        if should_call_llm:
            usage_tracker.pop("last_call", None)
            usage_tracker["budget_halted"] = False
            signals, shadow_actions, stage5_fn = _evaluate_shadow_decisions(
                version=version,
                packages=[{"funding_rate_unit": "fraction", **f} for f in factors],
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
                intervention_sink=intervention_sink,
                decision_reasons=decision_reasons,
                reserve_cost=reserve_cost,
            )
            if (usage_tracker.get("last_call") or {}).get("source") == "budget_halted":
                should_call_llm = False
        if intervention_sink:
            cf_ledger = record_ai_interventions(
                cf_ledger,
                intervention_sink,
                equity_usdt=adapter.equity,
                risk_ratio=eff_risk_ratio,
                now_ms=now_ms,
            )
        if should_call_llm:
            if not usage_tracker.get("last_error") and shadow_actions:
                session["successful"] = session.get("successful", 0) + 1
            def tag_entries(entries):
                for signal in entries:
                    if vid.startswith("sim-lock-"):
                        signal["tighten_only"] = True
                        signal["exit_policy"] = "shadow_lock"
                    if signal.get("action") in ("BUY_LONG", "SELL_SHORT"):
                        signal["decision_id"] = f"{now_ms}-{signal['symbol']}"
                        if signal["symbol"] in (usage_tracker.get("quotes") or {}):
                            signal["strict_limit_fill"] = True
                        if ttl and signal.get("expires_at_ms"):
                            ttl_ms = int(ttl) * 60_000
                            signal["expires_at_ms"] = now_ms + ttl_ms

            tag_entries(signals)
            closed_for_reeval = dispatch_sandbox_signals(adapter, signals, cycle_actions, entries_only=False)
            if closed_for_reeval and callable(stage5_fn):
                reeval_sigs = stage5_fn(closed_for_reeval)
                if reeval_sigs:
                    tag_entries(reeval_sigs)
                    signals.extend(reeval_sigs)
                    dispatch_sandbox_signals(adapter, reeval_sigs, cycle_actions, entries_only=True)
                    for rs in reeval_sigs:
                        if rs.get("symbol"):
                            shadow_actions[str(rs["symbol"])] = str(rs.get("action") or shadow_actions.get(str(rs["symbol"]), "WAIT"))
            for k, v in cycle_actions.items():
                action_counts[k] = int(action_counts.get(k, 0)) + int(v)
            cycle_no = int(session.get("cycles_evaluated") or 0) + 1
            session["cycles_evaluated"] = cycle_no
            session["symbol_evaluations"] = int(session.get("symbol_evaluations") or 0) + len(factors)
            session["last_llm_eval_at_ms"] = now_ms
        else:
            cycle_no = int(session.get("cycles_evaluated") or 0)
            if not cadence_due:
                session["cadence_skipped_ticks"] = int(session.get("cadence_skipped_ticks") or 0) + 1

        for trade in adapter._trades[previous_trades:]:
            for signal in signals:
                if canonical_base(str(signal.get("symbol") or "")) == trade.get("base"):
                    trade["decision_reason"] = str(signal.get("reason") or "")[:240]
                    break
        session["last_step_at_ms"] = now_ms
        cost_after = Decimal(str(usage_tracker.get("estimated_cost_usd") or 0))
        cost_delta_usd = float(max(Decimal(0), cost_after - cost_before))
        session["last_error"] = usage_tracker.get("last_error")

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
            if l_act is None:
                session["unmatched"] = session.get("unmatched", 0) + 1
                continue
            session["compared_actions"] = session.get("compared_actions", session.get("total_divergences", 0)) + 1
            if s_act != l_act:
                diverged_syms.append(iid)
                session["total_divergences"] = int(session.get("total_divergences") or 0) + 1
                entry = (live_brain_cache or {})[iid]
                event = [entry.get("cycle_id") or now_ms, iid]
                recent = session.setdefault("event_keys", [])
                if event not in recent:
                    session["events"] = session.get("events", 0) + 1
                    session["event_keys"] = (recent + [event])[-256:]
                decision = entry["decision"] if isinstance(entry.get("decision"), dict) else entry
                div_log.append({
                    "cycle": cycle_no,
                    "ts_ms": now_ms,
                    "instId": iid,
                    "shadow_action": s_act,
                    "live_action": l_act,
                    "live_reason": decision_summary(decision),
                    "reason": decision_reasons.get(iid, ""),
                    "virtual_equity": cur_eq,
                })

        session["divergence_log"] = div_log[-200:]
        if minute_gap or price_only or (cadence_due and (
            not should_call_llm or usage_tracker.get("last_error") or not shadow_actions
            or usage_tracker.get("market_gaps") or not usage_tracker.get("market_verified")
            or len(shadow_actions) < len(factors) or not live_brain_cache
        )):
            session["gaps"] = session.get("gaps", 0) + 1
        eq_curve = list(session.get("equity_curve") or [])
        settings = [risk, str(eff_risk_ratio), factors[0].get("_direction_bars"), cadence_ms, ttl, "closed-1m"]
        if settings != session.get("comparison_settings"):
            session["comparison_settings"] = settings
            session["segment"] = session.get("segment", 0) + 1
        point = {"ts_ms": now_ms, "segment": session["segment"], "equity": cur_eq, "calls": usage_tracker.get("attempts", 0),
                 "due": session.get("due", 0), "successful": session.get("successful", 0),
                 "compared": session.get("compared_actions", 0), "events": session.get("events", 0),
                 "gaps": session.get("gaps", 0), "cost": str(cost_after), "divergences": session.get("total_divergences", 0)}
        if eq_curve and eq_curve[-1]["ts_ms"] > now_ms:
            eq_curve.clear()
        eq_curve.append(point)
        session["equity_curve"] = eq_curve[-4096:]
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
        session["ai_counterfactual_ledger"] = cf_ledger
        from astra_backend.shadow_report import record_comparisons

        record_comparisons(session, shadow_actions, live_brain_cache, decision_reasons, signals, usage_tracker, now_ms)
        portfolio_path = path.parent.parent / "portfolio.json"
        with file_lock(portfolio_path.with_suffix(".lock")), file_lock(lock_path):
            current = _read_session(path)
            if not current or current.get("session_id") != session["session_id"]:
                return None
            saved = _read_session(portfolio_path) or {}
            stale = revision is not None and saved.get("revision", 0) != revision
            if current.get("status") != "active" or stale:
                current["token_usage"] = usage_tracker
                _atomic_write_json(path, current)
                return None
            for key in ("max_total_tokens", "max_cost_usd", "risk_ratio"):
                session[key] = current[key]
            _atomic_write_json(path, session)

        report = _adapter_report_summary(session)
        out = {
            "session_id": report["session_id"],
            "cycles_evaluated": report["cycles_evaluated"],
            "virtual_equity": report["virtual_equity"],
            "virtual_return_pct": report["virtual_return_pct"],
            "actions_executed": cycle_actions,
            "diverged_symbols": diverged_syms,
            "llm_evaluated": should_call_llm,
            "cost_delta_usd": cost_delta_usd,
        }
        if session.get("arm_id"):
            out["arm_id"] = session["arm_id"]
        return out


def step_shadow_for_account(
    account: str,
    *,
    all_factors: List[Dict[str, Any]],
    expected_primary: list | None = None,
    expected_revision: int | None = None,
    live_brain_cache: Optional[Dict[str, Any]] = None,
    live_equity_usdt: Optional[float] = None,
    as_of_ms: Optional[int] = None,
    state_dir: Optional[Path] = None,
    llm_call_fn: Optional[Callable[..., Any]] = None,
    warehouse: Optional[MarketReplayWarehouse] = None,
) -> Optional[Dict[str, Any]]:
    """Advance one live cycle for an account's primary shadow session and all active parallel arms."""
    now_ms = int(as_of_ms if as_of_ms is not None else time.time() * 1000)
    from astra_backend.shadow_portfolio import (
        get_shadow_portfolio_config, reconcile_transition, reserve_daily_cost,
    )
    from astra_backend import strategy_workbench as wb
    from astra_backend.shadow_comparison import record_baseline, yesterday_report

    with file_lock(wb._path()):
        state = wb._read(wb._path())
        primary_id = state["active"].get(account)
        history = state["activation_history"].get(account) or []
        if history:
            reconcile_transition(account, history[-1], state_dir=state_dir)
        pcfg = get_shadow_portfolio_config(account, state_dir=state_dir, now_ms=now_ms)
        if expected_primary is not None and expected_primary != [primary_id, history[-1]["at"] if history else None]:
            return None
        if expected_revision is not None and pcfg.get("revision", 0) != expected_revision:
            return None
        if not pcfg["enabled"]:
            return None
        selected = set(pcfg["selected_version_ids"]) - {primary_id}
        paths = {}
        active_arms = []
        for arm in list_shadow_arms(account, state_dir=state_dir):
            vid = arm["candidate_version_id"]
            if arm["status"] == "active" and vid in selected:
                active_arms.append(arm)
                paths.setdefault(vid, _arm_state_path(account, arm["arm_id"], state_dir))
    if not paths:
        return None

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
    minutes = load_trade_minutes(active_arms, symbols, now_ms, account.partition(":")[0], wh,
                                 online=expected_primary is not None)

    lock_arms = [arm for arm in active_arms if arm["candidate_version_id"].startswith("sim-lock-")]
    marks = load_trade_minutes(lock_arms, symbols, now_ms, account.partition(":")[0], wh,
                               online=expected_primary is not None, marks=True) if lock_arms else None
    directory = _account_arms_dir(account, state_dir).parent
    with file_lock(wb._path()):
        latest = wb._read(wb._path())
        if (latest["active"].get(account) != primary_id
                or latest["activation_history"].get(account, []) != history):
            return None
        yesterday_report(directory, now_ms)
        record_baseline(directory, primary_id, now_ms, live_equity_usdt,
                        activation=history[-1]["at"] if history else None)

    def run_arm(vid, path):
        try:
            return _step_single_session_file(
                path, account, factors=factors, candle_snapshot=candle_snapshot, specs=specs,
                live_brain_cache=live_brain_cache, live_equity_usdt=live_equity_usdt,
                now_ms=now_ms, llm_call_fn=llm_call_fn, warehouse=wh, minutes=minutes,
                marks=marks if vid.startswith("sim-lock-") else None,
                skip_llm_budget_halted=pcfg["daily_budget_halted"], revision=pcfg.get("revision", 0),
                reserve_cost=partial(reserve_daily_cost, account, vid, state_dir=state_dir, now_ms=now_ms),
            )
        except Exception as exc:
            _logger.warning("Shadow arm step failed (%s): %s", path.name, type(exc).__name__)
            with file_lock(path.with_suffix(".lock")):
                session = _read_session(path)
                if session and session.get("status") == "active":
                    session["last_error"] = "evaluation_error"
                    _atomic_write_json(path, session)
            return None

    pool = ThreadPoolExecutor(max_workers=MAX_CONCURRENT_SHADOW_ARMS)
    try:
        jobs = [pool.submit(run_arm, vid, path) for vid, path in paths.items()]
        done, pending = wait(jobs, timeout=SHADOW_STEP_TIMEOUT)
        if pending:
            _logger.warning("Shadow step deadline exceeded for %d arms", len(pending))
        results = [row for job in jobs if job in done and (row := job.result())]
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return {**results[0], "arms": results} if results else None
