"""开仓意图的定价与下单载荷装配。

提供 `resolve_entry_prices` 与 `build_order_intent`；保证金闸门（`order_margin_gate`）与
权益上限（`equity_margin_cap`）由调用方计算后注入。
"""
from __future__ import annotations

import time


def resolve_entry_prices(*, is_long, ai_decision, f, prec, tp_dist, sl_dist):
    """按 AI 决策给定或盘口兜底，算出 `(limit_px, tp_px, sl_px)`。

    与搬走前的内联实现逐字一致：

    - `limit_px`：AI 的 `entry_price`（>0 时）否则 `bidPx`（多）/ `askPx`（空），
      再退回 `f["price"]`；
    - `tp_px`：AI 的 `take_profit_price`（>0 时）否则 `limit_px + tp_dist`（多）/
      `limit_px - tp_dist`（空）；
    - `sl_px`：AI 的 `stop_loss_price`（>0 时）否则 `limit_px - sl_dist`（多）/
      `limit_px + sl_dist`（空）。

    注意原实现里 `tp_px` / `sl_px` 在赋值前并不存在，兜底基准是 `limit_px` 本身；
    这里保持同样的求值顺序（先算 `limit_px`，再算另两价）。
    """
    limit_px = round(
        ai_decision.get("entry_price")
        if (ai_decision and ai_decision.get("entry_price", 0) > 0)
        else ((f.get("bidPx") if is_long else f.get("askPx")) or f["price"]),
        prec)
    tp_px = round(
        ai_decision.get("take_profit_price")
        if (ai_decision and ai_decision.get("take_profit_price", 0) > 0)
        else (limit_px + tp_dist if is_long else limit_px - tp_dist),
        prec)
    sl_px = round(
        ai_decision.get("stop_loss_price")
        if (ai_decision and ai_decision.get("stop_loss_price", 0) > 0)
        else (limit_px - sl_dist if is_long else limit_px + sl_dist),
        prec)
    return limit_px, tp_px, sl_px


def build_order_intent(*, is_long, inst_id, actual_sz, ct_val, min_sz, limit_px, ai_lever,
                       max_margin_usdt, margin_usdt, inst_lever_cap, ai_conf,
                       ai_info):
    """装配 `submit_protected_limit_order` 所需方向参数与 `venue_ctx`。

    `notional_usdt` 按保证金 × 杠杆计算，`ct_val` 与 `min_sz` 透传至交易所边界用于下单量换算。
    """
    side = "buy" if is_long else "sell"
    pos_side = "long" if is_long else "short"
    venue_ctx = {
        "notional_usdt": round(float(margin_usdt or 0.0) * float(ai_lever or 0.0), 2),
        "margin_usdt": margin_usdt,
        "max_margin_usdt": max_margin_usdt,
        "leverage": ai_lever,
        # 池内单标的杠杆上限一并透传（router 取更严者）
        "max_leverage": inst_lever_cap,
        # per-venue min_confidence 闸门需要原始置信度（决策载荷里本没有）
        "confidence": ai_conf,
        # 场所边界换算「保证金 → 原生数量」所需的合约规格（OKX 直签链用池子口径）。
        "ct_val": ct_val,
        "min_sz": min_sz,
        "intent_id": (f"{inst_id}:BUY_LONG" if is_long else f"{inst_id}:SELL_SHORT")
                     + f":{int(ai_info.get('timestamp') or time.time())}",
    }
    decision = ai_info.get("decision") or {}
    if decision.get("decision_intent_id"):
        venue_ctx["decision_intent_id"] = decision["decision_intent_id"]
    if decision.get("dual_engine_setup"):
        # Cached plans from older versions carry the ATR but no structure list.
        venue_ctx["initial_tp_plan"] = decision.get("initial_tp_plan") or {"atr_4h": decision.get("atr_4h")}
    return side, pos_side, venue_ctx
