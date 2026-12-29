"""V3 / quant-pure portfolio dispatch flow extracted from ``scripts/brain/dispatch.py``."""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

_logger = logging.getLogger(__name__)


def _dispatch_v3_and_persist_decisions(
    *,
    strategy: Dict[str, Any],
    strategy_mode: str,
    packages: Any,
    active_inst_ids: Any,
    active_position_sides: Any,
    runtime_context: Any,
    policy_hash: Any,
    policy_snapshot: Any,
    policy_summary: Any,
    policy_version: Any,
    time_str: str,
    execute_llm_request: Any,
    api_format: str,
    api_key: str,
    base_url: str,
    effort: str,
    model_name: str,
    thinking_timeout: float,
    repair_json_object: Any,
    safe_float: Any,
    telemetry: Any,
    atomic_write_json: Any,
    assemble_decision_cache: Any,
    execute_brain_pending_cancels: Any,
    _normalize_position_management: Any,
    _build_history_record: Any,
    _record_cycle_health: Any,
    AI_DECISION_CACHE_FILE: str,
    AI_DECISION_HISTORY_FILE: str,
    AI_POSITION_MANAGEMENT_FILE: str,
    json: Any,
    os: Any,
    time: Any,
) -> Any:
    """Execute deterministic/LLM-veto V3 allocation and persist decision artifacts."""
    from astra_backend import council_manager, file_locks
    from astra_backend.editions import active_venue
    from astra_backend.playbook_registry import effective_playbook_policy
    from astra_backend.sandbox.cost_model import calibrate_cost_model_from_trace
    from astra_backend.trace_store import get_trace_store
    from scripts.brain.portfolio_allocator import allocate_portfolio_v3
    from scripts.brain.veto import (
        build_v3_no_candidate_output,
        build_v3_veto_prompts,
        extract_v3_custom_instruction,
        parse_v3_veto_response,
        uses_v3_council,
    )
    from scripts.factors.strategy_rules import evaluate_rule_pool_bundle

    ctx = dict(runtime_context) if isinstance(runtime_context, dict) else {}
    data_dir = os.path.dirname(os.path.abspath(AI_DECISION_CACHE_FILE))
    account_key = str(ctx.get("account_key") or "")
    venue = str(ctx.get("venue") or active_venue())
    environment = str(ctx.get("environment") or ctx.get("mode") or "demo")
    risk: Dict[str, Any] = {}
    try:
        from astra_backend import risk_config
        from astra_backend.strategy_workbench_risk import build_portfolio_risk_dict, resolve_version_risk_dict

        base_risk = build_portfolio_risk_dict(
            risk_config.current_values(),
            universe_size=max(1, len(packages or ())),
        )
        if strategy.get("suite") and isinstance(ctx.get("risk"), dict):
            base_risk.update(ctx["risk"])
        resolved_risk, ratio_override = resolve_version_risk_dict(
            base_risk, strategy, universe_size=max(1, len(packages or ())),
        )
        if ratio_override is not None:
            resolved_risk["risk_ratio"] = ratio_override
        risk.update(resolved_risk)
    except Exception as exc:
        if strategy.get("suite"):
            raise
        _logger.debug("v3 risk_config fallback: %s", exc)
    if not strategy.get("suite") and isinstance(ctx.get("risk"), dict):
        risk.update(ctx["risk"])

    live_positions = ctx.get("positions")
    if live_positions is None:
        live_positions = ctx.get("active_positions")
    if live_positions is None:
        live_positions = [
            {**p["position"], "instId": p["position"].get("instId") or p.get("instId")}
            for p in (packages or [])
            if isinstance(p, dict) and isinstance(p.get("position"), dict)
        ]
    pending_orders = ctx.get("pending_orders") or []
    equity_usdt = safe_float(next(
        (ctx[k] for k in ("equity", "equity_usdt", "total_eq", "usdt_available") if ctx.get(k) is not None),
        0,
    ))
    equity_missing = equity_usdt <= 0
    if equity_missing:
        _logger.warning("[V3 Dispatch] Missing or non-positive equity_usdt (%s); failing closed for new entries", equity_usdt)
        equity_usdt = 0.0
    free_margin_raw = ctx.get("usdt_available")
    free_margin_usdt = safe_float(free_margin_raw) if free_margin_raw is not None else None
    timestamp_ms = int(ctx.get("as_of_ms") or ctx.get("timestamp_ms") or time.time() * 1000)
    cadence_ms = int(strategy.get("cadence_minutes") or 60) * 60_000

    cost_by_symbol: Dict[str, float] = {}
    trace_store = None
    try:
        trace_store = get_trace_store()
        if account_key or venue:
            cm = calibrate_cost_model_from_trace(trace_store, venue=venue, environment=environment)
            cost_by_symbol = cm.round_trip_cost_bps_by_symbol()
    except Exception as exc:
        _logger.debug("v3 cost model calibration skipped: %s", exc)

    playbook_policy = effective_playbook_policy(strategy)
    _eff_min_rr = max(0.5, safe_float(risk.get("min_rr")) or 1.6)
    bundle = evaluate_rule_pool_bundle(
        list(packages or []),
        rules=strategy.get("rules"),
        min_net_rr=_eff_min_rr,
        max_gross_rr=max(0.5, safe_float(risk.get("max_rr")) or 2.8) or 2.8,
        entry_policy=str(strategy.get("entry_policy") or "original"),
        as_of_ms=timestamp_ms,
        include_range_repricing=bool(strategy.get("include_range_repricing")),
        allow_experimental=bool(strategy.get("allow_experimental_playbooks")),
        open_positions=list(live_positions.values()) if isinstance(live_positions, dict) else list(live_positions),
        playbook_policy=playbook_policy,
        cost_bps_by_symbol=cost_by_symbol or None,
    )

    btc_ret_14d = getattr(bundle, "btc_ret_14d_pct", None)
    veto_mode = str(strategy.get("veto_mode") or "llm_veto").strip().lower()
    is_deterministic = strategy_mode == "quant_pure" or veto_mode == "deterministic"
    has_thesis_close = any(
        r.recommended_action in ("CLOSE_THESIS_INVALIDATED", "REVERSE_AFTER_CLOSE")
        for r in (bundle.reevals or ())
    )

    veto_reviews: Optional[Dict[str, Any]] = None
    position_reviews: Optional[Dict[str, Any]] = None
    macro_assessment = ""
    raw_content = ""
    veto_user_prompt = ""
    council_transcript: Optional[Dict[str, Any]] = None
    tokens_in = 0
    tokens_out = 0
    tokens_cached = 0
    usage_dict: Dict[str, Any] = {}
    council_status: Dict[str, Any] = {"ran": False, "reason": "V3 量化候选内核直通"}
    if equity_missing:
        bundle.candidates = []
    review_failed = False
    tokens_saved = is_deterministic or (len(bundle.candidates) == 0 and not has_thesis_close)

    if tokens_saved:
        if len(bundle.candidates) == 0 and not has_thesis_close:
            council_status = {"ran": False, "reason": "V3 Zero-Token Idle：0候选且无持仓失效，跳过LLM"}
        elif strategy_mode == "quant_pure" or veto_mode == "deterministic":
            council_status = {"ran": False, "reason": "Quant Pure 确定性内核心法，无需LLM否决官"}
    else:
        veto_sys, veto_user = build_v3_veto_prompts(
            bundle.candidates,
            bundle.reevals,
            list(packages or []),
            dict(active_position_sides or {}),
            getattr(bundle, "btc_ret_14d_pct", None),
            time_str,
            custom_instruction=extract_v3_custom_instruction(strategy),
        )
        veto_user_prompt = veto_user
        # A failed review must not bypass the veto or suppress deterministic exits.
        try:
            from astra_backend.strategy_suite import council_for_version

            council_cfg = council_for_version(strategy, council_manager.load_council_config() or {})
            use_council = uses_v3_council(strategy, council_cfg or {})
            parsed_veto: Dict[str, Any] = {}
            if use_council:
                t_c0 = time.time()
                parsed_veto, transcript = council_manager.execute_council_debate(
                    veto_user,
                    veto_sys,
                    timeout=min(float(thinking_timeout), float((council_cfg or {}).get("timeout_seconds") or 240.0)),
                    runtime_context=ctx,
                    v3_veto_mode=True,
                    **({"suite_config": council_cfg} if strategy.get("suite") else {}),
                )
                council_transcript = transcript if isinstance(transcript, dict) else None
                raw_content = json.dumps(parsed_veto or {}, ensure_ascii=False)
                usage_dict = ((transcript or {}).get("cio") or {}).get("usage") or {}
                council_status = {
                    "ran": True,
                    "mode": (transcript or {}).get("consensus_mode", "standard"),
                    "v3_veto_mode": True,
                    "budget_guard": (transcript or {}).get("budget_guard"),
                    "duration_ms": int((time.time() - t_c0) * 1000),
                }
            else:
                council_status = {"ran": False, "reason": "V3 使用单模型风险审查"}
                if not callable(execute_llm_request):
                    raise RuntimeError("V3 model caller unavailable")
                raw_out, _reason, u_raw, _lat = execute_llm_request(
                    messages=[{"role": "system", "content": veto_sys}, {"role": "user", "content": veto_user}],
                    model=model_name,
                    base_url=base_url,
                    api_key=api_key,
                    api_format=api_format,
                    reasoning_effort=effort,
                    response_format={"type": "json_object"},
                    timeout=thinking_timeout,
                    allow_fallback=False,
                )
                raw_content = str(raw_out or "")
                usage_dict = u_raw if isinstance(u_raw, dict) else {}
                parsed_veto, _ = repair_json_object(content=raw_content) if raw_content.strip() else ({}, {})
            if not isinstance(parsed_veto, dict) or not parsed_veto:
                raise ValueError("Empty V3 review")
        except Exception as exc:
            review_failed = True
            parsed_veto = {}
            council_status = {"ran": False, "reason": "模型审查失败，暂停本轮开仓"}
            _logger.warning("V3 review unavailable; entries blocked (%s)", type(exc).__name__)

        tokens_in = int(usage_dict.get("prompt_tokens") or usage_dict.get("input_tokens") or 0)
        tokens_out = int(usage_dict.get("completion_tokens") or usage_dict.get("output_tokens") or 0)
        _pt_details = usage_dict.get("prompt_tokens_details")
        tokens_cached = int(
            usage_dict.get("cached_tokens")
            or (isinstance(_pt_details, dict) and _pt_details.get("cached_tokens") or 0)
            or usage_dict.get("cache_read_input_tokens")
            or 0
        )
        sanitized = parse_v3_veto_response(
            parsed_veto if isinstance(parsed_veto, dict) else {},
            bundle.candidates,
            fail_closed=True,
            open_positions=bundle.reevals,
        )
        veto_reviews = dict(sanitized.get("veto_reviews") or {})
        position_reviews = dict(sanitized.get("position_reviews") or {})
        macro_assessment = council_status["reason"] if review_failed else str(sanitized.get("macro_assessment") or "")

    instrument_specs = ctx.get("instrument_specs")
    if not isinstance(instrument_specs, dict):
        instrument_specs = {}
        try:
            from scripts.instrument_pool import load_instruments

            for inst_row in load_instruments() or []:
                if isinstance(inst_row, dict) and inst_row.get("instId"):
                    iid = str(inst_row["instId"])
                    instrument_specs[iid] = dict(inst_row)
                    instrument_specs[str(inst_row.get("name") or iid.split("-")[0])] = dict(inst_row)
        except Exception as exc:
            _logger.debug("v3 load_instruments fallback skipped: %s", exc)
        for p in (packages or []):
            if isinstance(p, dict) and p.get("instId"):
                iid = str(p["instId"])
                merged = dict(instrument_specs.get(iid) or {})
                merged.update({k: v for k, v in p.items() if v is not None})
                instrument_specs[iid] = merged
                instrument_specs[str(p.get("name") or iid.split("-")[0])] = merged

    allocated = allocate_portfolio_v3(
        bundle=bundle,
        packages=list(packages or []),
        live_positions=live_positions,
        pending_orders=pending_orders,
        equity_usdt=equity_usdt,
        free_margin_usdt=free_margin_usdt,
        risk=risk,
        playbook_policy=playbook_policy,
        veto_reviews=veto_reviews,
        position_reviews=position_reviews,
        strategy_mode=strategy_mode,
        instrument_specs=instrument_specs,
        stops_by_key=ctx.get("stops_by_key"),
        cooldown_inst_sides=ctx.get("cooldown_inst_sides"),
        cadence_ms=cadence_ms,
        timestamp_ms=timestamp_ms,
        macro_assessment=macro_assessment,
    )

    from astra_backend.direction_review.guard import (
        annotate_and_apply_direction_guard,
        direction_pause_enabled,
        pullback_breadth_no_ioc_enabled,
    )
    if direction_pause_enabled() or pullback_breadth_no_ioc_enabled():
        annotate_and_apply_direction_guard(
            plan=allocated,
            packages=packages or (),
            venue=venue,
            account_key=account_key,
            environment=environment,
            strategy_version_id=str(strategy.get("id") or ""),
            as_of_ms=int(timestamp_ms),
            completed_ms=int(time.time() * 1000),
        )

    if equity_missing:
        allocated["macro_assessment"] = "账户权益缺失或非正，暂停新开仓，保留持仓保护"
        council_status["reason"] = allocated["macro_assessment"]
    elif tokens_saved and (allocated.get("metrics") or {}).get("zero_token_idle"):
        _no_cand = build_v3_no_candidate_output(
            packages=list(packages or []),
            allocated=allocated,
            btc_ret_14d_pct=btc_ret_14d,
            time_str=time_str,
        )
        allocated["macro_assessment"] = _no_cand.get("macro_assessment") or allocated.get("macro_assessment")

    if not is_deterministic and not tokens_saved and account_key:
        try:
            from astra_backend.attribution.live_forward import record_live_v3_interventions

            record_live_v3_interventions(
                account_key,
                strategy_version_id=str(strategy.get("id") or "") or None,
                packages=packages,
                live_positions=live_positions,
                bundle=bundle,
                veto_reviews=veto_reviews,
                position_reviews=position_reviews,
                review_failed=review_failed,
                model_name=str(model_name or ""),
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                tokens_cached=tokens_cached,
                equity_usdt=equity_usdt,
                risk_ratio=float(risk.get("risk_ratio") or 0.015),
                now_ms=int(timestamp_ms),
            )
        except Exception as live_attr_exc:
            _logger.debug("Live V3 forward attribution skipped: %s", live_attr_exc)

    cycle_id = ""
    if trace_store is not None:
        try:
            cycle_id = trace_store.record_cycle(
                account_key=account_key or "default",
                venue=venue,
                environment=environment,
                trigger_type=str(ctx.get("trigger_type") or "scheduled"),
                as_of_ms=timestamp_ms,
                snapshot={"packages": packages, "runtime_context": ctx, "positions": live_positions},
                strategy_version_id=strategy.get("id"),
                strategy_schema=strategy_mode,
                plan={
                    **allocated,
                    "veto_reviews": veto_reviews,
                    "position_reviews": position_reviews,
                    "allocation_risk": risk,
                    "playbook_policy": playbook_policy,
                    "cost_bps_by_symbol": cost_by_symbol,
                },
                macro_assessment=str(allocated.get("macro_assessment") or "")[:240],
                status="failed" if review_failed else "completed",
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                tokens_cached=tokens_cached,
            )
            items_to_save = []
            seen_item_keys: set[tuple[str, str, str]] = set()
            for idx, f_item in enumerate(allocated.get("funnel") or []):
                selected = bool(f_item.get("selected"))
                cand_dec = (allocated.get("decisions") or {}).get(f_item.get("inst_id"), {})
                if not selected or cand_dec.get("candidate_id") != f_item.get("candidate_id"):
                    cand_dec = {}
                inst_k = str(f_item.get("inst_id") or "")
                act_k = str(f_item.get("direction") if selected else "WAIT")
                triple = ("entry", inst_k, act_k)
                row_item: Dict[str, Any] = {
                    "item_kind": "entry",
                    "inst_id": inst_k,
                    "action": act_k,
                    "rank": f_item.get("portfolio_rank"),
                    "setup_type": f_item.get("playbook"),
                    "regime_label": f_item.get("structure_state"),
                    "confidence": f_item.get("confidence"),
                    "calibrated_confidence": f_item.get("confidence"),
                    "execution_style": f_item.get("execution_style"),
                    "risk_weight_r": f_item.get("risk_weight_r"),
                    "planned_entry_px": f_item.get("entry_price"),
                    "planned_sl_px": f_item.get("invalidation_price"),
                    "planned_tp_px": f_item.get("target_price"),
                    "net_rr_after_cost": f_item.get("net_rr"),
                    "edge_cost_multiple": cand_dec.get("edge_cost_multiple"),
                    "thesis_card": cand_dec.get("thesis_card"),
                    "evidence_refs": [f_item.get("candidate_id")] if f_item.get("candidate_id") else [],
                    "conflict_analysis": (
                        {"veto": f_item["veto_verdict"]}
                        if veto_reviews is not None and f_item.get("veto_verdict") in ("VETO", "APPROVE", "REDUCE")
                        else None
                    ),
                    "status": "selected" if selected else "blocked",
                    "reject_stage": f_item.get("funnel_stage"),
                    "reject_code": f_item.get("reject_code"),
                    "reject_detail": f_item.get("reject_detail"),
                }
                if triple in seen_item_keys:
                    cid_sfx = str(f_item.get("candidate_id") or f"idx_{idx}")
                    row_item["intent_id"] = trace_store.make_intent_id(f"{cycle_id}:{cid_sfx}", inst_k, "entry", act_k)
                seen_item_keys.add(triple)
                items_to_save.append(row_item)
            for pm in allocated.get("position_management") or []:
                items_to_save.append({
                    "item_kind": "position_mgmt",
                    "inst_id": pm.get("instId"),
                    "action": pm.get("action") or "HOLD",
                    "status": "selected",
                    "thesis_card": {"reason": pm.get("reason"), "reversal_watch": pm.get("reversal_watch")},
                })
            if items_to_save:
                trace_store.upsert_decision_items(cycle_id, items_to_save)
        except Exception as exc:
            _logger.warning("V3 decision trace unavailable (%s)", type(exc).__name__)
            cycle_id = ""

    funnel_payload = {
        "cycle_id": cycle_id,
        "updated_ms": timestamp_ms,
        "time_str": time_str,
        "strategy_version_id": strategy.get("id"),
        "strategy_mode": strategy_mode,
        "tokens_saved": tokens_saved,
        "zero_token_idle": bool((allocated.get("metrics") or {}).get("zero_token_idle")),
        "metrics": allocated.get("metrics") or {},
        "funnel": allocated.get("funnel") or [],
        "reevals": allocated.get("reevals") or [],
        "reversal_watches": allocated.get("reversal_watches") or [],
        "macro_assessment": allocated.get("macro_assessment") or "",
    }
    try:
        atomic_write_json(os.path.join(data_dir, "opportunity_funnel_latest.json"), funnel_payload)
    except Exception as exc:
        _logger.debug("Failed to write opportunity_funnel_latest.json: %s", exc)

    decisions_dict = dict(allocated.get("decisions") or {})
    _strat_ver = strategy.get("id")
    _strat_exit = strategy.get("exit_policy")
    _strat_handoff = strategy.get("position_handoff") or "isolate_legacy"
    _strat_c4h = strategy.get("counter_4h_policy")
    for d_item in decisions_dict.values():
        if isinstance(d_item, dict):
            d_item.setdefault("min_rr_floor", _eff_min_rr)
            if _strat_ver is not None:
                d_item.setdefault("strategy_version", _strat_ver)
            d_item.setdefault("strategy_mode", strategy_mode)
            if _strat_exit is not None:
                d_item.setdefault("strategy_exit_policy", _strat_exit)
            d_item.setdefault("position_handoff", _strat_handoff)
            if _strat_c4h is not None:
                d_item.setdefault("counter_4h_policy", _strat_c4h)
            if cycle_id:
                d_item["cycle_id"] = cycle_id

    macro_summary = str(allocated.get("macro_assessment") or "宏观中性评估")[:120]
    standard_cache = assemble_decision_cache(
        packages=packages,
        decisions_dict=decisions_dict,
        active_inst_ids=active_inst_ids,
        active_position_sides=active_position_sides,
        time_str=time_str,
        macro_summary=macro_summary,
        policy_snapshot=policy_snapshot,
        council_status=council_status,
    )
    if isinstance(standard_cache, dict):
        for iid, row in standard_cache.items():
            if isinstance(row, dict) and isinstance(row.get("decision"), dict):
                dec = row["decision"]
                dec["strategy_version"] = _strat_ver
                dec["strategy_mode"] = strategy_mode
                dec["strategy_exit_policy"] = _strat_exit
                dec["position_handoff"] = _strat_handoff
                if _strat_c4h is not None:
                    dec["counter_4h_policy"] = _strat_c4h
                if cycle_id:
                    dec["cycle_id"] = cycle_id
                    if trace_store is not None and not dec.get("decision_intent_id"):
                        act_k = str(dec.get("action") or "WAIT").upper()
                        dec["decision_intent_id"] = trace_store.make_intent_id(cycle_id, str(iid), "entry", act_k)

    with file_locks.file_lock(AI_DECISION_CACHE_FILE):
        atomic_write_json(AI_DECISION_CACHE_FILE, standard_cache)

    pos_mgmt_norm = _normalize_position_management(
        allocated.get("position_management") or [],
        active_inst_ids,
        safe_float=safe_float,
    )
    pos_payload = {
        "cycle_id": cycle_id,
        "timestamp": int(time.time()),
        "time_str": time_str,
        "policy_version": policy_version,
        "policy_hash": policy_hash,
        "strategy_version": strategy.get("id"),
        "strategy_mode": strategy_mode,
        "strategy_exit_policy": strategy.get("exit_policy"),
        "position_handoff": strategy.get("position_handoff") or "isolate_legacy",
        "instructions": pos_mgmt_norm,
    }
    atomic_write_json(AI_POSITION_MANAGEMENT_FILE, pos_payload)

    history_item = _build_history_record(
        time_str=time_str,
        policy_version=policy_version,
        policy_hash=policy_hash,
        policy_snapshot=policy_snapshot,
        policy_summary=policy_summary,
        macro_summary=macro_summary,
        standard_cache=standard_cache,
        packages=packages,
        pos_mgmt_list=pos_mgmt_norm,
        council_status=council_status,
        ai_last_prompt=veto_user_prompt,
        council_transcript=council_transcript,
    )
    if isinstance(history_item, dict):
        history_item["strategy_version"] = strategy.get("id")
        history_item["strategy_mode"] = strategy_mode
        if cycle_id:
            history_item["cycle_id"] = cycle_id
        history_item["funnel_metrics"] = allocated.get("metrics") or {}
        history_item["reversal_watches"] = allocated.get("reversal_watches") or []

    existing_hist = []
    try:
        if os.path.exists(AI_DECISION_HISTORY_FILE):
            with open(AI_DECISION_HISTORY_FILE, "r", encoding="utf-8") as fh:
                loaded_h = json.load(fh)
                if isinstance(loaded_h, list):
                    existing_hist = loaded_h
    except Exception:
        existing_hist = []
    atomic_write_json(AI_DECISION_HISTORY_FILE, ([history_item] + existing_hist)[:50])

    try:
        execute_brain_pending_cancels(allocated.get("pending_orders_management") or [])
    except Exception as exc:
        _logger.debug("v3 pending cancels execution skipped: %s", exc)
    telemetry.finish("failed" if review_failed else "success", {"usage": usage_dict} if usage_dict else None, output_chars=len(raw_content))
    if review_failed:
        _record_cycle_health("failed", council_status["reason"])
    else:
        _record_cycle_health("ok")
    return standard_cache
