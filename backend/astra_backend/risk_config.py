"""后台「风控管理页」的参数 schema、校验与读写辅助。

执行层从后台保存的交易配置读取参数；
本模块只负责：给前端渲染用的元数据、写入前的服务端校验、以及当前生效值读取。
"""
from __future__ import annotations

import math
import time
from typing import Any, Mapping

from astra_backend.config import env_snapshot

from scripts.risk_constants import (
    DEFAULTS,
    RISK_ENV_KEYS,
    effective_daily_loss_limit,
    effective_max_positions,
    effective_single_asset_margin,
    effective_risk_per_trade,
    macro_counter_min_confidence,  # noqa: F401
    trading_parameter,
)
import logging
_logger = logging.getLogger(__name__)

# 本进程读取单一事实源（= 读一次 .env）的时刻。后台/worker 是长驻进程：改完 .env 后
# 这里的常量不会自己变，必须重启才同步——把它显式暴露出来，"改了没生效"才看得见。
_LOADED_AT = time.time()

from astra_backend.risk_config_schema import (  # noqa: E402,F401
    GROUPS,
    HIGH_RISK_LIMITS,
    HIGH_RISK_PHRASE,
    SUITES,
    _BALANCED_OVERRIDES,
    _EXECUTION_PARAMS,
    _INDEX,
    _PARAMS,
    _PRESET_PARAMS,
)


def suite_order_mode(suite_id: str | None) -> str | None:
    return next((suite.get("order_mode") for suite in SUITES if suite["id"] == suite_id), None)


def suite_values(suite_id: str) -> dict[str, float | int]:
    for s in SUITES:
        if s["id"] == suite_id:
            return dict(s["values"])
    raise ValueError(f"未知风控预设套件: {suite_id}")

# 一致性自检：schema 必须与执行层 DEFAULTS 一一对应，防止悄悄漂移
assert set(_INDEX) == set(DEFAULTS), (
    f"risk schema drift: schema={sorted(set(_INDEX) - set(DEFAULTS))} defaults={sorted(set(DEFAULTS) - set(_INDEX))}")
for _p in _PARAMS:
    _p["default"] = DEFAULTS[_p["key"]]


def high_risk_changes(values: dict[str, Any]) -> list[dict[str, Any]]:
    """返回本次保存中越过"极端值"线的参数（含阈值与请求值），供路由要求二次确认。"""
    out: list[dict[str, Any]] = []
    for key, threshold in HIGH_RISK_LIMITS.items():
        if key not in values:
            continue
        try:
            value = float(values[key])
        except (TypeError, ValueError) as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            continue
        if not math.isfinite(value) or value < threshold:
            continue
        label = next((p.get("label", key) for p in _PARAMS if p.get("key") == key), key)
        out.append({"key": key, "label": label, "value": value, "threshold": threshold})
    return out


def schema() -> dict[str, Any]:
    # 把"极端值线"随 schema 一起给前端，避免前端再抄一份阈值（漂移源）
    params = [
        {**p, "high_risk_at": HIGH_RISK_LIMITS.get(str(p.get("key")))} for p in _PARAMS
    ]
    return {"groups": GROUPS, "params": params, "high_risk_phrase": HIGH_RISK_PHRASE, "scope": "demo_and_live"}


def current_values() -> dict[str, float | int]:
    """Configured values, including saves from another backend process."""
    from astra_backend.settings_store import trading_settings_path
    from astra_backend.trading_settings import read

    values = {**env_snapshot(), **read(trading_settings_path())}
    return {key: trading_parameter(key, values) for key in RISK_ENV_KEYS}


def reload_risk_constants() -> None:
    """热重载 scripts.risk_constants 并同步已加载消费模块与快照时间戳。

    后台长驻进程在管理员保存修改后即可原地同步新值，无需手动重启后台。
    """
    import importlib
    import scripts.risk_constants as rc

    importlib.reload(rc)
    try:
        from astra_backend.strategy_workbench_risk import _sync_risk_consumers

        _sync_risk_consumers(rc)
    except Exception as exc:
        logging.getLogger(__name__).debug("Skipped syncing risk consumers during reload: %s", exc)
    global _LOADED_AT
    _LOADED_AT = time.time()


