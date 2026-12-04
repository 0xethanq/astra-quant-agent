"""限价单的三价顺序钳制（B3 抽取第十三块）。

## 这块在解决什么

开仓挂单要同时给出 `limit_px` / `tp_px` / `sl_px`，而 OKX（以及各所）对三者的
**大小顺序有硬性要求**，顺序错了直接拒单：

| 方向 | 必须满足 |
|---|---|
| 做多 | `sl_px < limit_px < tp_px` |
| 做空 | `tp_px < limit_px < sl_px` |

AI 可以自己给这三个价（`entry_price` / `take_profit_price` / `stop_loss_price`），
它给出**越界或相等**的组合是常事（例如把止损填在入场价上方做多）。原实现在
长/空两个分支里各写一段"越界就用兜底距离掰回来"的修正 —— 两段逻辑同构、
方向相反，且**各自独立演化**。抽成一处后：

- 顺序不变量只有一份权威实现，不会出现"多头修了、空头忘了"；
- 兜底距离（`max(实际距离, 现价×比例)`）也只有一个来源。

## 兜底比例为什么是 1.2% / 2.4%

原实现：止损兜底 `现价 × 0.012`，止盈兜底 `现价 × 0.024`。止盈的系数更大，
因为止盈被摆错时通常需要比止损更宽的空间才拉得开盈亏比。这两个数字是
**原样搬来的字面量**，本次搬运不改其值（重构不得改业务阈值）。

## 为什么"相等"也算越界

原实现用的是 `>=` / `<=`（不是 `>` / `<`）：`sl_px == limit_px` 同样会被掰开。
`tests/` 里对拍用旧实现副本逐点覆盖等值情形，避免把 `>=` 顺手改成 `>`。
"""
import os
from typing import Any, Optional


def normalize_bracket_prices(*, is_long, limit_px, tp_px, sl_px, sl_dist, tp_dist,
                             price, prec):
    """把三价掰成交易所可接受的顺序，返回 `(sl_px, tp_px)`。

    语义与搬走前的两段内联实现逐字一致：

    - 做多：`sl_px >= limit_px` → `limit_px - max(sl_dist, price*0.012)`；
            `tp_px <= limit_px` → `limit_px + max(tp_dist, price*0.024)`；
    - 做空：`sl_px <= limit_px` → `limit_px + max(sl_dist, price*0.012)`；
            `tp_px >= limit_px` → `limit_px - max(tp_dist, price*0.024)`。

    两次修正都是 `round(..., prec)`，`prec` 由调用方按标的精度传入。
    """
    if is_long:
        if sl_px >= limit_px:
            sl_px = round(limit_px - max(sl_dist, price * 0.012), prec)
        if tp_px <= limit_px:
            tp_px = round(limit_px + max(tp_dist, price * 0.024), prec)
    else:
        if sl_px <= limit_px:
            sl_px = round(limit_px + max(sl_dist, price * 0.012), prec)
        if tp_px >= limit_px:
            tp_px = round(limit_px - max(tp_dist, price * 0.024), prec)
    return sl_px, tp_px


