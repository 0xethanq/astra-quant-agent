"""Scoped proposal baselines, atomic settings changes and read-back verification."""

from __future__ import annotations

from decimal import Decimal
from hashlib import sha256
import json
import time
import uuid

from astra_backend import risk_config, trading_settings
from astra_backend.config import refresh_settings, resolve_order_mode
from astra_backend.editions import active_venue
from astra_backend.file_locks import file_lock
from astra_backend.settings_store import trading_settings_path, update_env

PAUSE = "ASTRA_TRADING_PAUSED"
ORDER = "ASTRA_ORDER_MODE"


class Conflict(ValueError):
    """Approval no longer describes the target resource."""


def scope():
    from astra_backend.strategy_workbench import account_key

    return sha256(f"{active_venue()}/{account_key()}".encode()).hexdigest()


def settings_target(item):
    data = item.get("payload") or {}
    if item["domain"] == "entry_pause":
        return {PAUSE: "1" if data["paused"] else "0"}
    if item["domain"] == "order_mode":
        return {ORDER: data["order_mode"]}
    if item["domain"] == "risk" and item["action"] == "update":
        updates = risk_config.normalize(data["values"])
        if Decimal(updates.get("ASTRA_SHADOW_EVAL_ENABLED", "0")) != 0:
            raise Conflict("Agent 不允许启动影子评估")
        if data.get("order_mode"):
            updates[ORDER] = data["order_mode"]
        return updates
    return {}


def current(keys):
    cfg = trading_settings.read(trading_settings_path())
    risks = risk_config.current_values()
    result = {}
    for key in keys:
        if key == ORDER:
            result[key] = cfg.get(key) or resolve_order_mode()
        elif key == PAUSE:
            result[key] = cfg.get(key) or (
                "1" if refresh_settings().trading_paused else "0"
            )
        else:
            result[key] = str(risks[key])
    return result


def pause_proposal(args):
    if type(args.get("paused")) is not bool or args.keys() - {"paused", "reason"}:
        raise ValueError("Invalid pause request")
    pause = args["paused"]
    if pause == (current([PAUSE])[PAUSE] == "1"):
        raise ValueError("开仓状态未改变")
    return dict(
        id="item_" + uuid.uuid4().hex[:10],
        domain="entry_pause",
        action="update",
        title="暂停新开仓" if pause else "恢复新开仓",
        reason=str(args.get("reason", ""))[:300],
        payload={"paused": pause},
        diff_type="kv",
        high_risk=True,
        required_phrase="PAUSE ENTRIES" if pause else "RESUME ENTRIES",
        diff=[dict(field=PAUSE, label="暂停新开仓", before=not pause, after=pause)],
        warnings=["仅影响后续常规决策周期，不撤已有挂单，不平仓，保留持仓保护。"],
    )


def resource_version(domains):
    """Fingerprint the fields a non-settings rollback would restore."""
    from .proposals import _capture_extra_pre_state
    from astra_backend.policy_snapshot import (
        capture_full_strategy_package,
        package_identity,
    )

    fields = {
        "llm": "llm_settings",
        "strategy": "strategy_workbench",
        "evolution": "evolution_config",
        "trading_session": "trading_session",
    }
    selected = [fields[d] for d in domains if d in fields]
    state = {}
    if selected:
        extra = _capture_extra_pre_state()
        for key in selected:
            if not extra.get(key):
                raise Conflict("缺少目标状态，无法确认变更")
            state[key] = extra[key]
    if "shared_signal" in domains:
        from astra_backend.brain.shared_signal_hub import load_shared_signal_control

        state["shared_signal"] = load_shared_signal_control()
    if domains & {"risk", "prompt", "memory", "council", "policy_restore"}:
        state["policy"] = package_identity(capture_full_strategy_package()["package"])
    return (
        sha256(json.dumps(state, sort_keys=True).encode()).hexdigest() if state else ""
    )


def bind(item):
    target = settings_target(item)
    item["approval"] = {
        "account": scope(),
        "expires": int(time.time()) + 1800,
        "baseline": current(target) if target else {},
    }
    if not target and item["action"] != "create_version":
        item["approval"]["resource"] = resource_version({item["domain"]})
    if item["domain"] == "instrument":
        from scripts.instrument_pool import load_instruments

        item["approval"]["pool"] = pool_version(load_instruments())
    return item


def pool_version(rows):
    return sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()


