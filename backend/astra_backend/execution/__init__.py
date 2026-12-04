"""Modular Execution Engine and Quantitative Pipeline for AstraQuant.

## 模块清单

| 模块 | 职责 | 注入面 |
|---|---|---|
| `indicators.py` | 纯技术指标计算（EMA / RSI / ATR / MACD / OBV / 布林挤压） | 无（纯函数） |
| `sizing.py` | 下单张数推导与四道钳制 | 由调用方传入上限常量 |
| `circuit_breaker.py` | 黑天鹅哨兵、熔断态、止损冷却期读写 | 无（读自身状态文件） |
| `risk_gates.py` | 杠杆区间夹取 / 单笔保证金夹取 / 同向敞口拒开（常量与失败工厂由调用方注入，不 import 上层入口） | 无（纯计算） |
| `own_records.py` | 交易所实况与台账对账及己仓归属判定（`untracked`/`ledger_unavailable` 视为不可判定而非外部仓） | 无（台账路径可注入） |
| `cooldowns.py` | 止损冷却读写与状态判定单一事实源 | 路径与时长由调用方传入 |
| `venue_gate.py` | 交易所入场闸门（同向敞口拒开 / 持仓模式只读体检） | 持仓与模式探针由调用方注入 |
| `portfolio_risk.py` | 组合联合风险、盯市日内净盈亏与资金费率保本线 | 无（纯函数） |
"""
from __future__ import annotations

from .indicators import (
    calc_ema,
    calc_rsi,
    calc_atr,
    calc_macd_histogram_acceleration,
    calc_obv_trend,
    calc_bollinger_squeeze,
)
from .sizing import (
    quantize_size,
    max_size_within_margin,
    effective_daily_loss_limit,
    effective_single_asset_margin,
    effective_risk_per_trade,
)
from .circuit_breaker import (
    check_black_swan_sentinel,
    is_circuit_breaker_active,
    is_in_stop_cooldown,
    add_stop_cooldown,
    load_stop_cooldowns,
)
from .risk_gates import (
    clamp_leverage,
    clamp_margin,
    check_total_exposure,
)
from .venue_gate import (
    venue_entry_gate,
)
from .portfolio_risk import (
    portfolio_correlated_risk_r,
    compute_mtm_daily_drawdown_usdt,
    funding_drag_pct,
    funding_aware_breakeven_pct,
)
from .cooldowns import (
    read_stop_cooldowns_state,
    is_in_stop_cooldown as is_in_stop_cooldown_impl,
    load_stop_cooldowns as load_stop_cooldowns_impl,
)

__all__ = [
    "calc_ema",
    "calc_rsi",
    "calc_atr",
    "calc_macd_histogram_acceleration",
    "calc_obv_trend",
    "calc_bollinger_squeeze",
    "quantize_size",
    "max_size_within_margin",
    "effective_daily_loss_limit",
    "effective_single_asset_margin",
    "effective_risk_per_trade",
    "check_black_swan_sentinel",
    "is_circuit_breaker_active",
    "is_in_stop_cooldown",
    "read_stop_cooldowns_state",
    "is_in_stop_cooldown_impl",
    "load_stop_cooldowns_impl",
    "add_stop_cooldown",
    "load_stop_cooldowns",
    "clamp_leverage",
    "clamp_margin",
    "check_total_exposure",
    "venue_entry_gate",
    "portfolio_correlated_risk_r",
    "compute_mtm_daily_drawdown_usdt",
    "funding_drag_pct",
    "funding_aware_breakeven_pct",
]
