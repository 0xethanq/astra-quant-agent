"""周期状态快照与持仓构成文案装配。

提供 `build_state_payload`（组装 `trading_state.json` 面板与巡检快照，并通过注入的
`evaluate_asset_signal` 保持信号同口径）与 `venue_position_span`（格式化持仓构成摘要行）。
"""
from __future__ import annotations


def build_state_payload(*, timestamp_full, active_pos_count, max_positions, long_count,
                        short_count, cb_active, cb_reason, executed_actions,
                        all_factors, evaluate_asset_signal):
    """装配写入 `trading_state.json` 的字典（面板与巡检的读取源）。

    逐字保留原实现的字段顺序与四舍五入（`round(..., 1)` / `round(..., 2)`）——
    面板按这些键取值，缺一个或改一次精度都会显示错。

    `evaluate_asset_signal` 注入：每个标的的 `(score, action, strat_tag, strat_desc)`
    由它现算，保证快照与执行用的是**同一次**信号求值口径。
    """
    payload = {
        "timestamp": timestamp_full,
        "active_positions_count": active_pos_count,
        "max_positions": max_positions,
        "long_count": long_count,
        "short_count": short_count,
        "circuit_breaker": {"active": cb_active, "reason": cb_reason},
        "executed_actions": executed_actions,
        "instruments": []
    }

    # 缺失值渲染助手：不以默认值冒充真实观测
    def _round_or_none(value, ndigits):
        return round(value, ndigits) if isinstance(value, (int, float)) else None

    def _trend_label(bullish):
        if bullish is None:
            return "--"          # 未知：既不是多头也不是空头
        return "多头" if bullish else "空头"

    for f in all_factors:
        score, action, reasons, strat_tag, strat_desc = evaluate_asset_signal(f)
        payload["instruments"].append({
            "name": f["name"],
            "instId": f["instId"],
            "type": f["type"],
            "price": f["price"],
            # 数值或方向缺失时统一置为 None / "--"
            "rsi": _round_or_none(f.get("rsi"), 1),
            "rsi_7": _round_or_none(f.get("rsi_7"), 1),
            "vwap_bias": _round_or_none(f.get("vwap_bias"), 2),
            "macd_hist": f.get("macd_hist"),
            "macd_accel": f.get("macd_accel"),
            "obv_flow": f.get("obv_flow") or "--",
            "bb_bandwidth": f.get("bb_bandwidth"),
            "vol_ratio": f.get("vol_ratio"),
            "market_regime": f.get("market_regime") or "--",
            "structure_1h": f.get("structure_1h") or "--",
            "trend_1h": _trend_label(f.get("trend_1h_bullish")),
            "trend_4h": _trend_label(f.get("trend_4h_bullish")),
            "score": score,
            "action": action,
            "strategy": strat_tag,
            "desc": strat_desc,
            "position": f["position"]
        })

    return payload


def venue_position_span(*, okx_count, okx_long, okx_short, max_positions):
    """格式化巡检通知与提示词共用的持仓构成摘要行（按当前专版展示活跃场所）。"""
    venue = "okx"
    try:
        from astra_backend.editions import active_venue

        venue = active_venue("okx")
    except Exception:
        venue = "okx"
    return (f"持仓 {int(okx_count)}/{max_positions} "
            f"(多{int(okx_long)}/空{int(okx_short)})｜{venue} {int(okx_count)}")
