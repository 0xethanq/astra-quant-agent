"""主脑批次的 LLM 派发与决策落盘。

覆盖 LLM 请求、决策解析与校验、决策缓存/历史/持仓指令落盘及周期健康记录；
全部外部依赖由调用方通过 kw-only 参数注入。
"""
from __future__ import annotations

import logging
from pathlib import Path
from time import monotonic

from astra_backend.execution.cooldowns import recent_reentry_stops
from astra_backend.logging_setup import get_stdout_logger
from astra_backend.strategy_workbench import ONLINE_STRATEGY_MODE, require_online_strategy
from scripts.brain.dispatch_trace import (  # noqa: F401
    _load_v2_modules,
    _merge_raw_usage,
    _parse_brain_json,
    _record_dispatch_trace,
    _safe_num,
    _strip_json_fences,
)
from scripts.brain.dispatch_v3 import _dispatch_v3_and_persist_decisions
from scripts.brain.entry_watches import ENTRY_WATCH_PROMPT, load_entry_watches, reconcile_entry_watches

_logger = logging.getLogger(__name__)
_out_log = get_stdout_logger(__name__)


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
        _eff_mode = str((strategy or {}).get("mode") or "")
        if _eff_mode in ("candidate_portfolio_v3", "quant_pure"):
            return _dispatch_v3_and_persist_decisions(
                strategy=strategy,
                strategy_mode=_eff_mode,
                packages=packages,
                active_inst_ids=active_inst_ids,
                active_position_sides=active_position_sides,
                runtime_context=runtime_context,
                policy_hash=policy_hash,
                policy_snapshot=policy_snapshot,
                policy_summary=policy_summary,
                policy_version=policy_version,
                time_str=time_str,
                execute_llm_request=execute_llm_request,
                api_format=api_format,
                api_key=api_key,
                base_url=base_url,
                effort=effort,
                model_name=model_name,
                thinking_timeout=thinking_timeout,
                repair_json_object=repair_json_object,
                safe_float=safe_float,
                telemetry=telemetry,
                atomic_write_json=atomic_write_json,
                assemble_decision_cache=assemble_decision_cache,
                execute_brain_pending_cancels=execute_brain_pending_cancels,
                _normalize_position_management=_normalize_position_management,
                _build_history_record=_build_history_record,
                _record_cycle_health=_record_cycle_health,
                AI_DECISION_CACHE_FILE=AI_DECISION_CACHE_FILE,
                AI_DECISION_HISTORY_FILE=AI_DECISION_HISTORY_FILE,
                AI_POSITION_MANAGEMENT_FILE=AI_POSITION_MANAGEMENT_FILE,
                json=json,
                os=os,
                time=time,
            )
        sys_prompt_used = effective_system_prompt
        user_prompt_used = prompt
        schema_v2, addendum_fn, build_repair_fn, validate_v2_fn, _ = _load_v2_modules()
        pool_inst_ids = [
            str(p.get("instId") or "").strip()
            for p in (packages or ())
            if isinstance(p, dict) and str(p.get("instId") or "").strip()
        ]
        try:
            from astra_backend.brain.portfolio_v2 import build_portfolio_v2_json_schema
            req_schema_v2 = build_portfolio_v2_json_schema(pool_inst_ids) if pool_inst_ids else schema_v2
        except Exception as exc:
            _logger.debug("Falling back to static PortfolioPlanV2 schema: %s", exc)
            req_schema_v2 = schema_v2
        _prompt_text = str(sys_prompt_used or "")
        _is_en_prompt = (
            ("Role:" in _prompt_text or "PortfolioPlanV2" in _prompt_text or "You are " in _prompt_text)
            and "【" not in _prompt_text[:600]
        )
        if not _is_en_prompt and "【15m 箱体均值回归】" not in _prompt_text:
            sys_prompt_used = _prompt_text + addendum_fn()

        ctx = runtime_context if isinstance(runtime_context, dict) else {}
        watch_scope = {key: ctx.get(key) for key in ("account_key", "venue", "environment")}
        watch_scope["strategy_version"] = (strategy or {}).get("id")
        watch_enabled = all(watch_scope.values()) and watch_scope["environment"] != "unknown"
        watch_as_of_ms = int(_safe_num(ctx.get("as_of_ms")) or t0 * 1000)
        prior_watches = {}
        reentry_stops = {}
        reentry_corrupt = False
        if watch_enabled:
            reentry_stops, reentry_corrupt = recent_reentry_stops(
                Path(AI_DECISION_CACHE_FILE).with_name("stop_cooldown.json"),
                environment=watch_scope["environment"], account=watch_scope["account_key"], now_ms=watch_as_of_ms,
            )
            if reentry_corrupt:
                _out_log.warning("[AI Brain Batch] stop_cooldown.json 不可读/损坏，按 fail-closed 禁止绕过重入观察门禁")
            prior_watches = load_entry_watches(
                AI_DECISION_CACHE_FILE, watch_scope, packages, now_ms=watch_as_of_ms, reentry_stops=reentry_stops,
            )
            if not _is_en_prompt:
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

        def validate_plan(
            parsed,
            report_range_mismatch_error: bool = False,
            report_omitted_decisions_error: bool = False,
        ):
            import inspect as _inspect
            import scripts.risk_constants as _rc
            _min_lev = int(_safe_num(ctx.get("min_leverage")) or max(1, int(round(float(_rc.MIN_LEVERAGE or 1)))))
            _max_lev = int(_safe_num(ctx.get("max_leverage")) or max(_min_lev, int(round(float(_rc.MAX_LEVERAGE or 5)))))
            val_kwargs = {
                "packages": packages,
                "active_inst_ids": active_inst_ids,
                "usdt_available": _safe_num(ctx.get("usdt_available")) or None,
                "min_leverage": _min_lev,
                "max_leverage": _max_lev,
                "min_net_rr": _safe_num(ctx.get("min_net_rr")) or 1.2,
                "strict_v2": True,
            }
            if report_range_mismatch_error or report_omitted_decisions_error:
                try:
                    sig = _inspect.signature(validate_v2_fn)
                    has_var_kw = any(
                        p.kind == _inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                    )
                    if report_range_mismatch_error and (
                        "report_range_mismatch_error" in sig.parameters or has_var_kw
                    ):
                        val_kwargs["report_range_mismatch_error"] = True
                    if report_omitted_decisions_error and (
                        "report_omitted_decisions_error" in sig.parameters or has_var_kw
                    ):
                        val_kwargs["report_omitted_decisions_error"] = True
                except (TypeError, ValueError) as exc:
                    _logger.debug("Ignored signature inspection error on validate_v2_fn: %s", exc)
            norm, errors = validate_v2_fn(parsed, **val_kwargs)
            if not isinstance(parsed, dict) or parsed.get("schema_version") != ONLINE_STRATEGY_MODE:
                errors.insert(0, f"schema_version must be {ONLINE_STRATEGY_MODE}")
            return norm, errors

        def _is_soft_repair_error(err: Any) -> bool:
            msg = str(err)
            return (
                "without matching range_setup_15m" in msg
                or "decisions missing pool instruments" in msg
                or "decisions missing summary_reason" in msg
            )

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
            from astra_backend.strategy_suite import council_for_version
            c_cfg = council_for_version(strategy, load_council_config())
            council_enabled = (
                bool(strategy.get("council_enabled"))
                if strategy
                else bool(c_cfg.get("enabled"))
            )
        except Exception:
            council_enabled = False

        council_status = {"ran": False, "reason": "未启用（后台投委会开关关闭）"}
        council_failed_fallback = False
        if council_enabled:
            council_status = {"ran": False, "reason": "辩论未返回"}
            _out_log.info("[AI Brain Council] 🏛️ 多模型委员会已开启，正在启动各专家参谋现场辩论与首席仲裁...")
            try:
                # 席位提示词里的 {{account_balance}}/{{market_matrix}}/{{trading_memory}}
                # 等占位符此前从不渲染（render_variables 在委员会全文 0 次）→ 模型只看得到花括号。
                # 这里把本轮真实运行上下文交给委员会，让席位提示词与交易提示词同源渲染。
                import inspect as _inspect
                debate_kwargs = {
                    "market_prompt": prompt,
                    "original_system_prompt": sys_prompt_used,
                    "timeout": min(float(c_cfg.get("timeout_seconds", 240.0)),
                                   request_budget("council").get("total_timeout", float("inf"))),
                    "runtime_context": runtime_context,
                    "portfolio_v2": True,
                }
                if (strategy or {}).get("suite"):
                    debate_kwargs["suite_config"] = c_cfg
                if pool_inst_ids:
                    try:
                        _dsig = _inspect.signature(execute_council_debate)
                        if "target_inst_ids" in _dsig.parameters or any(
                            p.kind == _inspect.Parameter.VAR_KEYWORD for p in _dsig.parameters.values()
                        ):
                            debate_kwargs["target_inst_ids"] = pool_inst_ids
                    except (TypeError, ValueError) as exc:
                        _logger.debug("Ignored signature inspection error on execute_council_debate: %s", exc)
                brain_output, council_transcript = execute_council_debate(**debate_kwargs)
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
                _out_log.info(
                    "[AI Brain Council] ✅ 委员会辩论与终审完成，耗时: %sms（参谋 %s/%s 提案有效）",
                    council_status["duration_ms"],
                    council_status["advisors_ok"],
                    council_status["advisors_total"],
                )
            except Exception as e:
                council_status = {"ran": False, "reason": f"{type(e).__name__}: {str(e)[:300]}"}
                _out_log.warning("[AI Brain Council] ⚠️ 委员会决策超时或异常: %s，自动降级为单模型极速决策！", e)
                brain_output = None
                council_failed_fallback = True

        if brain_output is None:
            _out_log.info(
                "[AI Brain Batch] 🚀 正在发起单次全市场大模型宏观决策推演 (%s / %s / 思考上限 %.0fs)...",
                model_name,
                api_format,
                thinking_timeout,
            )
            req_response_format = {
                "type": "json_schema",
                "json_schema": {"name": "portfolio_plan_v2", "strict": False, "schema": req_schema_v2},
            }
            if council_failed_fallback:
                _fb_timeout = max(45.0, float(thinking_timeout or 90.0) * 0.5)
                if deadline is not None:
                    deadline = max(deadline, monotonic() + _fb_timeout + 15.0)
                _initial_budget = {"allow_fallback": False, "total_timeout": _fb_timeout}
                _initial_timeout = _fb_timeout
            else:
                _initial_budget = request_budget("initial_call")
                _initial_timeout = thinking_timeout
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
                    timeout=_initial_timeout,
                    **_initial_budget,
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
                brain_output, errors = validate_plan(
                    parsed,
                    report_range_mismatch_error=bool(execute_llm_request),
                    report_omitted_decisions_error=bool(execute_llm_request),
                )
            except ValueError as parse_error:
                errors = [str(parse_error)]

            if errors and execute_llm_request:
                soft_only_errors = isinstance(brain_output, dict) and all(_is_soft_repair_error(e) for e in errors)
                initial_brain_output = brain_output if soft_only_errors else None
                repair_user_prompt = build_repair_fn(errors, content)
                _out_log.warning("[AI Brain Batch] PortfolioPlanV2 结构修复重推 (errors=%s)", len(errors))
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
                try:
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
                    brain_output, errors = validate_plan(
                        parsed,
                        report_range_mismatch_error=False,
                        report_omitted_decisions_error=False,
                    )
                    if errors and initial_brain_output is not None:
                        _out_log.warning(
                            "[AI Brain Batch] PortfolioPlanV2 软修复重试结果未通过校验，按 fail-soft 保留首轮合法结果: %s",
                            "; ".join(errors[:2]),
                        )
                        brain_output = initial_brain_output
                        errors = []
                except Exception as repair_exc:
                    if soft_only_errors and isinstance(initial_brain_output, dict):
                        _out_log.warning(
                            "[AI Brain Batch] PortfolioPlanV2 软修复重推失败，按 fail-soft 保留首轮校验结果: %s",
                            repair_exc,
                        )
                        brain_output = initial_brain_output
                        errors = []
                    else:
                        raise
            if errors:
                raise ValueError("Invalid PortfolioPlanV2: " + "; ".join(errors[:3]))

        request_budget("post_call")
        watch_states = {}
        completed_ms = int(time.time() * 1000)
        if watch_enabled:
            watch_states = reconcile_entry_watches(
                brain_output, prior_watches, packages, active_inst_ids=active_inst_ids,
                now_ms=watch_as_of_ms, completed_ms=completed_ms,
                reentry_stops=reentry_stops, reentry_corrupt=reentry_corrupt,
            )
        from astra_backend.direction_review.guard import (
            annotate_and_apply_direction_guard,
            direction_pause_enabled,
            pullback_breadth_no_ioc_enabled,
        )
        if direction_pause_enabled() or pullback_breadth_no_ioc_enabled():
            _dr_ctx = runtime_context if isinstance(runtime_context, dict) else {}
            annotate_and_apply_direction_guard(
                plan=brain_output,
                packages=packages,
                venue=str(_dr_ctx.get("venue") or ""),
                account_key=str(_dr_ctx.get("account_key") or ""),
                environment=str(_dr_ctx.get("environment") or ""),
                strategy_version_id=str((strategy or {}).get("id") or ""),
                as_of_ms=int(watch_as_of_ms or completed_ms),
                completed_ms=completed_ms,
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
            council_transcript=council_transcript if council_status["ran"] else None,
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
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                _logger.warning("Failed to read existing ai_decision_history: %s", exc)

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
        _out_log.info(
            "[AI Brain Batch] ✅ 全标的池(%s 币种)全景决策完成 (耗时 %ss, 宏观基调: %s)",
            len(packages),
            latency,
            macro_summary,
        )
        _record_cycle_health("ok")
        return standard_cache

    except Exception as e:
        telemetry.finish("failed", error=e)
        _out_log.error("[AI Brain Batch] Error in batch inference: %s", e)
        _record_cycle_health("failed", str(e))
        return None

