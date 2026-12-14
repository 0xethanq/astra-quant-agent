"""Prompt library, council, LLM settings, evolution, memory & ops action proposal builders."""
from __future__ import annotations

import copy
import difflib
import json
import re
import uuid
from typing import Any, Dict, List, Optional

from astra_backend import dependencies as deps


def _item_id() -> str:
    return f"item_{uuid.uuid4().hex[:10]}"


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

