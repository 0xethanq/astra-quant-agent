"""Strategy version, activation, rollback, policy restore & playbook proposal builders."""
from __future__ import annotations

import difflib
import json
import re
import uuid
from typing import Any, Dict, List, Optional

from astra_backend.strategy_workbench import (
    ONLINE_STRATEGY_MODE,
    OnlineStrategyDraft,
    diff_versions,
    freeze_draft,
    get_version,
    list_versions,
    public_version,
    require_online_strategy,
)


def _tw():
    from astra_backend.agent import tools_write as mod
    return mod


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
    account = _tw().account_key()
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
    account = _tw().account_key()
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

    if resolved not in listing["rollback_version_ids"]:
        raise ValueError("只能回滚到当前账户的可用历史版本")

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
        "high_risk": target_state in {"CANARY", "ACTIVE"} and reg.get("empirical_tier") in {"experimental", "shadow_guarded"},
        "required_phrase": "PROMOTE EXPERIMENTAL PLAYBOOK" if (target_state in {"CANARY", "ACTIVE"} and not gate["allowed"]) else "",
        "warnings": blockers,
        "diff": diffs,
    }

