"""市场与组合资产数据装配（无门面全局依赖的纯计算与只读聚合函数）。"""
from __future__ import annotations

import logging
import time
from typing import Any

from astra_backend.config import env_str
from astra_backend.logging_setup import get_stdout_logger
from scripts.instrument_pool import load_instruments

_logger = logging.getLogger(__name__)
_out_log = get_stdout_logger(__name__)

__all__ = [
    "get_target_instruments",
    "_TRADER_CYCLE_MINUTES_MEMO",
    "_trader_cycle_minutes",
    "_safe_float",
    "_is_meaningful_dashboard_snapshot",
    "_global_env_axis",
    "_load_portfolio_risk_data",
    "_load_multi_venue_portfolio",
]


def get_target_instruments() -> list[dict[str, Any]]:
    return load_instruments()


_TRADER_CYCLE_MINUTES_MEMO: list = []   # 非 None 才缓存（trader 周期是代码常量）


def _trader_cycle_minutes():
    """读取调度器 trader 作业周期（分钟）；不可得时返回 None。"""
    if _TRADER_CYCLE_MINUTES_MEMO:
        return _TRADER_CYCLE_MINUTES_MEMO[0]
    try:
        from astra_gateway.scheduler import current_jobs
        for _j in current_jobs():
            if str(getattr(_j, "name", "")) == "trader":
                _iv = getattr(_j, "interval_seconds", None)
                if _iv:
                    _m = max(1, int(round(int(_iv) / 60)))
                    _TRADER_CYCLE_MINUTES_MEMO.append(_m)
                    return _m
                break
    except Exception as exc:
        _logger.debug("Unable to query scheduler trader cycle minutes: %s", exc)
    return None


def _safe_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _is_meaningful_dashboard_snapshot(data):
    return isinstance(data, dict) and isinstance(data.get("account"), dict) and bool(data.get("account")) and "total_eq" in data["account"]


def _global_env_axis() -> str:
    """从唯一事实源 scripts.okx_runtime 解析当前环境档位，异常时保守返回 demo。"""
    try:
        from scripts.okx_runtime import current_environment
        return str(current_environment().mode)
    except Exception:
        return "demo"


def _load_portfolio_risk_data() -> dict:
    """读取组合风险预留层状态（仅本地只读；未配置总预算时 total_budget_usdt/available 返回 null）。"""
    try:
        budget_raw = env_str("ASTRA_PORTFOLIO_RISK_BUDGET_USDT", "").strip()
        try:
            budget_val = float(budget_raw) if budget_raw else 0.0
        except ValueError:
            budget_val = 0.0

        # budget_val == 0 时引擎不封顶，derived cap 仅作展示参考，不冒充硬预算
        reference_cap = None
        if budget_val <= 0:
            try:
                from scripts.risk_constants import MAX_CONCURRENT_POSITIONS_CAP, MAX_SINGLE_ASSET_MARGIN
                from scripts.instrument_pool import load_instruments
                pool_len = len(load_instruments() or []) or 8
                max_pos = MAX_CONCURRENT_POSITIONS_CAP if MAX_CONCURRENT_POSITIONS_CAP > 0 else pool_len
                reference_cap = round(float(max_pos) * float(MAX_SINGLE_ASSET_MARGIN or 0.0), 4)
            except Exception:
                reference_cap = None

        budget_mode = "configured" if budget_val > 0 else "uncapped"
        total_budget = budget_val if budget_val > 0 else None
        env = _global_env_axis()
        from astra_backend.risk_reservation import get_manager
        mgr = get_manager()
        reserved = float(mgr.gross_exposure(env) or 0.0)
        by_venue = mgr.total_reserved_by_venue(env)
        avail = round(max(0.0, total_budget - reserved), 4) if total_budget is not None else None
        utilization = round((reserved / total_budget) * 100.0, 1) if total_budget else None
        return {
            "environment": env,
            "status": "ok",
            "budget_mode": budget_mode,
            "total_budget_usdt": round(total_budget, 4) if total_budget is not None else None,
            "reference_cap_usdt": reference_cap,
            "reserved_usdt": round(reserved, 4),
            "available_usdt": avail,
            "utilization_pct": utilization,
            "by_venue": {str(k): round(float(v), 4) for k, v in by_venue.items()},
            "updated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
    except Exception as exc:
        return {
            "environment": _global_env_axis(),
            "status": "unavailable",
            "budget_mode": None,
            "total_budget_usdt": None, "reference_cap_usdt": None, "reserved_usdt": None,
            "available_usdt": None, "utilization_pct": None, "by_venue": {},
            "error": str(exc)[:160],
        }


def _load_multi_venue_portfolio(total_eq: float, avail_eq: float, positions: list, orders: list) -> dict:
    """装配 /api/all 的 multi_venue_portfolio 组合资产与权益快照（委托 portfolio_aggregator 聚合）。"""
    try:
        from astra_backend.editions import active_venue
        from astra_backend.portfolio_aggregator import aggregate_venue_accounts
        env = _global_env_axis()
        venue_key = active_venue()
        venues_map = {
            venue_key: {
                "status": "ready" if total_eq > 0 else "unavailable",
                "equity": total_eq,
                "available": avail_eq,
                "positions_count": len(positions) if isinstance(positions, list) else 0,
                "open_orders_count": len(orders) if isinstance(orders, list) else 0,
            },
        }
        return aggregate_venue_accounts(venues_map, env)
    except Exception as exc:      # noqa: BLE001 - 面板侧不得因一处异常炸掉整个载荷
        _out_log.warning(
            "[面板] warn 多所组合读取失败: %r（本次将显示为空组合 —— 请勿据此判断\"没有跨所仓位\"）",
            exc,
        )
        return {}