def process_values() -> dict[str, float | int]:
    """**本进程内**实际生效的值（= 本进程当前加载的风控常量真实值）。"""
    import scripts.risk_constants as rc

    mapping: dict[str, float | int] = {
        "ASTRA_PORTFOLIO_RISK_BUDGET_USDT": rc.PORTFOLIO_RISK_BUDGET_USDT,
        "ASTRA_MAX_TOTAL_EXPOSURE_USDT": rc.MAX_TOTAL_EXPOSURE_USDT,
        "ASTRA_MAX_CONCURRENT_POSITIONS": rc.MAX_CONCURRENT_POSITIONS_CAP,
        "ASTRA_MAX_SAME_DIRECTION_POSITIONS": rc.MAX_SAME_DIRECTION_POSITIONS,
        "ASTRA_MAX_MARGIN_EQUITY_RATIO": rc.MAX_MARGIN_EQUITY_RATIO,
        "ASTRA_SINGLE_ASSET_EQUITY_RATIO": rc.SINGLE_ASSET_EQUITY_RATIO,
        "ASTRA_MAX_SINGLE_ASSET_MARGIN_USDT": rc.MAX_SINGLE_ASSET_MARGIN,
        "ASTRA_MIN_LEVERAGE": rc.MIN_LEVERAGE,
        "ASTRA_MAX_LEVERAGE": rc.MAX_LEVERAGE,
        "ASTRA_RISK_PER_TRADE_RATIO": rc.RISK_PER_TRADE_EQUITY_RATIO,
        "ASTRA_MIN_RISK_REWARD": rc.MIN_RISK_REWARD_RATIO,
        "ASTRA_MAX_RISK_REWARD": rc.MAX_RISK_REWARD_RATIO,
        "ASTRA_MIN_ENTRY_CONFIDENCE": rc.MIN_ENTRY_CONFIDENCE,
        "ASTRA_STOP_LOSS_ATR_MULT": rc.STOP_LOSS_ATR_MULT,
        "ASTRA_MAX_DAILY_LOSS_USDT": rc.MAX_DAILY_LOSS_USDT,
        "ASTRA_DAILY_LOSS_EQUITY_RATIO": rc.DAILY_LOSS_EQUITY_RATIO,
        "ASTRA_TIME_STOP_HOURS": rc.TIME_STOP_HOURS,
        "ASTRA_TIME_STOP_ATR_BAND": rc.TIME_STOP_ATR_BAND,
        "ASTRA_STOP_COOLDOWN_MINUTES": rc.STOP_COOLDOWN_MINUTES,
        "ASTRA_MAX_SCALE_IN_COUNT": rc.MAX_SCALE_IN_COUNT,
        "ASTRA_MIN_SCALE_IN_PROFIT_RATIO": rc.MIN_SCALE_IN_PROFIT_RATIO,
        "ASTRA_MIN_SCALE_IN_CONFIDENCE": rc.MIN_SCALE_IN_CONFIDENCE,
        "ASTRA_SCALE_OUT_ENABLED": 1 if rc.SCALE_OUT_ENABLED else 0,
        "ASTRA_SCALE_OUT_RATIO": rc.SCALE_OUT_RATIO,
        "ASTRA_SCALE_OUT_TRIGGER_ATR": rc.SCALE_OUT_TRIGGER_ATR,
        "ASTRA_MAX_TAKE_PROFIT_ATR": rc.MAX_TAKE_PROFIT_ATR,
        "ASTRA_MAX_PORTFOLIO_OPEN_RISK_R": rc.MAX_PORTFOLIO_OPEN_RISK_R,
        "ASTRA_MAX_CORRELATED_RISK_R": rc.MAX_CORRELATED_RISK_R,
        "ASTRA_COUNTER_4H_RISK_SCALE": rc.COUNTER_4H_RISK_SCALE,
        "ASTRA_COUNTER_4H_MIN_CONFIDENCE": rc.COUNTER_4H_MIN_CONFIDENCE,
        "ASTRA_LIMIT_ORDER_TTL_MINUTES": rc.LIMIT_ORDER_TTL_MINUTES,
        "ASTRA_LIMIT_ORDER_DRIFT_ATR": rc.LIMIT_ORDER_DRIFT_ATR,
        "ASTRA_CHANDELIER_4H_EXIT": 1 if rc.CHANDELIER_4H_EXIT else 0,
        "ASTRA_EVOLUTION_MIN_TRADES": rc.EVOLUTION_MIN_TRADES,
    }
    return {key: mapping[key] if key in mapping else rc.trading_parameter(key) for key in RISK_ENV_KEYS}