def clamp_take_profit_width(*, is_long: bool, limit_px: float, sl_px: float, tp_px: float,
                            atr: float = 0.0, prec: int = 2,
                            max_tp_atr: float | None = None,
                            max_rr: float | None = None,
                            min_rr: float | None = None) -> float:
    """平滑钳制止盈宽度，防止 AI 给出过远无法触及的天际线止盈单。

    核心逻辑：
    1. 止损风险距离 risk = abs(limit_px - sl_px)。若 risk <= 0 或参数非法，原样返回 tp_px。
    2. 计算当前止盈距离 curr_reward = (tp_px - limit_px) if is_long else (limit_px - tp_px)。
       若 curr_reward <= 0，原样返回 tp_px。
    3. 允许的最大止盈距离：
       - 基于 ATR 的上限：atr * max_tp_atr（当 atr > 0 且 max_tp_atr > 0 时生效）
       - 基于最大盈亏比的上限：risk * max_rr（当 max_rr > 0 时生效）
       两者的较严者（最小值）为 allowed_max。
    4. 保证底线：allowed_max 不得低于 risk * min_rr（默认 2.0），绝不破坏最小盈亏比。
    5. 若 curr_reward > allowed_max，则将 tp_px 平滑收窄钳制到该上限并按精度取整。
    """
    try:
        limit_px = float(limit_px)
        sl_px = float(sl_px)
        tp_px = float(tp_px)
    except (TypeError, ValueError):
        return tp_px

    if limit_px <= 0 or sl_px <= 0 or tp_px <= 0:
        return tp_px

    # 动态加载风控常量（支持热重载）
    _chandelier_4h_active = False
    if max_tp_atr is None or max_rr is None or min_rr is None:
        try:
            from scripts.risk_constants import (
                MAX_TAKE_PROFIT_ATR as _def_tp_atr,
                MAX_RISK_REWARD_RATIO as _def_max_rr,
                MIN_RISK_REWARD_RATIO as _def_min_rr,
                trading_parameter as _tp_param,
            )
        except ImportError:
            from risk_constants import (
                MAX_TAKE_PROFIT_ATR as _def_tp_atr,
                MAX_RISK_REWARD_RATIO as _def_max_rr,
                MIN_RISK_REWARD_RATIO as _def_min_rr,
                trading_parameter as _tp_param,
            )
        _chandelier_4h_active = bool(int(_tp_param("ASTRA_CHANDELIER_4H_EXIT") or 0))
        if max_tp_atr is None:
            max_tp_atr = 0.0 if _chandelier_4h_active else _def_tp_atr
        if max_rr is None:
            max_rr = max(float(_def_max_rr or 0.0), 6.0) if _chandelier_4h_active else _def_max_rr
        if min_rr is None:
            min_rr = _def_min_rr

    risk = abs(limit_px - sl_px)
    if risk <= 0:
        return tp_px

    curr_reward = (tp_px - limit_px) if is_long else (limit_px - tp_px)
    if curr_reward <= 0:
        return tp_px

    # 计算各上限
    candidates = []
    try:
        atr_val = float(atr or 0.0)
        tp_atr_cap = float(max_tp_atr or 0.0)
        if atr_val > 0 and tp_atr_cap > 0:
            candidates.append(atr_val * tp_atr_cap)
    except (TypeError, ValueError):
        pass

    try:
        max_rr_val = float(max_rr or 0.0)
        if max_rr_val > 0:
            candidates.append(risk * max_rr_val)
    except (TypeError, ValueError):
        pass

    if not candidates:
        return tp_px

    allowed_max = min(candidates)

    # 绝不破坏最小盈亏比底线
    try:
        min_rr_val = float(min_rr or 2.0)
        floor_reward = risk * min_rr_val
        if allowed_max < floor_reward:
            allowed_max = floor_reward
    except (TypeError, ValueError):
        pass

    if curr_reward > allowed_max:
        if is_long:
            tp_px = round(limit_px + allowed_max, prec)
        else:
            tp_px = round(limit_px - allowed_max, prec)

    return tp_px


def reanchor_brackets_to_market(*, entry, tp, sl, market, is_long, prec=4):
    """市价单：把 `(entry, tp, sl)` 按「现价 / 计划价」整体缩放，使保护价锚在**真实成本**上。

    ## 为什么必须有这一步

    后台可切「市价单」（`ASTRA_ORDER_MODE=market`）。但 `entry`/`tp`/`sl` 三价是
    **按限价挂单的计划**算出来的（AI 的 `entry_price`，或买一/卖一兜底）——
    市价单根本不在这个价成交，而 TP/SL 却仍按计划价下单。危险形态：

    - 计划是**回踩挂单**（做多，计划价明显低于现价）⇒ 市价单在**现价**立即成交，
      而止盈价还留在计划价上方不远处 ⇒ 止盈价**低于真实成交价**。
      做多的「止盈」变成亏损价，成交瞬间即触发 ⇒ 开-秒平放血。

    ## 口径：等比缩放，不动 R:R

    记计划价 `E`、现价 `M`、缩放 `k = M / E`。返回 `(E·k, T·k, S·k)`：

    - 进场贴到现价 `M`；
    - 止盈距离 `(T·k − M) = k·(T − E)`、止损距离 `(M − S·k) = k·(E − S)`
      ⇒ **两者同比例放大缩小，盈亏比与"相对成本的百分比距离"逐位不变**。

    也就是说：市价单不会偷偷改变这笔交易的风险收益结构，只是把整套保护价
    平移到真实成交价上。与 `order_submit.py` 里 demo 沙盒 resize 用的是**同一套换算**。

    ## 返回 None = 拒绝下单（fail-closed）

    `market <= 0`（现价读不到）或 `entry <= 0`（计划价无效）时返回 `None`，
    由调用方**拒单**。此处刻意不"退回计划价继续下单"：那正是本节要消除的
    反挂风险，宁可不下单也不挂错保护价。

    等比缩放后仍做一次顺序兜底（做多 `S < E < T`，做空反之），防浮点/取整
    把两个价挤到相等。
    """
    try:
        entry = float(entry)
        tp = float(tp)
        sl = float(sl)
        market = float(market)
    except (TypeError, ValueError):
        return None
    if not (market > 0) or not (entry > 0):
        return None

    scale = market / entry
    new_entry = round(entry * scale, prec)
    new_tp = round(tp * scale, prec)
    new_sl = round(sl * scale, prec)

    if is_long:
        if new_sl >= new_entry:
            new_sl = round(new_entry * 0.98, prec)
        if new_tp <= new_entry:
            new_tp = round(new_entry * 1.04, prec)
    else:
        if new_sl <= new_entry:
            new_sl = round(new_entry * 1.02, prec)
        if new_tp >= new_entry:
            new_tp = round(new_entry * 0.96, prec)

    return new_entry, new_tp, new_sl


