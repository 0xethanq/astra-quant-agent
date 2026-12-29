"""Single-version strategy arm replay loop orchestrator."""
from __future__ import annotations

from collections import Counter
import json
import logging
from typing import Any, Callable, Optional

from astra_backend.exchanges.base import canonical_base
from astra_backend.replay._shared import replay_attr
from astra_backend.replay.anonymizer import AnonymizationContext, classify_cutoff_exposure
from astra_backend.replay.council_replay import resolve_replay_council_config, run_v3_council_replay_decision
from astra_backend.replay.loader import (
    BAR_MS,
    ReplayRequest,
    _enrich_positions_for_v2,
    _list_open_orders,
    _load_replay_instrument_specs,
    _model_decisions,
    _ms,
)
from astra_backend.replay.metrics import (
    build_playbook_breakdown,
    build_playbook_robustness,
    build_trade_breakdowns,
    inference_counts,
    payoff_ratio,
    record_verdicts,
    rolling_validation,
)
from astra_backend.replay.planner import (
    allocate_legacy_bar_orders,
    build_bar_packages,
    build_management_signals,
    build_orders_from_v2_plan,
    evaluate_post_close_reeval,
    price_breakout_maker,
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
    dry_run_count_only: bool = False,
    anonymization_mode: Optional[str] = None,
    trial_index: int = 0,
    ai_scope: str = "full",
    custom_v3_veto_fn: Optional[Callable[..., dict[str, Any]]] = None,
    keep_full_records: bool = False,
    job_budget: Optional[dict[str, Any]] = None,
) -> dict:
    from astra_backend.brain.portfolio_v2 import (
        PORTFOLIO_V2_SCHEMA_VERSION,
        build_portfolio_v2_json_schema,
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
        "provider_cached_tokens": 0,
        "estimated_cost_usd": 0.0,
        "estimated_cost_usd_str": "0.000000",
        "cache_hits": 0,
        "cache_misses": 0,
        "cached_tokens_saved": 0,
        "usage_reported_calls": 0,
        "usage_estimated_calls": 0,
        "truncated_responses": 0,
        "pricing_known": True,
        "budget_halted": False,
    }
    ai_counts: Counter[str] = Counter()
    eff_anon = str(anonymization_mode or getattr(request, "anonymization_mode", "off") or "off")
    if eff_anon == "paired_audit":
        eff_anon = "off"
    anonymizer = (
        AnonymizationContext(
            list(minutes),
            start_ms=_ms(request.start),
            initial_prices={sym: float(rows[0][1]) for sym, rows in minutes.items() if rows},
        )
        if eff_anon == "masked_price_normalized"
        else None
    )
    council_requested = bool(
        version.get("council_enabled")
        or str(version.get("veto_mode") or "").strip().lower() == "council_veto"
    )
    council_cfg = (
        resolve_replay_council_config(version)
        if (is_v3 and not dry_run_count_only and custom_v3_veto_fn is None and str(version.get("veto_mode") or "").strip().lower() != "deterministic")
        else None
    )
    council_agreements: list[float] = []
    cost_bps_by_symbol = (
        cost_model.round_trip_cost_bps_by_symbol()
        if is_v3 and cost_model is not None and hasattr(cost_model, "round_trip_cost_bps_by_symbol")
        else None
    ) or None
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

    if job_budget is not None:
        usage_tracker["_job_budget"] = job_budget

    def decide(system: str, user: str, *, schema_ver: str = "legacy", inst_ids: Optional[list[str]] = None) -> dict:
        decisions["model_batches"] += 1
        resp_fmt = (
            {
                "type": "json_schema",
                "json_schema": {
                    "name": "portfolio_plan_v2",
                    "strict": False,
                    "schema": build_portfolio_v2_json_schema(inst_ids),
                },
            }
            if schema_ver == PORTFOLIO_V2_SCHEMA_VERSION
            else {"type": "json_object"}
        )
        cache_meta = {
            "mode": mode,
            "entry_policy": entry_policy,
            "exit_policy": version.get("exit_policy"),
            "counter_4h_policy": version.get("counter_4h_policy"),
        }
        usage_tracker.pop("last_call", None)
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
                max_llm_calls=request.max_llm_calls,
                cache_policy=request.cache_policy,
                anonymization_mode=eff_anon,
                trial_index=trial_index,
            )
        except Exception as exc:
            _logger.warning("Replay decision model call failed (%s): %s", mode, exc)
            decisions["model_failures"] += 1
            if "last_call" not in usage_tracker:
                usage_tracker["last_call"] = {
                    "source": "budget_halted" if usage_tracker.get("budget_halted") else "fail_closed_error",
                    "cache_hit": False,
                    "latency_ms": 0,
                    "truncated": False,
                }
            return {}

    def _invoke_v3_review(v_sys: str, v_usr: str, candidates: Any, reevals: Any, as_of_ms: int) -> tuple[dict[str, Any], Optional[dict[str, Any]]]:
        if anonymizer is not None:
            v_usr = anonymizer.anonymize_v3_user_prompt(v_usr, as_of_ms=as_of_ms)
        if council_cfg is not None:
            return run_v3_council_replay_decision(
                council_cfg=council_cfg,
                base_system=v_sys,
                user_payload=v_usr,
                candidates=candidates,
                reevals=reevals,
                fallback_runtime=runtime or {"model": f"replay-{mode}"},
                warehouse=warehouse,
                llm_call_fn=llm_call_fn,
                usage_tracker=usage_tracker,
                decisions_counter=decisions,
                max_total_tokens=request.max_total_tokens,
                max_cost_usd=request.max_cost_usd,
                max_llm_calls=request.max_llm_calls,
                cache_policy=request.cache_policy,
                anonymization_mode=eff_anon,
                trial_index=trial_index,
                de_anonymize_fn=anonymizer.de_anonymize_v3_response if anonymizer is not None else None,
            )
        raw_resp = decide(v_sys, v_usr, schema_ver=mode)
        if anonymizer is not None:
            raw_resp = anonymizer.de_anonymize_v3_response(raw_resp)
        return raw_resp, None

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
            veto_mode = str(version.get("veto_mode") or "llm").strip().lower()
            has_thesis_close = any(
                r.recommended_action in ("CLOSE_THESIS_INVALIDATED", "REVERSE_AFTER_CLOSE")
                for r in (bundle.reevals or ())
            )
            ai_counts["regular_windows"] += 1
            if ai_scope == "entry_only":
                window_eligible = len(bundle.candidates) > 0
            elif ai_scope == "exit_only":
                window_eligible = has_thesis_close
            else:
                window_eligible = len(bundle.candidates) > 0 or has_thesis_close
            if window_eligible:
                ai_counts["eligible_windows"] += 1
                ai_counts["eligible_candidates_total"] += len(bundle.candidates)
            need_llm = (
                not dry_run_count_only
                and mode == "candidate_portfolio_v3"
                and (veto_mode != "deterministic" or callable(custom_v3_veto_fn))
                and window_eligible
            )
            veto_reviews: dict[str, dict[str, Any]] | None = None
            position_reviews: dict[str, dict[str, Any]] | None = None
            macro_assessment = ""
            window_source = "deterministic"
            window_cache_hit = False
            window_latency_ms = 0
            window_failed = False
            if need_llm and callable(custom_v3_veto_fn):
                raw_v = custom_v3_veto_fn(candidates=bundle.candidates, reevals=bundle.reevals, as_of_ms=as_of)
                window_source = "placebo_random"
                sanitized = parse_v3_veto_response(
                    raw_v if isinstance(raw_v, dict) else {},
                    bundle.candidates,
                    open_positions=bundle.reevals,
                    fail_closed=False,
                )
                veto_reviews = dict(sanitized.get("veto_reviews") or {}) if ai_scope != "exit_only" else None
                position_reviews = dict(sanitized.get("position_reviews") or {}) if ai_scope != "entry_only" else None
                macro_assessment = str(sanitized.get("macro_assessment") or "placebo")
            elif need_llm:
                sides = {p["instId"]: live[p["name"]]["side"] for p in packages if p["name"] in live}
                v_sys, v_usr = build_v3_veto_prompts(
                    bundle.candidates,
                    bundle.reevals,
                    packages,
                    sides,
                    getattr(bundle, "btc_ret_14d_pct", None),
                    str(as_of),
                    custom_instruction=extract_v3_custom_instruction(version),
                )
                failures_before = decisions["model_failures"]
                raw_v, c_meta = _invoke_v3_review(v_sys, v_usr, bundle.candidates, bundle.reevals, as_of)
                if c_meta is not None:
                    if c_meta.get("seat_agreement_pct") is not None:
                        council_agreements.append(float(c_meta["seat_agreement_pct"]))
                    ai_counts["council_windows"] += 1
                    trace_row["council_seat_verdicts"] = c_meta.get("seat_verdicts") or {}
                    trace_row["council_seat_agreement_pct"] = c_meta.get("seat_agreement_pct")
                last_meta = usage_tracker.get("last_call") or {}
                window_source = str(last_meta.get("source") or ("llm_live" if raw_v else "fail_closed_error"))
                window_cache_hit = bool(last_meta.get("cache_hit"))
                window_latency_ms = int(last_meta.get("latency_ms") or 0)
                window_failed = not bool(raw_v) or window_source in {"fail_closed_error", "budget_halted"}
                if window_failed or last_meta.get("truncated"):
                    window_source = "budget_halted" if window_source == "budget_halted" else "fail_closed_error"
                    window_failed = True
                    raw_v = {}
                sanitized = parse_v3_veto_response(
                    raw_v if isinstance(raw_v, dict) else {},
                    bundle.candidates,
                    open_positions=bundle.reevals,
                    fail_closed=True,
                )
                veto_reviews = dict(sanitized.get("veto_reviews") or {}) if ai_scope != "exit_only" else None
                position_reviews = dict(sanitized.get("position_reviews") or {}) if ai_scope != "entry_only" else None
                macro_assessment = str(sanitized.get("macro_assessment") or "")
                if ai_scope != "entry_only":
                    for pos in bundle.reevals or ():
                        if pos.recommended_action in ("CLOSE_THESIS_INVALIDATED", "REVERSE_AFTER_CLOSE"):
                            ai_counts["required_answers"] += 1
                            reply = (position_reviews or {}).get(pos.inst_id)
                            if reply and reply.get("decision_source") != "fail_closed_error":
                                ai_counts["valid_answers"] += 1
                            else:
                                window_failed = True
                if any(v.get("decision_source") == "fail_closed_error" for v in (veto_reviews or {}).values()):
                    window_failed = True
                if window_failed:
                    ai_counts["failed_windows"] += 1
                    if decisions["model_failures"] == failures_before:
                        ai_counts["incomplete_batches"] += 1
                    if window_source == "budget_halted":
                        ai_counts["budget_halted_windows"] += 1
                        decisions["llm_budget_halted_windows"] += 1
                else:
                    ai_counts["succeeded_windows"] += 1
            elif mode == "candidate_portfolio_v3":
                decisions["zero_token_idle_windows"] += 1
            trace_row["decision_source"] = window_source
            trace_row["cache_hit"] = window_cache_hit
            trace_row["latency_ms"] = window_latency_ms
            trace_row["model_failed"] = window_failed
            if veto_reviews:
                trace_row["veto_reviews"] = record_verdicts(
                    bundle.candidates, veto_reviews, window_source, as_of, "regular", ai_counts, decisions,
                )
            if position_reviews:
                trace_row["position_reviews"] = {
                    k: {
                        "verdict": v.get("verdict"),
                        "reason": str(v.get("reason") or "")[:80],
                        "quant_exit": any(r.inst_id == k and r.recommended_action in
                                          {"CLOSE_THESIS_INVALIDATED", "REVERSE_AFTER_CLOSE"} for r in bundle.reevals),
                    }
                    for k, v in position_reviews.items()
                }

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

            orders = build_management_signals(
                plan=allocated, packages=packages, live=live, timestamp_ms=as_of, stops=stops,
                prot_legs=prot_legs, counts=decisions, mgmt_actions=trace_row["management_actions"], risk_values=effective_risk_values,
            )
            for ord_sig in allocated.get("orders") or []:
                iid = str(ord_sig.get("symbol") or "")
                base = canonical_base(iid)
                act = str(ord_sig.get("action") or "BUY_LONG")
                decisions[act] += 1
                trace_row["actions"][iid] = act
                ord_sig["decision_id"] = f"{as_of}:regular:{ord_sig.get('candidate_id') or iid}"
                atr_val = float(ord_sig.get("atr") or 0.0)
                dist = atr_val * float(ord_sig.get("trail_atr_mult") or 3.0)
                if dist > 0:
                    owned[base] = {"watermark": float(ord_sig.get("price") or 0.0), "distance": dist}
                pkg_s = pkg_by_inst.get(iid) or {}
                if ord_sig.get("playbook") == "wide_range_repricing" and pkg_s.get("range_setup_15m"):
                    owned.setdefault(base, {})
                    owned[base]["range_setup_15m"] = pkg_s.get("range_setup_15m")
                    owned[base]["range_target"] = float(ord_sig.get("take_profit_price") or 0.0)
                orders.append(price_breakout_maker(ord_sig, pkg_s, specs))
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
            v2_payload_obj = {"canonical_snapshot": snap, "risk_budget": risk}
            if anonymizer is not None:
                v2_user_str, v2_inst_ids = anonymizer.anonymize_v2_payload(v2_payload_obj, as_of_ms=as_of)
            else:
                v2_user_str = json.dumps(v2_payload_obj, ensure_ascii=False)
                v2_inst_ids = [str(p["instId"]) for p in packages if p.get("instId")]
            raw_resp = decide(
                prompt,
                v2_user_str,
                schema_ver=PORTFOLIO_V2_SCHEMA_VERSION,
                inst_ids=v2_inst_ids,
            )
            if anonymizer is not None and raw_resp:
                raw_resp = anonymizer.de_anonymize_v2_response(raw_resp)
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

    def post_close_vote(system, user, candidates, reevals, as_of, equity):
        from astra_backend.brain.veto import parse_v3_veto_response

        if callable(custom_v3_veto_fn):
            raw = custom_v3_veto_fn(candidates=candidates, reevals=reevals, as_of_ms=as_of)
            source = "placebo_random"
        else:
            raw, _ = _invoke_v3_review(system, user, candidates, reevals, as_of)
            meta = usage_tracker.get("last_call") or {}
            source = meta.get("source", "llm_live")
            if meta.get("truncated") or not raw:
                raw = {}
                if source != "budget_halted":
                    source = "fail_closed_error"
        reviews = parse_v3_veto_response(raw, candidates, open_positions=reevals)["veto_reviews"]
        decision_trace.append({
            "as_of": as_of, "ts_ms": as_of - BAR_MS, "stage": "post_close",
            "equity": equity, "actions": {}, "decision_source": source,
            "veto_reviews": record_verdicts(candidates, reviews, source, as_of, "post_close", ai_counts, decisions),
        })
        return raw

    def post_close_reeval(adapter: Any, timestamp: int, closed_watches: list[dict]) -> list[dict[str, Any]]:
        return evaluate_post_close_reeval(
            adapter=adapter, timestamp=timestamp, closed_watches=closed_watches,
            is_v2=is_v2, is_v3=is_v3, version=version, mode=mode,
            entry_policy=entry_policy, prompt=prompt, risk=risk,
            eff_risk_ratio=eff_risk_ratio, effective_risk_values=effective_risk_values,
            specs=specs, owned=owned, cadence_ms=cadence_ms, decisions=decisions,
            build_packages_fn=_build_bar_packages, decide=decide, cost_bps_by_symbol=cost_bps_by_symbol,
            v3_review_fn=lambda *args: post_close_vote(*args, adapter.equity),
            anonymizer=anonymizer,
            dry_run_count_only=dry_run_count_only or ai_scope == "exit_only",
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
    by_symbol_breakdown, by_exit_reason_breakdown = build_trade_breakdowns(full_trades)

    report["payoff_ratio"] = payoff_ratio(full_trades)
    report["trades"] = full_trades[-100:]
    usage_tracker.pop("last_call", None)
    usage_tracker.pop("_job_budget", None)

    arm_rob = robust_pack["robustness"] if isinstance(robust_pack.get("robustness"), dict) else {}
    by_pb_rob = build_playbook_robustness(full_trades, arm_rob)

    inference_health = {
        **inference_counts(decisions, ai_counts, usage_tracker, len(decision_trace)),
        "anonymization_mode": eff_anon,
        "ai_scope": ai_scope,
        "trial_index": int(trial_index),
        "council_replayed": bool(council_cfg is not None),
        "council_windows": int(ai_counts.get("council_windows") or 0),
        "council_avg_seat_agreement_pct": (
            round(sum(council_agreements) / len(council_agreements), 2) if council_agreements else None
        ),
        "council_requested_but_single_model": bool(
            council_requested and mode == "candidate_portfolio_v3" and council_cfg is None and not dry_run_count_only
        ),
    }

    arm_out: dict[str, Any] = {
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
        "by_symbol_breakdown": by_symbol_breakdown,
        "by_exit_reason_breakdown": by_exit_reason_breakdown,
        "model": (runtime or {}).get("model"),
        "cutoff_exposure": classify_cutoff_exposure(
            request.start,
            request.end,
            model_name=str((runtime or {}).get("model") or ""),
            explicit_cutoff=getattr(request, "model_cutoff_date", None),
        ),
        "decisions": dict(decisions),
        "token_usage": usage_tracker,
        "inference_health": inference_health,
        "news_events_enabled": news_store is not None,
        "total_trace_points": len(decision_trace),
        "trace_truncated": len(decision_trace) > 200,
        "total_trades_recorded": len(full_trades),
        "trades_truncated": len(full_trades) > 100,
        "decision_trace": decision_trace[-200:],
        "_full_decision_trace": decision_trace,
    }
    if keep_full_records:
        arm_out["_full_trades"] = full_trades
    if by_pb_rob:
        arm_out["by_playbook_robustness"] = by_pb_rob
    return arm_out
