"""Real-Time Parallel Shadow Runner: evaluates one candidate strategy version on live ticks."""
from __future__ import annotations

from collections import Counter
import hashlib
import json
from pathlib import Path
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
from astra_backend.strategy_replay import (
    _enrich_positions_for_v2,
    _list_open_orders,
    _load_replay_instrument_specs,
    _model_decisions,
    _spec_values,
    build_orders_from_v2_plan,
)
from astra_backend.strategy_workbench import ROOT, get_version, resolve_strategy_model
from astra_backend.trading_settings import config_path

__all__ = [
    "start_shadow_session",
    "stop_shadow_session",
    "get_shadow_report",
    "step_shadow_for_account",
]


def _shadow_dir(state_dir: Optional[Path] = None) -> Path:
    return Path(state_dir) if state_dir is not None else (config_path(ROOT).parent / "shadow_runs")


def _account_state_path(account: str, state_dir: Optional[Path] = None) -> Path:
    acct = str(account or "default").strip() or "default"
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", acct).strip("_")[:32] or "acct"
    digest = hashlib.sha256(acct.encode("utf-8")).hexdigest()[:10]
    return _shadow_dir(state_dir) / f"{slug}_{digest}.json"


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
    """Read the current forward comparison report for an account's shadow session."""
    path = _account_state_path(account, state_dir)
    session = _read_session(path)
    if not session:
        return None
    return _adapter_report_summary(session)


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
    from scripts.brain.portfolio_v2 import (
        PORTFOLIO_PLAN_V2_JSON_SCHEMA,
        PORTFOLIO_V2_SCHEMA_VERSION,
        build_v2_system_addendum,
        validate_and_normalize_portfolio_plan_v2,
    )
    from scripts.brain.snapshot_builder import build_canonical_market_snapshot
    from scripts.factors.strategy_rules import evaluate_rule_pool
    from scripts.order_risk import validate_quote_geometry_and_rr

    mode = str(version.get("mode") or "llm_portfolio_v2")
    is_v3 = mode in {"candidate_portfolio_v3", "quant_pure"}
    is_v2 = mode == "llm_portfolio_v2" or version.get("schema_version") == PORTFOLIO_V2_SCHEMA_VERSION
    shadow_actions: Dict[str, str] = {}

    if is_v3:
        from astra_backend.playbook_registry import effective_playbook_policy
        from scripts.brain.portfolio_allocator import allocate_portfolio_v3
        from scripts.brain.veto import build_v3_veto_prompts, parse_v3_veto_response
        from scripts.factors.strategy_rules import evaluate_rule_pool_bundle

        list_prot = getattr(adapter, "list_protective_orders", None)
        prot_legs = list_prot() if callable(list_prot) else []
        stops = {
            (leg["base"], leg["pos_side"]): leg["sl_trigger_px"]
            for leg in prot_legs
            if leg.get("state") == "live" and leg.get("sl_trigger_px")
        }
        pkg_by_inst = {str(p.get("instId") or ""): p for p in packages if p.get("instId")}
        enriched = _enrich_positions_for_v2(live, owned, pkg_by_inst, stops)
        pb_policy = effective_playbook_policy(version)
        bundle = evaluate_rule_pool_bundle(
            list(packages),
            rules=version.get("rules"),
            min_net_rr=max(0.5, float(risk.get("min_rr") or 1.6)),
            max_gross_rr=max(0.5, float(risk.get("max_rr") or 2.8)) or 2.8,
            entry_policy=str(version.get("entry_policy") or "original"),
            as_of_ms=now_ms,
            include_range_repricing=bool(version.get("include_range_repricing")),
            allow_experimental=bool(version.get("allow_experimental_playbooks")),
            open_positions=enriched,
            playbook_policy=pb_policy,
        )
        btc_pkg = pkg_by_inst.get(next((k for k in pkg_by_inst if k.startswith("BTC")), ""), {})
        btc_ret_14d = float((btc_pkg.get("features_4h") or {}).get("ret_14d_pct") or 0.0)
        veto_mode = str(version.get("veto_mode") or "llm").strip().lower()
        has_close = any(
            r.recommended_action in ("CLOSE_THESIS_INVALIDATED", "REVERSE_AFTER_CLOSE")
            for r in (bundle.reevals or ())
        )
        need_llm = (
            mode == "candidate_portfolio_v3"
            and veto_mode != "deterministic"
            and (len(bundle.candidates) > 0 or has_close)
        )
        veto_reviews: Optional[Dict[str, Dict[str, Any]]] = None
        position_reviews: Optional[Dict[str, Dict[str, Any]]] = None
        macro_assessment = ""
        if need_llm:
            runtime = {"model": f"shadow-{mode}"} if llm_call_fn is not None else resolve_strategy_model(version)
            sides = {str(p.get("instId")): live[p["name"]]["side"] for p in packages if p.get("name") in live}
            v_sys, v_usr = build_v3_veto_prompts(bundle.candidates, bundle.reevals, packages, sides, btc_ret_14d, str(now_ms))
            raw_v = _model_decisions(
                [{"role": "system", "content": v_sys}, {"role": "user", "content": v_usr}],
                runtime,
                warehouse,
                schema_version=mode,
                cache_meta={"shadow": True, "version_id": version.get("id")},
                llm_call_fn=llm_call_fn,
                usage_tracker=usage_tracker,
                max_total_tokens=max_total_tokens,
                max_cost_usd=max_cost_usd,
            )
            sanitized = parse_v3_veto_response(
                raw_v if isinstance(raw_v, dict) else {},
                bundle.candidates,
                fail_closed=not bool(raw_v),
            )
            veto_reviews = dict(sanitized.get("veto_reviews") or {})
            position_reviews = dict(sanitized.get("position_reviews") or {})
            macro_assessment = str(sanitized.get("macro_assessment") or "")

        allocated = allocate_portfolio_v3(
            bundle=bundle,
            packages=packages,
            live_positions=enriched,
            pending_orders=_list_open_orders(adapter),
            equity_usdt=adapter.equity,
            free_margin_usdt=getattr(adapter, "free_margin", None),
            risk=risk,
            playbook_policy=pb_policy,
            veto_reviews=veto_reviews,
            position_reviews=position_reviews,
            strategy_mode=mode,
            instrument_specs=specs,
            stops_by_key=stops,
            cadence_ms=cadence_ms,
            timestamp_ms=now_ms,
            macro_assessment=macro_assessment,
        )
        signals: List[Dict[str, Any]] = []
        for pm in allocated.get("position_management") or []:
            if str(pm.get("action") or "").upper() != "CLOSE_MARKET":
                continue
            iid = str(pm.get("instId") or "")
            base = canonical_base(iid)
            lp = live.get(base) or {}
            if lp:
                shadow_actions[iid] = "CLOSE_MARKET"
                signals.append({
                    "symbol": iid,
                    "action": "CLOSE_MARKET",
                    "pos_side": lp.get("side"),
                    "reversal_watch": bool(pm.get("reversal_watch")),
                    "exit_reason": str(pm.get("reason") or "THESIS_INVALIDATED")[:80],
                })
        for ord_sig in allocated.get("orders") or []:
            iid = str(ord_sig.get("symbol") or "")
            base = canonical_base(iid)
            act = str(ord_sig.get("action") or "BUY_LONG")
            shadow_actions[iid] = act
            atr_val = float(ord_sig.get("atr") or 0.0)
            dist = atr_val * float(ord_sig.get("trail_atr_mult") or 3.0)
            if dist > 0:
                owned[base] = {"watermark": float(ord_sig.get("price") or 0.0), "distance": dist}
            signals.append(ord_sig)
        for iid, d_row in (allocated.get("decisions") or {}).items():
            shadow_actions.setdefault(iid, str((d_row or {}).get("action") or "WAIT"))

        def _stage5_v3_reeval(closed_watches: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
            watched_ids = {str(w.get("instId") or w.get("symbol") or "") for w in closed_watches}
            watched_ids.discard("")
            if not watched_ids:
                return []
            sub_pkgs = [p for p in packages if str(p.get("instId") or "") in watched_ids]
            if not sub_pkgs:
                return []
            live_now = {p["base"]: p for p in adapter.positions()}
            lp_fn = getattr(adapter, "list_protective_orders", None)
            cur_legs = lp_fn() if callable(lp_fn) else []
            cur_stops = {(l["base"], l["pos_side"]): l["sl_trigger_px"] for l in cur_legs if l.get("state") == "live" and l.get("sl_trigger_px")}
            sub_bundle = evaluate_rule_pool_bundle(
                sub_pkgs,
                rules=version.get("rules"),
                min_net_rr=max(0.5, float(risk.get("min_rr") or 1.6)),
                max_gross_rr=max(0.5, float(risk.get("max_rr") or 2.8)) or 2.8,
                entry_policy=str(version.get("entry_policy") or "original"),
                as_of_ms=now_ms,
                include_range_repricing=bool(version.get("include_range_repricing")),
                allow_experimental=bool(version.get("allow_experimental_playbooks")),
                open_positions=_enrich_positions_for_v2(live_now, owned, pkg_by_inst, cur_stops),
                playbook_policy=pb_policy,
            )
            sub_veto: Dict[str, Dict[str, Any]] = {}
            if mode == "candidate_portfolio_v3" and veto_mode != "deterministic" and sub_bundle.candidates:
                runtime_sub = {"model": f"shadow-{mode}"} if llm_call_fn is not None else resolve_strategy_model(version)
                s_sys, s_usr = build_v3_veto_prompts(sub_bundle.candidates, sub_bundle.reevals, sub_pkgs, {}, 0.0, str(now_ms))
                r2 = _model_decisions(
                    [{"role": "system", "content": s_sys}, {"role": "user", "content": s_usr}],
                    runtime_sub, warehouse, schema_version=mode,
                    cache_meta={"shadow": True, "stage5": True, "version_id": version.get("id")},
                    llm_call_fn=llm_call_fn, usage_tracker=usage_tracker,
                    max_total_tokens=max_total_tokens, max_cost_usd=max_cost_usd,
                )
                sub_veto = dict(parse_v3_veto_response(r2 if isinstance(r2, dict) else {}, sub_bundle.candidates, fail_closed=not bool(r2)).get("veto_reviews") or {})
            sub_alloc = allocate_portfolio_v3(
                bundle=sub_bundle,
                packages=sub_pkgs,
                live_positions=_enrich_positions_for_v2(live_now, owned, pkg_by_inst, cur_stops),
                pending_orders=_list_open_orders(adapter),
                equity_usdt=adapter.equity,
                free_margin_usdt=getattr(adapter, "free_margin", None),
                risk=risk,
                playbook_policy=pb_policy,
                veto_reviews=sub_veto,
                strategy_mode=mode,
                instrument_specs=specs,
                stops_by_key=cur_stops,
                cadence_ms=cadence_ms,
                timestamp_ms=now_ms,
            )
            return list(sub_alloc.get("orders") or [])

        return signals, shadow_actions, _stage5_v3_reeval

    if mode in ("quant", "hybrid") and not is_v2:
        from scripts.brain.veto import build_veto_prompts, merge_veto_results
        from scripts.trader.sizing import estimate_portfolio_open_risk_r, size_for_stop_risk

        all_signals, triggered, btc = evaluate_rule_pool(
            packages,
            version.get("rules"),
            min_net_rr=risk["min_rr"],
            max_gross_rr=risk["max_rr"],
            entry_policy=version.get("entry_policy", "original"),
        )
        candidates = {row["instId"]: row for row in triggered}
        if mode == "hybrid" and triggered:
            runtime = {"model": "shadow-hybrid"} if llm_call_fn is not None else resolve_strategy_model(version)
            sides = {p["instId"]: live[p["name"]]["side"] for p in packages if p.get("name") in live}
            sys_p, usr_p = build_veto_prompts(triggered, all_signals, packages, set(sides), sides, btc, str(now_ms))
            resp = _model_decisions(
                [{"role": "system", "content": sys_p}, {"role": "user", "content": usr_p}],
                runtime,
                warehouse,
                llm_call_fn=llm_call_fn,
                usage_tracker=usage_tracker,
                max_total_tokens=max_total_tokens,
                max_cost_usd=max_cost_usd,
            )
            candidates = merge_veto_results(all_signals, resp, packages).get("decisions") or {}

        list_prot = getattr(adapter, "list_protective_orders", None)
        prot_legs = list_prot() if callable(list_prot) else []
        stops = {
            (leg["base"], leg["pos_side"]): leg["sl_trigger_px"]
            for leg in prot_legs
            if leg.get("state") == "live" and leg.get("sl_trigger_px")
        }
        open_risk = estimate_portfolio_open_risk_r(
            all_factors=[
                {"instId": pos["instId"], "ctVal": pos["ct_val"],
                 "position": {"side": pos["side"], "pos": pos["amount"], "avgPx": pos["entry_price"],
                              "trailingStopPx": stops.get((base, pos["side"]), pos["initial_sl_px"])}}
                for base, pos in live.items()
            ],
            trackers=None, equity_usdt=adapter.equity, risk_per_trade_ratio=risk_ratio,
            max_risk_per_trade_usdt=risk["risk_usdt"],
        )
        one_r = max(1e-9, adapter.equity * risk_ratio)
        if risk["risk_usdt"] > 0:
            one_r = min(one_r, risk["risk_usdt"])

        signals = []
        for p in packages:
            iid = str(p.get("instId") or "")
            base = canonical_base(iid)
            d = candidates.get(iid) or {}
            act = str(d.get("action") or "WAIT").upper()
            shadow_actions[iid] = act if act in {"BUY_LONG", "SELL_SHORT"} else "WAIT"
            if act not in {"BUY_LONG", "SELL_SHORT"} or base in live:
                continue
            ct_val, step_sz, min_sz = _spec_values(specs.get(base))
            price = float(p.get("price") or 0.0)
            sl = float(d.get("stop_loss_price") or 0.0)
            tp = float(d.get("take_profit_price") or 0.0)
            ok, _, rr = validate_quote_geometry_and_rr(act, price, tp, sl, confidence=float(d.get("confidence") or 80), min_rr_floor=risk["min_rr"])
            if not ok or rr < risk["min_rr"] or (risk["max_rr"] > 0 and rr > risk["max_rr"]):
                continue
            pos_side = "long" if act == "BUY_LONG" else "short"
            same_side = sum(pos["side"] == pos_side for pos in live.values()) + sum(o["pos_side"] == pos_side for o in signals)
            remaining_r = risk["max_portfolio_open_r"] - open_risk
            if (len(live) + len(signals) >= risk["max_positions"]
                    or same_side >= risk["max_direction"]
                    or remaining_r <= 0.15):
                continue
            scale = float(d.get("veto_risk_scale") or 1.0) if mode == "hybrid" else 1.0
            free_margin = adapter.equity - sum(pos["margin_locked"] for pos in live.values())
            free_margin -= sum(o["contracts"] * o.get("ct_val", 1.0) * o["price"] / max(1.0, float(o.get("leverage") or risk["leverage"])) for o in signals)
            if free_margin <= 0:
                continue
            sz, risk_usdt, _ = size_for_stop_risk(
                equity_usdt=adapter.equity, entry_px=price, stop_px=sl, ct_val=ct_val,
                leverage=risk["leverage"], step_sz=step_sz, min_sz=min_sz,
                max_margin_usdt=min(adapter.equity * risk["margin_ratio"], free_margin),
                risk_per_trade_ratio=risk_ratio, max_risk_per_trade_usdt=risk["risk_usdt"],
                risk_scale=min(scale * risk["max_initial_entry_r"], remaining_r),
            )
            if sz > 0:
                open_risk += risk_usdt / one_r
                signals.append({
                    "symbol": iid, "action": act, "contracts": sz, "price": price,
                    "ct_val": ct_val,
                    "order_type": "market", "pos_side": pos_side,
                    "leverage": risk["leverage"], "margin_mode": "cross",
                    "stop_loss_price": sl, "take_profit_price": tp,
                })
        return signals, shadow_actions, None

    from scripts.ai_brain_trader import get_effective_system_prompt

    sys_prompt = get_effective_system_prompt(
        profile=version.get("prompt_snapshot"),
        override_text=version.get("prompt_override") or "",
    )
    if is_v2:
        sys_prompt = f"{sys_prompt}{build_v2_system_addendum()}"

    runtime = (
        {"model": f"shadow-{mode}"}
        if llm_call_fn is not None
        else resolve_strategy_model(version)
    )
    list_prot = getattr(adapter, "list_protective_orders", None)
    prot_legs = list_prot() if callable(list_prot) else []
    stops = {
        (leg["base"], leg["pos_side"]): leg["sl_trigger_px"]
        for leg in prot_legs
        if leg.get("state") == "live" and leg.get("sl_trigger_px")
    }
    pkg_by_inst = {str(p.get("instId") or ""): p for p in packages if p.get("instId")}
    enriched = _enrich_positions_for_v2(live, owned, pkg_by_inst, stops)
    from scripts.news.events import NewsEventStore, assets_for_instruments

    events = []
    if is_v2:
        import sqlite3

        try:
            events = NewsEventStore().current(
                as_of_ms=now_ms, assets=assets_for_instruments(packages), venue=venue,
            )
        except (OSError, ValueError, sqlite3.Error) as exc:
            print(f"[NewsEvents] shadow read failed: {type(exc).__name__}")
    snap = build_canonical_market_snapshot(
        account_key=account,
        venue=venue,
        environment="shadow",
        as_of_ms=now_ms,
        packages=packages,
        active_positions=enriched,
        pending_orders=_list_open_orders(adapter),
        usdt_available=adapter.equity,
        strategy_version_id=version.get("id"),
        trigger_type="shadow_live_cycle",
        news_events=events,
    )

    if not is_v2:
        usr = json.dumps({"canonical_snapshot": snap, "risk_budget": risk}, ensure_ascii=False)
        resp = _model_decisions(
            [{"role": "system", "content": sys_prompt}, {"role": "user", "content": usr}],
            runtime,
            warehouse,
            llm_call_fn=llm_call_fn,
            usage_tracker=usage_tracker,
            max_total_tokens=max_total_tokens,
            max_cost_usd=max_cost_usd,
        )
        decs = resp.get("decisions") if isinstance(resp.get("decisions"), dict) else {}
        signals = []
        from scripts.trader.sizing import size_for_stop_risk
        for p in packages:
            iid = str(p.get("instId") or "")
            base = canonical_base(iid)
            d = decs.get(iid) or {}
            act = str(d.get("action") or "WAIT").upper()
            shadow_actions[iid] = act if act in {"BUY_LONG", "SELL_SHORT"} else "WAIT"
            if act not in {"BUY_LONG", "SELL_SHORT"} or base in live:
                continue
            price = float(p.get("price") or 0.0)
            entry = float(d.get("entry_price") or price)
            sl = float(d.get("stop_loss_price") or 0.0)
            tp = float(d.get("take_profit_price") or 0.0)
            if entry > 0 and price > 0:
                ratio = price / entry
                sl, tp = sl * ratio, tp * ratio
            ok, _, _ = validate_quote_geometry_and_rr(act, price, tp, sl, confidence=float(d.get("confidence") or 0), min_rr_floor=risk["min_rr"])
            if not ok:
                continue
            ct_val, step_sz, min_sz = _spec_values(specs.get(base))
            sz, _, _ = size_for_stop_risk(
                equity_usdt=adapter.equity, entry_px=price, stop_px=sl, ct_val=ct_val,
                leverage=risk["leverage"], step_sz=step_sz, min_sz=min_sz,
                max_margin_usdt=adapter.equity * risk["margin_ratio"],
                risk_per_trade_ratio=risk_ratio, max_risk_per_trade_usdt=risk["risk_usdt"],
            )
            if sz > 0:
                signals.append({
                    "symbol": iid, "action": act, "contracts": sz, "price": price,
                    "order_type": "market", "pos_side": "long" if act == "BUY_LONG" else "short",
                    "leverage": risk["leverage"], "margin_mode": "cross",
                    "stop_loss_price": sl, "take_profit_price": tp,
                })
        return signals, shadow_actions, None

    # Full PortfolioPlanV2 evaluation + Stage 5 re-eval callback
    def _call_v2(user_obj: Dict[str, Any]) -> Dict[str, Any]:
        return _model_decisions(
            [{"role": "system", "content": sys_prompt}, {"role": "user", "content": json.dumps(user_obj, ensure_ascii=False)}],
            runtime,
            warehouse,
            schema_version=PORTFOLIO_V2_SCHEMA_VERSION,
            cache_meta={"shadow": True, "version_id": version.get("id")},
            response_format={
                "type": "json_schema",
                "json_schema": {"name": "portfolio_plan_v2", "strict": False, "schema": PORTFOLIO_PLAN_V2_JSON_SCHEMA},
            },
            llm_call_fn=llm_call_fn,
            usage_tracker=usage_tracker,
            max_total_tokens=max_total_tokens,
            max_cost_usd=max_cost_usd,
        )

    raw_resp = _call_v2({"canonical_snapshot": snap, "risk_budget": risk})
    norm_plan, _ = validate_and_normalize_portfolio_plan_v2(
        raw_resp,
        packages=packages,
        active_inst_ids={str(p.get("instId") or "") for p in live.values() if p.get("instId")},
        usdt_available=adapter.equity,
        min_leverage=2,
        max_leverage=max(2, int(risk["leverage"])),
        min_net_rr=risk["min_rr"],
        strict_v2=False,
        risk_values={"ASTRA_CONFIDENCE_TIER_SIZING_ENABLED": 0, **(version.get("risk_snapshot") or {})},
    )
    trace_holder: Dict[str, Any] = {}
    signals = build_orders_from_v2_plan(
        plan=norm_plan,
        packages=packages,
        adapter=adapter,
        live=live,
        owned=owned,
        risk=risk,
        risk_ratio=risk_ratio,
        cadence_ms=cadence_ms,
        timestamp_ms=now_ms,
        instrument_specs=specs,
        decisions_counter=Counter(),
        trace_entry=trace_holder,
        allow_management=True,
    )
    for iid in {str(p.get("instId") or "") for p in packages if p.get("instId")}:
        mgmt_act = (trace_holder.get("management_actions") or {}).get(iid)
        ent_act = (trace_holder.get("actions") or {}).get(iid) or "WAIT"
        shadow_actions[iid] = mgmt_act if (mgmt_act and mgmt_act != "HOLD") else ent_act

    def _stage5_reeval(closed_watches: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        watched_ids = {str(w.get("instId") or w.get("symbol") or "") for w in closed_watches}
        watched_ids.discard("")
        if not watched_ids:
            return []
        sub_pkgs = [p for p in packages if str(p.get("instId") or "") in watched_ids]
        live_now = {p["base"]: p for p in adapter.positions()}
        lp_fn = getattr(adapter, "list_protective_orders", None)
        cur_legs = lp_fn() if callable(lp_fn) else []
        cur_stops = {(l["base"], l["pos_side"]): l["sl_trigger_px"] for l in cur_legs if l.get("state") == "live" and l.get("sl_trigger_px")}
        sub_snap = build_canonical_market_snapshot(
            account_key=account, venue=venue, environment="shadow", as_of_ms=now_ms,
            packages=sub_pkgs, active_positions=_enrich_positions_for_v2(live_now, owned, pkg_by_inst, cur_stops),
            pending_orders=_list_open_orders(adapter), usdt_available=adapter.equity,
            strategy_version_id=version.get("id"), trigger_type="stage5_post_close_reeval",
        )
        r2 = _call_v2({"stage": "stage5_post_close_reeval", "watched_closes": closed_watches, "canonical_snapshot": sub_snap, "risk_budget": risk})
        n2, _ = validate_and_normalize_portfolio_plan_v2(
            r2, packages=sub_pkgs, active_inst_ids=set(), usdt_available=adapter.equity,
            min_leverage=2, max_leverage=max(2, int(risk["leverage"])), min_net_rr=risk["min_rr"], strict_v2=False,
            risk_values={"ASTRA_CONFIDENCE_TIER_SIZING_ENABLED": 0, **(version.get("risk_snapshot") or {})},
        )
        return build_orders_from_v2_plan(
            plan=n2, packages=sub_pkgs, adapter=adapter, live=live_now, owned=owned,
            risk=risk, risk_ratio=risk_ratio, cadence_ms=cadence_ms, timestamp_ms=now_ms,
            instrument_specs=specs, decisions_counter=Counter(), only_symbols=watched_ids, allow_management=False,
        )

    return signals, shadow_actions, _stage5_reeval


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
    """Advance one live cycle for an account's active shadow session in complete isolation."""
    path = _account_state_path(account, state_dir)
    if not path.is_file():
        return None
    lock_path = path.with_suffix(".lock")

    with file_lock(lock_path):
        session = _read_session(path)
        if not session or session.get("status") != "active":
            return None

        now_ms = int(as_of_ms if as_of_ms is not None else time.time() * 1000)
        factors = [dict(f) for f in (all_factors or []) if isinstance(f, dict) and f.get("instId")]
        if not factors:
            return None

        symbols = [str(f["instId"]) for f in factors]
        specs = _load_replay_instrument_specs(symbols)
        adapter = SandboxExchangeAdapter(
            initial_balance=float(session.get("initial_equity") or 10_000.0),
            instrument_specs=specs or None,
            margin_mode="cross",
        )
        adapter.load_state(session.get("adapter_state") or {})

        candle_snapshot: Dict[str, Dict[str, Any]] = {}
        for f in factors:
            iid = str(f["instId"])
            px = float(f.get("price") or 0.0)
            if px <= 0:
                continue
            name = str(f.get("name") or canonical_base(iid))
            f["name"] = name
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
        wh = warehouse or MarketReplayWarehouse(config_path(ROOT).with_name(DEFAULT_DB_PATH.name))

        signals, shadow_actions, stage5_fn = _evaluate_shadow_decisions(
            version=version,
            packages=factors,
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
            warehouse=wh,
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
        return {
            "session_id": report["session_id"],
            "cycles_evaluated": report["cycles_evaluated"],
            "virtual_equity": report["virtual_equity"],
            "virtual_return_pct": report["virtual_return_pct"],
            "actions_executed": cycle_actions,
            "diverged_symbols": diverged_syms,
        }
