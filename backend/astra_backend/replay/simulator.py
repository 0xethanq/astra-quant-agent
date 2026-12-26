"""Single-version strategy arm replay loop orchestrator."""
from __future__ import annotations

from collections import Counter
import json
import logging
from typing import Any, Callable, Optional

from astra_backend.exchanges.base import canonical_base
from astra_backend.replay._shared import replay_attr
from astra_backend.replay.loader import (
    BAR_MS,
    ReplayRequest,
    _enrich_positions_for_v2,
    _list_open_orders,
    _load_replay_instrument_specs,
    _model_decisions,
    _ms,
)
from astra_backend.replay.metrics import build_playbook_breakdown, payoff_ratio, rolling_validation
from astra_backend.replay.planner import (
    allocate_legacy_bar_orders,
    build_bar_packages,
    build_orders_from_v2_plan,
    evaluate_post_close_reeval,
)
from astra_backend.sandbox.cost_model import ExecutionCostModel
from astra_backend.sandbox.replay import PointInTimeReplayEngine
from scripts.backtest.robustness import compute_arm_robustness
from scripts.factors.dual_engine import TREND_GUARD_V1
from scripts.factors.range_repricing import range_pending_reason

_logger = logging.getLogger(__name__)


def _run_version(
    version: dict,
    request: ReplayRequest,
    *,
    data: Any,
    warehouse: Any,
    runtime: Any,
    risk: dict,
    progress: Any,
    llm_call_fn: Optional[Callable[..., Any]] = None,
    instrument_specs: Optional[dict[str, dict]] = None,
    oi_history: Optional[dict[str, list[dict]]] = None,
    news_event_venue: str = "",
    cost_model: Optional[ExecutionCostModel] = None,
    sub_bars_1m: Optional[dict[str, list[list[Any]]]] = None,
) -> dict:
    from astra_backend.brain.portfolio_v2 import (
        PORTFOLIO_PLAN_V2_JSON_SCHEMA,
        PORTFOLIO_V2_SCHEMA_VERSION,
        build_v2_system_addendum,
        validate_and_normalize_portfolio_plan_v2,
    )
    from scripts.brain.snapshot_builder import build_canonical_market_snapshot
    from scripts.news.events import NewsEventStore, assets_for_instruments

    mode = version["mode"]
    is_v3 = mode in {"candidate_portfolio_v3", "quant_pure"}
    is_v2 = mode == "llm_portfolio_v2" or version.get("schema_version") == PORTFOLIO_V2_SCHEMA_VERSION
    funnel_totals: Counter[str] = Counter()
    playbook_stats: Counter[str] = Counter()
    latest_funnel: list[dict[str, Any]] = []
    eff_risk_ratio = float(risk.get("risk_ratio") or request.risk_ratio)
    effective_risk_values = {
        "ASTRA_CONFIDENCE_TIER_SIZING_ENABLED": 0,
        **(version.get("risk_snapshot") or {}),
        **(version.get("risk_overrides") or {}),
    }
    news_store = NewsEventStore() if is_v2 and news_event_venue else None
    minutes, four_hours, marks, funding = data
    specs = (
        instrument_specs
        if instrument_specs is not None
        else replay_attr("_load_replay_instrument_specs", _load_replay_instrument_specs)(list(minutes))
    )
    oi_data = oi_history or {}
    engine = PointInTimeReplayEngine(
        initial_balance=request.initial_equity,
        instrument_specs=specs or None,
        margin_mode="cross",
        cost_model=cost_model,
    )
    cadence_ms = version["cadence_minutes"] * 60_000
    decisions: Counter[str] = Counter()
    entry_policy = version.get("entry_policy", "original")
    if entry_policy == TREND_GUARD_V1:
        decisions["entry_guard_blocked"] = 0
    owned: dict[str, dict] = {}
    decision_trace: list[dict[str, Any]] = []
    usage_tracker: dict[str, Any] = {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "estimated_cost_usd": 0.0,
        "cache_hits": 0,
        "cache_misses": 0,
        "cached_tokens_saved": 0,
        "budget_halted": False,
    }
    step_count = 0
    prompt = ""
    if mode in ("llm", "llm_portfolio_v2") or is_v2:
        from scripts.ai_brain_trader import get_effective_system_prompt

        prompt = get_effective_system_prompt(
            profile=version.get("prompt_snapshot"),
            override_text=version.get("prompt_override") or "",
        )
        if is_v2:
            prompt = f"{prompt}{build_v2_system_addendum()}"

    def _build_bar_packages(adapter: Any, timestamp: int, as_of: int) -> list[dict[str, Any]]:
        return build_bar_packages(
            adapter=adapter, timestamp=timestamp, as_of=as_of, start_day=request.start,
            minutes=minutes, four_hours=four_hours, oi_data=oi_data, is_v2=is_v2, is_v3=is_v3,
        )

    def decide(system: str, user: str, *, schema_ver: str = "legacy") -> dict:
        decisions["model_batches"] += 1
        resp_fmt = (
            {
                "type": "json_schema",
                "json_schema": {"name": "portfolio_plan_v2", "strict": False, "schema": PORTFOLIO_PLAN_V2_JSON_SCHEMA},
            }
            if schema_ver == PORTFOLIO_V2_SCHEMA_VERSION
            else {"type": "json_object"}
        )
        cache_meta = {
            "mode": mode,
            "entry_policy": entry_policy,
            "exit_policy": version.get("exit_policy"),
            "counter_4h_policy": version.get("counter_4h_policy"),
            "version_id": version.get("id"),
        }
        try:
            fn_model = replay_attr("_model_decisions", _model_decisions)
            return fn_model(
                [{"role": "system", "content": system}, {"role": "user", "content": user}],
                runtime or {"model": f"replay-{mode}"},
                warehouse,
                schema_version=schema_ver,
                cache_meta=cache_meta,
                response_format=resp_fmt,
                llm_call_fn=llm_call_fn,
                usage_tracker=usage_tracker,
                max_total_tokens=request.max_total_tokens,
                max_cost_usd=request.max_cost_usd,
            )
        except Exception as exc:
            _logger.warning("Replay decision model call failed (%s): %s", mode, exc)
            decisions["model_failures"] += 1
            return {}

    def step(adapter: Any, timestamp: int) -> list[dict[str, Any]]:
        nonlocal step_count
        step_count += 1
        if step_count % 24 == 0:
            progress(step_count)
        as_of = timestamp + BAR_MS
        live = {p["base"]: p for p in adapter.positions()}
        if is_v2 or is_v3:
            row_idx = (timestamp - _ms(request.start)) // BAR_MS
            for order in _list_open_orders(adapter):
                base, symbol = order.get("base"), order.get("instId")
                entry_plan = owned.get(base, {})
                setup = entry_plan.get("range_setup_15m")
                if setup and range_pending_reason(
                    setup, minutes.get(symbol, ())[row_idx:row_idx + 1],
                    target=entry_plan["range_target"], as_of_ms=as_of,
                ):
                    adapter.cancel_order(symbol, order_id=order["order_id"])
                    decisions["range_pending_cancelled"] += 1
            # Evaluate scenario exits (range target / 15m invalidation / range time stop) on open positions
            from scripts.trader.scenario_exit import scenario_exit_reason

            for base, position in list(live.items()):
                entry_plan = owned.get(base) or {}
                scen = entry_plan.get("scenario_exit")
                if not isinstance(scen, dict):
                    continue
                symbol = str(position.get("instId") or f"{base}-USDT-SWAP")
                is_long = str(position.get("side") or "long").lower() == "long"
                entry_px = float(position.get("entry_price") or 0.0)
                mark_px = float(position.get("mark_price") or entry_px)
                fav_move = (mark_px - entry_px) if is_long else (entry_px - mark_px)
                tr_proxy = {
                    "scenario_exit": scen,
                    "entryTs": float(position.get("opened_ts_ms") or timestamp) / 1000.0,
                    "entryPx": entry_px,
                    "initialStopPx": float(position.get("initial_sl_px") or 0.0),
                    "takeProfitPx": float(entry_plan.get("range_target") or 0.0),
                }
                bars_slice = minutes.get(symbol, ())[max(0, row_idx - 2) : row_idx + 1]
                scen_reason = scenario_exit_reason(
                    tr_proxy, bars_slice, is_long=is_long, now_ms=as_of, mark=mark_px, favorable_move=fav_move
                )
                if scen_reason:
                    close_fn = getattr(adapter, "fast_close_position", None)
                    if callable(close_fn):
                        close_fn(symbol, pos_side=position["side"], exit_reason=f"SCENARIO_EXIT:{scen_reason}")
                        live.pop(base, None)
                        decisions["scenario_exits"] = int(decisions.get("scenario_exits") or 0) + 1
        if version.get("exit_policy") == "chandelier":
            from astra_backend.execution.exit_kernel import evaluate_chandelier_4h_step

            list_prot_fn = getattr(adapter, "list_protective_orders", None)
            prot_map: dict[tuple[str, str], float] = {}
            if callable(list_prot_fn):
                for leg in list_prot_fn():
                    if leg.get("state") == "live" and leg.get("sl_trigger_px"):
                        prot_map[(leg["base"], leg["pos_side"])] = float(leg["sl_trigger_px"])
            for base, position in live.items():
                if base not in owned or "distance" not in owned[base] or owned[base]["distance"] <= 0:
                    continue
                plan = owned[base]
                price = float(position["mark_price"])
                is_long = position["side"] == "long"
                cur_candle = getattr(adapter, "_current_candles", {}).get(base) or {}
                extreme_px = float(cur_candle.get("high" if is_long else "low") or price)
                atr_4h_est = float(plan.get("atr_4h") or (float(plan["distance"]) / max(0.5, float(plan.get("trail_mult") or 3.0))))
                trail_mult = float(plan.get("trail_mult") or 3.0)
                old_sl = float(prot_map.get((base, position["side"])) or position.get("initial_sl_px") or 0.0)
                spec_d = (getattr(adapter, "_instrument_specs", None) or {}).get(base)
                tick_sz = float((spec_d or {}).get("tickSz") or (spec_d or {}).get("tick_size") or 0.0) if isinstance(spec_d, dict) else 0.0
                ch_step = evaluate_chandelier_4h_step(
                    is_long=is_long,
                    cur_px=price,
                    watermark_px=float(plan.get("watermark") or price),
                    old_sl_px=old_sl,
                    atr_4h=atr_4h_est,
                    trail_mult=trail_mult,
                    min_step_atr_frac=0.05,
                    tick_size=tick_sz,
                    prec=8,
                    intrabar_extreme_px=extreme_px,
                )
                plan["watermark"] = ch_step.new_watermark
                if ch_step.sl_tightened:
                    adapter.tighten_stop(base, position["side"], ch_step.new_sl)
        if as_of % cadence_ms:
            return []

        packages = _build_bar_packages(adapter, timestamp, as_of)
        row_idx = (timestamp - _ms(request.start)) // BAR_MS
        trace_row: dict[str, Any] = {
            "ts_ms": timestamp,
            "as_of": as_of,
            "equity": round(adapter.equity, 2),
            "positions_count": len(live),
            "open_orders_count": len(_list_open_orders(adapter)),
            "management_actions": {},
            "actions": {},
        }

        if is_v3:
            from astra_backend.playbook_registry import effective_playbook_policy
            from astra_backend.brain.portfolio_allocator import allocate_portfolio_v3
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
            pkg_by_inst = {p["instId"]: p for p in packages}
            enriched_positions = replay_attr("_enrich_positions_for_v2", _enrich_positions_for_v2)(
                live, owned, pkg_by_inst, stops,
            )
            cost_bps_by_symbol = (
                cost_model.round_trip_cost_bps_by_symbol()
                if cost_model is not None and hasattr(cost_model, "round_trip_cost_bps_by_symbol")
                else None
            ) or None
            playbook_policy = effective_playbook_policy(version, allow_dynamic_scorecards=False)
            bundle = evaluate_rule_pool_bundle(
                packages,
                rules=version.get("rules"),
                min_net_rr=max(0.5, float(risk.get("min_rr") or 1.6)),
                max_gross_rr=max(0.5, float(risk.get("max_rr") or 2.8)) or 2.8,
                entry_policy=entry_policy,
                as_of_ms=as_of,
                include_range_repricing=bool(version.get("include_range_repricing")),
                allow_experimental=bool(version.get("allow_experimental_playbooks")),
                open_positions=enriched_positions,
                playbook_policy=playbook_policy,
                cost_bps_by_symbol=cost_bps_by_symbol,
            )
            events = news_store.current(
                as_of_ms=as_of, assets=assets_for_instruments(packages), venue=news_event_venue,
            ) if news_store is not None else []
            if events:
                decisions["news_context_windows"] += 1
                trace_row["news_event_refs"] = [event["evidence_ref"] for event in events]

            btc_pkg = pkg_by_inst.get(next((k for k in pkg_by_inst if k.startswith("BTC")), ""), {})
            btc_ret_14d = float((btc_pkg.get("features_4h") or {}).get("ret_14d_pct") or 0.0)
            veto_mode = str(version.get("veto_mode") or "llm").strip().lower()
            has_thesis_close = any(
                r.recommended_action in ("CLOSE_THESIS_INVALIDATED", "REVERSE_AFTER_CLOSE")
                for r in (bundle.reevals or ())
            )
            need_llm = (
                mode == "candidate_portfolio_v3"
                and veto_mode != "deterministic"
                and (len(bundle.candidates) > 0 or has_thesis_close)
            )
            veto_reviews: dict[str, dict[str, Any]] | None = None
            position_reviews: dict[str, dict[str, Any]] | None = None
            macro_assessment = ""
            if need_llm:
                sides = {p["instId"]: live[p["name"]]["side"] for p in packages if p["name"] in live}
                v_sys, v_usr = build_v3_veto_prompts(
                    bundle.candidates,
                    bundle.reevals,
                    packages,
                    sides,
                    btc_ret_14d,
                    str(as_of),
                    custom_instruction=extract_v3_custom_instruction(version),
                )
                if events:
                    v_usr = f"{v_usr}\n\n[Breaking News Context]: {json.dumps(events, ensure_ascii=False)[:1200]}"
                raw_v = decide(v_sys, v_usr, schema_ver=mode)
                sanitized = parse_v3_veto_response(
                    raw_v if isinstance(raw_v, dict) else {},
                    bundle.candidates,
                    fail_closed=not bool(raw_v),
                )
                veto_reviews = dict(sanitized.get("veto_reviews") or {})
                position_reviews = dict(sanitized.get("position_reviews") or {})
                macro_assessment = str(sanitized.get("macro_assessment") or "")
            elif mode == "candidate_portfolio_v3":
                decisions["zero_token_idle_windows"] += 1

            allocated = allocate_portfolio_v3(
                bundle=bundle,
                packages=packages,
                live_positions=enriched_positions,
                pending_orders=_list_open_orders(adapter),
                equity_usdt=adapter.equity,
                free_margin_usdt=getattr(adapter, "free_margin", None),
                risk=risk,
                playbook_policy=playbook_policy,
                veto_reviews=veto_reviews,
                position_reviews=position_reviews,
                strategy_mode=mode,
                instrument_specs=specs,
                stops_by_key=stops,
                cadence_ms=cadence_ms,
                timestamp_ms=timestamp,
                macro_assessment=macro_assessment,
            )
            m_v3 = allocated.get("metrics") or {}
            funnel_totals["generated"] += int(m_v3.get("generated_count") or 0)
            funnel_totals["active_candidates"] += int(m_v3.get("active_candidate_count") or 0)
            funnel_totals["shadow_candidates"] += int(m_v3.get("shadow_candidate_count") or 0)
            funnel_totals["selected"] += int(m_v3.get("selected_count") or 0)
            funnel_totals["rejected"] += int(m_v3.get("rejected_count") or 0)
            for f_row in allocated.get("funnel") or []:
                if f_row.get("selected"):
                    playbook_stats[f"selected:{f_row.get('playbook')}"] += 1
                else:
                    playbook_stats[f"rejected:{f_row.get('reject_code') or 'blocked'}"] += 1
            latest_funnel[:] = list((allocated.get("funnel") or [])[:30])

            orders: list[dict[str, Any]] = []
            for pm in allocated.get("position_management") or []:
                if str(pm.get("action") or "").upper() != "CLOSE_MARKET":
                    continue
                iid = str(pm.get("instId") or "")
                base = canonical_base(iid)
                live_pos = live.get(base) or {}
                if live_pos:
                    decisions["CLOSE_MARKET"] += 1
                    trace_row["management_actions"][iid] = "CLOSE_MARKET"
                    orders.append({
                        "symbol": iid,
                        "action": "CLOSE_MARKET",
                        "pos_side": live_pos.get("side"),
                        "reversal_watch": bool(pm.get("reversal_watch")),
                        "exit_reason": str(pm.get("reason") or "THESIS_INVALIDATED")[:80],
                    })
            for ord_sig in allocated.get("orders") or []:
                iid = str(ord_sig.get("symbol") or "")
                base = canonical_base(iid)
                act = str(ord_sig.get("action") or "BUY_LONG")
                decisions[act] += 1
                trace_row["actions"][iid] = act
                atr_val = float(ord_sig.get("atr") or 0.0)
                dist = atr_val * float(ord_sig.get("trail_atr_mult") or 3.0)
                if dist > 0:
                    owned[base] = {"watermark": float(ord_sig.get("price") or 0.0), "distance": dist}
                pkg_s = pkg_by_inst.get(iid) or {}
                if ord_sig.get("playbook") == "wide_range_repricing" and pkg_s.get("range_setup_15m"):
                    owned.setdefault(base, {})
                    owned[base]["range_setup_15m"] = pkg_s.get("range_setup_15m")
                    owned[base]["range_target"] = float(ord_sig.get("take_profit_price") or 0.0)
                orders.append(ord_sig)
            for iid, d_row in (allocated.get("decisions") or {}).items():
                if iid not in trace_row["actions"]:
                    trace_row["actions"][iid] = str((d_row or {}).get("action") or "WAIT")
            decision_trace.append(trace_row)
            return orders

        if is_v2:
            list_prot = getattr(adapter, "list_protective_orders", None)
            prot_legs = list_prot() if callable(list_prot) else []
            stops = {
                (leg["base"], leg["pos_side"]): leg["sl_trigger_px"]
                for leg in prot_legs
                if leg.get("state") == "live" and leg.get("sl_trigger_px")
            }
            pkg_by_inst = {p["instId"]: p for p in packages}
            enriched_positions = replay_attr("_enrich_positions_for_v2", _enrich_positions_for_v2)(
                live, owned, pkg_by_inst, stops,
            )
            events = news_store.current(
                as_of_ms=as_of, assets=assets_for_instruments(packages), venue=news_event_venue,
            ) if news_store is not None else []
            if events:
                decisions["news_context_windows"] += 1
                trace_row["news_event_refs"] = [event["evidence_ref"] for event in events]
            snap = build_canonical_market_snapshot(
                venue="sandbox",
                environment="replay",
                as_of_ms=as_of,
                packages=packages,
                active_positions=enriched_positions,
                pending_orders=_list_open_orders(adapter),
                usdt_available=adapter.equity,
                strategy_version_id=version.get("id"),
                trigger_type="replay_cadence",
                news_events=events,
            )
            raw_resp = decide(prompt, json.dumps({"canonical_snapshot": snap, "risk_budget": risk}, ensure_ascii=False),
                              schema_ver=PORTFOLIO_V2_SCHEMA_VERSION)
            if not raw_resp:
                decision_trace.append(trace_row)
                return []
            active_insts = {str(pos.get("instId") or "") for pos in live.values() if pos.get("instId")}
            norm_plan, _ = validate_and_normalize_portfolio_plan_v2(
                raw_resp,
                packages=packages,
                active_inst_ids=active_insts,
                usdt_available=adapter.equity,
                min_leverage=2,
                max_leverage=max(2, int(risk["leverage"])),
                min_net_rr=risk["min_rr"],
                strict_v2=False,
                risk_values=effective_risk_values,
            )
            orders = replay_attr("build_orders_from_v2_plan", build_orders_from_v2_plan)(
                plan=norm_plan,
                packages=packages,
                adapter=adapter,
                live=live,
                owned=owned,
                risk=risk,
                risk_ratio=eff_risk_ratio,
                cadence_ms=cadence_ms,
                timestamp_ms=timestamp,
                instrument_specs=specs,
                decisions_counter=decisions,
                trace_entry=trace_row,
                allow_management=True,
            )
            decision_trace.append(trace_row)
            return orders

        return allocate_legacy_bar_orders(
            mode=mode, version=version, packages=packages, adapter=adapter,
            live=live, owned=owned, minutes=minutes, row_idx=row_idx, as_of=as_of,
            entry_policy=entry_policy, prompt=prompt, risk=risk, eff_risk_ratio=eff_risk_ratio,
            specs=specs, decisions=decisions, trace_row=trace_row, decide=decide,
            decision_trace=decision_trace,
        )

    def post_close_reeval(adapter: Any, timestamp: int, closed_watches: list[dict]) -> list[dict[str, Any]]:
        return evaluate_post_close_reeval(
            adapter=adapter, timestamp=timestamp, closed_watches=closed_watches,
            is_v2=is_v2, is_v3=is_v3, version=version, mode=mode,
            entry_policy=entry_policy, prompt=prompt, risk=risk,
            eff_risk_ratio=eff_risk_ratio, effective_risk_values=effective_risk_values,
            specs=specs, owned=owned, cadence_ms=cadence_ms, decisions=decisions,
            build_packages_fn=_build_bar_packages, decide=decide,
        )

    report = engine.run_replay(
        minutes,
        step,
        mark_candles=marks,
        funding_by_symbol=funding,
        sub_bars_1m=sub_bars_1m or None,
        post_close_reeval_fn=post_close_reeval if (is_v2 or is_v3) else None,
    ).to_dict()
    if decisions["model_batches"] and decisions["model_batches"] == decisions["model_failures"] and not usage_tracker.get("budget_halted"):
        raise ValueError("Every model decision window failed. Check model availability before rerunning.")
    full_trades = list(report["trades"])
    full_curve = list(report["equity_curve"])
    robust_pack = compute_arm_robustness(
        trades=full_trades,
        equity_curve=full_curve,
        initial_equity=float(request.initial_equity),
        max_drawdown_pct=float(report.get("max_drawdown_pct") or 0.0),
        n_trials=max(1, len(request.version_ids)),
        periods_per_year=365.0 * 24.0 * 4.0,
    )
    curve = report["equity_curve"]
    report["equity_curve"] = curve[:-1:max(1, len(curve) // 250)] + curve[-1:]
    report["fees_usdt"] = round(sum(float(row["fee"]) + float(row["entry_fee"]) for row in full_trades), 6)
    playbook_breakdown = build_playbook_breakdown(full_trades)

    report["payoff_ratio"] = payoff_ratio(full_trades)
    report["trades"] = full_trades[-100:]
    return {
        "version_id": version["id"],
        "name": version["name"],
        "mode": mode,
        "schema_version": mode if is_v3 else (PORTFOLIO_V2_SCHEMA_VERSION if is_v2 else "legacy"),
        "metrics": report,
        "rolling_validation": rolling_validation(full_curve),
        "robustness": robust_pack["robustness"],
        "breakdown": robust_pack["breakdown"],
        "funnel_summary": {
            "totals": dict(funnel_totals),
            "playbook_counts": dict(playbook_stats),
            "latest_funnel": latest_funnel,
        },
        "playbook_breakdown": playbook_breakdown,
        "model": (runtime or {}).get("model"),
        "decisions": dict(decisions),
        "token_usage": usage_tracker,
        "news_events_enabled": news_store is not None,
        "decision_trace": decision_trace[-200:],
    }
