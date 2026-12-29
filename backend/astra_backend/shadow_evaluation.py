"""Shadow-mode per-cycle decision evaluation across v3, quant, hybrid, legacy, and v2 strategies."""
from __future__ import annotations

from collections import Counter
import json
import logging
from typing import Any, Callable, Dict, List, Optional

from astra_backend.exchanges.base import canonical_base
from astra_backend.replay.planner import build_management_signals
from astra_backend.sandbox.adapter import SandboxExchangeAdapter
from astra_backend.sandbox.data_warehouse import MarketReplayWarehouse
from astra_backend.strategy_replay import (
    _enrich_positions_for_v2,
    _list_open_orders,
    _model_decisions,
    _spec_values,
    build_orders_from_v2_plan,
)

_logger = logging.getLogger(__name__)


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
    resolve_model_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    intervention_sink: Optional[List[Dict[str, Any]]] = None,
) -> tuple[List[Dict[str, Any]], Dict[str, str], Optional[Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]]]:
    """Evaluate one shadow cycle using quant, hybrid, legacy llm, or llm_portfolio_v2."""
    if resolve_model_fn is None:
        from astra_backend.strategy_workbench import resolve_strategy_model as resolve_model_fn
    from astra_backend.brain.portfolio_v2 import (
        PORTFOLIO_V2_SCHEMA_VERSION,
        build_portfolio_v2_json_schema,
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
        from astra_backend.brain.portfolio_allocator import allocate_portfolio_v3, build_reversal_bundle
        from astra_backend.brain.veto import (
            build_v3_veto_prompts,
            extract_v3_custom_instruction,
            parse_v3_veto_response,
        )
        from scripts.factors.strategy_rules import evaluate_rule_pool_bundle

        list_prot = getattr(adapter, "list_protective_orders", None)
        prot_legs = list_prot() if callable(list_prot) else []
        stops = {
            (leg["base"], leg["pos_side"]): leg["sl_trigger_px"]
            for leg in prot_legs
            if leg.get("state") == "live" and leg.get("sl_trigger_px")
        }
        risk = {**risk, "risk_ratio": risk_ratio}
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
        veto_mode = str(version.get("veto_mode") or "llm_veto").strip().lower()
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
            runtime = {"model": f"shadow-{mode}"} if llm_call_fn is not None else resolve_model_fn(version)
            sides = {str(p.get("instId")): live[p["name"]]["side"] for p in packages if p.get("name") in live}
            v_sys, v_usr = build_v3_veto_prompts(
                bundle.candidates,
                bundle.reevals,
                packages,
                sides,
                getattr(bundle, "btc_ret_14d_pct", None),
                str(now_ms),
                custom_instruction=extract_v3_custom_instruction(version),
            )
            usage_tracker.pop("last_call", None)
            llm_failed = False
            try:
                raw_v = _model_decisions(
                    [{"role": "system", "content": v_sys}, {"role": "user", "content": v_usr}],
                    runtime,
                    warehouse,
                    schema_version=mode,
                    cache_meta={"shadow": True},
                    llm_call_fn=llm_call_fn,
                    usage_tracker=usage_tracker,
                    max_total_tokens=max_total_tokens,
                    max_cost_usd=max_cost_usd,
                )
            except Exception as exc:
                _logger.warning("Shadow V3 LLM review failed (fail-closed): %s", exc)
                raw_v = {}
                llm_failed = True
            last_meta = usage_tracker.pop("last_call", None) or {}
            win_src = str(last_meta.get("source") or ("budget_halted" if usage_tracker.get("budget_halted") else ("fail_closed_error" if llm_failed else "llm_live")))
            if last_meta.get("truncated"):
                raw_v = {}
            if llm_failed or not isinstance(raw_v, dict) or not raw_v:
                win_src = "budget_halted" if usage_tracker.get("budget_halted") else "fail_closed_error"
            sanitized = parse_v3_veto_response(
                raw_v if isinstance(raw_v, dict) else {},
                bundle.candidates,
                open_positions=bundle.reevals,
                fail_closed=True,
            )
            veto_reviews = dict(sanitized.get("veto_reviews") or {})
            position_reviews = dict(sanitized.get("position_reviews") or {})
            macro_assessment = str(sanitized.get("macro_assessment") or "")
            if isinstance(intervention_sink, list):
                if win_src in {"fail_closed_error", "budget_halted"}:
                    intervention_sink.append({"kind": win_src})
                else:
                    for cand in bundle.candidates or ():
                        iid = str(getattr(cand, "inst_id", "") or "")
                        cid = str(getattr(cand, "candidate_id", "") or "")
                        rev = veto_reviews.get(cid) or veto_reviews.get(iid) or {}
                        if rev.get("decision_source") == "fail_closed_error":
                            intervention_sink.append({"kind": "fail_closed_error"})
                            continue
                        v_tag = str(rev.get("verdict") or "").upper()
                        if v_tag in {"VETO", "REDUCE"}:
                            intervention_sink.append({
                                "kind": "veto" if v_tag == "VETO" else "reduce_half",
                                "inst_id": iid,
                                "side": "long" if str(getattr(cand, "direction", "LONG")).upper() in {"LONG", "BUY_LONG"} else "short",
                                "playbook": str(getattr(cand, "playbook", "unspecified")),
                                "entry_price": float(getattr(cand, "entry_price", 0.0) or 0.0),
                                "sl_price": float(getattr(cand, "invalidation_price", 0.0) or 0.0),
                                "tp_price": float(getattr(cand, "target_price", 0.0) or 0.0),
                                "hold_horizon_hours": float(getattr(cand, "hold_horizon_hours", 72.0) or 72.0),
                                "reason": str(rev.get("summary_reason") or ""),
                                "decision_source": win_src,
                            })
                    for iid, prev in position_reviews.items():
                        if any(r.inst_id == iid and r.recommended_action in {"CLOSE_THESIS_INVALIDATED", "REVERSE_AFTER_CLOSE"}
                               for r in bundle.reevals):
                            continue
                        p_tag = str(prev.get("verdict") or "").upper()
                        if p_tag in {"CLOSE_THESIS_INVALIDATED", "REDUCE_PARTIAL"}:
                            base_p = canonical_base(iid)
                            pos = live.get(base_p) or {}
                            if pos:
                                cur_px = float(pos.get("mark_price") or pos.get("entry_price") or 0.0)
                                p_side = str(pos.get("side") or "long").lower()
                                reduce_frac = float(prev.get("reduce_pct") or 0.5) if p_tag == "REDUCE_PARTIAL" else 1.0
                                qty = abs(float(pos.get("amount") or 0.0)) * float(pos.get("ct_val") or 1.0)
                                intervention_sink.append({
                                    "kind": "early_exit",
                                    "inst_id": iid,
                                    "side": p_side,
                                    "playbook": str(pos.get("playbook") or "position_review"),
                                    "entry_price": cur_px,
                                    "sl_price": float(stops.get((base_p, p_side)) or pos.get("initial_sl_px") or 0.0),
                                    "tp_price": float(pos.get("take_profit_price") or 0.0),
                                    "notional_usdt": qty * cur_px * max(0.1, min(1.0, reduce_frac)),
                                    "reason": str(prev.get("reason") or ""),
                                    "decision_source": win_src,
                                })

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
        signals = build_management_signals(
            plan=allocated, packages=packages, live=live, timestamp_ms=now_ms, stops=stops,
            prot_legs=prot_legs, counts=Counter(), mgmt_actions={},
            risk_values={**(version.get("risk_snapshot") or {}), **(version.get("risk_overrides") or {})},
        )
        for signal in signals:
            shadow_actions[signal["symbol"]] = signal["action"]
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
            cur_stops = {(leg["base"], leg["pos_side"]): leg["sl_trigger_px"] for leg in cur_legs if leg.get("state") == "live" and leg.get("sl_trigger_px")}
            sub_bundle = build_reversal_bundle(
                sub_pkgs, packages,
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
            sub_veto: Optional[Dict[str, Dict[str, Any]]] = None
            if mode == "candidate_portfolio_v3" and veto_mode != "deterministic" and sub_bundle.candidates:
                runtime_sub = {"model": f"shadow-{mode}"} if llm_call_fn is not None else resolve_model_fn(version)
                s_sys, s_usr = build_v3_veto_prompts(
                    sub_bundle.candidates,
                    [],
                    sub_pkgs,
                    {r.inst_id: r.pos_side for r in sub_bundle.reevals},
                    getattr(sub_bundle, "btc_ret_14d_pct", None),
                    str(now_ms),
                    custom_instruction=extract_v3_custom_instruction(version),
                )
                r2 = _model_decisions(
                    [{"role": "system", "content": s_sys}, {"role": "user", "content": s_usr}],
                    runtime_sub, warehouse, schema_version=mode,
                    cache_meta={"shadow": True, "stage5": True, "version_id": version.get("id")},
                    llm_call_fn=llm_call_fn, usage_tracker=usage_tracker,
                    max_total_tokens=max_total_tokens, max_cost_usd=max_cost_usd,
                )
                sub_veto = dict(parse_v3_veto_response(r2 if isinstance(r2, dict) else {}, sub_bundle.candidates, fail_closed=True).get("veto_reviews") or {})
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
        from astra_backend.brain.veto import build_veto_prompts, merge_veto_results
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
            runtime = {"model": "shadow-hybrid"} if llm_call_fn is not None else resolve_model_fn(version)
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
        else resolve_model_fn(version)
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

    def _call_v2(user_obj: Dict[str, Any]) -> Dict[str, Any]:
        return _model_decisions(
            [{"role": "system", "content": sys_prompt}, {"role": "user", "content": json.dumps(user_obj, ensure_ascii=False)}],
            runtime,
            warehouse,
            schema_version=PORTFOLIO_V2_SCHEMA_VERSION,
            cache_meta={"shadow": True, "version_id": version.get("id")},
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
        cur_stops = {(leg["base"], leg["pos_side"]): leg["sl_trigger_px"] for leg in cur_legs if leg.get("state") == "live" and leg.get("sl_trigger_px")}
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
