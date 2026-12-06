"""主脑批次的 LLM 派发与决策落盘。

覆盖 LLM 请求、决策解析与校验、决策缓存/历史/持仓指令落盘及周期健康记录；
全部外部依赖由调用方通过 kw-only 参数注入。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional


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
        raw_res = None
        brain_output = None
        content = ""
        skipped_llm = False
        sys_prompt_used = effective_system_prompt
        user_prompt_used = prompt

        mode = (strategy or {}).get("mode")
        try:
            try:
                from scripts.risk_constants import trading_parameter as _disp_tp
            except ImportError:
                from risk_constants import trading_parameter as _disp_tp
            quant_veto_enabled = bool(int(_disp_tp("ASTRA_QUANT_VETO_ENABLED") or 0)) if not mode else mode == "hybrid"
        except Exception:
            quant_veto_enabled = False

        if quant_veto_enabled or mode == "quant":
            try:
                from scripts.brain.veto import (
                    build_no_candidate_output,
                    build_veto_prompts,
                    merge_veto_results,
                )
            except ImportError:
                from brain.veto import (
                    build_no_candidate_output,
                    build_veto_prompts,
                    merge_veto_results,
                )
            from scripts.factors.strategy_rules import evaluate_rule_pool

            all_signals, veto_candidates, btc_ret_14d = evaluate_rule_pool(
                packages,
                (strategy or {}).get("rules"),
                min_net_rr=float(_disp_tp("ASTRA_MIN_RISK_REWARD")),
                max_gross_rr=float(_disp_tp("ASTRA_MAX_RISK_REWARD")),
                entry_policy=(strategy or {}).get("entry_policy", "original"),
            )
            if mode == "quant":
                reviews = {candidate["instId"]: {"verdict": "APPROVE"} for candidate in veto_candidates}
                brain_output = merge_veto_results(all_signals, {
                    "veto_reviews": reviews, "macro_assessment": "确定性量化规则扫描完成",
                }, packages)
                for inst_id, decision in brain_output["decisions"].items():
                    decision.pop("veto_verdict", None)
                    decision.pop("veto_risk_scale", None)
                    decision["summary_reason"] = all_signals[inst_id].get("summary_reason", "")
                    decision["market_structure"] = "确定性量化规则"
                council_status = {"ran": False, "reason": "确定性量化策略"}
                skipped_llm = True
                user_prompt_used = "[Quant strategy: no model request]"
            elif not veto_candidates:
                council_status: Dict[str, Any] = {
                    "ran": False,
                    "reason": "量化双引擎(4H)本轮无候选信号（零Token跳过）",
                }
                brain_output = build_no_candidate_output(all_signals, btc_ret_14d, time_str)
                content = json.dumps(brain_output, ensure_ascii=False)
                skipped_llm = True
                user_prompt_used = f"[4H Quant Scan ZERO CANDIDATES @ {time_str}] BTC_14D={btc_ret_14d}"
                print(f"[Quant Veto] ⏭️ 4H 双引擎全池零触发 (BTC 14D={btc_ret_14d})，零 Token 跳过大模型调用")
            else:
                council_status = {
                    "ran": False,
                    "reason": "量化否决官模式：单模型快速风控终审",
                }
                veto_sys, veto_user = build_veto_prompts(
                    veto_candidates,
                    all_signals,
                    packages,
                    active_inst_ids,
                    active_position_sides,
                    btc_ret_14d,
                    time_str,
                )
                sys_prompt_used = veto_sys
                user_prompt_used = veto_user
                cand_names = ", ".join(f"{c['name']}:{c['setup_type']}({c['action']})" for c in veto_candidates)
                print(f"[Quant Veto] 🛡️ 4H 双引擎触发 {len(veto_candidates)} 候选 [{cand_names}] -> 召回 {model_name} 风险否决官...")
                if execute_llm_request:
                    content, _, usage_dict, _ = execute_llm_request(
                        messages=[
                            {"role": "system", "content": veto_sys},
                            {"role": "user", "content": veto_user},
                        ],
                        model=model_name,
                        base_url=base_url,
                        api_key=api_key,
                        api_format=api_format,
                        reasoning_effort=effort,
                        temperature=0.1,
                        response_format={"type": "json_object"},
                        timeout=thinking_timeout,
                        **({"allow_fallback": False} if strategy else {}),
                    )
                    raw_res = {"usage": usage_dict} if isinstance(usage_dict, dict) else {}
                else:
                    payload = {
                        "model": model_name,
                        "messages": [
                            {"role": "system", "content": veto_sys},
                            {"role": "user", "content": veto_user},
                        ],
                        "temperature": 0.1,
                        "response_format": {"type": "json_object"},
                    }
                    if effort not in ("none", "auto"):
                        payload["reasoning_effort"] = effort
                    req = urllib.request.Request(
                        f"{base_url}/chat/completions",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
                    )
                    with urllib.request.urlopen(req, timeout=thinking_timeout) as resp:
                        res = json.loads(resp.read().decode("utf-8"))
                        content = res["choices"][0]["message"]["content"].strip()
                        raw_res = res

                if content.startswith("```json"):
                    content = content[7:]
                if content.startswith("```"):
                    content = content[3:]
                if content.endswith("```"):
                    content = content[:-3]
                try:
                    parsed_veto = json.loads(content.strip())
                except ValueError as parse_error:
                    try:
                        parsed_veto, _repair_report = repair_json_object(content=content)
                    except ValueError:
                        raise parse_error
                if not isinstance(parsed_veto, dict):
                    raise ValueError("LLM veto response root must be an object")
                brain_output = merge_veto_results(all_signals, parsed_veto, packages)
        else:
            # Transparent check: is Multi-Agent Council enabled?
            council_enabled = False
            try:
                from astra_backend.council_manager import load_council_config, execute_council_debate
                c_cfg = load_council_config()
                council_enabled = not strategy and bool(c_cfg.get("enabled"))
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
                        original_system_prompt=effective_system_prompt,
                        timeout=float(c_cfg.get("timeout_seconds", 240.0)),
                        runtime_context=runtime_context,
                    )
                    if brain_output is not None:
                        content = json.dumps(brain_output, ensure_ascii=False)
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
                if execute_llm_request:
                    content, _, usage_dict, _ = execute_llm_request(
                        messages=[
                            {"role": "system", "content": effective_system_prompt},
                            {"role": "user", "content": prompt}
                        ],
                        model=model_name,
                        base_url=base_url,
                        api_key=api_key,
                        api_format=api_format,
                        reasoning_effort=effort,
                        temperature=0.2,
                        response_format={"type": "json_object"},
                        timeout=thinking_timeout,
                        **({"allow_fallback": False} if strategy else {}),
                    )
                    raw_res = {"usage": usage_dict} if isinstance(usage_dict, dict) else {}
                else:
                    payload = {
                        "model": model_name,
                        "messages": [
                            {"role": "system", "content": effective_system_prompt},
                            {"role": "user", "content": prompt}
                        ],
                        "temperature": 0.2,
                        "response_format": {"type": "json_object"}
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

                if content.startswith("```json"): content = content[7:]
                if content.startswith("```"): content = content[3:]
                if content.endswith("```"): content = content[:-3]

                try:
                    brain_output = json.loads(content.strip())
                except ValueError as parse_error:
                    # 容错修复常见 JSON 格式问题；修不动时抛出原始错误以维持 fail-closed
                    try:
                        brain_output, _repair_report = repair_json_object(content=content)
                    except ValueError:
                        raise parse_error
                if not isinstance(brain_output, dict):
                    raise ValueError("LLM response root must be an object")
        decisions_dict = brain_output.get("decisions", {})
        pos_mgmt_list = brain_output.get("position_management", [])
        macro_summary = str(brain_output.get("macro_assessment", "宏观中性震荡"))[:120]
        if not isinstance(decisions_dict, dict):
            decisions_dict = {}
        if mode == "llm":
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
        if isinstance(pending_mgmt_list, list):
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
        if strategy:
            for row in standard_cache.values():
                row["decision"].update(strategy_version=strategy["id"], strategy_mode=mode,
                                       strategy_exit_policy=strategy["exit_policy"])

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
            **({"strategy_version": strategy["id"]} if strategy else {}),
            "instructions": pos_mgmt_list
        })

        # Record durable history for Web Audit
        full_prompt_text = _build_effective_prompt_text(
            effective_system_prompt=sys_prompt_used, policy_version=policy_version,
            time_str=time_str, prompt=user_prompt_used)
        history_record = _build_history_record(
            time_str=time_str, policy_version=policy_version, policy_hash=policy_hash,
            policy_snapshot=policy_snapshot, policy_summary=policy_summary,
            macro_summary=macro_summary, council_status=council_status,
            ai_last_prompt=full_prompt_text, pos_mgmt_list=pos_mgmt_list,
            council_transcript=(brain_output.get("council_transcript")
                                if isinstance(brain_output, dict) else None),
            packages=packages, standard_cache=standard_cache,
        )
        if strategy:
            history_record.update(strategy_version=strategy["id"], strategy_mode=mode)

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
        if not skipped_llm:
            telemetry.finish("success", raw_res, output_chars=len(content))
        print(f"[AI Brain Batch] ✅ 全标的池({len(packages)} 币种)全景决策完成 (耗时 {latency}s, 宏观基调: {macro_summary})")
        _record_cycle_health("ok")
        return standard_cache

    except Exception as e:
        if not strategy or strategy["mode"] != "quant":
            telemetry.finish("failed", error=e)
        print(f"[AI Brain Batch] Error in batch inference: {e}")
        _record_cycle_health("failed", str(e))
        return None

