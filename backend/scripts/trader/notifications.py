"""开仓结果的各方向通知文案与参数构造（单型字经 _order_word() 调用期读取 ASTRA_ORDER_MODE）。"""


from astra_backend.config import resolve_order_mode


def _order_word() -> str:
    """当前委托单型的展示字：市价 / 智能 / 限价（读取 ASTRA_ORDER_MODE，与下单路径同源）。"""
    mode = resolve_order_mode("limit")
    if mode == "market":
        return "市价"
    if mode == "smart":
        return "智能"
    return "限价"


def money_size_text(*, margin_usdt=None, leverage=None, notional_usdt=None,
                    prefix="保证金", with_notional=False):
    """格式化仓位金额与杠杆文案（仅按保证金/名义额展示；缺失时返回 '--'，不回退张数）。"""
    def _num(v):
        try:
            return float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    parts = []
    _m = _num(margin_usdt)
    if _m > 0:
        parts.append(f"{prefix} {_m:.2f}U")
    _lv = _num(leverage)
    if _lv > 0:
        parts.append(f"{_lv:g}x 杠杆")
    _n = _num(notional_usdt)
    if with_notional and _n > 0:
        parts.append(f"名义 {_n:.0f}U")
    return " · ".join(parts) if parts else "--"


def entry_action_message(*, is_long, is_scale_in, name, margin_usdt, px, order_ref,
                         tp_px, sl_px, leverage=None):
    """开仓/加仓成功后的 `executed_actions` 文案（含方向与加仓标记）。

    ⚠️ 数量按**保证金 + 杠杆**说，不再说张数（见 `money_size_text`）。
    """
    _money = money_size_text(margin_usdt=margin_usdt, leverage=leverage)
    if is_scale_in:
        arrow = "🚀" if is_long else "🌪️"
        what = "加多" if is_long else "加空"
        return (f"[{name}] {arrow} AI顺势浮盈金字塔{what}挂单已提交 "
                f"{_money} @ {px} (order={order_ref}, TP={tp_px}, SL={sl_px})")
    what = "多" if is_long else "空"
    word = _order_word()
    # 市价单**当场成交**，写「待成交」不成立；限价单保持原文案逐字不变。
    tail = "已提交待成交" if word == "限价" else "已提交"
    return (f"[{name}] AI{word}{what}单{tail} "
            f"{_money} @ {px} (order={order_ref}, TP={tp_px}, SL={sl_px})")


def venue_executed_facts(venue_ctx):
    """下单**实提交**的 `(保证金U, 名义额U)`；取不到返回 `(None, None)`。

    下单路径把实提交结果回写到 `venue_ctx["venue_exec_*"]`。展示一律用这两个
    **钱**口径的值，不用计划值、更不用张数（实测 XRP：文案 `26.87 张｜预估 ~6.72U`，
    交易所实况 `199.9 XRP｜49.9U`）。

    取不到（老调用方或回写路径不同）时返回 `(None, None)`，
    由调用方回落计划值。
    """
    def _f(v):
        try:
            return float(v or 0.0)
        except (TypeError, ValueError):
            return 0.0

    ctx = venue_ctx if isinstance(venue_ctx, dict) else {}
    return (_f(ctx.get("venue_exec_margin")) or None,
            _f(ctx.get("venue_exec_notional")) or None)


def entry_failure_message(*, is_long, name, order_ref):
    """下单被拒后的 `executed_actions` 文案。"""
    return f"[{name}] AI{_order_word()}{'多' if is_long else '空'}单提交失败: {order_ref}"


def trade_open_kwargs(*, is_long, is_scale_in, name, margin_usdt, px, strat_tag,
                      ai_reason, tp_px, sl_px):
    """组装 `notify_trade_open(...)` 关键字实参（按保证金展示仓位，不含 `leverage`）。"""
    if is_scale_in:
        arrow = "🚀" if is_long else "🌪️"
        what = "加多" if is_long else "加空"
        return dict(inst=name, side=f"{'多' if is_long else '空'} (顺势{what})",
                    sz=None, px=px, strategy=f"{arrow} 顺势金字塔{what}",
                    reason=str(ai_reason), tp_px=tp_px, sl_px=sl_px,
                    margin_usdt=margin_usdt)
    return dict(inst=name, side="多" if is_long else "空",
                sz=None, px=px, strategy=strat_tag,
                reason=str(ai_reason), tp_px=tp_px, sl_px=sl_px,
                margin_usdt=margin_usdt)

