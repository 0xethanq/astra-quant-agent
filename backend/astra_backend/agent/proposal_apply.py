"""Single-item mutation dispatcher for Agent change proposals."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import tempfile
import time
from typing import Any, Dict, List

from astra_backend.agent import change_control as control
from astra_backend.audit import record as audit_record
from astra_backend.config import env_snapshot, env_str

_logger = logging.getLogger(__name__)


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
        from astra_backend.strategy_review import activate_reviewed
        from astra_backend.strategy_workbench import StrategyChanged, account_key

        acct = account_key()
        target_acct = str(payload.get("account_scope") or "")
        if not target_acct or target_acct != acct:
            raise control.Conflict("当前活跃账户已变更，请重新发起激活提案")
        review_id = str(payload.get("review_id") or "").strip()
        if not review_id:
            raise control.Conflict("该策略发布提案缺少统一评审凭证，请重新生成提案")
        vid = str(payload.get("version_id") or "").strip()
        if not vid:
            raise ValueError("请提供要发布的策略版本 ID")
        try:
            activate_reviewed(
                acct,
                vid,
                expected=payload.get("expected_version"),
                actor=actor,
                reason=str(payload.get("reason") or ""),
                job_id=payload.get("job_id"),
                lab_job_id=payload.get("lab_job_id"),
                review_id=review_id,
            )
        except StrategyChanged as exc:
            raise control.Conflict(str(exc)) from exc
        audit_record("strategy.version.activate", "success", {
            "actor": actor, "via": "agent", "account_scope": acct,
            "before": payload.get("expected_version"), "after": vid,
            "job_id": payload.get("job_id"), "review_id": review_id,
        })
        return {"ok": True, "detail": f"已激活策略版本 · {vid}"}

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
            from .write_tools.risk_and_market import pool_candidate

            new_item = pool_candidate(inst_id)
            if new_item != payload["item"]:
                raise control.Conflict("合约规格已变化，请重新生成提案")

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
                        fd, tmp_name = tempfile.mkstemp(prefix=".intents-", suffix=".tmp", dir=intents_file.parent)
                        try:
                            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                                handle.write(json.dumps(fresh, ensure_ascii=False, indent=2))
                                handle.flush()
                                os.fsync(handle.fileno())
                            os.replace(tmp_name, intents_file)
                        except Exception:
                            Path(tmp_name).unlink(missing_ok=True)
                            raise
            audit_record("agent.ops.cancel_stale", "success", {"actor": actor, "via": "agent", "removed": removed, "kept": kept})
            return {"ok": True, "detail": f"已清理 {removed} 条超期挂单意图（保留 {kept} 条在途）"}

    raise ValueError(f"不支持的变更域或动作：{domain}/{action}")
