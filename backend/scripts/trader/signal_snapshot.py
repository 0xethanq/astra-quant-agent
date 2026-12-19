"""开仓时刻信号快照组装。

封装 `build_signal_snapshot`：从传入因子字典提取 7 梯队观测字段，并在嵌套分组缺失时
从 `factor_library_snapshot.json` 补全对应字段（跨时间框架字段不回退兜底，读取失败时 fail-soft 保留 None）。
"""
from __future__ import annotations

import json
import os

# 快照键 ← 因子库快照 `factor_library_snapshot.json` 的取数表。
#:
#: 每项是 `(快照键, ((组名, 组内键), ...))`，组按优先级从前到后；`组名 is None`
#: 表示取该标的条目的**顶层键**。带 `or` 语义的旧链（如 `trend.get("rsi") or
#: f.get("rsi")`）留在上方 `snap` 构造里，本表只负责"缺了就补"。
#: 扁平 snapshot 键到因子库嵌套结构的映射表（严格采用因子库真源，不用 15M 字段跨周期回填）。
_TIER_LIBRARY_SOURCES = (
    # ---- T4 趋势动量（1H MACD/RSI）----
    ("macd_hist", (("trend_momentum", "macd_hist"),)),
    ("macd_accel", (("trend_momentum", "macd_accel"),)),
    ("macd_hist_pct", (("trend_momentum", "macd_hist_pct"),)),
    ("macd_accel_pct", (("trend_momentum", "macd_accel_pct"),)),
    ("macd_momentum_state", (("trend_momentum", "macd_momentum_state"),)),
    ("macd_divergence", (("trend_momentum", "macd_divergence"),)),
    ("rsi_1h", (("trend_momentum", "rsi_1h"),)),
    ("rsi_zone", (("trend_momentum", "rsi_zone"),)),
    ("rsi_divergence", (("trend_momentum", "rsi_divergence"),)),
    # ---- T0.5 订单流 ----
    ("cvd_5m_usd", (("volume_money_flow", "cvd_5m_usd"),)),
    ("cvd_1h_usd", (("volume_money_flow", "cvd_1h_usd"),)),
    ("cvd_divergence", (("volume_money_flow", "cvd_divergence"),)),
    ("taker_buy_sell_ratio", (("volume_money_flow", "taker_buy_sell_ratio"),)),
    # ---- T1 微观结构 ----
    ("obi_pct", (("microstructure", "obi_pct"),)),
    ("bid_ask_depth_ratio", (("microstructure", "bid_ask_depth_ratio"),)),
    ("spread_bps", (("microstructure", "spread_bps"),)),
    # ---- T3 价值区 / 筹码（`vwap_bias_pct` 两处都可能承载）----
    ("vwap_bias_pct", (("volume_profile", "vwap_bias_pct"),
                       ("trend_momentum", "vwap_bias_pct"))),
    ("value_area_position", (("volume_profile", "value_area_position"),)),
    ("vpvr_poc", (("volume_profile", "vpvr_poc"),)),
    # ---- T0 衍生品资金 / 持仓量 ----
    ("funding_rate_pct", (("smart_money_derivatives", "funding_rate_pct"),)),
    ("funding_crowding", (("smart_money_derivatives", "funding_crowding"),)),
    ("oi_chg_1h_pct", (("smart_money_derivatives", "oi_chg_1h_pct"),)),
    ("oi_price_quadrant", (("smart_money_derivatives", "oi_price_quadrant"),)),
    ("elite_divergence", (("smart_money_derivatives", "elite_divergence"),)),
    ("basis_annualized_pct", (("smart_money_derivatives", "basis_annualized_pct"),)),
    # ---- 旧口径四字段（原有补齐面，语义逐字保留）----
    ("adx", (("trend_momentum", "adx_1h"),)),
    ("funding_rate", (("smart_money_derivatives", "funding_rate_pct"),
                      ("trend_momentum", "funding_rate"))),
    ("smart_money_net", (("smart_money_derivatives", "smart_money_flow_usd"),)),
    ("composite_alpha_score", ((None, "composite_alpha_score"),)),
)


