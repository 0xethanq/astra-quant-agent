"""持仓保护判定与阶梯止损计算。

提供长空统一的硬止损触发判定 `protection_signals` 与追踪止损单向推进计算
`ratcheted_trailing_stop`，两函数均为纯函数，无外部状态依赖。
"""


def protection_signals(*, is_long, cur_px, hard_stop_px):
    """云端追踪止损是否已被击穿（硬止损只做亏损保护，与锁利是否激活无关）。

    原门面对应一行（长空方向合一）：

        hard_stop_px > 0 and ((is_long and cur_px <= hard_stop_px)
                              or (not is_long and cur_px >= hard_stop_px))

    `hard_stop_px > 0` 必须先判：`trailingStopPx` 缺失/为 0 表示"无止损保护"，
    此时**不得**把任意价格当成击穿（否则等于无止损强平）。
    """
    return hard_stop_px > 0 and (
        (is_long and cur_px <= hard_stop_px) or (not is_long and cur_px >= hard_stop_px)
    )


EARLY_TIGHTEN_MIN_PROFIT_ATR = 1.2
EARLY_TIGHTEN_BUFFER_ATR = 0.7


def ai_tightens_stop(
    instruction,
    position,
    *,
    min_profit_atr: float = EARLY_TIGHTEN_MIN_PROFIT_ATR,
    safe_buffer_atr: float = EARLY_TIGHTEN_BUFFER_ATR,
    allow_early_reduce: bool = False,
):
    """Check price geometry and buffer before allowing a strictly tighter stop."""
    from astra_backend.math_utils import safe_float

    new_sl = safe_float(instruction.get("suggested_sl_price"))
    side = str(position.get("posSide") or position.get("side") or "").lower()
    current_px = safe_float(position.get("markPx") or position.get("last"))
    avg_px = safe_float(position.get("avgPx"))
    old_sl = safe_float(position.get("trailingStopPx"))
    initial_sl = safe_float(position.get("initialStopPx"))
    atr = (safe_float(position.get("atr_1h")) or safe_float(position.get("real_entry_atr"))
           or (abs(avg_px - initial_sl) if avg_px > 0 and initial_sl > 0 else 0.0)
           or safe_float(position.get("atr")))
    if side not in {"long", "short"} or min(new_sl, current_px, avg_px, atr) <= 0:
        return False
    sign = 1 if side == "long" else -1
    buffer_px = sign * (current_px - new_sl)
    if buffer_px <= 0 or buffer_px < safe_buffer_atr * atr:
        return False
    if old_sl > 0 and sign * (new_sl - old_sl) <= 0:
        return False
    if allow_early_reduce and old_sl > 0:
        return True
    return sign * (current_px - avg_px) >= min_profit_atr * atr and sign * (new_sl - avg_px) >= 0


