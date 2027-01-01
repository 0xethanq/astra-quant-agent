"""Shadow-mode per-cycle decision evaluation for Pure-AI strategies (zero live order capability)."""
from __future__ import annotations

from collections import Counter
from decimal import Decimal
import json
import logging
from typing import Any, Callable, Dict, List, Optional

from astra_backend.exchanges.base import canonical_base
from astra_backend.sandbox.adapter import SandboxExchangeAdapter
from astra_backend.sandbox.data_warehouse import MarketReplayWarehouse
from astra_backend.strategy_replay import (
    _enrich_positions_for_v2,
    _list_open_orders,
    _model_decisions,
    build_orders_from_v2_plan,
)

_logger = logging.getLogger(__name__)


def decision_summary(decision: dict) -> str:
    return str(decision.get("summary_reason") or decision.get("reason") or "")[:240]


def _emit_ai_shadow_events(
    *,
    signals: List[Dict[str, Any]],
    live: Dict[str, Dict[str, Any]],
    packages: List[Dict[str, Any]],
    now_ms: int,
    usage_tracker: Dict[str, Any],
    intervention_sink: Optional[List[Dict[str, Any]]],
) -> None:
    if intervention_sink is None:
        return
    last_meta = usage_tracker.get("last_call") or {}
    source = str(last_meta.get("source") or "")
    if source in {"budget_halted", "fail_closed_error"}:
        intervention_sink.append({
            "kind": source,
            "inst_id": str((packages[0] or {}).get("instId") or "") if packages else "",
            "opened_ts_ms": now_ms,
        })
        return
    pkg_by_inst = {str(p.get("instId") or ""): p for p in packages if p.get("instId")}
    for sig in signals:
        act = str(sig.get("action") or "").upper()
        if act not in {"CLOSE_MARKET", "REDUCE_PARTIAL"}:
            continue
        iid = str(sig.get("symbol") or sig.get("instId") or "")
        base = canonical_base(iid)
        pos = live.get(base)
        if not isinstance(pos, dict):
            continue
        pkg = pkg_by_inst.get(iid) or {}
        intervention_sink.append({
            "kind": "early_exit" if act == "CLOSE_MARKET" else "reduce",
            "inst_id": iid,
            "side": str(pos.get("side") or "long").lower(),
            "entry_price": float(pkg.get("price") or pos.get("mark_price") or pos.get("entry_price") or 0.0),
            "sl_price": float(pos.get("initial_sl_px") or 0.0),
            "tp_price": float(pos.get("tp_px") or 0.0),
            "scale": float(sig.get("reduce_pct") or 1.0) if act == "REDUCE_PARTIAL" else 1.0,
            "opened_ts_ms": now_ms,
            "reason": str(sig.get("reason") or ""),
        })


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
    resolve_model_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    intervention_sink: Optional[List[Dict[str, Any]]] = None,
    decision_reasons: dict[str, str] | None = None,
) -> tuple[List[Dict[str, Any]], Dict[str, str], Optional[Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]]]:
    """Evaluate one shadow cycle using the unified Pure-AI strategy engine."""
    _ = action_counts
    if resolve_model_fn is None:
        from astra_backend.strategy_workbench import resolve_strategy_model as resolve_model_fn
    from astra_backend.brain.portfolio_v2 import (
        PORTFOLIO_V2_SCHEMA_VERSION,
        build_portfolio_v2_json_schema,
        build_v2_system_addendum,
        validate_and_normalize_portfolio_plan_v2,
    )
    from scripts.ai_brain_trader import get_effective_system_prompt
    from scripts.brain.snapshot_builder import build_canonical_market_snapshot
    from scripts.news.events import NewsEventStore, assets_for_instruments
    import sqlite3

    from astra_backend.strategy_workbench import resolve_strategy_prompt_profile
    from astra_backend.shadow_experiments import guard_simulated_entries, reprice_plan
    from astra_backend.market_evidence import market_fingerprint

    profile, override = resolve_strategy_prompt_profile(version)
    shadow_actions: Dict[str, str] = {}
    sys_prompt = (
        get_effective_system_prompt(
            profile=profile or version.get("prompt_snapshot"),
            override_text=override if override is not None else version.get("prompt_override") or "",
        )
        + build_v2_system_addendum()
    )
    runtime = {"model": "shadow-ai"} if llm_call_fn is not None else resolve_model_fn(version)

    list_prot = getattr(adapter, "list_protective_orders", None)
    prot_legs = list_prot() if callable(list_prot) else []
    stops = {
        (leg["base"], leg["pos_side"]): leg["sl_trigger_px"]
        for leg in prot_legs
        if leg.get("state") == "live" and leg.get("sl_trigger_px")
    }
    pkg_by_inst = {str(p.get("instId") or ""): p for p in packages if p.get("instId")}
    enriched = _enrich_positions_for_v2(live, owned, pkg_by_inst, stops)

    events = []
    try:
        events = NewsEventStore().current(
            as_of_ms=now_ms, assets=assets_for_instruments(packages), venue=venue,
        )
    except (OSError, ValueError, sqlite3.Error) as exc:
        _logger.warning("[NewsEvents] shadow read failed: %s", type(exc).__name__)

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

    usage_tracker.pop("confirmation", None)
    usage_tracker.pop("quotes", None)
    usage_tracker.pop("direction_blocks", None)
    usage_tracker["market_fingerprint"] = market_fingerprint(snap["instruments"])
    usage_tracker["market_verified"] = all(
        pkg.get("_primary_fingerprint") == usage_tracker["market_fingerprint"] for pkg in packages
    )
    usage_tracker["market_gaps"] = {
        row["instId"]: row["hourly_evidence"]["gap"] for row in snap["instruments"]
        if (row.get("hourly_evidence") or {}).get("gap")
    }

    start_pauses = dict(version.get("_pauses") or {})

    def _quote(plan, pkgs, *, reevaluate=False):
        if not version.get("_simulation"):
            return plan
        release = packages[0].get("_direction_bars") if packages else None
        if release and isinstance(plan, dict) and isinstance(plan.get("decisions"), dict):
            # Post-close re-evaluation shares the same completed bar. Advance it only once.
            pauses = dict(start_pauses) if reevaluate else version["_pauses"]
            plan, blocked = guard_simulated_entries(
                plan, snap["instruments"], pauses, adapter,
                as_of_ms=packages[0].get("_primary_as_of_ms", now_ms), now_ms=now_ms,
                release_bars=release,
            )
            if reevaluate:
                bases = {canonical_base(pkg["instId"]) for pkg in pkgs}
                version["_pauses"].update({k: v for k, v in pauses.items() if k.partition(":")[0] in bases})
            usage_tracker.setdefault("direction_blocks", {}).update(blocked)
        adjusted, audit = reprice_plan(plan, pkgs, specs, half=version["_simulation"] == "half",
                                       min_rr=risk["min_rr"])
        usage_tracker.setdefault("quotes", {}).update(audit)
        return adjusted

    def _confirm(plan, pkgs):
        if version.get("_simulation") != "confirm":
            return plan
        from astra_backend.shadow_rules import confirm_pullbacks

        adjusted, votes = confirm_pullbacks(plan, pkgs, version["_watches"], now_ms=now_ms,
                                           min_rr=risk["min_rr"], quotes=usage_tracker.get("quotes", {}))
        usage_tracker.setdefault("confirmation", {}).update(votes)
        return adjusted

    def _call_ai(user_obj: Dict[str, Any]) -> Dict[str, Any]:
        usage_tracker.pop("last_call", None)
        usage_tracker.pop("last_error", None)
        try:
            plan = _model_decisions(
                [{"role": "system", "content": sys_prompt}, {"role": "user", "content": json.dumps(user_obj, ensure_ascii=False)}],
                runtime,
                warehouse,
                schema_version=PORTFOLIO_V2_SCHEMA_VERSION,
                cache_meta={"shadow": True, "version_id": version.get("id")},
                # Simulated primary and quote variant must each infer and settle their own call.
                cache_policy="no_write" if version.get("_simulation") else "reuse",
                response_format={
                    "type": "json_schema",
                    "json_schema": {
                        "name": "portfolio_plan_v2",
                        "strict": False,
                        "schema": build_portfolio_v2_json_schema(
                            [str(p.get("instId") or "") for p in packages if isinstance(p, dict) and p.get("instId")]
                        ),
                    },
                },
                llm_call_fn=llm_call_fn,
                usage_tracker=usage_tracker,
                reserve_cost=reserve_cost,
                max_total_tokens=max_total_tokens,
                max_cost_usd=max_cost_usd,
            )
            last_call = usage_tracker.get("last_call") or {}
            if last_call.get("truncated"):
                usage_tracker["last_error"] = "truncated"
                last_call["source"] = "fail_closed_error"
                return {}
            return plan
        except Exception as exc:
            _logger.warning("[ShadowAI] decision call failed closed: %s", type(exc).__name__)
            pending = usage_tracker.pop("pending_estimate", None)
            if pending is not None:
                total = Decimal(str(usage_tracker.get("estimated_cost_usd_str") or usage_tracker.get("estimated_cost_usd") or 0)) + Decimal(pending)
                usage_tracker.update(estimated_cost_usd_str=format(total, "f"), estimated_cost_usd=float(total))
                usage_tracker["unconfirmed_calls"] = usage_tracker.get("unconfirmed_calls", 0) + 1
                usage_tracker["last_error"] = "timeout" if isinstance(exc, TimeoutError) else "model_error"
            elif not usage_tracker.get("budget_halted"):
                usage_tracker["last_error"] = "model_error"
            if "last_call" not in usage_tracker:
                usage_tracker["last_call"] = {
                    "source": "budget_halted" if usage_tracker.get("budget_halted") else "fail_closed_error",
                    "cache_hit": False,
                    "latency_ms": 0,
                    "truncated": False,
                }
            return {}

    min_lev = max(1, int(risk.get("min_leverage") or 1))
    max_lev = max(min_lev, int(risk["leverage"]))
    raw_resp = _call_ai({"canonical_snapshot": snap, "risk_budget": risk})
    if (usage_tracker.get("last_call") or {}).get("source") in {"budget_halted", "fail_closed_error"}:
        _emit_ai_shadow_events(signals=[], live=live, packages=packages, now_ms=now_ms,
                               usage_tracker=usage_tracker, intervention_sink=intervention_sink)
        return [], {}, None
    norm_plan, _ = validate_and_normalize_portfolio_plan_v2(
        _quote(raw_resp, packages),
        packages=packages,
        active_inst_ids={str(p.get("instId") or "") for p in live.values() if p.get("instId")},
        usdt_available=adapter.equity,
        min_leverage=min_lev,
        max_leverage=max_lev,
        strict_v2=False,
        risk_values={"ASTRA_CONFIDENCE_TIER_SIZING_ENABLED": 0, **(version.get("risk_snapshot") or {})},
    )
    norm_plan = _confirm(norm_plan, packages)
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
    _emit_ai_shadow_events(
        signals=signals,
        live=live,
        packages=packages,
        now_ms=now_ms,
        usage_tracker=usage_tracker,
        intervention_sink=intervention_sink,
    )
    management = {item["instId"]: item for item in norm_plan.get("position_management") or []
                  if isinstance(item, dict) and item.get("instId")}
    for iid in {str(p.get("instId") or "") for p in packages if p.get("instId")}:
        mgmt_act = (trace_holder.get("management_actions") or {}).get(iid)
        ent_act = (trace_holder.get("actions") or {}).get(iid) or "WAIT"
        managing = mgmt_act and mgmt_act != "HOLD"
        if not managing and iid not in (raw_resp.get("decisions") or {}):
            continue
        proposed = (raw_resp.get("decisions") or {}).get(iid)
        if not managing and (not isinstance(proposed, dict) or not proposed.get("action")):
            continue
        shadow_actions[iid] = mgmt_act if managing else ent_act
        decision = management.get(iid, {}) if managing else (norm_plan.get("decisions") or {}).get(iid) or {}
        if decision_reasons is not None:
            decision_reasons[iid] = decision_summary(decision)
    for signal in signals:
        if not signal.get("reason") and decision_reasons is not None:
            signal["reason"] = decision_reasons.get(signal.get("symbol"), "")

    def _stage5_reeval(closed_watches: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        watched_ids = {str(w.get("instId") or w.get("symbol") or "") for w in closed_watches}
        watched_ids.discard("")
        if not watched_ids:
            return []
        sub_pkgs = [p for p in packages if str(p.get("instId") or "") in watched_ids]
        live_now = {p["base"]: p for p in adapter.positions()}
        lp_fn = getattr(adapter, "list_protective_orders", None)
        cur_legs = lp_fn() if callable(lp_fn) else []
        cur_stops = {(leg["base"], leg["pos_side"]): leg["sl_trigger_px"] for leg in cur_legs if leg.get("state") == "live" and leg.get("sl_trigger_px")}
        sub_snap = build_canonical_market_snapshot(
            account_key=account, venue=venue, environment="shadow", as_of_ms=now_ms,
            packages=sub_pkgs, active_positions=_enrich_positions_for_v2(live_now, owned, pkg_by_inst, cur_stops),
            pending_orders=_list_open_orders(adapter), usdt_available=adapter.equity,
            strategy_version_id=version.get("id"), trigger_type="stage5_post_close_reeval",
        )
        r2 = _call_ai({"stage": "stage5_post_close_reeval", "watched_closes": closed_watches, "canonical_snapshot": sub_snap, "risk_budget": risk})
        n2, _ = validate_and_normalize_portfolio_plan_v2(
            _quote(r2, sub_pkgs, reevaluate=True), packages=sub_pkgs, active_inst_ids=set(), usdt_available=adapter.equity,
            min_leverage=min_lev, max_leverage=max_lev, strict_v2=False,
            risk_values={"ASTRA_CONFIDENCE_TIER_SIZING_ENABLED": 0, **(version.get("risk_snapshot") or {})},
        )
        n2 = _confirm(n2, sub_pkgs)
        reentries = build_orders_from_v2_plan(
            plan=n2, packages=sub_pkgs, adapter=adapter, live=live_now, owned=owned,
            risk=risk, risk_ratio=risk_ratio, cadence_ms=cadence_ms, timestamp_ms=now_ms,
            instrument_specs=specs, decisions_counter=Counter(), only_symbols=watched_ids, allow_management=False,
        )

        for signal in reentries:
            symbol = signal.get("symbol")
            signal["reason"] = decision_summary((n2.get("decisions") or {}).get(symbol) or {})
            if symbol and decision_reasons is not None:
                decision_reasons[symbol] = signal["reason"]
        return reentries

    return signals, shadow_actions, _stage5_reeval