def process_freshness() -> dict[str, Any]:
    """本进程的单一事实源快照 vs `.env` 文件的新鲜度（用于"需重启才生效"提示）。"""
    loaded_at = _LOADED_AT
    env_mtime: float | None = None
    try:
        from astra_backend.settings_store import ENV_FILE, trading_settings_path

        source = trading_settings_path()
        if not source.exists():
            source = ENV_FILE
        if source.exists():
            env_mtime = source.stat().st_mtime
    except Exception:
        env_mtime = None
    stale = bool(env_mtime is not None and env_mtime > loaded_at + 1.0)
    return {
        "loaded_at": loaded_at,
        "env_file_mtime": env_mtime,
        "stale": stale,
        # 陈旧的判定与解释都给出，前端不自行编造文案
        "note": ("本进程的风控快照早于已保存的配置。新交易周期会读取最新配置。"
                 if stale else "本进程的风控快照与已保存的配置同步。"),
    }


def file_vs_process_diff() -> dict[str, Any]:
    """`current_values()`（文件/环境） vs `process_values()`（进程内快照）的差异。"""
    file_values = current_values()
    proc_values = process_values()
    differing: dict[str, dict[str, float | int]] = {}
    for key in RISK_ENV_KEYS:
        want, have = file_values.get(key), proc_values.get(key)
        if isinstance(want, (int, float)) and isinstance(have, (int, float)) and float(want) != float(have):
            differing[key] = {"file": want, "process": have}
    return {"differing": differing, "count": len(differing)}


def effective_engine_values(usdt_available: float | None = None,
                            pool_size: int | None = None) -> dict[str, Any]:
    """引擎此刻「真正会用」的派生口径（与提示词同源的 min()/目标值）。

    权益缺失（None）时只给绝对封顶与不依赖权益的量，并把 `usdt_available_used` 显式标为
    None——绝不用 0 代填（缺失≠0）。池容量缺失时同样如实标注，不臆造持仓上限。
    """
    import scripts.risk_constants as rc

    if pool_size is None:
        try:
            from scripts.instrument_pool import load_instruments

            pool_size = len(load_instruments())
        except Exception:
            pool_size = None
    total: int | None = None
    same: int | None = None
    if isinstance(pool_size, int) and pool_size > 0:
        total, same = effective_max_positions(pool_size)
    from scripts.trader.confidence_sizing import confidence_tier_plan

    return {
        "confidence_tier_plan": confidence_tier_plan(),
        "daily_loss_limit_usdt": effective_daily_loss_limit(usdt_available),
        "single_asset_margin_usdt": effective_single_asset_margin(usdt_available),
        "risk_per_trade_usdt": effective_risk_per_trade(0.0, usdt_available),
        "max_positions": total,
        "max_same_direction": same,
        "pool_size_used": pool_size,
        # 目标 R:R 下限跟随可配硬底线（最低 1.4），与提示词口径保持同源
        "target_rr": round(max(1.4, float(rc.MIN_RISK_REWARD_RATIO or 0.0)), 2),
        "max_risk_reward": float(rc.MAX_RISK_REWARD_RATIO),
        "max_take_profit_atr": float(rc.MAX_TAKE_PROFIT_ATR),
        "stop_loss_atr_mult": float(rc.STOP_LOSS_ATR_MULT),
        # 标定带下沿与实际新开仓置信度门槛保持一致
        "confidence_band": [float(rc.MIN_ENTRY_CONFIDENCE or 0.0),
                            float(rc.MIN_ENTRY_CONFIDENCE or 0.0) + 8.0],
        "scale_out_enabled": bool(rc.SCALE_OUT_ENABLED),
        "scale_out_ratio": float(rc.SCALE_OUT_RATIO),
        "scale_out_trigger_atr": float(rc.SCALE_OUT_TRIGGER_ATR),
        "macro_counter_filter_enabled": rc.macro_counter_filter_enabled(),
        "macro_counter_entry_confidence": rc.macro_counter_min_confidence(),
        "usdt_available_used": usdt_available,
    }


def _coerce(param: dict[str, Any], value: Any) -> float | int:
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{param['label']}: 必须是数字，收到 {value!r}") from exc
    if not math.isfinite(num):
        raise ValueError(f"{param['label']}: 必须是有限数值")
    if param["type"] == "int":
        num = int(round(num))
    else:
        num = round(num, 6)
    if num < param["min"] or num > param["max"]:
        disp_min, disp_max = param["min"] * param["display_scale"], param["max"] * param["display_scale"]
        raise ValueError(f"{param['label']}: 须在 {disp_min:g}~{disp_max:g} {param['unit']} 之间（收到 {num * param['display_scale']:g}）")
    return num