def ratcheted_trailing_stop(*, is_long, entry_px, atr, prec, peak_profit_px,
                            old_sl, tier1_breakeven_trigger, tier2_lock_trigger,
                            peak_price=None, chandelier_atr_mult: float = 0.0,
                            tier0_risk_cut_trigger=None, risk_cut_sl=None,
                            tier2_lock_atr_mult: float = 1.0):
    """按峰值浮盈把保底止损**单向**推进，返回 `(dynamic_floor_sl, stage_desc)`。

    - 峰值浮盈 >= `tier2_lock_trigger`：锁 `tier2_lock_atr_mult * ATR` 波段利润；若传入
      `peak_price` 与 `chandelier_atr_mult > 0`，进一步按吊灯止损 `peak - mult * ATR`
      持续上移保护利润（与 Tier-2 取更优边界，严格单向不退回）。
    - 否则若 >= `tier1_breakeven_trigger`：推到保本（±0.30% 成本垫），覆盖双边费用与滑点。
    - 否则若传入 `tier0_risk_cut_trigger` & `risk_cut_sl` 且 >= `tier0_risk_cut_trigger`：
      半程减险，单向收紧止损至 `risk_cut_sl`（如 `-0.35R`），大幅削减回撤打损亏损。
    - 均不满足：维持原止损（`old_sl`）。
    """
    dynamic_floor_sl = old_sl
    stage_desc = None
    if peak_profit_px >= tier2_lock_trigger:
        _lock_mult = float(tier2_lock_atr_mult if tier2_lock_atr_mult is not None else 1.0)
        locked = round(entry_px + _lock_mult * atr, prec) if is_long else round(entry_px - _lock_mult * atr, prec)
        if peak_price is not None and float(chandelier_atr_mult or 0.0) > 0 and float(peak_price or 0.0) > 0:
            _pk = float(peak_price)
            _mult = float(chandelier_atr_mult)
            _chand = round(_pk - _mult * atr, prec) if is_long else round(_pk + _mult * atr, prec)
            locked = max(locked, _chand) if is_long else min(locked, _chand)
        dynamic_floor_sl = max(dynamic_floor_sl, locked) if is_long else min(dynamic_floor_sl, locked)
        stage_desc = f"锁定大波段利润 (保底止损 {dynamic_floor_sl})"
    elif peak_profit_px >= tier1_breakeven_trigger:
        breakeven = round(entry_px + 0.0030 * entry_px, prec) if is_long \
            else round(entry_px - 0.0030 * entry_px, prec)
        dynamic_floor_sl = max(dynamic_floor_sl, breakeven) if is_long else min(dynamic_floor_sl, breakeven)
        stage_desc = f"已推保本无风险 (保底止损 {dynamic_floor_sl})"
    elif (
        tier0_risk_cut_trigger is not None
        and risk_cut_sl is not None
        and float(risk_cut_sl or 0.0) > 0
        and peak_profit_px >= float(tier0_risk_cut_trigger)
    ):
        _rc_sl = round(float(risk_cut_sl), prec)
        dynamic_floor_sl = max(dynamic_floor_sl, _rc_sl) if is_long else min(dynamic_floor_sl, _rc_sl)
        stage_desc = f"半程减险收紧止损 (保底止损 {dynamic_floor_sl})"
    return dynamic_floor_sl, stage_desc


# 载荷字段顺序由 `close_trade_payload` 的字面量保证，并由
# `tests/extraction/test_trader_protection_extraction.py` 对旧载荷做逐键对拍。


def close_fee(pos_sz, ct_val, cur_px, taker_fee_rate):
    """平仓手续费 = 张数 × 合约面值 × 成交价 × taker 费率。

    原门面在 6 处把同一表达式内联为局部量，另有 1 处直接作为 `fee=` 实参；
    抽成函数后费率仍是**调用期注入**（`TAKER_FEE_RATE` 由门面传入，
    不在本模块 import 期烘焙）。
    """
    return (pos_sz * ct_val * cur_px) * taker_fee_rate


def close_trade_payload(*, is_long, timestamp_full, name, action_type, side_suffix,
                        pos_sz, cur_px, fee, pnl, remark):
    """装配一条平仓台账载荷（原门面 7 处 `record_trade({...})` 的公共 14 字段）。

    `venue` 不在这里给：`record_trade()` 会 `setdefault("venue", "okx")`，
    而 7 处调用点全部是 OKX V5 直签链路。在此显式写 `okx` 会在 dict 顺序上
    **多一个键**，与旧载荷不再逐字节相同 —— 故保持原样交给 `setdefault`。

    `direction` / `side` 的拼法与旧载荷逐字一致：
    `direction = f"平{'多' if is_long else '空'}"`、`side = f"{前缀}单{side_suffix}"`。
    """
    direction_char = "多" if is_long else "空"
    return {
        "is_trade": True,
        "time": timestamp_full,
        "inst": name,
        "name": name,
        "action": "平仓",
        "action_type": action_type,
        "direction": f"平{direction_char}",
        "side": f"{direction_char}单{side_suffix}",
        "size": pos_sz,
        "sz": pos_sz,
        "price": cur_px,
        "fee": fee,
        "pnl": pnl,
        "remark": remark,
    }
