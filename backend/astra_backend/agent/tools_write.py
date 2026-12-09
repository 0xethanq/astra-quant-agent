"""写操作提案构造工具：所有变更必须先经服务端校验并生成结构化 Diff 提案，绝不绕过确认直接落盘。"""
from __future__ import annotations

import copy
import difflib
import json
import re
import uuid
from typing import Any, Dict, List, Optional

from astra_backend import dependencies as deps
from astra_backend.strategy_workbench import (
    ONLINE_STRATEGY_MODE,
    OnlineStrategyDraft,
    account_key,
    diff_versions,
    freeze_draft,
    get_version,
    list_versions,
    public_version,
    require_online_strategy,
)


def _item_id() -> str:
    return f"item_{uuid.uuid4().hex[:10]}"


def _combined_prompt_text_for_diff(version: Dict[str, Any]) -> str:
    parts: List[str] = []
    snap = version.get("prompt_snapshot")
    if isinstance(snap, dict):
        sys_txt = str(snap.get("trading_system") or "").strip()
        if sys_txt:
            parts.append(f"[trading_system]\n{sys_txt}")
    ovr = str(version.get("prompt_override") or "").strip()
    if ovr:
        parts.append(f"[prompt_override]\n{ovr}")
    return "\n\n".join(parts)


def _propose_strategy_version(args: Dict[str, Any]) -> Dict[str, Any]:
    spec = freeze_draft(OnlineStrategyDraft.model_validate(args))
    return {
        "id": _item_id(), "domain": "strategy", "action": "create_version",
        "title": f"保存策略草案 · {spec['name']}", "reason": "",
        "payload": spec, "diff_type": "kv", "high_risk": False, "required_phrase": "",
        "diff": [{"field": key, "label": key, "before": "—",
                  "after": json.dumps(value, ensure_ascii=False) if isinstance(value, dict) else str(value)}
                 for key, value in public_version(spec).items() if value is not None],
    }


def _propose_llm_strategy_version(args: Dict[str, Any]) -> Dict[str, Any]:
    mode = str(args.get("mode") or ONLINE_STRATEGY_MODE).strip()
    hypothesis = str(args.get("hypothesis") or "").strip()
    evidence = str(args.get("evidence") or "").strip()
    draft_input: Dict[str, Any] = {
        key: args[key]
        for key in (
            "name", "cadence_minutes", "exit_policy", "counter_4h_policy",
            "council_enabled", "prompt_profile_id", "prompt_instruction",
            "parent_version_id", "risk_overrides", "wakeup_policy",
            "schema_version", "position_handoff",
        )
        if args.get(key) is not None
    }
    draft_input["mode"] = mode
    if hypothesis:
        draft_input["hypothesis"] = hypothesis
    spec = freeze_draft(OnlineStrategyDraft.model_validate(draft_input))
    pub_spec = public_version(spec)
    parent_id = spec.get("parent_version_id")
    unified_lines: List[str] = []
    diffs: List[Dict[str, Any]] = []
    if parent_id:
        parent = get_version(str(parent_id))
        pub_parent = public_version(parent)
        for field in (
            "name", "mode", "schema_version", "cadence_minutes", "exit_policy",
            "counter_4h_policy", "council_enabled", "prompt_profile_id",
            "risk_overrides", "hypothesis", "parent_version_id",
        ):
            if pub_parent.get(field) != pub_spec.get(field):
                diffs.append({
                    "field": field,
                    "label": field,
                    "before": json.dumps(pub_parent.get(field), ensure_ascii=False) if isinstance(pub_parent.get(field), dict) else str(pub_parent.get(field) if pub_parent.get(field) is not None else "—"),
                    "after": json.dumps(pub_spec.get(field), ensure_ascii=False) if isinstance(pub_spec.get(field), dict) else str(pub_spec.get(field) if pub_spec.get(field) is not None else "—"),
                })
        unified_lines = list(difflib.unified_diff(
            _combined_prompt_text_for_diff(parent).splitlines(),
            _combined_prompt_text_for_diff(spec).splitlines(),
            fromfile=f"parent:{parent_id}",
            tofile=f"candidate:{spec['name']}",
            lineterm="",
        ))
        if unified_lines:
            diffs.append({
                "field": "prompt_diff",
                "label": "提示词 Unified Diff",
                "before": str(parent.get("prompt_override") or ""),
                "after": "\n".join(unified_lines),
            })
    if not diffs:
        diffs = [
            {
                "field": key,
                "label": key,
                "before": "—",
                "after": json.dumps(value, ensure_ascii=False) if isinstance(value, dict) else str(value),
            }
            for key, value in pub_spec.items() if value is not None
        ]
        unified_lines = list(difflib.unified_diff(
            [],
            _combined_prompt_text_for_diff(spec).splitlines(),
            fromfile="none",
            tofile=f"candidate:{spec['name']}",
            lineterm="",
        ))

    return {
        "id": _item_id(),
        "domain": "strategy",
        "action": "create_version",
        "title": f"保存 LLM 策略候选 · {spec['name']}",
        "reason": hypothesis or evidence,
        "evidence": evidence,
        "payload": spec,
        "diff_type": "kv",
        "unified_diff": unified_lines,
        "high_risk": False,
        "required_phrase": "",
        "diff": diffs,
    }


def _propose_strategy_activation(args: Dict[str, Any]) -> Dict[str, Any]:
    version_id = str(args.get("version_id") or "").strip()
    if not version_id:
        raise ValueError("请提供要发布的 V2 版本 ID")
    reason = str(args.get("reason") or args.get("evidence") or "").strip()
    evidence = str(args.get("evidence") or "").strip()
    account = account_key()
    account_mode = account.split(":", 2)[1] if ":" in account else "demo"
    listing = list_versions(account)
    expected_version = listing.get("active_version")
    if expected_version == version_id:
        raise ValueError("目标策略版本已处于当前激活状态，无需重复发布")

    target_meta = public_version(require_online_strategy(get_version(version_id)))
    diffs: List[Dict[str, Any]] = [{
        "field": "active_version",
        "label": "激活版本",
        "before": str(expected_version or "default(builtin)"),
        "after": version_id,
    }]
    unified_diff: List[str] = []
    if expected_version is not None:
        dv = diff_versions(expected_version, version_id)
        for fd in dv.get("field_diffs") or []:
            diffs.append({
                "field": str(fd["field"]),
                "label": str(fd["field"]),
                "before": json.dumps(fd["before"], ensure_ascii=False) if isinstance(fd["before"], (dict, list)) else str(fd["before"]),
                "after": json.dumps(fd["after"], ensure_ascii=False) if isinstance(fd["after"], (dict, list)) else str(fd["after"]),
            })
        for rd in dv.get("risk_diffs") or []:
            diffs.append({
                "field": str(rd["key"]),
                "label": str(rd["key"]),
                "before": str(rd["before"]),
                "after": str(rd["after"]),
            })
        unified_diff = list(dv.get("prompt_diff") or [])

    is_live = account_mode == "live"
    warnings = [f"作用账户：{account}（{'实盘 LIVE' if is_live else '模拟 DEMO'}）"]
    validation_evidence: Optional[Dict[str, Any]] = None
    try:
        from astra_backend.strategy_replay_jobs import get_replay_job, list_replay_jobs

        for job_meta in list_replay_jobs():
            if job_meta.get("status") != "completed":
                continue
            req = job_meta.get("request") if isinstance(job_meta.get("request"), dict) else {}
            if version_id not in (req.get("version_ids") or []):
                continue
            full_job = get_replay_job(str(job_meta.get("id") or ""))
            rep = full_job.get("report") if isinstance(full_job.get("report"), dict) else {}
            arm = next((a for a in (rep.get("arms") or []) if isinstance(a, dict) and a.get("version_id") == version_id), None)
            if isinstance(arm, dict):
                m = arm.get("metrics") or {}
                rob = arm.get("robustness") or {}
                gate = rob.get("activation_gate") if isinstance(rob.get("activation_gate"), dict) else {}
                validation_evidence = {
                    "job_id": full_job.get("id"),
                    "data_from": rep.get("data_from"),
                    "data_until_exclusive": rep.get("data_until_exclusive"),
                    "total_trades": m.get("total_trades", 0),
                    "total_return_pct": m.get("total_return_pct", 0.0),
                    "max_drawdown_pct": m.get("max_drawdown_pct", 0.0),
                    "dsr": (rob.get("deflated_sharpe") or {}).get("dsr"),
                    "weekly_ci95_low_pct": (rob.get("weekly_bootstrap") or {}).get("ci95_return_low_pct"),
                    "weekly_ci95_high_pct": (rob.get("weekly_bootstrap") or {}).get("ci95_return_high_pct"),
                    "turnover_ratio": rob.get("turnover_ratio"),
                    "gate_passed": gate.get("passed"),
                    "gate_warnings": list(gate.get("warnings") or []),
                }
                if gate and not gate.get("passed"):
                    warnings.extend(gate.get("warnings") or [])
                break
    except Exception:
        validation_evidence = None

    if validation_evidence is None:
        warnings.append("未找到该版本已完成的回放验证报告，建议先在工作台运行回放与防过拟合评估。")

    gate_failed = bool(validation_evidence is None or validation_evidence.get("gate_passed") is False)
    precheck = {
        "kind": "strategy_activation",
        "status": "warn" if gate_failed else "pass",
        "gate_passed": not gate_failed,
        "summary": (
            "未检测到通过防过拟合门禁的回放验证报告，建议先在策略工作台完成回放校验。"
            if gate_failed
            else "已通过防过拟合回放验证门禁。"
        ),
        "warnings": list(warnings),
    }
    return {
        "id": _item_id(),
        "domain": "strategy",
        "action": "activate_version",
        "title": f"发布激活策略 · {target_meta['name']}",
        "reason": reason or evidence,
        "evidence": evidence,
        "validation_evidence": validation_evidence,
        "precheck": precheck,
        "payload": {
            "account_scope": account,
            "version_id": version_id,
            "expected_version": expected_version,
            "reason": reason,
        },
        "diff_type": "kv",
        "unified_diff": unified_diff,
        "high_risk": is_live,
        "required_phrase": "PUBLISH LIVE STRATEGY" if is_live else "",
        "phrase_reason": (
            "实盘账户切换激活策略将直接影响下一周期实盘决策（且需确认回放防过拟合门禁指标）。"
            if is_live and gate_failed
            else ("实盘账户切换激活策略将直接影响下一周期实盘决策。" if is_live else "")
        ),
        "warnings": warnings,
        "diff": diffs,
    }