def resolve_effective_order_mode(
    configured_mode: str,
    *,
    planned_px: float,
    market_px: float,
    is_long: bool,
    confidence: float = 0.0,
    smart_market_dist_pct: Optional[float] = None,
    smart_market_confidence: Optional[float] = None,
    spread_pct: float = 0.0,
) -> str:
    """Resolve configured entry mode ('limit' | 'market' | 'smart') to concrete 'limit' or 'market'.

    In 'smart' mode:
    - Crossing quotes (BUY >= market or SELL <= market) or near-market quotes (<= 0.18%)
      or high-confidence signals (>= 82%) within 0.6% execute immediately as 'market'
      (and re-anchor TP/SL to live fill price).
    - Deeper pullback quotes fall back to 'limit' maker orders.
    - Missing/invalid live market price fails closed to 'limit'.
    """
    from scripts.risk_constants import trading_parameter

    if smart_market_dist_pct is None:
        smart_market_dist_pct = trading_parameter("ASTRA_SMART_MARKET_DIST_PCT")
    if smart_market_confidence is None:
        smart_market_confidence = trading_parameter("ASTRA_SMART_MARKET_CONFIDENCE")
    mode = str(configured_mode or "limit").strip().lower()
    if mode == "market":
        return "market"
    if mode == "smart":
        try:
            p_px = float(planned_px or 0.0)
            m_px = float(market_px or 0.0)
            conf = float(confidence or 0.0)
        except (TypeError, ValueError):
            return "limit"
        if m_px <= 0 or p_px <= 0:
            return "limit"
        dist = abs(p_px - m_px) / m_px
        is_crossing = (is_long and p_px >= m_px) or (not is_long and p_px <= m_px)
        spread = float(spread_pct or 0.0)
        if spread > 0.0008 and not is_crossing:
            return "limit"
        if is_crossing or dist <= smart_market_dist_pct or (conf >= smart_market_confidence and dist <= 0.006):
            return "market"
        return "limit"
    return "limit"


def compute_ioc_collar_price(
    *,
    is_long: bool,
    bid_px: float,
    ask_px: float,
    market_px: float,
    atr_pct: float = 0.0,
    prec: int = 4,
) -> Optional[float]:
    """计算带滑点保护围栏的 IOC 限价（防薄盘口市价单扫穿）。

    滑点上限 = `min(0.15%, max(0.04%, 0.25 × ATR%))`；无有效 BBO 时返回 None。
    """
    try:
        bid = float(bid_px or 0.0)
        ask = float(ask_px or 0.0)
        mkt = float(market_px or 0.0)
        atr_p = max(0.0, float(atr_pct or 0.0))
    except (TypeError, ValueError):
        return None
    ref = (ask if is_long else bid) or mkt
    if ref <= 0:
        return None
    slip_cap = min(0.0015, max(0.0004, atr_p * 0.25))
    raw = ref * (1.0 + slip_cap) if is_long else ref * (1.0 - slip_cap)
    return round(raw, max(0, int(prec or 4)))


def resolve_smart_order_type(
    raw_order_mode: str,
    effective_mode: str,
    *,
    is_long: bool,
    planned_px: float,
    bid_px: float = 0.0,
    ask_px: float = 0.0,
    range_plan: Any = None,
) -> str:
    """在 `smart` 模式下升级为真正的 Maker(post_only) / 滑点围栏 IOC 混合路由。"""
    if range_plan:
        return "post_only"
    raw = str(raw_order_mode or "limit").strip().lower()
    eff = str(effective_mode or "limit").strip().lower()
    if raw == "smart":
        if eff == "market":
            if (is_long and float(ask_px or 0.0) > 0) or ((not is_long) and float(bid_px or 0.0) > 0):
                return "ioc"
            return "market"
        # smart 下的回踩挂单：确认不穿越对侧最优价时使用 post_only 锁定 2 bps Maker 费率
        if (is_long and float(ask_px or 0.0) > 0 and float(planned_px or 0.0) < float(ask_px)) or (
            (not is_long) and float(bid_px or 0.0) > 0 and float(planned_px or 0.0) > float(bid_px)
        ):
            return "post_only"
        return "limit"
    return "market" if eff == "market" else "limit"
