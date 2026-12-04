"""因子库默认结构定义。

每次调用 `build_default_factors` 时现取 `timestamp`；各 Pillar 按语义保留比率（1.0）、
百分位（50.0）、幅度（0.0）初值，未取数源显式使用 `available=False` 与 `"--"` 占位。
"""
from __future__ import annotations

import time
from typing import Any, Dict

__all__ = ["build_default_factors"]


def build_default_factors(inst_id: str, name: str) -> Dict[str, Any]:
    """按标的名建出因子字典的完整默认结构。

    `timestamp` 在**调用时**取当前时间（见模块文档串）。
    """
    return {
        "instId": inst_id,
        "name": name,
        "timestamp": int(time.time()),
        "price": 0.0,
        "chg24h": 0.0,

        # Pillar 1: Trend & Momentum
        # T4 动量确认：MACD(12,26,9) 柱 + 加速度 + 顶底背离；RSI(14) 情境区间。
        "trend_momentum": {
            "adx_1h": 0.0,
            "rsi_14": 50.0,
            "rsi_1h": 50.0,
            "rsi_15m": 50.0,
            "rsi_zone": "NEUTRAL",
            "rsi_divergence": "NONE",
            "kdj_j": 50.0,
            "vwap_bias_pct": 0.0,
            "trend_regime": "NEUTRAL",
            "macd_dif": 0.0,
            "macd_dea": 0.0,
            "macd_hist": 0.0,
            "macd_accel": 0.0,
            # 占现价百分比的归一化 MACD，避免低价币绝对值显示失真
            "macd_hist_pct": 0.0,
            "macd_accel_pct": 0.0,
            "macd_momentum_state": "NEUTRAL",
            "macd_divergence": "NONE",
        },

        # Pillar 2: Volatility & Channel
        "volatility_channel": {
            "atr_14": 0.0,
            "atr_pct": 0.0,
            "atr_1h": 0.0,
            "atr_1h_pct": 0.0,
            "bb_width_1h": 0.0,
            "bb_squeeze": False,
            "volatility_regime": "NORMAL"
        },

        # Pillar 3: Volume & Money Flow
        # T0.5 订单流：CVD（主动买-主动卖）与 Taker 买卖比、量价背离。
        "volume_money_flow": {
            "vol_ratio_15m": 1.0,
            "obv_flow": "NEUTRAL",
            "cmf_1h": 0.0,
            "taker_net_usd": "0 U",
            "taker_buy_sell_ratio": 1.0,
            "cvd_5m_usd": 0.0,
            "cvd_1h_usd": 0.0,
            "cvd_divergence": "NONE",
            "flow_sentiment": "BALANCED"
        },

        # Pillar 4: Microstructure & Orderbook
        # T1 盘口：OBI 失衡度、Top5/Top20 深度比、有效点差 bps。
        "microstructure": {
            "bid_px": 0.0,
            "ask_px": 0.0,
            "spread_pct": 0.0,
            "spread_bps": 0.0,
            "bid_ask_depth_ratio": 1.0,
            "obi_robust_pct": 0.0,
            "depth_reliable": False,
            "depth_note": "盘口未取回",
            "depth_ratio_20": 1.0,
            "obi_pct": 0.0,
            "depth_bias": "NEUTRAL"
        },

        # Pillar 5: Smart Money & Derivatives
        # T0 衍生品：费率（当期/预测/拥挤度）、OI 与 1H ΔOI 四象限、清算脉冲、基差年化。
        # 缺失语义：无公开等价接口的字段显式 available=False + 占位符，
        # 禁止以 50/NEUTRAL/0 中性值冒充真实信号。
        "smart_money_derivatives": {
            "available": False,
            "reason": "OKX CLI 已移除，smartmoney 无公开 V5 等价接口（待接新数据源）",
            "weighted_long_pct": "--",
            "smart_money_flow_usd": "--",
            "funding_rate_pct": 0.0,
            "next_funding_rate_pct": 0.0,
            "funding_crowding": "NEUTRAL",
            "oi_usd": "--",
            "oi_chg_1h_pct": 0.0,
            "oi_price_quadrant": "NEUTRAL",
            "long_short_ratio": "--",
            # ⚠️ 缺省 `None` 而不是 0.0：比值 0 是"不可能值"，用 0 会读成
            # "精英多空比为零"。缺失一律 `None` ⇒ 提示词渲染成 `--`。
            "elite_account_ratio": None,
            "elite_position_ratio": None,
            "elite_divergence": "NEUTRAL",
            "liquidation_long_usd": 0.0,
            "liquidation_short_usd": 0.0,
            "liquidation_net_usd": 0.0,
            "liquidation_bias": "NEUTRAL",
            # 强平价位分桶堆积数据
            "liquidation_clusters": [],
            "liquidation_window_min": None,
            "liquidation_cluster_top": "--",
            "basis_annualized_pct": 0.0,
            "loan_rate_usdt": 0.0,
            "avg_long_entry": "--",
            "avg_short_entry": "--",
            "top_win_rate": "--",
            "signal": "UNAVAILABLE"
        },

        # Pillar 7: Volume Profile & Value Area (T3 筹码分布与统计中枢)
        # 24H 滚动 VWAP ± 1σ（价值区）/ ± 2σ（统计极值带）与 VPVR 筹码密集峰 POC。
        "volume_profile": {
            "vwap_24h": 0.0,
            "vwap_sigma_pct": 0.0,
            "vah": 0.0,
            "val": 0.0,
            "vpvr_poc": 0.0,
            "value_area_position": "NEUTRAL",
            "vwap_extreme_band": "NONE"
        },

        # Pillar 8: Options Microstructure (T1.5，仅 BTC/ETH 有完备期权链)
        # 缺失语义：山寨币没有期权市场 ⇒ 显式 available=False，绝不用 0 冒充。
        "options_structure": {
            "available": False,
            "reason": "无期权链数据（仅 BTC/ETH 具备完备期权市场）",
            "atm_iv_pct": "--",
            "risk_reversal_25d_pct": "--",
            "put_call_oi_ratio": "--",
            "max_pain_price": "--",
            "max_pain_expiry": "--",
            "max_pain_total_oi": None,
            "max_pain_reason": "期权持仓量未取回",
            "expiry": "--"
        },

        # Composite Factor Score (-100 to +100)
        "composite_alpha_score": 0.0,
        "signal_recommendation": "WAIT"
    }
