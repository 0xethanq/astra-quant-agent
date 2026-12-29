"""Agent 变更提案的审批确认、前置策略快照与原子落地引擎。"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from astra_backend.config import resolve_order_mode

_logger = logging.getLogger(__name__)

from astra_backend.agent import change_control as control, execution
from astra_backend.agent.proposal_apply import _apply_single_item
from astra_backend.agent.store import AgentStore
from astra_backend.agent.tools_read import build_state_summary
from astra_backend.audit import record as audit_record
from astra_backend.time_utils import BJ_TZ as _CORE_BJ_TZ, now_business

BJ_TZ = _CORE_BJ_TZ


def _capture_extra_pre_state() -> Dict[str, Any]:
    """捕获整包政策快照之外的附加策略面状态（标的池/时段/LLM设置/自进化配置）。"""
    out: Dict[str, Any] = {}
    try:
        from scripts.instrument_pool import load_instruments
        full_pool = [i for i in load_instruments() if isinstance(i, dict)]
        out["instruments"] = [i.get("instId") for i in full_pool]
        out["instruments_full"] = full_pool
    except Exception:
        out["instruments"] = []
        out["instruments_full"] = []
    try:
        from astra_backend.trading_session_store import load_trading_session
        out["trading_session"] = load_trading_session()
    except Exception:
        out["trading_session"] = {}
    try:
        from astra_backend.llm_manager import load_llm_config
        cfg = load_llm_config(mask_keys=True)
        out["llm_settings"] = {
            "active_model_id": cfg.get("active_model_id"),
            "active_reasoning_effort": cfg.get("active_reasoning_effort"),
            "thinking_timeout": cfg.get("thinking_timeout"),
            "request_attempts": cfg.get("request_attempts"),
            "fallback_model_ids": cfg.get("fallback_model_ids") or [],
        }
    except Exception:
        out["llm_settings"] = {}
    try:
        from astra_backend.evolution_config import load_evolution_config
        out["evolution_config"] = load_evolution_config()
    except Exception:
        out["evolution_config"] = {}
    try:
        out["order_mode"] = resolve_order_mode()
    except Exception:
        out["order_mode"] = "limit"
    try:
        from astra_backend.strategy_workbench import account_key, list_versions
        acct = account_key()
        listing = list_versions(acct)
        out["strategy_workbench"] = {
            "account_scope": acct,
            "active_version": listing.get("active_version"),
        }
    except Exception:
        out["strategy_workbench"] = {}
    return out


def apply_proposal(
    store: AgentStore,
    proposal_id: str,
    actor: str,
    selected_item_ids: Optional[List[str]] = None,
    confirmations: Optional[Dict[str, str]] = None,
    item_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    with execution.exclusive(store):
        return _apply_locked(
            store, proposal_id, actor, selected_item_ids, confirmations, item_overrides
        )


def _apply_locked(
    store, proposal_id, actor, selected_item_ids, confirmations, item_overrides
):
    from astra_backend.agent.proposal_edit import recompute_item_with_overrides

    proposal = store.get_proposal(proposal_id)
    if not proposal:
        raise KeyError(f"未找到变更提案：{proposal_id}")
    if proposal["status"] != "pending" or proposal["applied_result"].get(
        "needs_reconciliation"
    ):
        raise control.Conflict("提案已处理或待核对，不可重复应用")

    raw_items = proposal.get("items") or []
    available = {it["id"] for it in raw_items}
    selected = set(selected_item_ids) if selected_item_ids is not None else available
    if (
        len(available) != len(raw_items)
        or selected - available
        or set(item_overrides or {}) - selected
    ):
        raise control.Conflict("审批项与当前提案不符")
    if selected_item_ids is not None and len(selected) != len(selected_item_ids):
        raise control.Conflict("不能重复选择审批项")
    all_items: List[Dict[str, Any]] = []
    for it in raw_items:
        iid = str(it.get("id") or "")
        ov = (
            (item_overrides or {}).get(iid)
            if isinstance(item_overrides, dict)
            else None
        )
        if ov:
            all_items.append(recompute_item_with_overrides(it, ov))
        else:
            all_items.append(it)

    chosen = [item for item in all_items if item["id"] in selected]

    if not chosen:
        raise ValueError("请至少勾选一项要应用的变更")

    affected = set()
    for item in chosen:
        original = next(it for it in raw_items if it["id"] == item["id"])
        control.validate(original)
        keys = control.settings_target(item).keys()
        if original.get("approval"):
            if set(keys) != set(original["approval"]["baseline"]):
                raise control.Conflict("编辑超出已审批字段范围")
            item["approval"] = original["approval"]
        if affected.intersection(keys):
            raise control.Conflict("同一设置不能重复审批")
        affected.update(keys)
    if len(chosen) > 1 and any(
        it["domain"] in {"entry_pause", "instrument", "policy_restore"} for it in chosen
    ):
        raise control.Conflict("开仓开关、标的池或整包恢复操作请单独审批")
    if affected and any(not control.settings_target(it) for it in chosen):
        raise control.Conflict("独立配置与策略整包请分开审批")
    raw_confs = confirmations or {}
    conf_by_id = {str(k): str(v or "").strip().upper() for k, v in raw_confs.items()}
    conf_by_phrase = {
        str(k).strip().upper(): str(v or "").strip().upper()
        for k, v in raw_confs.items()
    }
    missing_phrases: List[str] = []
    for it in chosen:
        req_phrase = str(it.get("required_phrase") or "").strip().upper()
        if not req_phrase:
            continue
        item_id = str(it.get("id") or "")
        provided = (
            conf_by_id.get(item_id)
            or conf_by_phrase.get(req_phrase)
            or conf_by_id.get("_global")
            or ""
        )
        if provided != req_phrase:
            missing_phrases.append(req_phrase)
    if missing_phrases:
        raise ValueError(
            f"高危变更缺少精确确认短语：{', '.join(dict.fromkeys(missing_phrases))}"
        )

    # 原子抢占提案（SQLite BEGIN IMMEDIATE CAS），防止并发双击/重试造成双应用
    approval = execution.plan(chosen, actor)
    claim_token = store.claim_proposal(
        proposal_id,
        actor=actor,
        execution=approval,
        expected_items=raw_items,
    )
    if not claim_token:
        raise control.Conflict("提案正在应用中或已被处理，请勿重复提交")

    # 应用前自动拍一次整包策略快照作为兜底
    snapshot_hash = ""
    try:
        from astra_backend.policy_snapshot import archive_current_policy

        ts_label = now_business().strftime("%m%d-%H%M%S")
        arch_entry = archive_current_policy(
            name=f"Agent变更前-{ts_label}",
            description=str(proposal.get("title") or proposal_id)[:180],
            author=f"{actor}(agent)",
        )
        snapshot_hash = str(
            arch_entry.get("package_hash") or arch_entry.get("policy_hash") or ""
        )
        if not snapshot_hash:
            raise control.Conflict("无法确认变更前快照")
        pre_state = _capture_extra_pre_state()
        for item in chosen:
            control.validate(item)
        pre_state["scope"] = control.scope()
        if pre_state["scope"] != approval["scope"]:
            raise control.Conflict("账户已切换")
        store.checkpoint(
            proposal_id, claim_token, snapshot_hash, pre_state, [], items=all_items
        )
    except Exception as exc:
        store.release_proposal_claim(proposal_id, claim_token)
        if isinstance(exc, control.Conflict) and snapshot_hash:
            raise
        _logger.warning("Agent proposal snapshot failed (%s)", type(exc).__name__)
        raise control.Conflict("无法保存变更前快照，未执行变更") from exc
    results = execution.run_steps(
        store,
        proposal,
        chosen,
        actor,
        claim_token,
        snapshot_hash,
        pre_state,
        _apply_single_item,
    )
    if not results[-1]["ok"]:
        audit_record(
            "agent.proposal.review",
            "pending",
            {
                "actor": actor,
                "via": "agent",
                "session_id": proposal["session_id"],
                "proposal_id": proposal_id,
                "item_id": results[-1]["item_id"],
            },
        )
        return {
            "ok": False,
            "status": "review_required",
            "proposal": store.get_proposal(proposal_id),
            "results": results,
            "snapshot_hash": snapshot_hash,
        }
    domains = {
        it["domain"]
        for it, row in zip(chosen, results)
        if row["ok"] and not row.get("settings")
    }
    if domains:
        try:
            pre_state["post_version"] = control.resource_version(domains)
        except Exception as exc:
            _logger.warning(
                "Agent post-change state unavailable (%s)", type(exc).__name__
            )
            pre_state["post_version"] = None

    response = execution.finish(
        store,
        proposal,
        actor,
        claim_token,
        snapshot_hash,
        pre_state,
        results,
        edited=any(it.get("edited") for it in chosen),
    )
    return {**response, "state_summary":build_state_summary()}


def reject_proposal(store: AgentStore, proposal_id: str, actor: str, reason: str = "") -> Dict[str, Any]:
    from astra_backend.agent.proposal_edit import append_proposal_receipt

    proposal = store.get_proposal(proposal_id)
    if not proposal:
        raise KeyError(f"未找到变更提案：{proposal_id}")
    if proposal["status"] != "pending" or proposal["applied_result"].get("needs_reconciliation"):
        raise control.Conflict("提案已处理或待核对，不可拒绝")
    updated = store.update_proposal(
        proposal_id,
        "rejected",
        applied_result={"rejected_reason": reason.strip()[:200]},
        actor=actor,
    )
    audit_record(
        "agent.proposal.reject",
        "success",
        {"actor": actor, "via": "agent", "session_id": proposal["session_id"], "proposal_id": proposal_id},
    )
    receipt_msg = append_proposal_receipt(
        store,
        updated or proposal,
        event="rejected",
        actor=actor,
        summary_lines=[reason.strip()[:160]] if reason.strip() else [],
    )
    return {"ok": True, "proposal": updated, "receipt_message": receipt_msg}


from astra_backend.agent.proposal_rollback import rollback_proposal as rollback_proposal


def ingest_evolution_proposal(store: AgentStore, queue_path: Optional[Path] = None, *, session_id: str = "evolution-auto") -> Optional[Dict[str, Any]]:
    """将自进化影子评估筛出的待审批候选参数桥接为 AgentStore 审批提案（兼容 v2 队列与 v1 单条格式）。"""
    from astra_backend import dependencies as deps

    path = queue_path or (deps.DATA_DIR / "evolution_proposals_queue.json")
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None

    # 兼容 v2 {"schema_version": 2, "proposals": [...]} 与 v1 {"recommendation": {...}}
    rec: Optional[Dict[str, Any]] = None
    generated_at = str(payload.get("generated_at") or "latest")
    if isinstance(payload.get("proposals"), list) and payload["proposals"]:
        pending_v2 = [
            p for p in payload["proposals"]
            if isinstance(p, dict) and str(p.get("status") or "pending").lower() in {"pending", "approved_for_draft"}
        ]
        if pending_v2:
            top = pending_v2[-1]
            rec = top
            generated_at = str(top.get("generated_at") or top.get("created_at") or generated_at)
    elif isinstance(payload.get("recommendation"), dict):
        rec = payload["recommendation"]
    if not rec:
        return None

    # 确保目标会话存在，避免外键约束失败
    if store.get_session(session_id) is None:
        with store.connect() as conn:
            now_iso = now_business().isoformat()
            conn.execute(
                "INSERT OR IGNORE INTO agent_sessions(id, title, actor, model_id, created_at, updated_at) "
                "VALUES (?, ?, ?, 'auto', ?, ?)",
                (session_id, "自进化影子验证提案", "evolution-engine", now_iso, now_iso),
            )

    delta_r = float(rec.get("delta_expectancy_r") or (rec.get("metrics") or {}).get("delta_expectancy_r") or 0.0)
    risk_changes = rec.get("risk_overrides") or rec.get("changes") or {}
    if not isinstance(risk_changes, dict) or not risk_changes:
        return None
    from .tools_write import build_proposal_item

    items = [build_proposal_item("propose_risk_update", {
        "values": risk_changes, "reason": f"历史评估净期望提升 {delta_r:+.3f}R",
    })]

    return store.create_proposal(
        session_id=session_id,
        title=f"自进化影子验证提升提案 ({generated_at})",
        summary=f"Shadow eval 净期望提升 {delta_r:+.3f}R，建议人工审核采纳",
        items=items,
    )