def _propose_strategy_rollback(args: Dict[str, Any]) -> Dict[str, Any]:
    raw_target = args.get("target_version_id")
    target_version_id = str(raw_target).strip() if raw_target else None
    steps = int(args.get("steps") or 1)
    if args.get("to_default"):
        raise ValueError("回滚需要指定或选取历史 V2 版本")
    reason = str(args.get("reason") or "").strip()
    account = account_key()
    account_mode = account.split(":", 2)[1] if ":" in account else "demo"
    listing = list_versions(account)
    current_version = listing.get("active_version")

    if target_version_id is not None:
        require_online_strategy(get_version(target_version_id))
        resolved = target_version_id
    else:
        if steps < 1:
            raise ValueError("steps 必须 >= 1")
        chain = listing["rollback_version_ids"]
        if steps > len(chain):
            raise ValueError(f"当前仅可回退 {len(chain)} 步历史版本")
        resolved = chain[steps - 1]

    if resolved == current_version:
        raise ValueError("目标回滚版本与当前激活版本一致")

    is_live = account_mode == "live"
    return {
        "id": _item_id(),
        "domain": "strategy",
        "action": "rollback_version",
        "title": f"策略版本回滚 -> {resolved}",
        "reason": reason or f"rollback(steps={steps})",
        "payload": {
            "account_scope": account,
            "target_version_id": resolved,
            "steps": steps,
            "expected_version": current_version,
            "reason": reason,
        },
        "diff_type": "kv",
        "high_risk": is_live,
        "required_phrase": "ROLLBACK LIVE STRATEGY" if is_live else "",
        "phrase_reason": "实盘账户回滚激活策略将立即切换下一周期决策策略。" if is_live else "",
        "warnings": [f"作用账户：{account}（{'实盘 LIVE' if is_live else '模拟 DEMO'}）"],
        "diff": [{
            "field": "active_version",
            "label": "回滚策略版本",
            "before": str(current_version or "default(builtin)"),
            "after": str(resolved or "default(builtin)"),
        }],
    }


