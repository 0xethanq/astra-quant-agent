"""主脑批次的 LLM 派发与决策落盘。

覆盖 LLM 请求、决策解析与校验、决策缓存/历史/持仓指令落盘及周期健康记录；
全部外部依赖由调用方通过 kw-only 参数注入。
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from time import monotonic
from typing import Any, Dict, List, Optional

from astra_backend.execution.cooldowns import recent_reentry_stops
from astra_backend.strategy_workbench import ONLINE_STRATEGY_MODE, require_online_strategy
from scripts.brain.entry_watches import ENTRY_WATCH_PROMPT, load_entry_watches, reconcile_entry_watches


def _safe_num(value: Any, default: float = 0.0) -> float:
    try:
        num = float(value)
        return default if num != num else num
    except (TypeError, ValueError):
        return default


def _strip_json_fences(raw_text: str) -> str:
    text = str(raw_text or "").strip()
    if text.startswith("```json"):
        text = text[7:]
    elif text.startswith("```"):
        text = text[3:]
    if text.endswith("```"):
        text = text[:-3]
    return text.strip()


def _parse_brain_json(raw_text: str, *, json_mod: Any, repair_fn: Any) -> Dict[str, Any]:
    cleaned = _strip_json_fences(raw_text)
    try:
        parsed = json_mod.loads(cleaned)
    except ValueError as parse_error:
        # 容错修复常见 JSON 格式问题；修不动时抛出原始错误以维持 fail-closed
        try:
            parsed, _repair_report = repair_fn(content=cleaned)
        except ValueError:
            raise parse_error
    if not isinstance(parsed, dict):
        raise ValueError("LLM response root must be an object")
    return parsed


def _load_v2_modules():
    try:
        from scripts.brain.portfolio_v2 import (
            PORTFOLIO_PLAN_V2_JSON_SCHEMA,
            build_v2_system_addendum,
            build_validation_repair_prompt,
            validate_and_normalize_portfolio_plan_v2,
        )
        from scripts.brain.snapshot_builder import build_canonical_market_snapshot
    except ImportError:
        from brain.portfolio_v2 import (
            PORTFOLIO_PLAN_V2_JSON_SCHEMA,
            build_v2_system_addendum,
            build_validation_repair_prompt,
            validate_and_normalize_portfolio_plan_v2,
        )
        from brain.snapshot_builder import build_canonical_market_snapshot
    return (
        PORTFOLIO_PLAN_V2_JSON_SCHEMA,
        build_v2_system_addendum,
        build_validation_repair_prompt,
        validate_and_normalize_portfolio_plan_v2,
        build_canonical_market_snapshot,
    )


def _merge_raw_usage(first_res: Any, second_res: Any) -> Any:
    if not isinstance(first_res, dict):
        return second_res
    if not isinstance(second_res, dict):
        return first_res
    u1 = first_res.get("usage") if isinstance(first_res.get("usage"), dict) else {}
    u2 = second_res.get("usage") if isinstance(second_res.get("usage"), dict) else {}
    merged = dict(u1)
    for k in ("prompt_tokens", "completion_tokens", "total_tokens", "input_tokens", "output_tokens"):
        if k in u1 or k in u2:
            merged[k] = int(_safe_num(u1.get(k))) + int(_safe_num(u2.get(k)))
    return {"usage": merged} if merged else second_res


def _record_dispatch_trace(
    *,
    runtime_context: Any,
    packages: Any,
    strategy: Any,
    brain_output: Any,
    standard_cache: Any,
    pos_mgmt_list: Any,
    macro_summary: str,
    full_prompt_text: str,
    raw_res: Any,
    t0: float,
    time_mod: Any,
    os_mod: Any,
) -> Optional[str]:
    """Fail-soft persist CanonicalMarketSnapshot + cycle + decision_items into TraceStore."""
    try:
        from astra_backend.trace_store import get_trace_store

        _, _, _, _, build_snapshot_fn = _load_v2_modules()
        ctx = runtime_context if isinstance(runtime_context, dict) else {}
        account_key = str(ctx.get("account_key") or "default")
        venue = str(ctx.get("venue") or os_mod.environ.get("ASTRA_EXCHANGE") or "okx")
        okx_env_raw = str(os_mod.environ.get("ASTRA_OKX_ENV") or "").strip().lower()
        sim_flag = (
            okx_env_raw == "demo"
            or (
                not okx_env_raw
                and str(os_mod.environ.get("OKX_IS_SIMULATED") or "").strip().lower() in ("1", "true", "yes")
            )
        )
        environment = str(ctx.get("environment") or ("demo" if sim_flag else "live"))
        trigger_type = str(
            ctx.get("trigger_type")
            or ("event_wakeup" if os_mod.environ.get("ASTRA_EVENT_WAKEUP_REASON") else "scheduled")
        )

        news_events = ctx.get("news_events") or []
        if os_mod.environ.get("ASTRA_NEWS_WAKE_REVISIONS"):
            trigger_type = "news_event"
        now_ms = int(_safe_num(ctx.get("as_of_ms"), 0.0) or (time_mod.time() * 1000))
        usdt_avail_raw = ctx.get("usdt_available")
        usdt_avail = _safe_num(usdt_avail_raw) if usdt_avail_raw is not None else None
        snapshot = build_snapshot_fn(
            account_key=account_key,
            venue=venue,
            environment=environment,
            as_of_ms=now_ms,
            packages=list(packages or []),
            active_positions=ctx.get("active_positions") if isinstance(ctx.get("active_positions"), list) else None,
            pending_orders=ctx.get("pending_orders") if isinstance(ctx.get("pending_orders"), list) else None,
            usdt_available=usdt_avail,
            macro_sentiment=ctx.get("macro_sentiment"),
            news_briefs=ctx.get("news_briefs") if isinstance(ctx.get("news_briefs"), list) else None,
            news_events=news_events,
            memory_lessons=str(ctx.get("trading_memory") or ""),
            strategy_version_id=strategy.get("id") if isinstance(strategy, dict) else None,
            trigger_type=trigger_type,
        )

        usage = raw_res.get("usage") if isinstance(raw_res, dict) and isinstance(raw_res.get("usage"), dict) else {}
        tokens_in = int(_safe_num(usage.get("prompt_tokens") or usage.get("input_tokens")))
        tokens_out = int(_safe_num(usage.get("completion_tokens") or usage.get("output_tokens")))
        details = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
        tokens_cached = int(_safe_num(details.get("cached_tokens") or usage.get("cache_read_input_tokens")))
        latency_ms = int(max(0.0, (time_mod.time() - t0) * 1000))
        prompt_fp = hashlib.sha256(str(full_prompt_text or "").encode("utf-8")).hexdigest()[:24]

        store = get_trace_store()
        cycle_id = store.record_cycle(
            account_key=account_key,
            venue=venue,
            environment=environment,
            trigger_type=trigger_type,
            as_of_ms=now_ms,
            snapshot=snapshot,
            snapshot_hash=snapshot.get("snapshot_hash"),
            strategy_version_id=strategy.get("id") if isinstance(strategy, dict) else None,
            strategy_schema=ONLINE_STRATEGY_MODE,
            prompt_fingerprint=prompt_fp,
            plan=brain_output if isinstance(brain_output, dict) else None,
            macro_assessment=macro_summary,
            status="completed",
            latency_ms=latency_ms,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            tokens_cached=tokens_cached,
        )

        if news_events:
            try:
                from scripts.news.events import NewsEventStore

                NewsEventStore().acknowledge(account_key, cycle_id, news_events)
            except Exception as exc:
                print(f"[NewsEvents] decision acknowledgement failed: {type(exc).__name__}")

        pkg_by_inst = {
            str(p.get("instId") or ""): p
            for p in (packages or [])
            if isinstance(p, dict) and p.get("instId")
        }
        conflicts_list = (
            brain_output.get("regime_conflicts")
            if isinstance(brain_output, dict) and isinstance(brain_output.get("regime_conflicts"), list)
            else []
        )
        conflict_by_inst = {
            str(c.get("instId") or ""): c
            for c in conflicts_list
            if isinstance(c, dict) and c.get("instId")
        }

        items: List[Dict[str, Any]] = []
        if isinstance(standard_cache, dict):
            for inst_id, row in standard_cache.items():
                if not isinstance(row, dict) or not isinstance(row.get("decision"), dict):
                    continue
                dec = row["decision"]
                act = str(dec.get("action") or "WAIT")
                pkg = pkg_by_inst.get(str(inst_id), {})
                if dec.get("gate_blocked"):
                    item_status = "blocked"
                elif act in ("BUY_LONG", "SELL_SHORT"):
                    item_status = "selected"
                else:
                    item_status = "wait"
                items.append({
                    "item_kind": "entry",
                    "inst_id": str(inst_id),
                    "action": act,
                    "rank": dec.get("portfolio_rank"),
                    "setup_type": dec.get("playbook"),
                    "regime_label": pkg.get("market_regime") or pkg.get("market_regime_4state"),
                    "confidence": dec.get("confidence"),
                    "calibrated_confidence": dec.get("calibrated_confidence"),
                    "execution_style": dec.get("execution_style"),
                    "risk_weight_r": dec.get("risk_weight_r"),
                    "planned_entry_px": dec.get("entry_price"),
                    "planned_sl_px": dec.get("stop_loss_price"),
                    "planned_tp_px": dec.get("take_profit_price"),
                    "net_rr_after_cost": dec.get("net_rr_after_cost"),
                    "edge_cost_multiple": dec.get("edge_cost_multiple"),
                    "thesis_card": dec.get("thesis_card"),
                    "evidence_refs": dec.get("evidence_refs"),
                    "conflict_analysis": conflict_by_inst.get(str(inst_id)),
                    "status": item_status,
                    "reject_stage": "gate" if dec.get("gate_blocked") else None,
                    "reject_code": "gate_blocked" if dec.get("gate_blocked") else None,
                    "reject_detail": dec.get("gate_reason") or None,
                })

        for pm in (pos_mgmt_list or []):
            if not isinstance(pm, dict) or not pm.get("instId"):
                continue
            pm_flags = {
                k: pm[k]
                for k in ("reduce_pct", "reversal_watch", "invalidation_triggered", "reason")
                if pm.get(k) is not None
            }
            items.append({
                "item_kind": "position_mgmt",
                "inst_id": str(pm.get("instId")),
                "action": str(pm.get("action") or "HOLD"),
                "confidence": pm.get("confidence"),
                "planned_sl_px": pm.get("suggested_sl_price"),
                "planned_tp_px": pm.get("suggested_tp1_price"),
                "conflict_analysis": pm_flags or None,
                "status": "selected",
            })

        if items:
            store.upsert_decision_items(cycle_id, items)
        return cycle_id
    except Exception as trace_err:
        print(f"[AI Brain Batch] ⚠️ TraceStore attribution skipped (non-fatal): {trace_err}")
        return None


def dispatch_llm_and_persist_decisions(*,
        AI_DECISION_CACHE_FILE,
        AI_DECISION_HISTORY_FILE,
        AI_POSITION_MANAGEMENT_FILE,
        Any,
        Dict,
        _build_effective_prompt_text,
        _build_history_record,
        _normalize_position_management,
        _record_cycle_health,
        active_inst_ids,
        active_position_sides,
        api_format,
        api_key,
        assemble_decision_cache,
        atomic_write_json,
        base_url,
        effective_system_prompt,
        effort,
        execute_brain_pending_cancels,
        execute_llm_request,
        json,
        model_name,
        os,
        packages,
        policy_hash,
        policy_snapshot,
        policy_summary,
        policy_version,
        prompt,
        repair_json_object,
        runtime_context,
        safe_float,
        telemetry,
        thinking_timeout,
        time,
        time_str,
        urllib,
        strategy=None):
    """主脑批次：LLM 请求派发 → 决策解析归一 → 缓存/历史/持仓指令落盘 → 健康记录。"""
    try:
        t0 = time.time()
        deadline = monotonic() + float(thinking_timeout) if strategy is not None else None
        raw_res = None
        brain_output = None
        content = ""
        if strategy is not None:
            require_online_strategy(strategy)
        sys_prompt_used = effective_system_prompt
        user_prompt_used = prompt
        schema_v2, addendum_fn, build_repair_fn, validate_v2_fn, _ = _load_v2_modules()
        if "【15m 箱体均值回归】" not in str(sys_prompt_used or ""):
            sys_prompt_used = str(sys_prompt_used or "") + addendum_fn()

        ctx = runtime_context if isinstance(runtime_context, dict) else {}
        watch_scope = {key: ctx.get(key) for key in ("account_key", "venue", "environment")}
        watch_scope["strategy_version"] = (strategy or {}).get("id")
        watch_enabled = all(watch_scope.values()) and watch_scope["environment"] != "unknown"
        watch_as_of_ms = int(_safe_num(ctx.get("as_of_ms")) or t0 * 1000)
        prior_watches = {}
        reentry_stops = {}
        if watch_enabled:
            reentry_stops, _ = recent_reentry_stops(
                Path(AI_DECISION_CACHE_FILE).with_name("stop_cooldown.json"),
                environment=watch_scope["environment"], account=watch_scope["account_key"], now_ms=watch_as_of_ms,
            )
            prior_watches = load_entry_watches(
                AI_DECISION_CACHE_FILE, watch_scope, packages, now_ms=watch_as_of_ms, reentry_stops=reentry_stops,
            )
            sys_prompt_used += ENTRY_WATCH_PROMPT
            if prior_watches:
                prompt += "\n\n【已有入场观察与程序判定】\n" + json.dumps(
                    prior_watches, ensure_ascii=False, separators=(",", ":"),
                )
            if reentry_stops:
                prompt += "\n\n【近期止损与同向重入限制】\n" + json.dumps(
                    reentry_stops, ensure_ascii=False, separators=(",", ":"),
                )
            user_prompt_used = prompt

        def validate_plan(parsed):
            import scripts.risk_constants as _rc
            _min_lev = int(_safe_num(ctx.get("min_leverage")) or max(1, int(round(float(_rc.MIN_LEVERAGE or 1)))))
            _max_lev = int(_safe_num(ctx.get("max_leverage")) or max(_min_lev, int(round(float(_rc.MAX_LEVERAGE or 5)))))
            norm, errors = validate_v2_fn(
                parsed,
                packages=packages,
                active_inst_ids=active_inst_ids,
                usdt_available=_safe_num(ctx.get("usdt_available")) or None,
                min_leverage=_min_lev,
                max_leverage=_max_lev,
                min_net_rr=_safe_num(ctx.get("min_net_rr")) or 1.2,
                strict_v2=True,
            )
            if not isinstance(parsed, dict) or parsed.get("schema_version") != ONLINE_STRATEGY_MODE:
                errors.insert(0, f"schema_version must be {ONLINE_STRATEGY_MODE}")
            return norm, errors

        _start_mono = monotonic()

        def request_budget(phase: str = "call"):
            if deadline is None:
                return {}
            elapsed = monotonic() - _start_mono
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"LLM 请求已达到本轮决策截止时间 (phase={phase}, elapsed={elapsed:.1f}s/{float(thinking_timeout):.0f}s)"
                )
            return {"allow_fallback": False, "total_timeout": remaining}

        # Transparent check: is Multi-Agent Council enabled?
        council_enabled = False
        try:
            from astra_backend.council_manager import load_council_config, execute_council_debate
            c_cfg = load_council_config()
            council_enabled = (
                bool(strategy.get("council_enabled"))
                if strategy
                else bool(c_cfg.get("enabled"))
            )
        except Exception:
            council_enabled = False

        council_status = {"ran": False, "reason": "未启用（后台投委会开关关闭）"}
        if council_enabled:
            council_status = {"ran": False, "reason": "辩论未返回"}
            print("[AI Brain Council] 🏛️ 多模型委员会已开启，正在启动各专家参谋现场辩论与首席仲裁...")
            try:
                # 席位提示词里的 {{account_balance}}/{{market_matrix}}/{{trading_memory}}
                # 等占位符此前从不渲染（render_variables 在委员会全文 0 次）→ 模型只看得到花括号。
                # 这里把本轮真实运行上下文交给委员会，让席位提示词与交易提示词同源渲染。
                brain_output, council_transcript = execute_council_debate(
                    market_prompt=prompt,
                    original_system_prompt=sys_prompt_used,
                    timeout=min(float(c_cfg.get("timeout_seconds", 240.0)),
                                request_budget("council").get("total_timeout", float("inf"))),
                    runtime_context=runtime_context,
                    portfolio_v2=True,
                )
                if brain_output is not None:
                    content = json.dumps(brain_output, ensure_ascii=False)
                    brain_output, errors = validate_plan(brain_output)
                    if errors:
                        raise ValueError("Invalid council PortfolioPlanV2: " + "; ".join(errors[:3]))
                council_status = {
                    "ran": True,
                    "duration_ms": int(council_transcript.get("total_duration_ms") or 0),
                    "consensus_mode": council_transcript.get("consensus_mode"),
                    "advisors_ok": sum(
                        1 for v in (council_transcript.get("advisors") or {}).values()
                        if isinstance(v, dict) and v.get("status") != "error"
                    ),
                    "advisors_total": len(council_transcript.get("advisors") or {}),
                }
                print(f"[AI Brain Council] ✅ 委员会辩论与终审完成，耗时: {council_status['duration_ms']}ms"
                      f"（参谋 {council_status['advisors_ok']}/{council_status['advisors_total']} 提案有效）")
            except Exception as e:
                council_status = {"ran": False, "reason": f"{type(e).__name__}: {str(e)[:300]}"}
                print(f"[AI Brain Council] ⚠️ 委员会决策超时或异常: {e}，自动降级为单模型极速决策！")
                brain_output = None

        if brain_output is None:
            print(f"[AI Brain Batch] 🚀 正在发起单次全市场大模型宏观决策推演 ({model_name} / {api_format} / 思考上限 {thinking_timeout:.0f}s)...")
            req_response_format = {
                "type": "json_schema",
                "json_schema": {"name": "portfolio_plan_v2", "strict": False, "schema": schema_v2},
            }
            if execute_llm_request:
                content, _, usage_dict, _ = execute_llm_request(
                    messages=[
                        {"role": "system", "content": sys_prompt_used},
                        {"role": "user", "content": prompt}
                    ],
                    model=model_name,
                    base_url=base_url,
                    api_key=api_key,
                    api_format=api_format,
                    reasoning_effort=effort,
                    temperature=0.2,
                    response_format=req_response_format,
                    timeout=thinking_timeout,
                    **request_budget("initial_call"),
                )
                raw_res = {"usage": usage_dict} if isinstance(usage_dict, dict) else {}
            else:
                payload = {
                    "model": model_name,
                    "messages": [
                        {"role": "system", "content": sys_prompt_used},
                        {"role": "user", "content": prompt}
                    ],
                    "temperature": 0.2,
                    "response_format": req_response_format
                }
                if effort not in ("none", "auto"):
                    payload["reasoning_effort"] = effort
                req = urllib.request.Request(
                    f"{base_url}/chat/completions",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
                )
                with urllib.request.urlopen(req, timeout=thinking_timeout) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                    content = res["choices"][0]["message"]["content"].strip()
                    raw_res = res

            try:
                parsed = _parse_brain_json(content, json_mod=json, repair_fn=repair_json_object)
                brain_output, errors = validate_plan(parsed)
            except ValueError as parse_error:
                errors = [str(parse_error)]

            if errors and execute_llm_request:
                repair_user_prompt = build_repair_fn(errors, content)
                print(f"[AI Brain Batch] PortfolioPlanV2 结构修复重推 (errors={len(errors)})")
                retry_messages = (
                    [
                        {"role": "system", "content": sys_prompt_used},
                        {"role": "user", "content": prompt},
                        {"role": "assistant", "content": content},
                        {"role": "user", "content": repair_user_prompt},
                    ]
                    if prompt
                    else [
                        {"role": "system", "content": sys_prompt_used},
                        {"role": "user", "content": repair_user_prompt},
                    ]
                )
                content, _, retry_usage, _ = execute_llm_request(
                    messages=retry_messages,
                    model=model_name,
                    base_url=base_url,
                    api_key=api_key,
                    api_format=api_format,
                    reasoning_effort=effort,
                    temperature=0.1,
                    response_format=req_response_format,
                    timeout=thinking_timeout,
                    **request_budget("repair_retry"),
                )
                retry_raw = {"usage": retry_usage} if isinstance(retry_usage, dict) else {}
                raw_res = _merge_raw_usage(raw_res, retry_raw)
                parsed = _parse_brain_json(content, json_mod=json, repair_fn=repair_json_object)
                brain_output, errors = validate_plan(parsed)
            if errors:
                raise ValueError("Invalid PortfolioPlanV2: " + "; ".join(errors[:3]))

        request_budget("post_call")
        watch_states = {}
        if watch_enabled:
            watch_states = reconcile_entry_watches(
                brain_output, prior_watches, packages, active_inst_ids=active_inst_ids,
                now_ms=watch_as_of_ms, completed_ms=int(time.time() * 1000), reentry_stops=reentry_stops,
            )
        decisions_dict = brain_output.get("decisions", {})
        pos_mgmt_list = brain_output.get("position_management", [])
        macro_summary = str(brain_output.get("macro_assessment", "宏观中性震荡"))[:120]
        if not isinstance(decisions_dict, dict):
            decisions_dict = {}
        for decision in decisions_dict.values():
            if isinstance(decision, dict):
                for key in ("dual_engine_setup", "atr_4h", "trail_atr_mult", "veto_risk_scale",
                            "veto_verdict", "initial_tp", "initial_tp_plan"):
                    decision.pop(key, None)
        if not isinstance(pos_mgmt_list, list):
            pos_mgmt_list = []

        # 白名单归一 + 遗漏持仓安全兜底，见 scripts/brain/cycle_parts.py
        pos_mgmt_list = _normalize_position_management(
            pos_mgmt_list, active_inst_ids, safe_float=safe_float)

        # Execute Pending Orders Cancellation if AI Brain decides CANCEL
        pending_mgmt_list = brain_output.get("pending_orders_management", [])
        if isinstance(pending_mgmt_list, list) and pending_mgmt_list:
            execute_brain_pending_cancels(pending_mgmt_list)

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
        attribution = {"schema_version": ONLINE_STRATEGY_MODE, "strategy_mode": ONLINE_STRATEGY_MODE}
        if strategy:
            attribution.update(strategy_version=strategy.get("id"), strategy_exit_policy=strategy.get("exit_policy"))
            for key in ("position_handoff", "counter_4h_policy"):
                if strategy.get(key):
                    attribution[key] = strategy[key]
        for row in standard_cache.values():
            if isinstance(row, dict) and isinstance(row.get("decision"), dict):
                row["decision"].update(attribution)
        for inst_id, plans in watch_states.items():
            if plans and inst_id in standard_cache:
                standard_cache[inst_id]["entry_watches"] = {"scope": watch_scope, "plans": plans}

        full_prompt_text = _build_effective_prompt_text(
            effective_system_prompt=sys_prompt_used, policy_version=policy_version,
            time_str=time_str, prompt=user_prompt_used)

        cycle_id = _record_dispatch_trace(
            runtime_context=runtime_context,
            packages=packages,
            strategy=strategy,
            brain_output=brain_output,
            standard_cache=standard_cache,
            pos_mgmt_list=pos_mgmt_list,
            macro_summary=macro_summary,
            full_prompt_text=full_prompt_text,
            raw_res=raw_res,
            t0=t0,
            time_mod=time,
            os_mod=os,
        )
        if cycle_id and isinstance(standard_cache, dict):
            from astra_backend.trace_store import TraceStore

            for inst_id, row in standard_cache.items():
                if isinstance(row, dict) and isinstance(row.get("decision"), dict):
                    decision = row["decision"]
                    decision["cycle_id"] = cycle_id
                    if decision.get("action") in ("BUY_LONG", "SELL_SHORT"):
                        decision["decision_intent_id"] = TraceStore.make_intent_id(
                            cycle_id, inst_id, "entry", decision["action"],
                        )

        # 整档覆盖与 trader 的 venue-decision 读-改-写互斥
        # （astra_backend.file_locks，同锁文件路径即同临界区），防互相回退。
        from astra_backend.file_locks import file_lock
        with file_lock(AI_DECISION_CACHE_FILE):
            atomic_write_json(AI_DECISION_CACHE_FILE, standard_cache)
        atomic_write_json(AI_POSITION_MANAGEMENT_FILE, {
            "timestamp": int(time.time()),
            "time_str": time_str,
            "policy_version": policy_version,
            "policy_hash": policy_hash,
            **({"strategy_version": strategy.get("id")} if strategy else {}),
            **({"strategy_exit_policy": strategy.get("exit_policy")} if strategy and strategy.get("exit_policy") else {}),
            "schema_version": ONLINE_STRATEGY_MODE,
            **({"position_handoff": strategy.get("position_handoff")} if strategy and strategy.get("position_handoff") else {}),
            **({"cycle_id": cycle_id} if cycle_id else {}),
            "instructions": pos_mgmt_list
        })

        # Record durable history for Web Audit
        history_record = _build_history_record(
            time_str=time_str, policy_version=policy_version, policy_hash=policy_hash,
            policy_snapshot=policy_snapshot, policy_summary=policy_summary,
            macro_summary=macro_summary, council_status=council_status,
            ai_last_prompt=full_prompt_text, pos_mgmt_list=pos_mgmt_list,
            council_transcript=(brain_output.get("council_transcript")
                                if isinstance(brain_output, dict) else None),
            packages=packages, standard_cache=standard_cache,
        )
        if isinstance(history_record, dict):
            history_record.update(attribution)
            if cycle_id:
                history_record["cycle_id"] = cycle_id
            if isinstance(brain_output, dict) and brain_output.get("regime_conflicts"):
                history_record["regime_conflicts"] = brain_output["regime_conflicts"]

        history_list = []
        if os.path.exists(AI_DECISION_HISTORY_FILE):
            try:
                with open(AI_DECISION_HISTORY_FILE, "r", encoding="utf-8") as f:
                    history_list = json.load(f)
            except Exception:
                pass

        history_list.insert(0, history_record)
        history_list = history_list[:50] # Keep recent 50 rounds
        # 轻量化优化：首条(当前最新轮次)完整保留全景提示词用于排错审计；
        # 历史较旧轮次(idx >= 1)剔除重复庞大的 40KB prompt，缩减至前缀，大幅削减 90% 存储与反序列化开销
        for idx, item in enumerate(history_list):
            if idx > 0 and isinstance(item, dict) and "ai_last_prompt" in item:
                p_text = str(item["ai_last_prompt"])
                if len(p_text) > 500:
                    item["ai_last_prompt"] = p_text[:200] + "...(历史轮次已精简收敛)"

        atomic_write_json(AI_DECISION_HISTORY_FILE, history_list)

        latency = round(time.time() - t0, 2)
        telemetry.finish("success", raw_res, output_chars=len(content))
        print(f"[AI Brain Batch] ✅ 全标的池({len(packages)} 币种)全景决策完成 (耗时 {latency}s, 宏观基调: {macro_summary})")
        _record_cycle_health("ok")
        return standard_cache

    except Exception as e:
        telemetry.finish("failed", error=e)
        print(f"[AI Brain Batch] Error in batch inference: {e}")
        _record_cycle_health("failed", str(e))
        return None