def _lib_pick(libf: dict, sources) -> object:
    """按优先级从因子库条目取第一个非 None 值（保留 0 / False / "" 这类合法假值）。"""
    for group, key in sources:
        container = libf if group is None else (libf.get(group) or {})
        if not isinstance(container, dict):
            continue
        value = container.get(key)
        if value is not None:
            return value
    return None


def build_signal_snapshot(f: dict, *, data_dir: str) -> dict:
    """组装开仓时刻的 7 梯队因子快照，供自进化复盘归因使用。

    优先读取 `f` 中已装配的嵌套因子组（`trend_momentum` / `volume_money_flow` 等）；
    任一梯队字段缺失时从 `factor_library_snapshot.json` 按 `_TIER_LIBRARY_SOURCES` 补齐，
    不以扁平 15M 字段跨周期回填。
    """
    micro = f.get("microstructure") or {}
    money = f.get("smart_money_derivatives") or {}
    trend = f.get("trend_momentum") or {}
    flow = f.get("volume_money_flow") or {}
    value = f.get("volume_profile") or {}
    snap = {
        "price": f.get("price"),
        "atr": f.get("atr"),
        # 7 梯队因子证据字段
        "macd_hist": trend.get("macd_hist"),
        "macd_accel": trend.get("macd_accel"),
        # 归一化（占现价 %）：跨标的复盘可比（低价币绝对值小到看不见）
        "macd_hist_pct": trend.get("macd_hist_pct"),
        "macd_accel_pct": trend.get("macd_accel_pct"),
        "macd_momentum_state": trend.get("macd_momentum_state"),
        "macd_divergence": trend.get("macd_divergence"),
        "rsi_1h": trend.get("rsi_1h") or f.get("rsi_1h"),
        "rsi_zone": trend.get("rsi_zone"),
        "rsi_divergence": trend.get("rsi_divergence"),
        "cvd_5m_usd": flow.get("cvd_5m_usd"),
        "cvd_1h_usd": flow.get("cvd_1h_usd"),
        "cvd_divergence": flow.get("cvd_divergence"),
        "taker_buy_sell_ratio": flow.get("taker_buy_sell_ratio"),
        "obi_pct": micro.get("obi_pct"),
        "bid_ask_depth_ratio": micro.get("bid_ask_depth_ratio"),
        "spread_bps": micro.get("spread_bps"),
        "vwap_bias_pct": value.get("vwap_bias_pct") or trend.get("vwap_bias_pct"),
        "value_area_position": value.get("value_area_position"),
        "vpvr_poc": value.get("vpvr_poc"),
        "funding_rate_pct": money.get("funding_rate_pct"),
        "funding_crowding": money.get("funding_crowding"),
        "oi_chg_1h_pct": money.get("oi_chg_1h_pct"),
        "oi_price_quadrant": money.get("oi_price_quadrant"),
        "elite_divergence": money.get("elite_divergence"),
        "basis_annualized_pct": money.get("basis_annualized_pct"),
        "adx": trend.get("adx") or f.get("adx") or f.get("adx_1h"),
        "rsi": trend.get("rsi") or f.get("rsi") or f.get("rsi_14"),
        "funding_rate": micro.get("funding_rate") or f.get("funding_rate"),
        "composite_alpha_score": f.get("composite_alpha_score") or f.get("alpha_score"),
        "smart_money_net": money.get("net_flow") or money.get("taker_net") or money.get("smart_money_flow_usd"),
    }

    # 若嵌套组仍有缺失，从 factor_library_snapshot.json 补齐（读取失败或缺失时保持 None）
    if any(snap.get(key) is None for key, _srcs in _TIER_LIBRARY_SOURCES):
        try:
            lib_file = os.path.join(data_dir, "factor_library_snapshot.json")
            if os.path.exists(lib_file):
                with open(lib_file, "r", encoding="utf-8") as handle:
                    lib = json.load(handle)
                entries = lib.get("instruments") or []
                if isinstance(entries, dict):
                    entries = list(entries.values())
                libf = next(
                    (x for x in entries if isinstance(x, dict) and x.get("instId") == f.get("instId")),
                    None,
                )
                if libf:
                    for _key, _sources in _TIER_LIBRARY_SOURCES:
                        if snap.get(_key) is None:
                            snap[_key] = _lib_pick(libf, _sources)
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("Failed to enrich signal snapshot from factor_library_snapshot: %s", exc)
    return snap