def _propose_risk_update(args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend import risk_config
    from scripts.trader.confidence_sizing import confidence_tier_plan, describe_tier

    suite_id = str(args.get("suite_id") or "").strip()
    values = args.get("values") if isinstance(args.get("values"), dict) else {}
    reason = str(args.get("reason") or "").strip()

    merged: Dict[str, Any] = {}
    if suite_id:
        merged.update(risk_config.suite_values(suite_id))
    merged.update(values)
    if not merged:
        raise ValueError("未提供任何需要修改的风控参数或预设套件")

    normalized_str = risk_config.normalize(merged)
    before = risk_config.current_values()
    schema_by_key = {p["key"]: p for p in risk_config.schema().get("params") or []}

    diffs: List[Dict[str, Any]] = []
    parsed_updates: Dict[str, float | int] = {}
    for key, raw_str in normalized_str.items():
        p_meta = schema_by_key.get(key, {})
        val: float | int = int(float(raw_str)) if p_meta.get("type") == "int" else float(raw_str)
        prev = before.get(key)
        if prev is None or abs(float(prev) - float(val)) > 1e-9:
            parsed_updates[key] = val
            scale = float(p_meta.get("display_scale") or 1)
            unit = str(p_meta.get("unit") or "")
            diffs.append({
                "field": key,
                "label": str(p_meta.get("label") or key),
                "before": f"{round(float(prev) * scale, 4):g}{unit}" if prev is not None else "—",
                "after": f"{round(float(val) * scale, 4):g}{unit}",
            })

    suite_mode = risk_config.suite_order_mode(suite_id)
    if suite_mode:
        from astra_backend.config import settings

        if suite_mode == settings.order_mode:
            suite_mode = None
        else:
            diffs.append({"field": "ASTRA_ORDER_MODE", "label": "委托订单模式",
                          "before": settings.order_mode, "after": suite_mode})
    if not diffs:
        raise ValueError("目标风控参数与当前生效值完全一致，无需产生变更")

    high_risk = risk_config.high_risk_changes(parsed_updates)
    phrase = ""
    phrase_reason = ""
    warnings: List[str] = []
    candidate = {**before, **parsed_updates}
    old_plan, new_plan = confidence_tier_plan(before), confidence_tier_plan(candidate)
    if old_plan != new_plan:
        for prefix, plan in (("当前", old_plan), ("拟生效", new_plan)):
            warnings.append(f"{prefix}分档 · " + ("；".join(map(describe_tier, plan)) if plan else "关闭"))
    if {"ASTRA_MACRO_COUNTER_MIN_CONFIDENCE", "ASTRA_COUNTER_4H_MIN_CONFIDENCE",
        "ASTRA_MIN_ENTRY_CONFIDENCE", "ASTRA_MACRO_COUNTER_FILTER"} & parsed_updates.keys():
        effective = risk_config.macro_counter_min_confidence(candidate)
        if candidate["ASTRA_MACRO_COUNTER_FILTER"]:
            warnings.append(f"模拟盘和实盘共用。顺标的逆大盘首开生效门槛为 {effective:g}%。")
        else:
            warnings.append("模拟盘和实盘共用。大盘逆势过滤关闭。")
    if high_risk:
        phrase = risk_config.HIGH_RISK_PHRASE
        phrase_reason = "；".join(
            f"{i['label']} = {i['value'] * 100 if 'RATIO' in i['key'] else i['value']:g}"
            f"（极端阈值 {i['threshold'] * 100 if 'RATIO' in i['key'] else i['threshold']:g}）"
            for i in high_risk
        )
        warnings.append(f"命中极端风控区间，应用时需逐字确认：{phrase}")

    # 自动预验证：纯内存执行前后风控一致性冲突差分（绝不落盘）
    precheck: Dict[str, Any] = {
        "kind": "risk_audit",
        "status": "warn" if high_risk else "pass",
        "before_issues": 0,
        "after_issues": 0,
        "new_issues": [],
        "resolved_issues": [],
        "high_risk_count": len(high_risk),
    }
    try:
        from astra_backend.config import settings as _cfg_settings

        eff_order_mode = suite_mode or getattr(_cfg_settings, "order_mode", "limit")
        audit_before = risk_config.audit_risk_consistency(before, order_mode=getattr(_cfg_settings, "order_mode", "limit"))
        audit_after = risk_config.audit_risk_consistency(candidate, order_mode=eff_order_mode)
        b_issues = [x for x in (audit_before.get("issues") or []) if isinstance(x, dict)]
        a_issues = [x for x in (audit_after.get("issues") or []) if isinstance(x, dict)]
        b_codes = {str(x.get("code") or x.get("title") or "") for x in b_issues}
        a_codes = {str(x.get("code") or x.get("title") or "") for x in a_issues}
        new_issues = [
            {
                "code": str(x.get("code") or ""),
                "severity": str(x.get("severity") or "warning"),
                "title": str(x.get("title") or x.get("code") or ""),
                "detail": str(x.get("detail") or ""),
            }
            for x in a_issues
            if str(x.get("code") or x.get("title") or "") not in b_codes
        ]
        resolved_issues = [
            str(x.get("title") or x.get("code") or "")
            for x in b_issues
            if str(x.get("code") or x.get("title") or "") not in a_codes
        ]
        has_new_crit = any(i["severity"] in ("critical", "error") for i in new_issues)
        precheck.update({
            "before_issues": len(b_issues),
            "after_issues": len(a_issues),
            "new_issues": new_issues,
            "resolved_issues": resolved_issues,
            "status": "block_advised" if has_new_crit else ("warn" if (new_issues or high_risk) else "pass"),
        })
        for ni in new_issues:
            warnings.append(f"预检发现新增风控冲突 [{ni['severity']}]：{ni['title']}")
    except Exception:
        pass

    title = f"应用风控套件「{suite_id}」" if suite_id and not values else f"调整 {len(diffs)} 项风控参数"
    return {
        "id": _item_id(),
        "domain": "risk",
        "action": "update",
        "title": title,
        "reason": reason,
        "payload": {"suite_id": suite_id or None, "values": parsed_updates,
                    **({"order_mode": suite_mode} if suite_mode else {})},
        "diff_type": "kv",
        "diff": diffs,
        "warnings": warnings,
        "precheck": precheck,
        "high_risk": bool(high_risk),
        "required_phrase": phrase,
        "required_phrase_reason": phrase_reason,
    }


def _propose_risk_reset(args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend import risk_config
    from scripts.risk_constants import DEFAULTS

    reason = str(args.get("reason") or "").strip()
    before = risk_config.current_values()
    schema_by_key = {p["key"]: p for p in risk_config.schema().get("params") or []}
    diffs = []
    for k, default_v in DEFAULTS.items():
        if abs(float(before.get(k, default_v)) - float(default_v)) > 1e-9:
            p_meta = schema_by_key.get(k, {})
            scale = float(p_meta.get("display_scale") or 1)
            unit = str(p_meta.get("unit") or "")
            diffs.append({
                "field": k,
                "label": str(p_meta.get("label") or k),
                "before": f"{round(float(before[k]) * scale, 4):g}{unit}",
                "after": f"{round(float(default_v) * scale, 4):g}{unit}",
            })
    if not diffs:
        raise ValueError("当前所有风控参数已是出厂基线默认值，无需重置")
    return {
        "id": _item_id(),
        "domain": "risk",
        "action": "reset",
        "title": f"重置 {len(diffs)} 项自定义风控为出厂基线",
        "reason": reason,
        "payload": {},
        "diff_type": "kv",
        "diff": diffs,
        "warnings": ["该操作将清除所有自定义风控覆盖值并回退代码基线"],
        "high_risk": True,
        "required_phrase": "RESET RISK",
        "required_phrase_reason": "清除全部自定义风控参数覆盖值",
    }


def _propose_prompt_edit(args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend.prompt_views import EVOLUTION_USER_TEMPLATE, TRADING_USER_TEMPLATE
    from scripts.ai_brain_trader import SYSTEM_PROMPT
    from scripts.prompt_library import (
        TEMPLATE_KEYS,
        _clean_profile,
        demote_edited_base_modules,
        get_profile,
        load_library,
        pipeline_view,
        profile_history,
        validate_profile,
    )
    from scripts.self_improvement_engine import EVOLUTION_SYSTEM_PROMPT

    base_map = {
        "trading_system": SYSTEM_PROMPT,
        "trading_user": TRADING_USER_TEMPLATE,
        "evolution_system": EVOLUTION_SYSTEM_PROMPT,
        "evolution_user": EVOLUTION_USER_TEMPLATE,
    }
    action = str(args.get("action") or "edit_module").strip()
    reason = str(args.get("reason") or args.get("note") or "").strip()
    lib = load_library()
    profile_id = str(args.get("profile_id") or "").strip() or str(lib.get("active_profile_id") or "allpattern_swing")

    if action == "clone_profile":
        source_id = profile_id
        get_profile(source_id)  # 验证存在
        new_name = str(args.get("new_name") or "").strip()
        if not 1 <= len(new_name) <= 60:
            raise ValueError("克隆新方案的名称长度必须为 1~60 字符")
        desc = str(args.get("description") or "").strip()[:240]
        return {
            "id": _item_id(),
            "domain": "prompt",
            "action": "clone_profile",
            "title": f"克隆提示词方案「{new_name}」",
            "reason": reason,
            "payload": {"source_id": source_id, "name": new_name, "description": desc, "activate": bool(args.get("activate", False))},
            "diff_type": "kv",
            "diff": [
                {"field": "source_id", "label": "复制源方案", "before": source_id, "after": new_name},
                {"field": "activate", "label": "创建后激活", "before": "否", "after": "是" if args.get("activate") else "否"},
            ],
            "warnings": [],
            "high_risk": False,
            "required_phrase": "",
            "required_phrase_reason": "",
        }

    if action == "activate_profile":
        prof = get_profile(profile_id)
        if not prof.get("enabled", True):
            raise ValueError("目标提示词方案已停用，无法直接激活")
        cur_active = str(lib.get("active_profile_id") or "")
        if cur_active == profile_id:
            raise ValueError(f"方案 {profile_id} 已是当前激活方案")
        return {
            "id": _item_id(),
            "domain": "prompt",
            "action": "activate_profile",
            "title": f"切换激活提示词方案为「{prof.get('name', profile_id)}」",
            "reason": reason,
            "payload": {"profile_id": profile_id},
            "diff_type": "kv",
            "diff": [{"field": "active_profile_id", "label": "激活提示词方案", "before": cur_active, "after": profile_id}],
            "warnings": [],
            "high_risk": False,
            "required_phrase": "",
            "required_phrase_reason": "",
        }

    if action == "rollback_profile":
        rev_id = str(args.get("revision_id") or "").strip()
        hist = profile_history(profile_id)
        rev = next((h for h in hist if h.get("id") == rev_id), None)
        if not rev:
            raise ValueError(f"方案 {profile_id} 中未找到历史修订 {rev_id}")
        return {
            "id": _item_id(),
            "domain": "prompt",
            "action": "rollback_profile",
            "title": f"回滚提示词方案 {profile_id} 至修订 {rev_id}",
            "reason": reason,
            "payload": {"profile_id": profile_id, "revision_id": rev_id},
            "diff_type": "kv",
            "diff": [{"field": "revision_id", "label": "回滚目标修订", "before": "当前版本", "after": f"{rev_id} ({rev.get('created_at', '')})"}],
            "warnings": [],
            "high_risk": False,
            "required_phrase": "",
            "required_phrase_reason": "",
        }

    pipeline = str(args.get("pipeline") or "trading_system").strip()
    if pipeline not in TEMPLATE_KEYS:
        raise ValueError(f"无效管线名：{pipeline}")
    prof = get_profile(profile_id)
    modules = copy.deepcopy(pipeline_view(base_map[pipeline], prof, pipeline))
    mod_id = str(args.get("module_id") or "").strip()
    mod_title = str(args.get("module_title") or "").strip()

    if action == "add_module":
        title = mod_title or "自定义规则模块"
        content = str(args.get("content") or "").strip()
        if not content:
            raise ValueError("新增提示词模块内容不能为空")
        new_mod = {
            "id": f"module-{uuid.uuid4().hex[:10]}",
            "title": title[:100],
            "content": content,
            "enabled": True if args.get("enabled") is None else bool(args.get("enabled")),
            "locked": False,
            "source": "custom",
        }
        modules.append(new_mod)
        old_text = ""
        new_text = content
        target_label = f"{pipeline}/{title}"
    elif action in {"edit_module", "toggle_module"}:
        idx = next(
            (i for i, m in enumerate(modules) if (mod_id and m.get("id") == mod_id) or (mod_title and m.get("title") == mod_title)),
            None,
        )
        if idx is None:
            raise ValueError(f"在方案 {profile_id} 的 {pipeline} 管线中未找到指定模块（module_id={mod_id!r}, module_title={mod_title!r}）")
        target_mod = modules[idx]
        target_label = f"{pipeline}/{target_mod.get('title') or mod_id}"
        old_text = str(target_mod.get("content") or "")
        new_text = str(args["content"]).strip() if ("content" in args and args.get("content") is not None) else old_text
        if action == "toggle_module":
            new_enabled = bool(args["enabled"]) if args.get("enabled") is not None else not bool(target_mod.get("enabled", True))
            target_mod["enabled"] = new_enabled
            if not new_text:
                new_text = old_text
        else:
            if not new_text:
                raise ValueError("edit_module 必须提供非空 content")
            target_mod["content"] = new_text
            if args.get("enabled") is not None:
                target_mod["enabled"] = bool(args.get("enabled"))
    else:
        raise ValueError(f"不支持的提示词操作：{action}")

    # 用服务端同一条规范化 + 校验闸预先检查（如篡改只读 JSON Schema / 未知变量直接拒绝）
    pipelines_next = copy.deepcopy(prof.get("pipelines") or {})
    pipelines_next[pipeline] = demote_edited_base_modules(modules, base_map[pipeline], pipeline)
    cand = _clean_profile({**prof, "pipelines": pipelines_next}, profile_id)
    check = validate_profile(cand)
    if not check["valid"]:
        raise ValueError("；".join(check["errors"]))

    if action == "toggle_module" and old_text == new_text:
        diff_type = "kv"
        diff_data: Any = [{"field": target_label, "label": target_label, "before": "启用" if not modules[idx]["enabled"] else "停用", "after": "启用" if modules[idx]["enabled"] else "停用"}]
    else:
        diff_type = "text"
        diff_lines = list(difflib.unified_diff(
            old_text.splitlines(),
            new_text.splitlines(),
            fromfile=f"修改前 ({target_label})",
            tofile=f"修改后 ({target_label})",
            lineterm="",
            n=3,
        ))
        diff_data = "\n".join(diff_lines) if diff_lines else f"(仅变更模块启停状态: {target_label})"

    return {
        "id": _item_id(),
        "domain": "prompt",
        "action": action,
        "title": f"修改提示词：{target_label}（方案 {prof.get('name', profile_id)}）",
        "reason": reason,
        "payload": {
            "profile_id": profile_id,
            "pipeline": pipeline,
            "pipelines": {pipeline: pipelines_next[pipeline]},
            "note": reason or f"Agent 修改 {target_label}",
        },
        "diff_type": diff_type,
        "diff": diff_data,
        "warnings": list(check.get("warnings") or []),
        "high_risk": False,
        "required_phrase": "",
        "required_phrase_reason": "",
    }


def _propose_council_update(args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend.council.policy import VALID_CONSENSUS_MODES
    from astra_backend.council.roster import clamp_council_timeout, validate_council_roles, validate_seat_model_bindings
    from astra_backend.council_manager import load_council_config

    cur = load_council_config()
    nxt = copy.deepcopy(cur)
    diffs: List[Dict[str, Any]] = []
    reason = str(args.get("reason") or "").strip()

    if args.get("enabled") is not None:
        val = bool(args["enabled"])
        if val != bool(cur.get("enabled", False)):
            diffs.append({"field": "enabled", "label": "启用模型委员会", "before": str(bool(cur.get("enabled"))), "after": str(val)})
        nxt["enabled"] = val

    if args.get("consensus_mode"):
        mode = str(args["consensus_mode"]).strip().lower()
        if mode not in VALID_CONSENSUS_MODES:
            raise ValueError(f"无效共识模式：{mode}（可选：{', '.join(sorted(VALID_CONSENSUS_MODES))}）")
        if mode != cur.get("consensus_mode"):
            diffs.append({"field": "consensus_mode", "label": "共识模式", "before": str(cur.get("consensus_mode")), "after": mode})
        nxt["consensus_mode"] = mode

    if args.get("timeout_seconds") is not None:
        t_val = clamp_council_timeout(args["timeout_seconds"])
        if abs(float(cur.get("timeout_seconds", 240.0)) - t_val) > 1e-6:
            diffs.append({"field": "timeout_seconds", "label": "超时(秒)", "before": str(cur.get("timeout_seconds")), "after": str(t_val)})
        nxt["timeout_seconds"] = t_val

    role_updates = args.get("role_updates")
    if isinstance(role_updates, dict):
        roles = nxt.setdefault("roles", {})
        for rid, patch_data in role_updates.items():
            if not isinstance(patch_data, dict):
                continue
            if rid not in roles or not isinstance(roles[rid], dict):
                raise ValueError(f"模型委员会不存在席位：{rid}")
            for field_name in ("enabled", "weight", "model_id", "reasoning_effort", "temperature", "prompt", "name"):
                if field_name not in patch_data or patch_data[field_name] is None:
                    continue
                old_v = roles[rid].get(field_name)
                new_v = patch_data[field_name]
                if field_name == "weight":
                    new_v = min(1.0, max(0.05, float(new_v)))
                elif field_name == "temperature":
                    new_v = min(1.0, max(0.0, float(new_v)))
                if old_v != new_v:
                    before_disp = f"{str(old_v)[:80]}..." if field_name == "prompt" and len(str(old_v)) > 80 else str(old_v)
                    after_disp = f"{str(new_v)[:80]}..." if field_name == "prompt" and len(str(new_v)) > 80 else str(new_v)
                    diffs.append({"field": f"roles.{rid}.{field_name}", "label": f"席位 {rid} · {field_name}", "before": before_disp, "after": after_disp})
                roles[rid][field_name] = new_v

    if not diffs:
        raise ValueError("模型委员会配置与当前一致，无变更")

    prob = validate_council_roles(nxt.get("roles"))
    if prob:
        raise ValueError(f"模型委员会配置校验失败：{prob}")
    model_probs = validate_seat_model_bindings(nxt.get("roles"), cur.get("roles"))
    if model_probs:
        raise ValueError("；".join(model_probs))

    return {
        "id": _item_id(),
        "domain": "council",
        "action": "update",
        "title": f"更新模型委员会配置（{len(diffs)} 项）",
        "reason": reason,
        "payload": {
            "enabled": bool(nxt.get("enabled", False)),
            "consensus_mode": nxt.get("consensus_mode"),
            "timeout_seconds": nxt.get("timeout_seconds"),
            "roles": nxt.get("roles"),
        },
        "diff_type": "kv",
        "diff": diffs,
        "warnings": [],
        "high_risk": False,
        "required_phrase": "",
        "required_phrase_reason": "",
    }


def _propose_instrument_change(args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend.routers.risk import _holdings_report
    from scripts.instrument_pool import from_okx_instrument, load_instruments

    action = str(args.get("action") or "").strip().lower()
    inst_id = str(args.get("inst_id") or "").strip().upper()
    reason = str(args.get("reason") or "").strip()
    try:
        from astra_backend.editions import get_edition
        ed = get_edition()
        if not ed.is_valid_symbol(inst_id):
            raise ValueError(f"仅支持标准 {ed.display_name} USDT 永续合约标识（如 {ed.format_symbol('SOL')}）")
    except ValueError:
        raise
    except Exception:
        if not re.fullmatch(r"[A-Z0-9]{2,15}-USDT-SWAP", inst_id):
            raise ValueError("仅支持标准 USDT 永续合约标识（如 SOL-USDT-SWAP）")

    pool = load_instruments()
    if action == "add":
        if any(row.get("instId") == inst_id for row in pool):
            raise ValueError(f"{inst_id} 已在交易标的池中")
        if len(pool) >= deps.MAX_POOL_SIZE:
            raise ValueError(f"交易池已达上限 {deps.MAX_POOL_SIZE} 个币种")
        try:
            matches = deps.okx.instruments("SWAP", inst_id)
        except Exception as exc:
            raise ValueError(f"OKX 合约校验失败：{exc}") from exc
        raw = matches[0] if matches else {}
        if raw.get("instId") != inst_id or raw.get("settleCcy") != "USDT" or raw.get("state") != "live":
            raise ValueError(f"{inst_id} 不是 OKX 在线可交易的 USDT 永续合约")
        item = from_okx_instrument(raw)
        return {
            "id": _item_id(),
            "domain": "instrument",
            "action": "add",
            "title": f"新增交易标的：{inst_id}",
            "reason": reason,
            "payload": {"inst_id": inst_id, "item": item},
            "diff_type": "kv",
            "diff": [
                {"field": "instId", "label": "新增标的", "before": "未收录", "after": f"{inst_id} ({item.get('tier')}, max {item.get('max_leverage')}x)"},
            ],
            "warnings": [],
            "high_risk": False,
            "required_phrase": "",
            "required_phrase_reason": "",
        }

    if action == "remove":
        try:
            from astra_backend.editions import get_edition
            btc_sym = get_edition().btc_symbol
        except Exception:
            btc_sym = "BTC-USDT-SWAP"
        if inst_id in {btc_sym, "BTC-USDT-SWAP"}:
            raise ValueError(f"{btc_sym} 是全局黑天鹅基准，禁止删除")
        if len(pool) <= deps.MIN_POOL_SIZE:
            raise ValueError(f"交易池至少保留 {deps.MIN_POOL_SIZE} 个币种")
        if not any(row.get("instId") == inst_id for row in pool):
            raise ValueError(f"{inst_id} 不在当前交易池中")
        trackers = deps.read_json("position_trackers.json", {})
        if not isinstance(trackers, dict):
            trackers = {}
        report = _holdings_report(inst_id, trackers)
        if report["tracker_keys"] or report["held_live"] or report["holdings_unknown"]:
            raise ValueError(
                f"Fail-Closed 拒绝移除 {inst_id}："
                f"{report['holdings_unknown'] or '存在持仓或追踪记录，删除后将失去风控接管'}"
            )
        return {
            "id": _item_id(),
            "domain": "instrument",
            "action": "remove",
            "title": f"从交易池移除：{inst_id}",
            "reason": reason,
            "payload": {"inst_id": inst_id},
            "diff_type": "kv",
            "diff": [{"field": "instId", "label": "移除标的", "before": f"{inst_id}（池内）", "after": "移出交易池"}],
            "warnings": ["移除后交易引擎将停止扫描与开仓该标的"],
            "high_risk": True,
            "required_phrase": f"REMOVE {inst_id}",
            "required_phrase_reason": f"确认从交易池移除 {inst_id}",
        }

    raise ValueError(f"不支持的标的池操作：{action}（仅支持 add / remove）")


def _propose_trading_session_update(args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend.trading_session_store import load_trading_session
    from scripts.trader.session import normalize_session

    cur, _ = normalize_session(load_trading_session())
    raw_next = {
        "enabled": bool(args.get("enabled")) if args.get("enabled") is not None else cur.get("enabled", False),
        "mode_outside": args.get("mode_outside") or cur.get("mode_outside", "manage_only"),
        "timezone": cur.get("timezone", "Asia/Shanghai"),
        "windows": args.get("windows") if args.get("windows") is not None else cur.get("windows", []),
    }
    nxt, errors = normalize_session(raw_next)
    if errors:
        raise ValueError("；".join(errors))
    if nxt == cur:
        raise ValueError("交易时段配置与当前一致，无变更")
    return {
        "id": _item_id(),
        "domain": "trading_session",
        "action": "update",
        "title": "调整允许开仓的交易时段窗口",
        "reason": str(args.get("reason") or "").strip(),
        "payload": nxt,
        "diff_type": "kv",
        "diff": [
            {"field": "enabled", "label": "时段闸门开关", "before": str(cur["enabled"]), "after": str(nxt["enabled"])},
            {"field": "mode_outside", "label": "窗口外模式", "before": str(cur["mode_outside"]), "after": str(nxt["mode_outside"])},
            {"field": "windows", "label": "允许时段列表", "before": str(cur["windows"]), "after": str(nxt["windows"])},
        ],
        "warnings": [],
        "high_risk": False,
        "required_phrase": "",
        "required_phrase_reason": "",
    }


def _propose_llm_settings_update(args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend.llm.policy import MAX_FALLBACK_MODELS, MAX_REQUEST_ATTEMPTS, MIN_REQUEST_ATTEMPTS, STANDARD_REASONING_EFFORTS
    from astra_backend.llm_manager import load_llm_config

    cfg = load_llm_config(mask_keys=True)
    known = {str(m.get("id")) for m in (cfg.get("models") or []) if isinstance(m, dict) and m.get("id")}
    diffs: List[Dict[str, Any]] = []
    payload: Dict[str, Any] = {}

    if args.get("active_model_id"):
        mid = str(args["active_model_id"]).strip()
        if known and mid not in known:
            raise ValueError(f"模型 {mid} 未在「模型连接」中登记")
        if mid != cfg.get("active_model_id"):
            diffs.append({"field": "active_model_id", "label": "交易主脑模型", "before": str(cfg.get("active_model_id")), "after": mid})
            payload["active_model_id"] = mid

    if args.get("reasoning_effort"):
        eff = str(args["reasoning_effort"]).strip().lower()
        if eff not in STANDARD_REASONING_EFFORTS:
            raise ValueError(f"不支持的思考强度：{eff}")
        if eff != cfg.get("active_reasoning_effort"):
            diffs.append({"field": "reasoning_effort", "label": "思考强度", "before": str(cfg.get("active_reasoning_effort")), "after": eff})
            payload["reasoning_effort"] = eff

    if args.get("thinking_timeout") is not None:
        t_val = max(5.0, min(float(args["thinking_timeout"]), 1800.0))
        if abs(float(cfg.get("thinking_timeout", 120.0)) - t_val) > 1e-6:
            diffs.append({"field": "thinking_timeout", "label": "推理超时(秒)", "before": str(cfg.get("thinking_timeout")), "after": str(t_val)})
            payload["thinking_timeout"] = t_val

    if args.get("request_attempts") is not None:
        att = int(args["request_attempts"])
        if not (MIN_REQUEST_ATTEMPTS <= att <= MAX_REQUEST_ATTEMPTS):
            raise ValueError(f"请求次数需在 {MIN_REQUEST_ATTEMPTS}~{MAX_REQUEST_ATTEMPTS} 之间")
        if att != cfg.get("request_attempts"):
            diffs.append({"field": "request_attempts", "label": "单模型重试次数", "before": str(cfg.get("request_attempts")), "after": str(att)})
            payload["request_attempts"] = att

    if args.get("fallback_model_ids") is not None:
        fb = [str(x).strip() for x in args["fallback_model_ids"] if str(x).strip()]
        target_active = payload.get("active_model_id") or cfg.get("active_model_id")
        fb = [x for x in fb if x != target_active]
        for x in fb:
            if known and x not in known:
                raise ValueError(f"回退模型 {x} 未在模型库登记")
        if len(fb) > MAX_FALLBACK_MODELS:
            raise ValueError(f"回退模型最多 {MAX_FALLBACK_MODELS} 个")
        if fb != (cfg.get("fallback_model_ids") or []):
            diffs.append({"field": "fallback_model_ids", "label": "容灾回退链", "before": str(cfg.get("fallback_model_ids") or []), "after": str(fb)})
            payload["fallback_model_ids"] = fb

    if not diffs:
        raise ValueError("LLM 全局设置与当前完全一致，无变更")

    return {
        "id": _item_id(),
        "domain": "llm",
        "action": "update",
        "title": f"调整交易 LLM 全局设置（{len(diffs)} 项）",
        "reason": str(args.get("reason") or "").strip(),
        "payload": payload,
        "diff_type": "kv",
        "diff": diffs,
        "warnings": [],
        "high_risk": False,
        "required_phrase": "",
        "required_phrase_reason": "",
    }


def _propose_evolution_config_update(args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend.evolution_config import MAX_TIMEOUT, MIN_TIMEOUT, VALID_EFFORTS, load_evolution_config
    from astra_backend.llm_manager import load_llm_config

    cur = load_evolution_config()
    diffs: List[Dict[str, Any]] = []
    payload: Dict[str, Any] = {}

    if args.get("model_id"):
        mid = str(args["model_id"]).strip()
        if mid != "auto":
            known = {str(m.get("id")) for m in (load_llm_config(mask_keys=True).get("models") or []) if isinstance(m, dict)}
            if known and mid not in known:
                raise ValueError(f"自进化模型 {mid} 未在模型库登记")
        if mid != cur.get("model_id"):
            diffs.append({"field": "model_id", "label": "复盘模型", "before": str(cur.get("model_id")), "after": mid})
            payload["model_id"] = mid

    if args.get("reasoning_effort"):
        eff = str(args["reasoning_effort"]).strip().lower()
        if eff not in VALID_EFFORTS:
            raise ValueError(f"复盘思考强度无效：{eff}（可选：{', '.join(sorted(VALID_EFFORTS))}）")
        if eff != cur.get("reasoning_effort"):
            diffs.append({"field": "reasoning_effort", "label": "思考强度", "before": str(cur.get("reasoning_effort")), "after": eff})
            payload["reasoning_effort"] = eff

    if args.get("thinking_timeout") is not None:
        t_val = max(MIN_TIMEOUT, min(MAX_TIMEOUT, float(args["thinking_timeout"])))
        if abs(float(cur.get("thinking_timeout", 300.0)) - t_val) > 1e-6:
            diffs.append({"field": "thinking_timeout", "label": "超时(秒)", "before": str(cur.get("thinking_timeout")), "after": str(t_val)})
            payload["thinking_timeout"] = t_val

    if args.get("analysis_depth"):
        depth = str(args["analysis_depth"]).strip().lower()
        if depth not in {"standard", "deep"}:
            raise ValueError("analysis_depth 仅支持 standard 或 deep")
        if depth != cur.get("analysis_depth"):
            diffs.append({"field": "analysis_depth", "label": "复盘深度", "before": str(cur.get("analysis_depth")), "after": depth})
            payload["analysis_depth"] = depth

    if args.get("start_time"):
        st = str(args["start_time"]).strip()
        if st != cur.get("start_time"):
            diffs.append({"field": "start_time", "label": "起算时间", "before": str(cur.get("start_time")), "after": st})
            payload["start_time"] = st

    if not diffs:
        raise ValueError("定时复盘配置与当前一致，无变更")

    return {
        "id": _item_id(),
        "domain": "evolution",
        "action": "update",
        "title": f"更新定时复盘配置（{len(diffs)} 项）",
        "reason": str(args.get("reason") or "").strip(),
        "payload": payload,
        "diff_type": "kv",
        "diff": diffs,
        "warnings": [],
        "high_risk": False,
        "required_phrase": "",
        "required_phrase_reason": "",
    }


def _propose_memory_mutation(args: Dict[str, Any]) -> Dict[str, Any]:
    from scripts import evolution_shield

    action = str(args.get("action") or "").strip().lower()
    reason = str(args.get("reason") or "").strip()
    view = evolution_shield.admin_memory_view()
    lessons = view.get("structured_lessons") or []

    if action == "add":
        text = str(args.get("text") or "").strip()
        if not text or len(text) > 1000:
            raise ValueError("心法内容长度须在 1~1000 字符之间")
        passed, shield_reason = evolution_shield.audit_proposed_lesson(text, sample_size=3)
        if not passed:
            raise ValueError(f"心法未通过宪法门禁校验：{shield_reason}")
        return {
            "id": _item_id(),
            "domain": "memory",
            "action": "add",
            "title": "添加经验规则",
            "reason": reason,
            "payload": {"text": text},
            "diff_type": "kv",
            "diff": [{"field": "lesson", "label": "新增规则", "before": "—", "after": text}],
            "warnings": [],
            "high_risk": False,
            "required_phrase": "",
            "required_phrase_reason": "",
        }

    if action in {"toggle", "delete"}:
        lesson_id = str(args.get("lesson_id") or "").strip()
        target = next((item for item in lessons if isinstance(item, dict) and item.get("id") == lesson_id), None)
        if not target:
            raise ValueError(f"未找到心法条目：{lesson_id}")
        if action == "toggle":
            nxt_enabled = not bool(target.get("enabled", True))
            return {
                "id": _item_id(),
                "domain": "memory",
                "action": "toggle",
                "title": f"{'启用' if nxt_enabled else '停用'}规则：{str(target.get('rule_text') or '')[:32]}",
                "reason": reason,
                "payload": {"lesson_id": lesson_id},
                "diff_type": "kv",
                "diff": [{
                    "field": lesson_id,
                    "label": str(target.get("rule_text") or "")[:80],
                    "before": "启用" if target.get("enabled", True) else "停用",
                    "after": "启用" if nxt_enabled else "停用",
                }],
                "warnings": [],
                "high_risk": False,
                "required_phrase": "",
                "required_phrase_reason": "",
            }
        return {
            "id": _item_id(),
            "domain": "memory",
            "action": "delete",
            "title": f"删除规则：{str(target.get('rule_text') or '')[:32]}",
            "reason": reason,
            "payload": {"lesson_id": lesson_id},
            "diff_type": "kv",
            "diff": [{
                "field": lesson_id,
                "label": "删除条目",
                "before": str(target.get("rule_text") or ""),
                "after": "（已删除）",
            }],
            "warnings": [],
            "high_risk": False,
            "required_phrase": "",
            "required_phrase_reason": "",
        }

    if action == "reset":
        return {
            "id": _item_id(),
            "domain": "memory",
            "action": "reset",
            "title": f"清空全部 {len(lessons)} 条规则",
            "reason": reason,
            "payload": {},
            "diff_type": "kv",
            "diff": [{"field": "lessons", "label": "规则数量", "before": str(len(lessons)), "after": "0"}],
            "warnings": ["将清空所有已保存的经验规则（应用前自动备份快照）"],
            "high_risk": True,
            "required_phrase": "RESET MEMORY",
            "required_phrase_reason": "清空全部经验规则",
        }

    raise ValueError(f"不支持的心法操作：{action}")


def _propose_policy_restore(args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend.policy_snapshot import ARCHIVE_DIR, _resolve_archive_file, load_archive_index

    policy_hash = str(args.get("policy_hash") or "").strip()
    if not policy_hash or not re.fullmatch(r"[a-zA-Z0-9_-]+", policy_hash):
        raise ValueError(f"无效的策略快照标识：{policy_hash}")
    arch_file = _resolve_archive_file(ARCHIVE_DIR, policy_hash)
    if not arch_file.is_file():
        raise ValueError(f"未找到归档策略快照：{policy_hash}")
    entry = next(
        (i for i in load_archive_index() if i.get("policy_hash") == policy_hash or i.get("package_hash") == policy_hash),
        {"policy_hash": policy_hash, "name": policy_hash},
    )
    return {
        "id": _item_id(),
        "domain": "policy_restore",
        "action": "restore",
        "title": f"回滚整套策略至快照「{entry.get('name', policy_hash)}」",
        "reason": str(args.get("reason") or "").strip(),
        "payload": {"policy_hash": policy_hash},
        "diff_type": "kv",
        "diff": [
            {"field": "target_snapshot", "label": "目标策略快照", "before": "当前运行策略", "after": f"{entry.get('name', policy_hash)} ({policy_hash})"},
            {"field": "archived_at", "label": "快照归档时间", "before": "—", "after": str(entry.get("archived_at") or "—")},
        ],
        "warnings": ["将同步恢复该快照对应的提示词、规则、模型委员会与风控参数"],
        "high_risk": False,
        "required_phrase": "",
        "required_phrase_reason": "",
    }


def _propose_order_mode_update(args: Dict[str, Any]) -> Dict[str, Any]:
    import os
    from astra_backend.config import settings

    target = str(args.get("order_mode") or "").strip().lower()
    if target not in {"limit", "market", "smart"}:
        raise ValueError(f"不支持的委托订单模式：{target}（允许 limit / market / smart）")
    current = (os.getenv("ASTRA_ORDER_MODE") or getattr(settings, "order_mode", "limit") or "limit").strip().lower()
    if current == target:
        raise ValueError(f"当前委托订单模式已为 {current}，无需重复修改")
    labels = {
        "limit": "限价单 (limit)",
        "market": "市价单 (market)",
        "smart": "智能自适应 (smart)",
    }
    return {
        "id": _item_id(),
        "domain": "order_mode",
        "action": "update",
        "title": f"切换委托订单模式为 {labels[target]}",
        "reason": str(args.get("reason") or "").strip(),
        "payload": {"order_mode": target},
        "diff_type": "kv",
        "diff": [
            {"field": "ASTRA_ORDER_MODE", "label": "委托订单模式", "before": labels.get(current, current), "after": labels[target]},
        ],
        "warnings": ["smart 模式根据偏离程度自动选择市价或限价委托"] if target == "smart" else [],
        "high_risk": False,
        "required_phrase": "",
        "required_phrase_reason": "",
    }


def _propose_ops_action(args: Dict[str, Any]) -> Dict[str, Any]:
    action = str(args.get("action") or "").strip().lower()
    reason = str(args.get("reason") or "").strip()
    meta = {
        "run_dry_run": {
            "title": "运行一次决策模拟测试 (Dry-Run)",
            "after": "立即基于最新行情与策略触发只读预演",
            "warnings": ["仅作模拟测试，不会实际下单"],
            "high_risk": False,
            "phrase": "",
            "phrase_reason": "",
        },
        "trigger_evolution_review": {
            "title": "运行一次策略复盘",
            "after": "拉起 self_improvement_engine 执行一次只读账本复盘",
            "warnings": ["仅触发复盘分析与记忆评估，不改变实盘头寸"],
            "high_risk": False,
            "phrase": "",
            "phrase_reason": "",
        },
        "cancel_stale_limit_orders": {
            "title": "清理超期或失效限价挂单意图",
            "after": "清理超过 TTL 的过期挂单意图记录（不强制平已有持仓）",
            "warnings": ["请核对在途挂单情况；执行后将清除过期挂单意图等待下一轮重评估"],
            "high_risk": True,
            "phrase": "CANCEL STALE ORDERS",
            "phrase_reason": "清理过期或失效的限价挂单意图",
        },
    }
    if action not in meta:
        raise ValueError(f"不支持的运维动作：{action}")
    spec = meta[action]
    return {
        "id": _item_id(),
        "domain": "ops_action",
        "action": action,
        "title": spec["title"],
        "reason": reason,
        "payload": {"action": action},
        "diff_type": "kv",
        "diff": [
            {"field": "ops_action", "label": "运维执行动作", "before": "待审批触发", "after": spec["after"]},
        ],
        "warnings": list(spec["warnings"]),
        "high_risk": bool(spec["high_risk"]),
        "required_phrase": spec["phrase"],
        "required_phrase_reason": spec["phrase_reason"],
    }


WRITE_TOOL_SCHEMAS: List[Dict[str, Any]] = [
    {
        "name": "propose_risk_update",
        "description": "生成模拟盘与实盘共用的风控变更提案。先读取当前参数，只修改用户指定的设置，由超级管理员确认后生效。",
        "parameters": {
            "type": "object",
            "properties": {
                "suite_id": {"type": "string", "enum": ["conservative", "balanced", "aggressive"], "description": "可选：应用整套风控预设"},
                "values": {"type": "object", "description": "需要调整的 ASTRA_* 风控键与原生值（比例用小数如 0.25 表示 25%）"},
                "reason": {"type": "string", "description": "给用户看的修改原因说明"},
            },
        },
    },
    {
        "name": "propose_risk_reset",
        "description": "生成「重置风控为出厂基线」提案卡片（需二次确认 RESET RISK）。",
        "parameters": {
            "type": "object",
            "properties": {"reason": {"type": "string"}},
        },
    },
    {
        "name": "propose_prompt_edit",
        "description": "生成「提示词方案编辑/新增/启停/克隆/切换/回滚」提案卡片（默认精准编辑当前激活方案模块，只读 JSON 输出契约不可篡改）。",
        "parameters": {
            "type": "object",
            "required": ["action"],
            "properties": {
                "action": {"type": "string", "enum": ["edit_module", "add_module", "toggle_module", "clone_profile", "activate_profile", "rollback_profile"]},
                "profile_id": {"type": "string", "description": "目标方案 ID，留空默认当前激活方案"},
                "pipeline": {"type": "string", "enum": ["trading_system", "trading_user", "evolution_system", "evolution_user"]},
                "module_id": {"type": "string", "description": "要编辑/启停的模块 ID（先用 get_prompt_library 查看）"},
                "module_title": {"type": "string", "description": "模块标题（匹配或新增模块名）"},
                "content": {"type": "string", "description": "修改后或新增模块的完整正文"},
                "enabled": {"type": "boolean", "description": "模块启停状态"},
                "new_name": {"type": "string", "description": "clone_profile 时的新方案名称"},
                "description": {"type": "string", "description": "clone_profile 时的方案说明"},
                "activate": {"type": "boolean", "description": "clone_profile 后是否立即激活"},
                "revision_id": {"type": "string", "description": "rollback_profile 时的修订 ID"},
                "reason": {"type": "string"},
            },
        },
    },
    {
        "name": "propose_council_update",
        "description": "生成「多模型投委会」变更提案卡片（总开关、仲裁模式、超时、各席位权重/模型/提示词）。",
        "parameters": {
            "type": "object",
            "properties": {
                "enabled": {"type": "boolean"},
                "consensus_mode": {"type": "string", "enum": ["standard", "cross_examination", "debate"]},
                "timeout_seconds": {"type": "number"},
                "role_updates": {"type": "object", "description": "按 role_id 映射要修改的席位字段"},
                "reason": {"type": "string"},
            },
        },
    },
    {
        "name": "propose_instrument_change",
        "description": "生成「交易标的池新增/移除」提案卡片（移除遵循持仓 Fail-Closed 与 BTC 保底红线）。",
        "parameters": {
            "type": "object",
            "required": ["action", "inst_id"],
            "properties": {
                "action": {"type": "string", "enum": ["add", "remove"]},
                "inst_id": {"type": "string", "description": "永续合约标识，如 AVAX-USDT-SWAP"},
                "reason": {"type": "string"},
            },
        },
    },
    {
        "name": "propose_trading_session_update",
        "description": "生成「交易时段闸门」变更提案卡片（控制允许 AI 决策开仓的北京时间窗口）。",
        "parameters": {
            "type": "object",
            "properties": {
                "enabled": {"type": "boolean"},
                "mode_outside": {"type": "string", "enum": ["manage_only", "off"]},
                "windows": {"type": "array", "items": {"type": "object"}, "description": "[{days:[0..6], start:'HH:MM', end:'HH:MM'}]"},
                "reason": {"type": "string"},
            },
        },
    },
    {
        "name": "propose_llm_settings_update",
        "description": "生成「交易 LLM 全局设置」变更提案卡片（切换已登记主脑模型、思考强度、超时、重试次数与回退链；绝不触碰密钥）。",
        "parameters": {
            "type": "object",
            "properties": {
                "active_model_id": {"type": "string"},
                "reasoning_effort": {"type": "string", "enum": ["none", "minimal", "low", "medium", "high", "auto"]},
                "thinking_timeout": {"type": "number"},
                "request_attempts": {"type": "integer"},
                "fallback_model_ids": {"type": "array", "items": {"type": "string"}},
                "reason": {"type": "string"},
            },
        },
    },
    {
        "name": "propose_evolution_config_update",
        "description": "生成「自进化引擎专属配置」变更提案卡片（模型、思考强度、超时、复盘深度与起算时间）。",
        "parameters": {
            "type": "object",
            "properties": {
                "model_id": {"type": "string"},
                "reasoning_effort": {"type": "string", "enum": ["low", "medium", "high", "max"]},
                "thinking_timeout": {"type": "number"},
                "analysis_depth": {"type": "string", "enum": ["standard", "deep"]},
                "start_time": {"type": "string"},
                "reason": {"type": "string"},
            },
        },
    },
    {
        "name": "propose_memory_mutation",
        "description": "生成「自进化心法库增删改开关」提案卡片（新增条目须通过宪法红线校验）。",
        "parameters": {
            "type": "object",
            "required": ["action"],
            "properties": {
                "action": {"type": "string", "enum": ["add", "toggle", "delete", "reset"]},
                "text": {"type": "string", "description": "action=add 时的心法文本"},
                "lesson_id": {"type": "string", "description": "action=toggle/delete 时的心法 ID"},
                "reason": {"type": "string"},
            },
        },
    },
    {
        "name": "propose_policy_restore",
        "description": "生成「回滚整套策略快照」提案卡片（应用前同样会先拍当前快照保护）。",
        "parameters": {
            "type": "object",
            "required": ["policy_hash"],
            "properties": {
                "policy_hash": {"type": "string", "description": "目标快照的 policy_hash 或 package_hash"},
                "reason": {"type": "string"},
            },
        },
    },
    {
        "name": "propose_order_mode_update",
        "description": "生成「切换委托订单执行模式 (limit / market / smart)」提案卡片，不直接落盘。",
        "parameters": {
            "type": "object",
            "required": ["order_mode"],
            "properties": {
                "order_mode": {"type": "string", "enum": ["limit", "market", "smart"], "description": "目标委托执行模式"},
                "reason": {"type": "string", "description": "变更原因"},
            },
        },
    },
    {
        "name": "propose_ops_action",
        "description": "生成可控运维触发提案卡片（执行实景预演 run_dry_run、触发自进化复盘 trigger_evolution_review、或清理过期挂单 cancel_stale_limit_orders）。",
        "parameters": {
            "type": "object",
            "required": ["action"],
            "properties": {
                "action": {"type": "string", "enum": ["run_dry_run", "trigger_evolution_review", "cancel_stale_limit_orders"]},
                "reason": {"type": "string", "description": "触发原因"},
            },
        },
    },
]

def _propose_playbook_state(args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend.playbook_registry import (
        PLAYBOOK_CATALOG,
        VALID_PLAYBOOK_STATES,
        evaluate_playbook_promotion_gate,
        load_playbook_registry,
    )

    pb = str(args.get("playbook") or "").strip()
    if pb not in PLAYBOOK_CATALOG:
        raise ValueError(f"未知 Playbook：{pb}")
    target_state = str(args.get("target_state") or "").strip().upper()
    if target_state not in VALID_PLAYBOOK_STATES:
        raise ValueError(f"无效状态 {target_state}，可选：{', '.join(VALID_PLAYBOOK_STATES)}")
    weight_raw = args.get("weight")
    weight = float(weight_raw) if weight_raw is not None else None
    note = str(args.get("note") or args.get("reason") or "").strip()
    evidence = str(args.get("evidence") or note).strip()
    force = bool(args.get("force", False))

    reg = load_playbook_registry()["playbooks"][pb]
    gate = evaluate_playbook_promotion_gate(pb, target_state)
    blockers = list(gate.get("blockers") or [])
    precheck = {
        "kind": "playbook_promotion",
        "status": "pass" if gate["allowed"] else "warn",
        "gate_passed": bool(gate["allowed"]),
        "summary": (
            f"{pb} 满足迁移至 {target_state} 的经验门禁条件"
            if gate["allowed"]
            else f"{pb} 暂不满足 {target_state} 门禁：{'; '.join(blockers)}"
        ),
        "warnings": blockers,
    }
    diffs = [
        {
            "field": "state",
            "label": "生命周期状态",
            "before": str(reg.get("state")),
            "after": target_state,
        }
    ]
    if weight is not None:
        diffs.append({
            "field": "weight",
            "label": "战法权重系数",
            "before": str(reg.get("weight")),
            "after": str(round(weight, 4)),
        })
    return {
        "id": _item_id(),
        "domain": "strategy",
        "action": "set_playbook_state",
        "title": f"调整 Playbook · {pb} -> {target_state}",
        "reason": note or f"提议将 {pb} 状态调整为 {target_state}",
        "evidence": evidence,
        "precheck": precheck,
        "payload": {
            "playbook": pb,
            "target_state": target_state,
            "weight": weight,
            "note": note,
            "force": force,
        },
        "diff_type": "kv",
        "high_risk": target_state == "ACTIVE" and reg.get("empirical_tier") in {"experimental", "shadow_guarded"},
        "required_phrase": "PROMOTE EXPERIMENTAL PLAYBOOK" if (target_state == "ACTIVE" and not gate["allowed"]) else "",
        "warnings": blockers,
        "diff": diffs,
    }


_WRITE_BUILDERS = {
    "propose_strategy_version": _propose_strategy_version,
    "propose_llm_strategy_version": _propose_llm_strategy_version,
    "propose_strategy_activation": _propose_strategy_activation,
    "propose_strategy_rollback": _propose_strategy_rollback,
    "propose_playbook_state": _propose_playbook_state,
    "propose_risk_update": _propose_risk_update,
    "propose_risk_reset": _propose_risk_reset,
    "propose_prompt_edit": _propose_prompt_edit,
    "propose_council_update": _propose_council_update,
    "propose_instrument_change": _propose_instrument_change,
    "propose_trading_session_update": _propose_trading_session_update,
    "propose_llm_settings_update": _propose_llm_settings_update,
    "propose_evolution_config_update": _propose_evolution_config_update,
    "propose_memory_mutation": _propose_memory_mutation,
    "propose_policy_restore": _propose_policy_restore,
    "propose_order_mode_update": _propose_order_mode_update,
    "propose_ops_action": _propose_ops_action,
}

from astra_backend.strategy_workbench import ONLINE_STRATEGY_MODES as _ONLINE_STRATEGY_MODES

WRITE_TOOL_SCHEMAS.extend([
    {
        "name": "propose_strategy_version",
        "description": "生成策略版本提案（支持 candidate_portfolio_v3 / quant_pure / llm_portfolio_v2）。批准后保存草案，可回测并在策略中心发布。",
        "parameters": OnlineStrategyDraft.model_json_schema(),
    },
    {
        "name": "propose_llm_strategy_version",
        "description": "创建携带改动假设、父版本血缘、风险覆盖参数与 Unified Diff 的策略候选版本提案（支持 V3 / Quant Pure / V2）。",
        "parameters": {
            "type": "object",
            "required": ["name", "hypothesis"],
            "properties": {
                "name": {"type": "string", "minLength": 1, "maxLength": 80, "description": "候选版本名称"},
                "mode": {"type": "string", "enum": list(_ONLINE_STRATEGY_MODES)},
                "hypothesis": {"type": "string", "minLength": 1, "maxLength": 500, "description": "本次版本改动假设与预期"},
                "evidence": {"type": "string", "description": "Trace 归因/回测/Shadow 对比证据摘要"},
                "parent_version_id": {"type": "string", "description": "可选：父策略版本 ID（将自动生成提示词与参数 Unified Diff）"},
                "schema_version": {"type": "string", "enum": list(_ONLINE_STRATEGY_MODES)},
                "veto_mode": {"type": "string", "enum": ["llm", "deterministic"]},
                "cadence_minutes": {"type": "integer", "enum": [15, 30, 60, 120, 240]},
                "exit_policy": {"type": "string", "enum": ["chandelier", "managed"]},
                "counter_4h_policy": {"type": "string", "enum": ["llm_decides", "strict_4h"]},
                "council_enabled": {"type": "boolean"},
                "include_range_repricing": {"type": "boolean"},
                "allow_experimental_playbooks": {"type": "boolean"},
                "prompt_profile_id": {"type": "string", "maxLength": 100},
                "prompt_instruction": {"type": "string", "maxLength": 4000},
                "risk_overrides": {"type": "object", "additionalProperties": True, "description": "版本级风控参数覆盖键值"},
                "wakeup_policy": {"type": "object", "additionalProperties": True},
            },
        },
    },
    {
        "name": "propose_playbook_state",
        "description": "提议调整指定 Playbook 战法的状态（ACTIVE/CANARY/SHADOW_ONLY/DEMOTED/DISABLED）或权重，自动校验经验晋升门禁。",
        "parameters": {
            "type": "object",
            "required": ["playbook", "target_state"],
            "properties": {
                "playbook": {"type": "string", "description": "Playbook ID（如 S4_DONCHIAN_BREAKOUT / shock_confirm_fade / wide_range_repricing）"},
                "target_state": {"type": "string", "enum": ["ACTIVE", "CANARY", "SHADOW_ONLY", "DEMOTED", "DISABLED"]},
                "weight": {"type": "number", "minimum": 0.0, "maximum": 1.5},
                "note": {"type": "string"},
                "evidence": {"type": "string"},
            },
        },
    },
    {
        "name": "propose_strategy_activation",
        "description": "提议在当前账户（demo/live）发布激活指定策略版本（含 CAS 并发校验与结构化版本对比；live 环境强制二次确认短语）。",
        "parameters": {
            "type": "object",
            "required": ["version_id"],
            "properties": {
                "version_id": {"type": "string", "description": "目标策略版本 ID"},
                "reason": {"type": "string", "description": "发布说明"},
                "evidence": {"type": "string", "description": "回测/Shadow 对比依据"},
            },
        },
    },
    {
        "name": "propose_strategy_rollback",
        "description": "提议在当前账户将激活策略回滚到以前生效的策略版本（live 环境强制二次确认短语）。",
        "parameters": {
            "type": "object",
            "properties": {
                "target_version_id": {"type": "string", "description": "可选：明确回滚到的历史版本 ID"},
                "steps": {"type": "integer", "minimum": 1, "maximum": 50, "description": "按激活历史回退步数（默认 1）"},
                "reason": {"type": "string", "description": "回滚原因"},
            },
        },
    },
])


def is_write_proposal_tool(name: str) -> bool:
    return name in _WRITE_BUILDERS


def build_proposal_item(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    builder = _WRITE_BUILDERS.get(name)
    if not builder:
        raise ValueError(f"未知提案构造工具：{name}")
    return builder(args or {})
