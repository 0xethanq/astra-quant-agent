"""Agent 变更提案的审批确认、前置策略快照与原子落地引擎。"""
from __future__ import annotations

import json
import logging
from pathlib import Path
import time
from typing import Any, Dict, List, Optional

from astra_backend.config import env_snapshot, env_str, resolve_order_mode

_logger = logging.getLogger(__name__)

from astra_backend.agent import change_control as control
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

        def check_pool(pool):
            expected = item.get("approval", {}).get("pool")
            if expected and control.pool_version(pool) != expected:
                raise control.Conflict("标的池已变化，请重新确认")

        if action == "add":
            new_item = dict(payload["item"])

            def _append_pool(pool: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
                check_pool(pool)
                if any(r.get("instId") == inst_id for r in pool):
                    raise ValueError(f"{inst_id} 已在交易池中")
                if len(pool) >= deps.MAX_POOL_SIZE:
                    raise ValueError(f"交易池已达上限 {deps.MAX_POOL_SIZE}")
                return [*pool, new_item]

            mutate_instruments(_append_pool)
            audit_record(
                "instrument.add",
                "success",
                {"actor": actor, "via": "agent", "instId": inst_id},
            )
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
            report = _holdings_report(
                inst_id, trackers if isinstance(trackers, dict) else {}
            )
            if (
                report["tracker_keys"]
                or report["held_live"]
                or report["holdings_unknown"]
            ):
                raise ValueError(f"无法移除 {inst_id}：存在持仓或实时持仓未知")
            from scripts import okx_rest

            pending = okx_rest.pending_orders(inst_id=inst_id)
            if not isinstance(pending, list) or pending:
                raise ValueError("存在挂单或无法核实挂单状态")

            def remove(pool):
                check_pool(pool)
                if len(pool) <= deps.MIN_POOL_SIZE or not any(
                    r.get("instId") == inst_id for r in pool
                ):
                    raise control.Conflict("标的池已变化")
                return [r for r in pool if r.get("instId") != inst_id]

            mutate_instruments(remove)
            audit_record(
                "instrument.remove",
                "success",
                {"actor": actor, "via": "agent", "instId": inst_id},
            )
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
                        import os as _os
                        import tempfile as _tempfile
                        fd, tmp_name = _tempfile.mkstemp(prefix=".intents-", suffix=".tmp", dir=intents_file.parent)
                        try:
                            with _os.fdopen(fd, "w", encoding="utf-8") as handle:
                                handle.write(json.dumps(fresh, ensure_ascii=False, indent=2))
                                handle.flush()
                                _os.fsync(handle.fileno())
                            _os.replace(tmp_name, intents_file)
                        except Exception:
                            Path(tmp_name).unlink(missing_ok=True)
                            raise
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

    # 原子抢占提案（SQLite BEGIN IMMEDIATE CAS），防止并发双击/重试造成双应用
    claim_token = store.claim_proposal(proposal_id, actor=actor)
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
        pre_state["scope"] = control.scope()
        store.checkpoint(proposal_id, claim_token, snapshot_hash, pre_state, [])
    except Exception as exc:
        store.release_proposal_claim(proposal_id, claim_token)
        _logger.warning("Agent proposal snapshot failed (%s)", type(exc).__name__)
        raise control.Conflict("无法保存变更前快照，未执行变更") from exc
    results: List[Dict[str, Any]] = []
    applied_count = 0
    failed_count = 0

    for index, it in enumerate(chosen):
        item_id = str(it.get("id") or "")
        operation = it["domain"] + "." + it.get("action", "update")
        store.record_step(
            proposal["session_id"], proposal_id, index, operation, "running"
        )
        try:
            res = control.apply_checked(it, actor, _apply_single_item)
            applied_count += 1
            results.append(
                {
                    "item_id": item_id,
                    "title": it.get("title"),
                    "ok": True,
                    "detail": res.get("detail", ""),
                    "settings": res.get("settings"),
                }
            )
        except Exception as exc:
            failed_count += 1
            _logger.warning("Agent step %s failed (%s)", operation, type(exc).__name__)
            results.append(
                {
                    "item_id": item_id,
                    "title": it.get("title"),
                    "ok": False,
                    "error": "执行失败，请核对目标状态",
                }
            )
        store.checkpoint(proposal_id, claim_token, snapshot_hash, pre_state, results)
        store.record_step(
            proposal["session_id"],
            proposal_id,
            index,
            operation,
            "ok" if results[-1]["ok"] else "error",
        )
        if failed_count:
            break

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
        claim_token=claim_token,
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
