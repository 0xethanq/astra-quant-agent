"""Restore the prior policy and configuration for a proposal."""
from __future__ import annotations

import logging
from typing import Any, Dict, List
from astra_backend.agent.store import AgentStore
from astra_backend.agent.tools_read import build_state_summary
from astra_backend.audit import record as audit_record
from astra_backend.time_utils import now_business_iso

_logger = logging.getLogger(__name__)


def rollback_proposal(store: AgentStore, proposal_id: str, actor: str) -> Dict[str, Any]:
    """一键回滚已应用的 Agent 提案，尽量恢复到变更前自动捕获的策略快照与运行状态。"""
    proposal = store.get_proposal(proposal_id)
    if not proposal:
        raise KeyError(f"未找到变更提案：{proposal_id}")
    if proposal["status"] not in ("applied", "partially_applied"):
        raise ValueError(f"提案当前状态为 {proposal['status']}，仅支持回滚已应用提案")
    if proposal.get("rolled_back"):
        raise ValueError("该提案已完成回滚，不可重复回滚")
    applied = (proposal.get("applied_result") or {}).get("results") or []
    applied_ids = {result.get("item_id") for result in applied if result.get("ok")}
    items = [item for item in (proposal.get("items") or []) if not applied or item.get("id") in applied_ids]
    if items and all(item.get("domain") == "strategy" and item.get("action") == "create_version" for item in items):
        raise ValueError("策略草案没有修改运行配置。已发布版本可在策略工作台切回上一版本。")

    pre = proposal.get("pre_state") if isinstance(proposal.get("pre_state"), dict) else {}
    has_strategy_change = any(it.get("domain") == "strategy" and it.get("action") in {"activate_version", "rollback_version"} for it in items)
    if has_strategy_change:
        from astra_backend.strategy_workbench import account_key, get_version, require_online_strategy, resolve_strategy_model

        sw_pre = pre.get("strategy_workbench") or {}
        if sw_pre.get("account_scope") != account_key():
            raise ValueError("当前活跃账户已变更，请在策略工作台操作")
        previous = sw_pre.get("active_version")
        if not previous:
            raise ValueError("策略提案回滚需要之前生效的 V2 版本")
        resolve_strategy_model(require_online_strategy(get_version(previous)))

    details: List[str] = []
    snap_hash = str(proposal.get("snapshot_hash") or "").strip()
    if snap_hash:
        try:
            from astra_backend.policy_snapshot import restore_archived_policy

            restore_archived_policy(policy_hash=snap_hash)
            details.append(f"已恢复前置策略快照 {snap_hash}")
        except Exception as exc:
            details.append(f"前置策略快照恢复警告：{exc}")

    prev_order_mode = str(pre.get("order_mode") or "").strip().lower()
    if prev_order_mode in {"limit", "market", "smart"}:
        from astra_backend.config import refresh_settings
        from astra_backend.settings_store import update_env

        update_env({"ASTRA_ORDER_MODE": prev_order_mode})
        refresh_settings()
        details.append(f"已恢复委托订单模式为 {prev_order_mode}")

    if isinstance(pre.get("trading_session"), dict) and pre["trading_session"]:
        try:
            from astra_backend.trading_session_store import save_trading_session
            from scripts.trader.session import normalize_session

            norm_sess, errs = normalize_session(pre["trading_session"])
            if not errs:
                save_trading_session(norm_sess)
                details.append("已恢复交易时段配置")
        except Exception as exc:
            _logger.warning("Failed to rollback trading_session: %s", exc)

    if isinstance(pre.get("llm_settings"), dict) and pre["llm_settings"].get("active_model_id"):
        try:
            from astra_backend.llm_manager import update_llm_settings

            ls = pre["llm_settings"]
            update_llm_settings(
                active_model_id=ls.get("active_model_id"),
                reasoning_effort=ls.get("active_reasoning_effort"),
                thinking_timeout=ls.get("thinking_timeout"),
                request_attempts=ls.get("request_attempts"),
                fallback_model_ids=ls.get("fallback_model_ids"),
            )
            details.append("已恢复 LLM 全局设置")
        except Exception as exc:
            _logger.warning("Failed to rollback llm_settings: %s", exc)

    if isinstance(pre.get("instruments_full"), list) and pre["instruments_full"]:
        try:
            from scripts.instrument_pool import save_instruments

            save_instruments(pre["instruments_full"])
            details.append(f"已恢复标的池配置（{len(pre['instruments_full'])} 项）")
        except Exception as exc:
            _logger.warning("Failed to rollback instruments_full: %s", exc)

    if isinstance(pre.get("evolution_config"), dict) and pre["evolution_config"]:
        try:
            from astra_backend.evolution_config import save_evolution_config

            save_evolution_config(pre["evolution_config"])
            details.append("已恢复自进化引擎配置")
        except Exception as exc:
            _logger.warning("Failed to rollback evolution_config: %s", exc)

    if has_strategy_change:
        sw_pre = pre.get("strategy_workbench") if isinstance(pre.get("strategy_workbench"), dict) else {}
        if sw_pre.get("account_scope"):
            try:
                from astra_backend.strategy_workbench import account_key, activate, list_versions

                if account_key() == sw_pre["account_scope"]:
                    cur_ver = list_versions(sw_pre["account_scope"]).get("active_version")
                    prev_ver = sw_pre.get("active_version")
                    if cur_ver != prev_ver:
                        activate(
                            sw_pre["account_scope"],
                            prev_ver,
                            expected=cur_ver,
                            actor=actor,
                            reason=f"proposal_rollback:{proposal_id}",
                        )
                        details.append(f"已恢复激活策略版本为 {prev_ver or '系统默认策略'}")
            except Exception as exc:
                details.append(f"策略版本恢复警告：{exc}")

    old_res = dict(proposal.get("applied_result") or {})
    old_res.update({
        "rolled_back": True,
        "rolled_back_at": now_business_iso(),
        "rolled_back_by": actor,
        "rollback_details": details,
    })
    updated = store.update_proposal(
        proposal_id,
        proposal["status"],
        applied_result=old_res,
        actor=actor,
    )
    audit_record(
        "agent.proposal.rollback",
        "success",
        {
            "actor": actor,
            "via": "agent",
            "session_id": proposal["session_id"],
            "proposal_id": proposal_id,
            "snapshot_hash": snap_hash,
            "details": details,
        },
    )
    from astra_backend.agent.proposal_edit import append_proposal_receipt

    receipt_msg = append_proposal_receipt(store, updated or proposal, event="rolled_back", actor=actor, summary_lines=details)
    return {
        "ok": True,
        "proposal": updated,
        "receipt_message": receipt_msg,
        "details": details,
        "state_summary": build_state_summary(),
    }
