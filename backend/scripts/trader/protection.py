"""持仓保护判定与阶梯止损计算（B3 抽取第三块）。

从 `scripts/ai_factor_trader.py` 的 `manage_position_tp_and_trailing`（331 行）搬出的
**两块纯计算**。它们原先在长/空两个分支里各写一遍，是同一份数学的两次抄写。

## 为什么是这块（为什么安全）

- 只搬**纯函数**：入参全是数值/布尔，返回值是数值/布尔，无 I/O、无模块状态读取。
  因此不存在 `tests/risk_test_env.py::pin_baseline_risk_env()` 的重载陷阱
  —— 那个名单只含 `risk_constants` / `ai_factor_trader` / `ai_brain_trader`，
  但本模块**不 import 任何门面全局**，没有任何 import 期烘焙值可被刷新或失效。
- 两个函数都**不在任何测试的源码锚点或结构 split 断言里**（已逐条比对
  `grep -rn 'split("def ' tests/` 与 8 个读源码的审计测试）。
- 门面里全部调用点都走**全局名**查找，原位置无需留壳（新名字不覆盖任何旧名字），
  **调用点只改这一处**。

## 被搬走的两次抄写

| 函数 | 原门面位置 | 作用 |
|---|---|---|
| `protection_signals` | 硬止损判定（L2005-L2006） | 云端追踪止损是否已被击穿 |
| `ratcheted_trailing_stop` | 阶梯锁利 L2105-L2114 / L2185-L2192 | 按峰值浮盈把保底止损单向推进 |

对比：搬走前长空两份 `if peak_profit_px >= tier2_lock_trigger / elif … tier1 …`
共 20 行，数学相同、方向相反。合并后由 `is_long` 选 `max` / `min` 与
`prec` 舍入方向，语义逐字对齐（见 `tests/extraction/test_trader_protection_extraction.py`
的旧实现差分）。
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


# 反过早收紧止损的三个判定常量（原门面内联字面量，逐个搬来、值不得改）
EARLY_TIGHTEN_MIN_PROFIT_ATR = 1.2   # 浮盈须达 1.2x ATR 才算"有意义的盈利"
EARLY_TIGHTEN_BUFFER_ATR = 0.7       # 现价与新止损之间须留 0.7x ATR 呼吸垫
EARLY_TIGHTEN_ATR_FLOOR_RATIO = 0.012  # ATR 缺失时的地板：现价的 1.2%


def ai_tightens_stop(
    instruction,
    position,
    *,
    min_profit_atr: float = EARLY_TIGHTEN_MIN_PROFIT_ATR,
    safe_buffer_atr: float = EARLY_TIGHTEN_BUFFER_ATR,
):
    """AI 持仓指令 `UPDATE_SL` 是否**真的在收紧风险**（返回 bool）。

    默认阈值保持 `1.2x ATR / 0.7x ATR` 以向后兼容既有对拍门；
    调用方（如 `position_mgmt.py`）可显式传入更灵敏的 `min_profit_atr` / `safe_buffer_atr`。
    """
    new_sl = float(instruction.get("suggested_sl_price", 0) or 0)
    side = str(position.get("posSide", "net")).lower()
    current_px = float(position.get("markPx", position.get("last", 0)) or 0)
    avg_px = float(position.get("avgPx", 0) or 0)
    atr_val = max(float(position.get("atr_1h", 0) or 0),
                  float(position.get("atr", 0) or 0),
                  current_px * EARLY_TIGHTEN_ATR_FLOOR_RATIO)

    if side == "long":
        min_profit_reached = (current_px - avg_px) >= float(min_profit_atr) * atr_val
        safe_buffer_from_current = (current_px - new_sl) >= float(safe_buffer_atr) * atr_val
        tightens_risk = (new_sl > 0 and avg_px <= new_sl < current_px
                         and min_profit_reached and safe_buffer_from_current)
    elif side == "short":
        min_profit_reached = (avg_px - current_px) >= float(min_profit_atr) * atr_val
        safe_buffer_from_current = (new_sl - current_px) >= float(safe_buffer_atr) * atr_val
        tightens_risk = (new_sl > 0 and current_px < new_sl <= avg_px
                         and min_profit_reached and safe_buffer_from_current)
    else:
        tightens_risk = False

    return bool(tightens_risk)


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