def validate(item):
    stamp = item.get("approval")
    if not stamp:
        raise Conflict("旧提案缺少账户与变更基线，请重新生成提案")
    if stamp["expires"] <= time.time() or stamp["account"] != scope():
        raise Conflict("审批已过期或账户已切换，请重新生成提案")
    if (
        stamp.get("resource")
        and resource_version({item["domain"]}) != stamp["resource"]
    ):
        raise Conflict("目标状态已变化，请重新生成提案")
    if item.get("domain") == "llm":
        from astra_backend.llm_manager import load_llm_config
        from .diagnostics import validate_route

        validate_route(load_llm_config(mask_keys=True), item["payload"])
    if stamp.get("pool"):
        from scripts.instrument_pool import load_instruments

        if pool_version(load_instruments()) != stamp["pool"]:
            raise Conflict("标的池已变化，请重新生成提案")
    if stamp["baseline"] and current(stamp["baseline"]) != stamp["baseline"]:
        raise Conflict("配置已变化，请重新生成提案")


def verify(values):
    saved = trading_settings.read(trading_settings_path())
    for k, v in values.items():
        if saved.get(k) is None or (
            saved[k] != v if k in (PAUSE, ORDER) else Decimal(saved[k]) != Decimal(v)
        ):
            raise Conflict("持久化回读失败，请核对配置")


def readback(item):
    """Check requested state, or return False when only an action receipt exists."""
    target = settings_target(item)
    if target:
        verify(target)
        return True
    domain, action, payload = item["domain"], item["action"], item["payload"]
    if domain == "instrument":
        from scripts.instrument_pool import load_instruments

        found = any(
            r["instId"] == payload["inst_id"].upper() for r in load_instruments()
        )
        if found != (action == "add"):
            raise Conflict("标的池回读失败")
        return True
    if domain == "strategy" and action in {"activate_version", "rollback_version"}:
        from astra_backend.strategy_workbench import account_key, list_versions

        active = list_versions(account_key()).get("active_version")
        expected = payload.get(
            "version_id" if action == "activate_version" else "target_version_id"
        )
        if active != expected:
            raise Conflict("策略版本回读失败")
        return True
    if domain == "trading_session":
        from astra_backend.trading_session_store import load_trading_session
        from scripts.trader.session import normalize_session

        saved = load_trading_session()
        payload, errors = normalize_session(payload)
        if errors:
            raise Conflict("交易时段无法核对")
    elif domain == "shared_signal":
        from astra_backend.brain.shared_signal_hub import load_shared_signal_control

        saved = load_shared_signal_control()
    elif domain == "llm":
        from astra_backend.llm_manager import load_llm_config

        saved = load_llm_config(mask_keys=True)
        saved = {**saved, "reasoning_effort": saved.get("active_reasoning_effort")}
    elif domain == "evolution":
        from astra_backend.evolution_config import load_evolution_config

        saved = load_evolution_config()
    elif domain == "council":
        from astra_backend.council_manager import load_council_config

        saved = load_council_config()
    else:
        return False
    if not payload or any(
        key not in saved or saved[key] != value for key, value in payload.items()
    ):
        raise Conflict("设置回读失败")
    return True


def apply_checked(item, actor, apply):
    target = settings_target(item)
    if not target:
        validate(item)
        result = apply(item, actor)
        if result.get("ok") is False:
            raise Conflict("操作未完成")
        return {**result, "verified": readback(item)}
    with file_lock(trading_settings_path()):
        validate(item)
        before = current(target)
        if item["domain"] == "entry_pause":
            update_env(target)
            result = {"detail": item["title"]}
        else:
            result = apply(item, actor)
        verify(target)
        return {**result, "settings": {"before": before, "after": current(target)}}


def undo_settings(results):
    before, after = {}, {}
    for row in results:
        step = row.get("settings")
        if not step:
            continue
        before.update(step["before"])
        after.update(step["after"])
    if not before:
        return []
    with file_lock(trading_settings_path()):
        if current(after) != after:
            raise Conflict("应用后配置已变化，拒绝覆盖后续修改")
        risk = {k: v for k, v in before.items() if k not in (ORDER, PAUSE)}
        updates = {**before, **risk_config.normalize(risk)} if risk else before
        update_env(updates)
        verify(updates)
        if risk:
            risk_config.reload_risk_constants()
            if {"ASTRA_MIN_LEVERAGE", "ASTRA_MAX_LEVERAGE"} & risk.keys():
                from scripts.instrument_pool import sync_pool_leverage_caps

                values = risk_config.current_values()
                sync_pool_leverage_caps(
                    min_leverage=values["ASTRA_MIN_LEVERAGE"],
                    max_leverage=values["ASTRA_MAX_LEVERAGE"],
                )
    return ["已回读恢复配置 " + ", ".join(sorted(before))]
