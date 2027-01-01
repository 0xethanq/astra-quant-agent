"""Modular Execution Engine and Quantitative Pipeline for AstraQuant.

## 模块清单

| 模块 | 职责 | 注入面 |
|---|---|---|
| `indicators.py` | 纯技术指标计算（EMA / RSI / ATR / MACD / OBV / 布林挤压） | 无（纯函数） |
| `entry_health.py` | 交易周期内的新增风险健康检查 | 冻结账户、实时行情与交易所只读查询 |
| `risk_tiers.py` | 周期风控等级、保证金额度与披露校验 | 无 |
| `demo_trial.py` | 模拟盘 BTC 试单准入与下单风险上限 | 账户隔离的历史记录 |
| `sizing.py` | 下单张数推导与四道钳制 | 由调用方传入上限常量 |
| `ledger_amounts.py` | 台账金额、同步对账及风控校验 | 读取同步状态 |
| `circuit_breaker.py` | 黑天鹅哨兵、熔断态、止损冷却期读写 | 无（读自身状态文件） |
| `risk_gates.py` | 杠杆区间夹取 / 单笔保证金夹取 / 同向敞口拒开（常量与失败工厂由调用方注入，不 import 上层入口） | 无（纯计算） |
| `own_records.py` | 交易所实况与台账对账及己仓归属判定（`untracked`/`ledger_unavailable` 视为不可判定而非外部仓） | 无（台账路径可注入） |
| `cooldowns.py` | 止损冷却读写与状态判定单一事实源 | 路径与时长由调用方传入 |
| `venue_gate.py` | 交易所入场闸门（同向敞口拒开 / 持仓模式只读体检） | 持仓与模式探针由调用方注入 |
| `portfolio_risk.py` | 组合联合风险、盯市日内净盈亏与资金费率保本线 | 无（纯函数） |
| `exit_kernel.py` | Live 与 Sandbox Replay 共用的确定性离场、TP1 保本、时间止损/衰减、4H 吊灯与 AI PM 护栏内核 | 无（纯函数） |
| `profit_guard.py` | 托管仓位标记价格峰值、停滞与单向利润保护 | 纯计算 |
| `limit_expiry.py` | 到期限价入场单归属校验、撤单及回执复核 | 账户、交易所和订单追踪库 |
| `smart_amend.py` | 可控挂单追价改单（`amend_order`）与 L2 盘口深度流动性冲击门禁 | 无（纯函数） |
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
    format_decimal_plain,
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
from .exit_kernel import (
    CHOP_REGIME_LABELS,
    DEFAULT_SCALE_OUT_RATIO,
    DEFAULT_TP1_BE_MIN_PCT,
    DEFAULT_TP1_BE_LOCK_R,
    TimeStopEvaluation,
    ChandelierStepResult,
    AiPmGuardResult,
    is_chop_regime,
    align_stop_price,
    compute_tp1_breakeven_sl,
    evaluate_time_stop_and_decay,
    evaluate_chandelier_4h_step,
    validate_ai_pm_instruction,
)
from .smart_amend import (
    SmartAmendDecision,
    L2LiquidityResult,
    evaluate_smart_amend_candidate,
    check_l2_liquidity_impact,
    evaluate_v3_pending_cancels,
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
    "format_decimal_plain",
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
    "CHOP_REGIME_LABELS",
    "DEFAULT_SCALE_OUT_RATIO",
    "DEFAULT_TP1_BE_MIN_PCT",
    "DEFAULT_TP1_BE_LOCK_R",
    "TimeStopEvaluation",
    "ChandelierStepResult",
    "AiPmGuardResult",
    "is_chop_regime",
    "align_stop_price",
    "compute_tp1_breakeven_sl",
    "evaluate_time_stop_and_decay",
    "evaluate_chandelier_4h_step",
    "validate_ai_pm_instruction",
    "SmartAmendDecision",
    "L2LiquidityResult",
    "evaluate_smart_amend_candidate",
    "check_l2_liquidity_impact",
    "evaluate_v3_pending_cancels",
]
