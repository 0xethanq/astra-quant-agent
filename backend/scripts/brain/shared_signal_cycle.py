"""Subscriber & publisher cycle integration for the cross-venue Shared Signal Bus."""
from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from astra_backend.brain.shared_signal import (
    adapt_shared_signal_for_subscriber,
    publish_shared_signal,
    wait_and_load_shared_signal,
    write_subscriber_heartbeat,
)
from astra_backend.config import env_str
from astra_backend.file_locks import file_lock
from astra_backend.logging_setup import get_stdout_logger
from astra_backend.strategy_workbench import ONLINE_STRATEGY_MODE
from scripts.brain.dispatch_trace import _record_dispatch_trace

_logger = logging.getLogger(__name__)
_out_log = get_stdout_logger(__name__)

__all__ = [
    "extract_expected_signal_id",
    "read_llm_cost_total_usd",
    "run_subscriber_shared_signal_cycle",
    "publish_cycle_shared_signal",
]


def read_llm_cost_total_usd() -> float:
    """Fail-soft read of cumulative estimated LLM spend USD for publisher cycle deltas."""
    try:
        from astra_gateway.publisher import DB_PATH
        from astra_gateway.store import GatewayStore

        bd = GatewayStore(DB_PATH).model_stats_breakdown()
        return float((bd or {}).get("total_estimated_cost_usd") or 0.0)
    except Exception as exc:
        _logger.debug("LLM cost total read skipped: %s", exc)
        return 0.0


def extract_expected_signal_id(wakeup_reason: str = "") -> str:
    raw = str(wakeup_reason or env_str("ASTRA_EVENT_WAKEUP_REASON", "")).strip()
    if raw.startswith("shared_signal:"):
        return raw.split(":", 1)[1].split(";", 1)[0].strip()
    return ""