def normalize(values: Mapping[str, Any]) -> dict[str, str]:
    """校验风控配置，返回可直接写入的参数值。"""
    # Historical strategy and policy snapshots can still carry this retired switch.
    values = {key: value for key, value in values.items() if key != "ASTRA_QUANT_VETO_ENABLED"}
    unknown = [k for k in values if k not in _INDEX]
    if unknown:
        raise ValueError(f"未知风控参数: {', '.join(sorted(unknown))}")
    parsed: dict[str, float | int] = {}
    errors: list[str] = []
    before = current_values()
    for key, value in values.items():
        param = _INDEX[key]
        try:
            parsed[key] = _coerce(param, value)
        except ValueError as exc:
            errors.append(str(exc))
    # 跨字段一致性：同向上限不应超过显式配置的总仓上限（0=自动 时由执行层按池容量钳制）
    total = parsed.get("ASTRA_MAX_CONCURRENT_POSITIONS", before["ASTRA_MAX_CONCURRENT_POSITIONS"])
    same = parsed.get("ASTRA_MAX_SAME_DIRECTION_POSITIONS", before["ASTRA_MAX_SAME_DIRECTION_POSITIONS"])
    if isinstance(total, (int, float)) and total > 0 and isinstance(same, (int, float)) and same > total:
        errors.append(f"同向持仓上限 ({same:g}) 不能高于最高持仓数 ({total:g})")
    # 杠杆区间一致性：下限不得越过上限（执行层虽有读时兜底钳制，配置面必须显式拒绝）
    lev_min = parsed.get("ASTRA_MIN_LEVERAGE", before["ASTRA_MIN_LEVERAGE"])
    lev_max = parsed.get("ASTRA_MAX_LEVERAGE", before["ASTRA_MAX_LEVERAGE"])
    if isinstance(lev_min, (int, float)) and isinstance(lev_max, (int, float)) and lev_min > lev_max:
        errors.append(f"杠杆下限 ({lev_min:g}x) 不能高于杠杆上限 ({lev_max:g}x)")
    from scripts.trader.confidence_sizing import thresholds_valid

    candidate = {**before, **parsed}
    if candidate["ASTRA_CONFIDENCE_TIER_SIZING_ENABLED"] and not thresholds_valid(candidate):
        errors.append("置信度分档需满足：入场门槛 < 常规档门槛 < 主攻档门槛")
    # 盈亏比区间一致性：底线不得高于上限
    rr_min = parsed.get("ASTRA_MIN_RISK_REWARD", before["ASTRA_MIN_RISK_REWARD"])
    rr_max = parsed.get("ASTRA_MAX_RISK_REWARD", before["ASTRA_MAX_RISK_REWARD"])
    if isinstance(rr_min, (int, float)) and isinstance(rr_max, (int, float)) and rr_min > rr_max:
        errors.append(f"最小盈亏比底线 ({rr_min:g}) 不能高于最大盈亏比上限 ({rr_max:g})")
    # 分批止盈触发门槛护栏：不得低于 1.2x ATR，防止首批止盈远早于止损被击穿（倒置为赢小输大结构）
    scale_out_atr = parsed.get("ASTRA_SCALE_OUT_TRIGGER_ATR", before["ASTRA_SCALE_OUT_TRIGGER_ATR"])
    if isinstance(scale_out_atr, (int, float)) and scale_out_atr < 1.2:
        errors.append(f"分批止盈触发门槛 ({scale_out_atr:g}x ATR) 不得低于 1.2x ATR，否则首批止盈在止损之前被击穿，导致盈亏比倒置（赢小输大）")
    if errors:
        raise ValueError("；".join(errors))
    return {k: str(v) for k, v in parsed.items()}


def reset_keys() -> list[str]:
    return list(RISK_ENV_KEYS)


