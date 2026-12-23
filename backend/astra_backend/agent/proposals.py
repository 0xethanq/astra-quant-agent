"""Agent 变更提案的审批确认、前置策略快照与原子落地引擎。"""
from __future__ import annotations

import json
import logging
from pathlib import Path
import time
from typing import Any, Dict, List, Optional

from astra_backend.config import env_snapshot, env_str, resolve_order_mode

_logger = logging.getLogger(__name__)

from astra_backend.agent.store import AgentStore
from astra_backend.agent.tools_read import build_state_summary
from astra_backend.audit import record as audit_record
from astra_backend.time_utils import BJ_TZ as _CORE_BJ_TZ, now_business, now_business_iso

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


def _apply_single_item(item: Dict[str, Any], actor: str) -> Dict[str, Any]:
    domain = str(item.get("domain") or "")
    action = str(item.get("action") or "")
    payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}

    if domain == "strategy" and action == "create_version":
        from astra_backend.strategy_workbench import require_online_strategy, save_version

        version = save_version(require_online_strategy(payload))
        audit_record("strategy.version.create", "success", {"actor": actor, "via": "agent", "version_id": version["id"]})
        return {"ok": True, "detail": f"策略草案已保存 · {version['id']}"}

    if domain == "strategy" and action == "activate_version":
        from astra_backend.strategy_workbench import account_key, activate

        acct = account_key()
        target_acct = str(payload.get("account_scope") or acct)
        if target_acct != acct:
            raise ValueError("当前活跃账户已变更，请重新发起激活提案")
        vid = payload.get("version_id")
        activate(acct, vid, expected=payload.get("expected_version"), actor=actor, reason=str(payload.get("reason") or ""))
        audit_record("strategy.version.activate", "success", {
            "actor": actor, "via": "agent", "account_scope": acct,
            "before": payload.get("expected_version"), "after": vid,
        })
        return {"ok": True, "detail": f"已激活策略版本 · {vid or '系统默认策略'}"}

    if domain == "strategy" and action == "rollback_version":
        from astra_backend.strategy_workbench import account_key, rollback_to_version

        acct = account_key()
        target_acct = str(payload.get("account_scope") or acct)
        if target_acct != acct:
            raise ValueError("当前活跃账户已变更，请重新发起回滚提案")
        res = rollback_to_version(
            acct,
            target_version_id=payload.get("target_version_id"),
            steps=int(payload.get("steps") or 1),
            to_default=bool(payload.get("to_default")),
            expected=payload.get("expected_version"),
            actor=actor,
            reason=str(payload.get("reason") or ""),
        )
        audit_record("strategy.version.rollback", "success", {
            "actor": actor, "via": "agent", "account_scope": acct,
            "before": res.get("from_version"), "after": res.get("to_version"),
        })
        return {"ok": True, "detail": f"已回滚策略版本 -> {res.get('to_version') or '系统默认策略'}"}

    if domain == "strategy" and action == "set_playbook_state":
        from astra_backend.playbook_registry import evaluate_playbook_promotion_gate, save_playbook_override

        pb = str(payload.get("playbook") or "").strip()
        target_state = str(payload.get("target_state") or "").strip().upper()
        weight = payload.get("weight")
        note = str(payload.get("note") or "")
        force = bool(payload.get("force"))
        gate = evaluate_playbook_promotion_gate(pb, target_state)
        if not gate["allowed"] and not force:
            raise ValueError("; ".join(gate.get("blockers") or ["Playbook promotion gate not satisfied"]))
        updated = save_playbook_override(pb, state=target_state, weight=weight, note=note, actor=actor)
        audit_record("strategy.playbook.update", "success", {
            "actor": actor, "via": "agent", "playbook": pb, "target_state": target_state, "weight": weight,
        })
        return {"ok": True, "detail": f"Playbook {pb} 已更新为 {updated['state']} (权重 {updated['weight']})"}

    if domain == "risk":
        from astra_backend import risk_config
        from astra_backend.config import refresh_settings
        from astra_backend.settings_store import remove_env, update_env

        if action == "reset":
            remove_env(set(risk_config.reset_keys()))
            refresh_settings()
            risk_config.reload_risk_constants()
            try:
                from scripts.instrument_pool import sync_pool_leverage_caps
                cur_v = risk_config.current_values()
                sync_pool_leverage_caps(
                    min_leverage=float(cur_v.get("ASTRA_MIN_LEVERAGE", 2.0)),
                    max_leverage=float(cur_v.get("ASTRA_MAX_LEVERAGE", 5.0)),
                )
            except Exception as exc:
                _logger.warning("Failed to sync pool leverage caps on agent risk reset: %s", exc)
            audit_record("risk.config.reset", "success", {"actor": actor, "via": "agent"})
            return {"ok": True, "detail": "已重置全部风控参数为出厂基线"}

        merged: Dict[str, Any] = {}
        if payload.get("suite_id") and "values" not in payload:
            merged.update(risk_config.suite_values(str(payload["suite_id"])))
        if isinstance(payload.get("values"), dict):
            merged.update(payload["values"])
        env_updates = risk_config.normalize(merged)
        suite_mode = payload.get("order_mode")
        if suite_mode and suite_mode != risk_config.suite_order_mode(payload.get("suite_id")):
            raise ValueError("风控套件的委托订单模式无效")
        update_env({**env_updates, **({"ASTRA_ORDER_MODE": suite_mode} if suite_mode else {})})
        refresh_settings()
        risk_config.reload_risk_constants()
        try:
            from scripts.instrument_pool import sync_pool_leverage_caps
            cur_v = risk_config.current_values()
            sync_pool_leverage_caps(
                min_leverage=float(env_updates.get("ASTRA_MIN_LEVERAGE", cur_v.get("ASTRA_MIN_LEVERAGE", 2.0))),
                max_leverage=float(env_updates.get("ASTRA_MAX_LEVERAGE", cur_v.get("ASTRA_MAX_LEVERAGE", 5.0))),
            )
        except Exception as exc:
            _logger.warning("Failed to sync pool leverage caps on agent risk update: %s", exc)
        audit_record("risk.config.update", "success", {"actor": actor, "via": "agent", "updated": sorted(env_updates.keys())})
        return {"ok": True, "detail": f"已更新 {len(env_updates)} 项风控参数（下一交易周期自动生效）"}

    if domain == "prompt":
        from scripts.prompt_library import activate_profile, create_profile, rollback_profile, update_profile

        if action == "clone_profile":
            created = create_profile(
                str(payload["name"]),
                str(payload.get("description") or ""),
                str(payload.get("source_id") or "allpattern_swing"),
                note=f"Agent 克隆 ({actor})",
            )
            if payload.get("activate"):
                activate_profile(created["id"])
            audit_record("prompt.profile.create", "success", {"actor": actor, "via": "agent", "profile_id": created["id"]})
            return {"ok": True, "detail": f"已创建方案 {created['id']}"}

        if action == "activate_profile":
            pid = str(payload["profile_id"])
            activate_profile(pid)
            audit_record("prompt.profile.activate", "success", {"actor": actor, "via": "agent", "profile_id": pid})
            return {"ok": True, "detail": f"已激活方案 {pid}"}

        if action == "rollback_profile":
            pid = str(payload["profile_id"])
            rev_id = str(payload["revision_id"])
            rollback_profile(pid, rev_id)
            audit_record("prompt.profile.rollback", "success", {"actor": actor, "via": "agent", "profile_id": pid, "revision_id": rev_id})
            return {"ok": True, "detail": f"已回滚方案 {pid} 至 {rev_id}"}

        pid = str(payload["profile_id"])
        pipelines = payload.get("pipelines") or {}
        note = str(payload.get("note") or f"Agent 更新 ({actor})")
        update_profile(pid, {"pipelines": pipelines}, note)
        audit_record("prompt.profile.update", "success", {"actor": actor, "via": "agent", "profile_id": pid})
        return {"ok": True, "detail": f"已保存提示词方案 {pid}"}

    if domain == "council":
        from astra_backend.council_manager import save_council_config

        saved = save_council_config({
            "enabled": payload.get("enabled"),
            "consensus_mode": payload.get("consensus_mode"),
            "timeout_seconds": payload.get("timeout_seconds"),
            "roles": payload.get("roles"),
        })
        audit_record("council.config.update", "success", {"actor": actor, "via": "agent", "enabled": saved.get("enabled")})
        return {"ok": True, "detail": "已更新模型委员会配置"}

    if domain == "instrument":
        from astra_backend import dependencies as deps
        from astra_backend.routers.risk import _holdings_report
        from scripts.instrument_pool import load_instruments, mutate_instruments

        inst_id = str(payload["inst_id"]).upper()
        if action == "add":
            new_item = dict(payload["item"])

            def _append_pool(pool: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
                if any(r.get("instId") == inst_id for r in pool):
                    raise ValueError(f"{inst_id} 已在交易池中")
                if len(pool) >= deps.MAX_POOL_SIZE:
                    raise ValueError(f"交易池已达上限 {deps.MAX_POOL_SIZE}")
                return [*pool, new_item]

            mutate_instruments(_append_pool)
            audit_record("instrument.add", "success", {"actor": actor, "via": "agent", "instId": inst_id})
            return {"ok": True, "detail": f"已新增交易标的 {inst_id}"}

        if action == "remove":
            try:
                from astra_backend.editions import get_edition
                btc_sym = get_edition().btc_symbol
            except Exception:
                btc_sym = "BTC-USDT-SWAP"
            if inst_id in {btc_sym, "BTC-USDT-SWAP"}:
                raise ValueError(f"{btc_sym} 不可删除")
            current = load_instruments()
            if len(current) <= deps.MIN_POOL_SIZE:
                raise ValueError(f"交易池至少保留 {deps.MIN_POOL_SIZE} 个币种")
            trackers = deps.read_json("position_trackers.json", {})
            report = _holdings_report(inst_id, trackers if isinstance(trackers, dict) else {})
            if report["tracker_keys"] or report["held_live"] or report["holdings_unknown"]:
                raise ValueError(f"无法移除 {inst_id}：存在持仓或实时持仓未知")
            mutate_instruments(lambda pool: [r for r in pool if r.get("instId") != inst_id])
            audit_record("instrument.remove", "success", {"actor": actor, "via": "agent", "instId": inst_id})
            return {"ok": True, "detail": f"已移除交易标的 {inst_id}"}

    if domain == "trading_session":
        from astra_backend.trading_session_store import save_trading_session
        from scripts.trader.session import normalize_session

        norm_sess, errs = normalize_session(payload)
        if errs:
            raise ValueError("；".join(errs))
        save_trading_session(norm_sess)
        audit_record("gateway.trading_session.update", "success", {"actor": actor, "via": "agent", "enabled": norm_sess["enabled"]})
        return {"ok": True, "detail": "已更新交易时段限制"}

    if domain == "llm":
        from astra_backend.llm_manager import update_llm_settings

        res = update_llm_settings(
            active_model_id=payload.get("active_model_id"),
            reasoning_effort=payload.get("reasoning_effort"),
            thinking_timeout=payload.get("thinking_timeout"),
            request_attempts=payload.get("request_attempts"),
            fallback_model_ids=payload.get("fallback_model_ids"),
        )
        audit_record("llm.settings.update", "success", {"actor": actor, "via": "agent", "active_model_id": res.get("active_model_id")})
        return {"ok": True, "detail": f"已更新模型设置（主模型：{res.get('active_model_id')}）"}

    if domain == "evolution":
        from astra_backend.evolution_config import save_evolution_config

        save_evolution_config(payload)
        audit_record("evolution.config.update", "success", {"actor": actor, "via": "agent"})
        return {"ok": True, "detail": "已更新定时复盘配置"}

    if domain == "memory":
        from scripts import evolution_shield

        view = evolution_shield.admin_memory_view()
        ver = view.get("version")
        if action == "add":
            evolution_shield.admin_mutate("add", texts=[str(payload["text"])], expected_version=ver)
            audit_record("memory.item.add", "success", {"actor": actor, "via": "agent"})
            return {"ok": True, "detail": "已添加经验规则"}
        if action == "toggle":
            target = evolution_shield.toggle_lesson(str(payload["lesson_id"]), expected_version=ver)
            if not target:
                raise ValueError("未找到指定规则条目")
            audit_record("memory.lesson.toggle", "success", {"actor": actor, "via": "agent", "id": payload["lesson_id"]})
            return {"ok": True, "detail": f"已切换规则状态：{payload['lesson_id']}"}
        if action == "delete":
            evolution_shield.admin_mutate("delete", index=0, lesson_id=str(payload["lesson_id"]), expected_version=ver)
            audit_record("memory.item.delete", "success", {"actor": actor, "via": "agent", "id": payload["lesson_id"]})
            return {"ok": True, "detail": f"已删除规则：{payload['lesson_id']}"}
        if action == "reset":
            evolution_shield.reset_all_lessons(expected_version=ver)
            audit_record("memory.reset_all", "success", {"actor": actor, "via": "agent"})
            return {"ok": True, "detail": "已清空经验规则"}

    if domain == "policy_restore":
        from astra_backend.policy_snapshot import restore_archived_policy

        p_hash = str(payload["policy_hash"])
        restore_archived_policy(policy_hash=p_hash)
        audit_record("policy.restore", "success", {"actor": actor, "via": "agent", "policy_hash": p_hash})
        return {"ok": True, "detail": f"已回滚策略至快照 {p_hash}"}

    if domain == "order_mode":
        from astra_backend.config import refresh_settings
        from astra_backend.settings_store import update_env

        mode = str(payload.get("order_mode") or "").strip().lower()
        if mode not in {"limit", "market", "smart"}:
            raise ValueError(f"不支持的委托订单模式：{mode}")
        update_env({"ASTRA_ORDER_MODE": mode})
        refresh_settings()
        audit_record("system.order_mode.update", "success", {"actor": actor, "via": "agent", "order_mode": mode})
        return {"ok": True, "detail": f"已切换委托订单模式为 {mode}（下一决策周期立即生效）"}

    if domain == "shared_signal":
        from astra_backend.brain.shared_signal_hub import save_shared_signal_control

        paused = payload.get("paused") if "paused" in payload else None
        fb = payload.get("fallback_override") if "fallback_override" in payload else None
        saved = save_shared_signal_control(paused=paused, fallback_override=fb, actor=actor)
        audit_record("control_plane.shared_signal.patch", "success", {"actor": actor, "via": "agent", "paused": saved.get("paused"), "fallback_override": saved.get("fallback_override")})
        return {"ok": True, "detail": f"已更新共享信号控制（paused={saved.get('paused')}, fallback={saved.get('fallback_override') or 'env'}）"}

    if domain == "ops_action":
        act = str(payload.get("action") or action or "").strip().lower()
        if act == "run_dry_run":
            from astra_backend.agent.tools_verify import execute_verify_tool

            res = execute_verify_tool("dry_run_decision_preview", {"mode": "single"})
            audit_record("agent.ops.dry_run", "success" if res.get("ok") else "failed", {"actor": actor, "via": "agent"})
            if not res.get("ok"):
                raise ValueError(str(res.get("error") or "预演失败"))
            return {"ok": True, "detail": "已完成实景快照只读预演"}

        if act == "trigger_evolution_review":
            from astra_backend import dependencies as deps
            from astra_backend.spawn import run_script

            script_path = deps.ROOT / "scripts" / "self_improvement_engine.py"
            if not script_path.is_file():
                raise ValueError("未找到 self_improvement_engine.py")
            cp = run_script(script_path, timeout=240, label="agent-evolution", env=env_snapshot())
            audit_record("agent.ops.evolution", "success" if cp.returncode == 0 else "failed", {"actor": actor, "via": "agent", "rc": cp.returncode})
            if cp.returncode != 0:
                raise ValueError(f"自进化复盘退出码 {cp.returncode}")
            return {"ok": True, "detail": "已完成策略复盘"}

        if act == "cancel_stale_limit_orders":
            from astra_backend import dependencies as deps
            from astra_backend.file_locks import file_lock
            from scripts.risk_constants import LIMIT_ORDER_TTL_MINUTES

            override_dir = env_str("ASTRA_DATA_DIR", "").strip()
            base_dir = Path(override_dir) if (override_dir and deps.DATA_DIR == deps.ROOT / "data") else deps.DATA_DIR
            intents_file = base_dir / "open_order_intents.json"
            removed = 0
            kept = 0
            if intents_file.is_file():
                with file_lock(intents_file):
                    try:
                        raw = json.loads(intents_file.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        raw = []
                    if isinstance(raw, list):
                        cutoff_ms = int(time.time() * 1000) - int(float(LIMIT_ORDER_TTL_MINUTES or 90) * 60_000)
                        fresh: List[Dict[str, Any]] = []
                        for entry in raw:
                            ts_val = int(entry.get("ts") or 0) if isinstance(entry, dict) else 0
                            if ts_val and ts_val < cutoff_ms:
                                removed += 1
                            else:
                                fresh.append(entry)
                        kept = len(fresh)
                        intents_file.write_text(json.dumps(fresh, ensure_ascii=False, indent=2), encoding="utf-8")
            audit_record("agent.ops.cancel_stale", "success", {"actor": actor, "via": "agent", "removed": removed, "kept": kept})
            return {"ok": True, "detail": f"已清理 {removed} 条超期挂单意图（保留 {kept} 条在途）"}

    raise ValueError(f"不支持的变更域或动作：{domain}/{action}")


def apply_proposal(
    store: AgentStore,
    proposal_id: str,
    actor: str,
    selected_item_ids: Optional[List[str]] = None,
    confirmations: Optional[Dict[str, str]] = None,
    item_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """审批通过提案：校验微调覆盖与二次确认短语、前置自动拍策略快照、逐项原子落地、写入回执并记录审计。"""
    from astra_backend.agent.proposal_edit import append_proposal_receipt, recompute_item_with_overrides

    proposal = store.get_proposal(proposal_id)
    if not proposal:
        raise KeyError(f"未找到变更提案：{proposal_id}")
    if proposal["status"] != "pending":
        raise ValueError(f"提案当前状态为 {proposal['status']}，不可重复应用")

    raw_items = proposal.get("items") or []
    all_items: List[Dict[str, Any]] = []
    any_edited = False
    for it in raw_items:
        iid = str(it.get("id") or "")
        ov = (item_overrides or {}).get(iid) if isinstance(item_overrides, dict) else None
        if ov:
            all_items.append(recompute_item_with_overrides(it, ov))
            any_edited = True
        else:
            all_items.append(it)

    if selected_item_ids is not None:
        selected_set = set(selected_item_ids)
        chosen = [it for it in all_items if it.get("id") in selected_set]
    else:
        chosen = list(all_items)

    if not chosen:
        raise ValueError("请至少勾选一项要应用的变更")

    raw_confs = confirmations or {}
    conf_by_id = {str(k): str(v or "").strip().upper() for k, v in raw_confs.items()}
    conf_by_phrase = {str(k).strip().upper(): str(v or "").strip().upper() for k, v in raw_confs.items()}
    missing_phrases: List[str] = []
    for it in chosen:
        req_phrase = str(it.get("required_phrase") or "").strip().upper()
        if not req_phrase:
            continue
        item_id = str(it.get("id") or "")
        provided = conf_by_id.get(item_id) or conf_by_phrase.get(req_phrase) or conf_by_id.get("_global") or ""
        if provided != req_phrase:
            missing_phrases.append(req_phrase)
    if missing_phrases:
        raise ValueError(f"高危变更缺少精确确认短语：{', '.join(dict.fromkeys(missing_phrases))}")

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
        snapshot_hash = str(arch_entry.get("package_hash") or arch_entry.get("policy_hash") or "")
    except Exception:
        snapshot_hash = ""

    pre_state = _capture_extra_pre_state()
    results: List[Dict[str, Any]] = []
    applied_count = 0
    failed_count = 0

    for it in chosen:
        item_id = str(it.get("id") or "")
        try:
            res = _apply_single_item(it, actor)
            applied_count += 1
            results.append({"item_id": item_id, "title": it.get("title"), "ok": True, "detail": res.get("detail", "")})
        except Exception as exc:
            failed_count += 1
            results.append({"item_id": item_id, "title": it.get("title"), "ok": False, "error": str(exc)})

    if applied_count > 0 and failed_count == 0:
        final_status = "applied"
    elif applied_count > 0 and failed_count > 0:
        final_status = "partially_applied"
    else:
        final_status = "failed"

    audit_record(
        "agent.proposal.apply",
        "success" if failed_count == 0 else ("partial" if applied_count > 0 else "failed"),
        {
            "actor": actor,
            "via": "agent",
            "session_id": proposal["session_id"],
            "proposal_id": proposal_id,
            "snapshot_hash": snapshot_hash,
            "results": results,
        },
    )

    updated = store.update_proposal(
        proposal_id,
        final_status,
        snapshot_hash=snapshot_hash,
        pre_state=pre_state,
        applied_result={"results": results, "applied_count": applied_count, "failed_count": failed_count, "edited": any_edited},
        items=all_items if any_edited else None,
        actor=actor,
    )
    receipt_lines = [
        f"{'✓' if r.get('ok') else '✗'} {r.get('title')}: {r.get('detail') or r.get('error') or ''}"
        for r in results
    ]
    receipt_msg = append_proposal_receipt(store, updated or proposal, event=final_status, actor=actor, summary_lines=receipt_lines)
    return {
        "ok": failed_count == 0,
        "status": final_status,
        "proposal": updated,
        "receipt_message": receipt_msg,
        "snapshot_hash": snapshot_hash,
        "results": results,
        "state_summary": build_state_summary(),
    }


def reject_proposal(store: AgentStore, proposal_id: str, actor: str, reason: str = "") -> Dict[str, Any]:
    from astra_backend.agent.proposal_edit import append_proposal_receipt

    proposal = store.get_proposal(proposal_id)
    if not proposal:
        raise KeyError(f"未找到变更提案：{proposal_id}")
    if proposal["status"] != "pending":
        raise ValueError(f"提案当前状态为 {proposal['status']}，不可再拒绝")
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


def ingest_evolution_proposal(store: AgentStore, queue_path: Optional[Path] = None, *, session_id: str = "evolution-auto") -> Optional[Dict[str, Any]]:
    """将自进化影子评估筛出的待审批候选参数桥接为 AgentStore 审批提案。"""
    from astra_backend import dependencies as deps

    path = queue_path or (deps.DATA_DIR / "evolution_proposals_queue.json")
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict) or not payload.get("recommendation"):
        return None
    rec = payload["recommendation"]
    return store.create_proposal(
        session_id=session_id,
        title=f"自进化影子验证提升提案 ({payload.get('generated_at') or 'latest'})",
        summary=f"Shadow eval 净期望提升 {rec.get('delta_expectancy_r', 0):+.3f}R，建议人工审核采纳",
        items=[],
    )