def run_subscriber_shared_signal_cycle(
    *,
    shared_cfg: Dict[str, Any],
    packages: List[Dict[str, Any]],
    active_inst_ids: set,
    active_position_sides: Dict[str, str],
    usdt_available: Optional[float],
    runtime_context: Dict[str, Any],
    policy_hash: str,
    policy_snapshot: Optional[Dict[str, Any]],
    policy_summary: str,
    policy_version: str,
    time_str: str,
    min_leverage: int,
    max_leverage: int,
    risk_per_trade_ratio: float,
    max_margin_equity_ratio: float,
    assemble_decision_cache: Callable[..., Dict[str, Any]],
    atomic_write_json: Callable[[str, Any], None],
    normalize_position_management: Callable[..., List[Dict[str, Any]]],
    build_history_record: Callable[..., Dict[str, Any]],
    record_cycle_health: Callable[[str, str], None],
    safe_float: Callable[..., float],
    ai_decision_cache_file: str,
    ai_decision_history_file: str,
    ai_position_management_file: str,
    json_mod: Any,
    os_mod: Any,
    time_mod: Any,
    strategy: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """Consume and adapt the publisher's shared signal with zero LLM calls.

    Returns ``(handled, standard_cache)``. When ``handled`` is ``False``, the
    caller should fall back to local LLM inference (only when
    ``ASTRA_SHARED_SIGNAL_FALLBACK=local``).
    """
    t0 = time_mod.time()
    expected_signal_id = extract_expected_signal_id()
    fallback_mode = str(shared_cfg.get("fallback") or "skip")
    if bool(shared_cfg.get("paused", False)):
        _out_log.info("[SharedSignal] 共享信号消费已临时暂停（Admin 控制面），跳过本轮新开仓（0 LLM 调用）")
        try:
            write_subscriber_heartbeat(
                shared_cfg["signal_file"],
                status="paused",
                fallback_mode=fallback_mode,
                paused=True,
                llm_calls=0,
                now_s=t0,
            )
        except Exception as hb_exc:
            _logger.debug("Subscriber paused heartbeat skipped: %s", hb_exc)
        record_cycle_health("ok", "共享信号消费已暂停")
        return True, None

    signal_payload = wait_and_load_shared_signal(
        shared_cfg["signal_file"],
        expected_signal_id=expected_signal_id,
        wait_seconds=int(shared_cfg.get("wait_seconds", 180)),
        max_age_seconds=int(shared_cfg.get("max_age_seconds", 600)),
    )
    if signal_payload is None:
        if fallback_mode == "local":
            _out_log.warning(
                "[SharedSignal] 等待主站信号超时（%ss），按 fallback=local 降级为本所 LLM 推理",
                shared_cfg.get("wait_seconds", 180),
            )
            try:
                write_subscriber_heartbeat(
                    shared_cfg["signal_file"],
                    status="timeout_fallback_local",
                    fallback_mode=fallback_mode,
                    paused=False,
                    llm_calls=1,
                    now_s=time_mod.time(),
                )
            except Exception as hb_exc:
                _logger.debug("Subscriber fallback heartbeat skipped: %s", hb_exc)
            return False, None
        _out_log.warning(
            "[SharedSignal] 等待主站信号超时（%ss），按 skip 策略跳过本轮新开仓（0 LLM 调用）",
            shared_cfg.get("wait_seconds", 180),
        )
        try:
            write_subscriber_heartbeat(
                shared_cfg["signal_file"],
                status="timeout_skip",
                fallback_mode=fallback_mode,
                paused=False,
                llm_calls=0,
                now_s=time_mod.time(),
            )
        except Exception as hb_exc:
            _logger.debug("Subscriber timeout heartbeat skipped: %s", hb_exc)
        record_cycle_health("failed", "等待共享信号超时，跳过本轮新开仓")
        return True, None

    # Only a publisher running the same AI contract may place orders for a subscriber.
    published = signal_payload.get("decisions_by_base") or {}
    if not published or any(
        not isinstance(row, dict) or row.get("schema_version") != ONLINE_STRATEGY_MODE
        for row in published.values()
    ):
        record_cycle_health("failed", "共享信号没有可验证的 AI 决策版本")
        return True, None
    publisher_venue = str(signal_payload.get("publisher_venue") or "publisher")
    signal_id = str(signal_payload.get("signal_id") or "")
    shared_meta = {
        "role": "subscriber",
        "publisher_venue": publisher_venue,
        "signal_id": signal_id,
        "slot_15m": signal_payload.get("slot_15m"),
        "published_at_ms": signal_payload.get("published_at_ms"),
        "published_at": signal_payload.get("published_at"),
    }

    _sub_venue, _sub_acct, _sub_env = "", "", ""
    try:
        from scripts.okx_runtime import current_environment
        _cur_env = current_environment()
        _sub_venue = str(getattr(_cur_env, "venue", None) or "")
        _sub_acct = str(getattr(_cur_env, "identity", None) or "")
        _sub_env = str(getattr(_cur_env, "mode", None) or "")
    except Exception as exc:
        _logger.debug("Subscriber env lookup for direction guard skipped: %s", exc)

    decisions_dict, raw_pos_mgmt, macro_summary = adapt_shared_signal_for_subscriber(
        signal_payload,
        packages=packages,
        active_inst_ids=active_inst_ids,
        active_position_sides=active_position_sides,
        usdt_available=usdt_available,
        min_leverage=min_leverage,
        max_leverage=max_leverage,
        max_price_drift_pct=float(shared_cfg.get("max_price_drift_pct", 0.02)),
        sync_closes=bool(shared_cfg.get("sync_closes", True)),
        risk_per_trade_ratio=risk_per_trade_ratio,
        max_margin_equity_ratio=max_margin_equity_ratio,
        local_direction_recheck=False,
        venue=_sub_venue,
        account_key=_sub_acct,
        environment=_sub_env,
        strategy_version_id=str((strategy or {}).get("id") or ""),
    )
    pos_mgmt_list = normalize_position_management(
        raw_pos_mgmt, active_inst_ids, safe_float=safe_float,
    )
    council_status = {"ran": False, "reason": f"共享信号订阅 ({publisher_venue})"}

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

    attribution: Dict[str, Any] = {
        "schema_version": ONLINE_STRATEGY_MODE,
        "strategy_mode": ONLINE_STRATEGY_MODE,
        "shared_signal": shared_meta,
    }
    if strategy:
        attribution.update(
            strategy_version=strategy.get("id"),
            strategy_exit_policy=strategy.get("exit_policy"),
        )
        for key in ("position_handoff", "counter_4h_policy"):
            if strategy.get(key):
                attribution[key] = strategy[key]

    for row in standard_cache.values():
        if isinstance(row, dict) and isinstance(row.get("decision"), dict):
            row["decision"].update(attribution)

    synthetic_prompt = (
        f"[SharedSignal Subscriber] source={publisher_venue} signal_id={signal_id} "
        f"published_at={signal_payload.get('published_at') or ''}"
    )
    brain_output = {
        "schema_version": ONLINE_STRATEGY_MODE,
        "macro_assessment": macro_summary,
        "shared_signal": shared_meta,
        "decisions": decisions_dict,
        "position_management": pos_mgmt_list,
    }
    cycle_id = _record_dispatch_trace(
        runtime_context=runtime_context,
        packages=packages,
        strategy=strategy,
        brain_output=brain_output,
        standard_cache=standard_cache,
        pos_mgmt_list=pos_mgmt_list,
        macro_summary=macro_summary,
        full_prompt_text=synthetic_prompt,
        raw_res={"usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}},
        t0=t0,
        time_mod=time_mod,
        os_mod=os_mod,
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

    with file_lock(ai_decision_cache_file):
        atomic_write_json(ai_decision_cache_file, standard_cache)

    atomic_write_json(ai_position_management_file, {
        "timestamp": int(time_mod.time()),
        "time_str": time_str,
        "policy_version": policy_version,
        "policy_hash": policy_hash,
        **({"strategy_version": strategy.get("id")} if strategy else {}),
        **({"strategy_exit_policy": strategy.get("exit_policy")} if strategy and strategy.get("exit_policy") else {}),
        "schema_version": ONLINE_STRATEGY_MODE,
        **({"position_handoff": strategy.get("position_handoff")} if strategy and strategy.get("position_handoff") else {}),
        **({"cycle_id": cycle_id} if cycle_id else {}),
        "shared_signal": shared_meta,
        "instructions": pos_mgmt_list,
    })

    history_record = build_history_record(
        time_str=time_str,
        policy_version=policy_version,
        policy_hash=policy_hash,
        policy_snapshot=policy_snapshot,
        policy_summary=policy_summary,
        macro_summary=macro_summary,
        council_status=council_status,
        ai_last_prompt=synthetic_prompt,
        pos_mgmt_list=pos_mgmt_list,
        council_transcript=None,
        packages=packages,
        standard_cache=standard_cache,
    )
    if isinstance(history_record, dict):
        history_record.update(attribution)
        if cycle_id:
            history_record["cycle_id"] = cycle_id

    history_list: List[Any] = []
    if os_mod.path.exists(ai_decision_history_file):
        try:
            with open(ai_decision_history_file, "r", encoding="utf-8") as fh:
                loaded = json_mod.load(fh)
            if isinstance(loaded, list):
                history_list = loaded
        except (OSError, ValueError, TypeError) as exc:
            _logger.warning("Failed to read existing ai_decision_history in subscriber mode: %s", exc)

    history_list.insert(0, history_record)
    history_list = history_list[:50]
    for idx, item in enumerate(history_list):
        if idx > 0 and isinstance(item, dict) and "ai_last_prompt" in item:
            p_text = str(item["ai_last_prompt"])
            if len(p_text) > 500:
                item["ai_last_prompt"] = p_text[:200] + "...(历史轮次已精简收敛)"

    atomic_write_json(ai_decision_history_file, history_list)

    now_done = time_mod.time()
    latency = round(now_done - t0, 2)
    pub_ms = int(safe_float(signal_payload.get("published_at_ms"), 0.0))
    lag_seconds = max(0.0, now_done - (pub_ms / 1000.0)) if pub_ms > 0 else None
    drift_skip_count = sum(
        1
        for dec in decisions_dict.values()
        if isinstance(dec, dict) and "跨所价差超限" in str(dec.get("gate_reason") or "")
    )
    close_sync_count = sum(
        1
        for pm in pos_mgmt_list
        if isinstance(pm, dict) and str(pm.get("action") or "").upper() == "CLOSE_MARKET"
    )
    saved_delta = max(0.0, safe_float(signal_payload.get("cycle_llm_cost_usd"), 0.0))
    try:
        write_subscriber_heartbeat(
            shared_cfg["signal_file"],
            status="synced",
            slot_15m=int(safe_float(signal_payload.get("slot_15m"), 0.0)) or None,
            signal_id=signal_id,
            published_at_ms=pub_ms,
            lag_seconds=lag_seconds,
            adapted_count=len(decisions_dict),
            drift_skip_count=drift_skip_count,
            close_sync_count=close_sync_count,
            fallback_mode=fallback_mode,
            paused=False,
            llm_calls=0,
            saved_cost_usd_delta=saved_delta,
            health={"ok": True},
            now_s=now_done,
        )
    except Exception as hb_exc:
        _logger.debug("Subscriber synced heartbeat skipped: %s", hb_exc)
    _out_log.info(
        "[SharedSignal] ✅ 订阅适配完成 (来源=%s, signal_id=%s, 标的=%s, 漂移跳过=%s, 耗时=%ss, LLM=0)",
        publisher_venue,
        signal_id,
        len(packages),
        drift_skip_count,
        latency,
    )
    record_cycle_health("ok", "")
    return True, standard_cache


def publish_cycle_shared_signal(
    *,
    signal_file: str,
    standard_cache: Dict[str, Any],
    packages: Sequence[Dict[str, Any]],
    active_position_sides: Dict[str, str],
    ai_position_management_file: str,
    policy_version: str,
    policy_hash: str,
    time_str: str,
    json_mod: Any,
    os_mod: Any,
    cycle_llm_cost_usd: float = 0.0,
    publisher_health: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Fail-soft publish of the publisher's completed decision cache to the shared signal bus."""
    try:
        pos_mgmt_list: List[Dict[str, Any]] = []
        cycle_id: Optional[str] = None
        if ai_position_management_file and os_mod.path.exists(ai_position_management_file):
            try:
                with open(ai_position_management_file, "r", encoding="utf-8") as fh:
                    pm_data = json_mod.load(fh)
                if isinstance(pm_data, dict):
                    cycle_id = pm_data.get("cycle_id")
                    if isinstance(pm_data.get("instructions"), list):
                        pos_mgmt_list = pm_data["instructions"]
            except (OSError, ValueError, TypeError) as exc:
                _logger.debug("Could not read position management file for shared signal publish: %s", exc)

        macro_summary = ""
        for row in (standard_cache or {}).values():
            if isinstance(row, dict):
                if not macro_summary and row.get("macro_assessment"):
                    macro_summary = str(row["macro_assessment"])
                dec = row.get("decision") if isinstance(row.get("decision"), dict) else {}
                if not cycle_id and dec.get("cycle_id"):
                    cycle_id = str(dec["cycle_id"])
                if macro_summary and cycle_id:
                    break

        payload = publish_shared_signal(
            signal_file,
            standard_cache=standard_cache,
            packages=packages,
            pos_mgmt_list=pos_mgmt_list,
            active_position_sides=active_position_sides,
            macro_summary=macro_summary,
            policy_version=policy_version,
            policy_hash=policy_hash,
            time_str=time_str,
            cycle_id=cycle_id,
            cycle_llm_cost_usd=cycle_llm_cost_usd,
            publisher_health=publisher_health,
        )
        _out_log.info(
            "[SharedSignal] 📡 已发布共享信号 signal_id=%s (标的=%s, 失效平仓=%s)",
            payload.get("signal_id"),
            len(payload.get("decisions_by_base") or {}),
            len(payload.get("close_signals_by_base") or {}),
        )
        return payload
    except Exception as exc:
        _out_log.warning("[SharedSignal] ⚠️ 发布共享信号失败（不影响主站本地交易）: %s", exc)
        return None