def audit_risk_consistency(values: Mapping[str, Any] | None = None, *, order_mode: str | None = None) -> dict[str, Any]:
    """Check mathematical consistency and execution viability across risk parameters."""
    vals = dict(values) if values is not None else current_values()

    def _f(key: str, default: float) -> float:
        try:
            return float(vals.get(key, default))
        except (TypeError, ValueError):
            return float(default)

    def _i(key: str, default: int) -> int:
        try:
            return int(round(float(vals.get(key, default))))
        except (TypeError, ValueError):
            return int(default)

    sl_atr = _f("ASTRA_STOP_LOSS_ATR_MULT", DEFAULTS["ASTRA_STOP_LOSS_ATR_MULT"])
    tp_cap_atr = _f("ASTRA_MAX_TAKE_PROFIT_ATR", DEFAULTS["ASTRA_MAX_TAKE_PROFIT_ATR"])
    min_rr = _f("ASTRA_MIN_RISK_REWARD", DEFAULTS["ASTRA_MIN_RISK_REWARD"])
    max_rr = _f("ASTRA_MAX_RISK_REWARD", DEFAULTS["ASTRA_MAX_RISK_REWARD"])
    min_conf = _f("ASTRA_MIN_ENTRY_CONFIDENCE", DEFAULTS["ASTRA_MIN_ENTRY_CONFIDENCE"])
    counter_conf = _f("ASTRA_COUNTER_4H_MIN_CONFIDENCE", DEFAULTS["ASTRA_COUNTER_4H_MIN_CONFIDENCE"])
    scale_out_enabled = _i("ASTRA_SCALE_OUT_ENABLED", int(DEFAULTS["ASTRA_SCALE_OUT_ENABLED"]))
    scale_out_trig = _f("ASTRA_SCALE_OUT_TRIGGER_ATR", DEFAULTS["ASTRA_SCALE_OUT_TRIGGER_ATR"])
    ttl_minutes = _i("ASTRA_LIMIT_ORDER_TTL_MINUTES", int(DEFAULTS["ASTRA_LIMIT_ORDER_TTL_MINUTES"]))
    drift_atr = _f("ASTRA_LIMIT_ORDER_DRIFT_ATR", DEFAULTS["ASTRA_LIMIT_ORDER_DRIFT_ATR"])

    theoretical_max_rr = round(tp_cap_atr / sl_atr, 4) if sl_atr > 0 else 0.0
    issues: list[dict[str, Any]] = []

    if sl_atr > 0 and theoretical_max_rr + 1e-4 < min_rr:
        issues.append({
            "code": "SL_TP_RR_DEADLOCK",
            "severity": "critical",
            "title": "止盈 ATR 上限与最低盈亏比构成数学死锁",
            "detail": (
                f"当前止盈宽度上限 ({tp_cap_atr:g}x ATR) ÷ 止损距离 ({sl_atr:g}x ATR) = "
                f"理论最大盈亏比 {theoretical_max_rr:.2f}:1，低于最低盈亏比底线 {min_rr:g}:1，导致所有新单在风控门禁被物理拦截。"
            ),
            "recommendation": f"将 ASTRA_MAX_TAKE_PROFIT_ATR 提高至 ≥ {round(sl_atr * max(min_rr + 0.3, min_rr), 2):g} 或下调 ASTRA_MIN_RISK_REWARD / ASTRA_STOP_LOSS_ATR_MULT。",
        })
    elif sl_atr > 0 and theoretical_max_rr < min_rr + 0.15:
        issues.append({
            "code": "SL_TP_RR_TIGHT_MARGIN",
            "severity": "warning",
            "title": "理论最大盈亏比余量偏窄",
            "detail": (
                f"理论最大盈亏比 {theoretical_max_rr:.2f}:1 仅比最低底线 {min_rr:g}:1 高 "
                f"{round(theoretical_max_rr - min_rr, 2):.2f}，宽止损结构单极易触顶裁减后被拒绝。"
            ),
            "recommendation": f"建议适度放宽 ASTRA_MAX_TAKE_PROFIT_ATR 至 ≥ {max(3.5, round(sl_atr * (min_rr + 0.25), 2)):g}x ATR。",
        })

    if min_rr > max_rr:
        issues.append({
            "code": "RR_RANGE_INVERTED",
            "severity": "critical",
            "title": "盈亏比上下限倒置",
            "detail": f"最小盈亏比 {min_rr:g} 高于最大盈亏比 {max_rr:g}。",
            "recommendation": "保持 ASTRA_MIN_RISK_REWARD ≤ ASTRA_MAX_RISK_REWARD。",
        })

    if scale_out_enabled:
        min_scale_out_ref = round(max(1.2, sl_atr * 0.80), 4)
        if scale_out_trig + 1e-9 < min_scale_out_ref:
            issues.append({
                "code": "SCALE_OUT_BEFORE_SL",
                "severity": "warning",
                "title": "分批止盈触发门槛低于止损宽度",
                "detail": f"分批止盈触发 {scale_out_trig:g}x ATR 低于基准止损 {sl_atr:g}x ATR 的安全下限 ({min_scale_out_ref:g}x ATR)，可能形成赢小输大结构。",
                "recommendation": f"保持 ASTRA_SCALE_OUT_TRIGGER_ATR ≥ {min_scale_out_ref:g}。",
            })
        if scale_out_trig > tp_cap_atr:
            issues.append({
                "code": "SCALE_OUT_ABOVE_TP_CAP",
                "severity": "warning",
                "title": "分批止盈门槛高于总止盈宽度上限",
                "detail": f"分批门槛 {scale_out_trig:g}x ATR 超过最大止盈 {tp_cap_atr:g}x ATR，可能导致分批止盈无法提前触发。",
                "recommendation": "提高 ASTRA_MAX_TAKE_PROFIT_ATR 或下调分批门槛。",
            })

    if ttl_minutes < 10 or drift_atr < 0.8:
        issues.append({
            "code": "LIMIT_ORDER_STRICT_EXPIRY",
            "severity": "warning",
            "title": "限价单过期/漂移撤单偏紧",
            "detail": f"当前挂单 TTL={ttl_minutes}m、漂移撤单阈值={drift_atr:g}x ATR，趋势微幅拉扯易反复撤单空转。",
            "recommendation": "建议搭配智能订单模式 (smart)，并将 TTL ≥ 15m、漂移阈值 ≥ 1.0~1.2x ATR。",
        })

    if counter_conf < min_conf:
        issues.append({
            "code": "COUNTER_CONF_LOWER_THAN_ENTRY",
            "severity": "warning",
            "title": "逆 4H 置信度门槛低于顺势开仓门槛",
            "detail": f"逆势门槛 {counter_conf:g}% < 常规开仓门槛 {min_conf:g}%。",
            "recommendation": "确保 ASTRA_COUNTER_4H_MIN_CONFIDENCE ≥ ASTRA_MIN_ENTRY_CONFIDENCE。",
        })

    from scripts.trader.confidence_sizing import thresholds_valid

    configured = {**DEFAULTS, **vals}
    tier_enabled = bool(configured["ASTRA_CONFIDENCE_TIER_SIZING_ENABLED"])
    if tier_enabled and not thresholds_valid(configured):
        issues.append({
            "code": "CONF_TIER_THRESHOLDS_INVERTED", "severity": "critical",
            "title": "置信度档位门槛倒置", "detail": "入场门槛、常规档和主攻档必须依次递增。",
            "recommendation": "调整三项门槛，确保每档都有独立区间。",
        })
    if tier_enabled and configured["ASTRA_MIN_LEVERAGE"] == configured["ASTRA_MAX_LEVERAGE"]:
        issues.append({
            "code": "CONF_TIER_LEVERAGE_FLAT", "severity": "warning",
            "title": "三档使用相同杠杆", "detail": "全局杠杆上下限相同，档位只改变风险预算与时间。",
            "recommendation": "如需杠杆梯度，请拉开杠杆区间。",
        })
    if _f("ASTRA_TIME_STOP_HOURS", 0) <= 0:
        issues.append({
            "code": "TIME_STOP_DISABLED", "severity": "warning",
            "title": "无进展超时关闭", "detail": "通用超时退出和半程收紧保护均停用。",
            "recommendation": "按交易剧本配置无进展超时。",
        })
    if order_mode == "market" and min_conf < 65 and not tier_enabled:
        issues.append({
            "code": "LOW_CONF_MARKET_FEE_DRAG", "severity": "warning",
            "title": "低置信度候选可能以市价执行", "detail": "低波动时，吃单费用与滑点可能消耗预期收益。",
            "recommendation": "启用分档的只挂单试探档，或切换智能委托。",
        })

    critical_count = sum(1 for item in issues if item["severity"] == "critical")
    warning_count = sum(1 for item in issues if item["severity"] == "warning")
    status = "critical" if critical_count else ("warning" if warning_count else "healthy")
    return {
        "ok": critical_count == 0,
        "status": status,
        "critical_count": critical_count,
        "warning_count": warning_count,
        "theoretical_max_rr": theoretical_max_rr,
        "sl_atr_mult": sl_atr,
        "max_take_profit_atr": tp_cap_atr,
        "min_risk_reward": min_rr,
        "issues": issues,
    }
