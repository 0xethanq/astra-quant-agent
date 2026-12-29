"""Adaptive risk-budget prompt section builder extracted from ``scripts/ai_brain_trader.py``."""
from __future__ import annotations

from typing import Any, Dict

from astra_backend.config import env_str
from scripts.instrument_pool import load_instruments

TARGET_INSTRUMENTS = load_instruments()


def build_risk_budget_text(usdt_available: float = None, *, strategy: Dict[str, Any] | None = None) -> str:
    """【本周期风险预算】小节。

    现在两个封顶值直接取 `risk_constants.effective_*`（与执行层同一函数对象），
    并把此前对模型完全不可见的 5 个旋钮一并披露：组合风险总预算、并发持仓上限、
    单标的绝对封顶、日亏绝对封顶、时间止损带宽。
    """
    if usdt_available is None or usdt_available < 0:
        return "[MISSING_CONTEXT:risk_budget]"
    # 动态取单一事实源对象（支持后台热重载与多用例隔离）
    import scripts.risk_constants as rc
    param = rc.trading_parameter
    total_slots, same_side_slots = rc.effective_max_positions(len(TARGET_INSTRUMENTS))
    _eq = float(usdt_available)
    _max_ratio = float(rc.MAX_MARGIN_EQUITY_RATIO or 0.20)
    if _max_ratio >= 0.40:
        _lo_ratio = round(_max_ratio * 0.25, 3)
        _regular_hi_ratio = min(0.42, round(_max_ratio * 0.75, 3))
    else:
        _lo_ratio = 0.03
        _regular_hi_ratio = min(0.25, round(_max_ratio * 0.70, 3)) if _max_ratio > 0.20 else min(0.12, _max_ratio)
    _m_lo = round(_eq * _lo_ratio, 2)
    _m_hi = round(_eq * _regular_hi_ratio, 2)
    _m_strong = round(_eq * _max_ratio, 2)
    _asset_cap = rc.effective_single_asset_margin(_eq)
    _daily_stop = rc.effective_daily_loss_limit(_eq)
    _daily_stop_note = (f"min({rc.MAX_DAILY_LOSS_USDT:g} 绝对封顶, 可用余额 {rc.DAILY_LOSS_EQUITY_RATIO:.0%})"
                        if _daily_stop < round(max(_eq * rc.DAILY_LOSS_EQUITY_RATIO, 1.0), 2) else f"可用余额 {rc.DAILY_LOSS_EQUITY_RATIO:.0%}")
    if rc.MAX_SINGLE_ASSET_MARGIN and rc.MAX_SINGLE_ASSET_MARGIN > 0:
        _m_strong_cap = min(_m_strong, _asset_cap)
        _strong_cap_note = f"(min(权益 {_max_ratio:.0%}={_m_strong}, 单标的封顶 {round(_asset_cap, 2)})，执行层硬顶)"
        _asset_cap_note = (f"min({rc.MAX_SINGLE_ASSET_MARGIN:g} 绝对封顶, 可用余额 {rc.SINGLE_ASSET_EQUITY_RATIO:.0%})"
                           if _asset_cap < round(_eq * rc.SINGLE_ASSET_EQUITY_RATIO, 2)
                           else f"可用余额 {rc.SINGLE_ASSET_EQUITY_RATIO:.0%} (按比例计算，低于 {rc.MAX_SINGLE_ASSET_MARGIN:g} 绝对封顶)")
    else:
        _m_strong_cap = _m_strong
        _strong_cap_note = f"(可用余额 {_max_ratio:.0%}={_m_strong}，纯按比例动态推导，不设绝对金额硬顶)"
        _asset_cap_note = f"可用余额 {rc.SINGLE_ASSET_EQUITY_RATIO:.0%} ({rc.MAX_SINGLE_ASSET_MARGIN:g} 绝对封顶=不设绝对硬顶，纯按比例动态推导)"
    if getattr(rc, "MAX_RISK_PER_TRADE_USDT", 0.0) and rc.MAX_RISK_PER_TRADE_USDT > 0:
        _risk_1r_note = f"min({rc.MAX_RISK_PER_TRADE_USDT:g} 绝对封顶, 可用余额 {rc.RISK_PER_TRADE_EQUITY_RATIO:.1%})"
    else:
        _risk_1r_note = f"可用余额 {rc.RISK_PER_TRADE_EQUITY_RATIO:.1%} (纯按比例动态推导，不设绝对金额硬顶)"
    text = (
        f"【本周期风险预算｜按实际可用余额 {_eq:.2f} USDT 与后台风控配置自适应推导，严禁套用任何固定绝对金额】:\n"
        f"- 常规单笔保证金: {_m_lo} ~ {_m_hi} USDT (可用余额 {_lo_ratio:.0%}~{_regular_hi_ratio:.0%})\n"
        f"- 强信号单笔保证金上限: {round(_m_strong_cap, 2)} USDT {_strong_cap_note}\n"
        f"- 单标的累计保证金上限(含金字塔加仓): {_asset_cap} USDT ({_asset_cap_note}，执行层已按同一 min() 硬夹)\n"
        f"- 单笔最大可承受亏损: 基准 1.0R ({_risk_1r_note})。新标的首仓最多 {rc.max_initial_entry_risk_r():g}R，再按风险缩放与组合余量定仓。\n"
        f"- 当日累计亏损熔断线: -{_daily_stop} USDT ({_daily_stop_note}，执行层已按同一 min() 硬夹)\n"
        f"- 全系统同向持仓上限: {same_side_slots} 笔 (多/空各自封顶，含在途开仓挂单)\n"
        f"- 全系统并发持仓上限: {total_slots} 笔 (按标的池容量与配置计算，含在途开仓挂单)\n"
        + (
            f"- 组合风险总预算: {rc.PORTFOLIO_RISK_BUDGET_USDT:.2f} USDT (执行层按总名义敞口强制)\n"
            if rc.PORTFOLIO_RISK_BUDGET_USDT > 0 else
            "- 组合风险总预算: 未配置额外的 USDT 总名义敞口上限，仍执行下方的组合在途止损风险预算。\n"
        )
        + (
            f"- 同向敞口上限: {rc.MAX_TOTAL_EXPOSURE_USDT:.2f} USDT (同一标同方向合计名义额，含本单；超出执行层拒开)\n"
            if rc.MAX_TOTAL_EXPOSURE_USDT > 0 else
            "- 同向敞口上限: 未设上限 (0=不限制；仍受单标的/同向/并发上限约束)\n"
        )
        + f"- 单笔杠杆区间: {rc.MIN_LEVERAGE:g}x ~ {rc.MAX_LEVERAGE:g}x。加仓最多 {rc.MAX_SCALE_IN_COUNT} 次，底仓须已保本。\n"
        "- 方向、策略形态、置信度、盈亏比和退出时机由模型自主评估。止损只可收紧。\n"
        + f"- 止损后同标的冷静期: {rc.STOP_COOLDOWN_MINUTES} 分钟 · 反手防洗盘冷静期: {int(param('ASTRA_WHIPSAW_REVERSE_COOLDOWN_MINUTES') or 0)} 分钟\n"
        + f"- 组合在途风险预算上限: Σ open_risk_R <= {rc.MAX_PORTFOLIO_OPEN_RISK_R:g}R (含在途开仓订单，已保本/锁利仓位计 0R)\n"
        + f"- 组合相关性联合在险风险上限: sqrt(r^T Σ r) <= {rc.MAX_CORRELATED_RISK_R:g}R (防高相关标的同向集中踩踏)\n"
        + f"- 不利资金费率硬上限: 单期绝对值 > {param('ASTRA_MAX_ADVERSE_FUNDING_PCT'):.3%}/8h 自动拒开逆费率方向新单（含模拟盘畸形费率）。\n"
        f"限价穿价上限 {param('ASTRA_MAX_PRICE_CROSS_PCT'):.2%}、偏离上限 {param('ASTRA_MAX_PRICE_FAR_PCT'):.2%}。"
        f"执行盘口偏离上限 {param('ASTRA_MAX_VENUE_PRICE_DRIFT_PCT'):.2%}、点差上限 {param('ASTRA_MAX_VENUE_SPREAD_PCT'):.2%}（盘口两项 0 为关闭）。\n"
    )
    # Preserve operator preferences as context, without making them admission gates.
    reference = (
        f"目标盈亏比 R:R {rc.MIN_RISK_REWARD_RATIO:g}~{rc.MAX_RISK_REWARD_RATIO:g}, "
        f"置信度标定带 {rc.MIN_ENTRY_CONFIDENCE:g}%, 加仓 {rc.MIN_SCALE_IN_CONFIDENCE:g}%, "
        f"分批止盈 {rc.SCALE_OUT_TRIGGER_ATR:g}x ATR / {rc.SCALE_OUT_RATIO:.0%}, "
        f"持仓 {rc.TIME_STOP_HOURS:g}h, 衰减 {param('ASTRA_TIME_DECAY_STOP_R'):g}R, "
        f"主动退出 {param('ASTRA_AI_CLOSE_MIN_HOLD_MINUTES'):g}min / "
        f"{param('ASTRA_AI_CLOSE_MIN_PROFIT_R'):g}R / {param('ASTRA_AI_CLOSE_EMERGENCY_CONFIDENCE'):g}%"
    )
    text += f"- 用户偏好，仅供参考，不自动执行或拒单：{reference}。\n"
    text += (f"- 止盈调整至少 {param('ASTRA_TP_AMEND_MIN_STEP_ATR'):g}×ATR，"
             f"收紧止盈目标{'开启' if param('ASTRA_TP_ALLOW_ADVERSE') else '关闭'}。\n")
    if _eq < 200:
        text += "\n- 小资金账户提示：请核对交易所最小下单量与可用保证金。"
    try:
        from scripts.prompt_library import active_ai_locale as _active_ai_locale
        _is_en_ai = (_active_ai_locale() == "en-US")
    except Exception:
        _ai_loc_raw = env_str("ASTRA_AI_LOCALE").strip().lower()
        _is_en_ai = not _ai_loc_raw.startswith("zh")
    if _is_en_ai:
        _cap_1r = float(getattr(rc, "MAX_RISK_PER_TRADE_USDT", 0.0) or 0.0)
        _eff_risk_fn = getattr(rc, "effective_risk_per_trade", None)
        _raw_1r = round(_eq * rc.RISK_PER_TRADE_EQUITY_RATIO, 2)
        if callable(_eff_risk_fn):
            _risk_1r_usdt = round(float(_eff_risk_fn(0.0, _eq)), 2)
        else:
            _risk_1r_usdt = round(min(_raw_1r, _cap_1r), 2) if _cap_1r > 0 else _raw_1r
        _risk_1r_en = (
            f"min({_cap_1r:g} hard cap, {rc.RISK_PER_TRADE_EQUITY_RATIO:.1%} equity)"
            if _cap_1r > 0 else f"{rc.RISK_PER_TRADE_EQUITY_RATIO:.1%} equity (unbounded proportional)"
        )
        _asset_cap_en = (
            f"min({rc.MAX_SINGLE_ASSET_MARGIN:g} hard cap, {rc.SINGLE_ASSET_EQUITY_RATIO:.0%} equity)"
            if rc.MAX_SINGLE_ASSET_MARGIN and rc.MAX_SINGLE_ASSET_MARGIN > 0
            else f"{rc.SINGLE_ASSET_EQUITY_RATIO:.0%} equity (unbounded proportional)"
        )
        _daily_en = (
            f"min({rc.MAX_DAILY_LOSS_USDT:g} hard cap, {rc.DAILY_LOSS_EQUITY_RATIO:.0%} equity)"
            if _daily_stop < round(max(_eq * rc.DAILY_LOSS_EQUITY_RATIO, 1.0), 2)
            else f"{rc.DAILY_LOSS_EQUITY_RATIO:.0%} equity"
        )
        _portfolio_budget_en = (
            f"- Portfolio Risk Budget: {rc.PORTFOLIO_RISK_BUDGET_USDT:.2f} USDT (enforced on total notional exposure)\n"
            if rc.PORTFOLIO_RISK_BUDGET_USDT > 0 else
            "- Portfolio Risk Budget: UNBOUNDED (0=no extra USDT notional cap; open_risk_R budget still applies)\n"
        )
        _exposure_cap_en = (
            f"- Same-Direction Exposure Cap: {rc.MAX_TOTAL_EXPOSURE_USDT:.2f} USDT (per-symbol same-side notional incl. order; hard reject)\n"
            if rc.MAX_TOTAL_EXPOSURE_USDT > 0 else
            "- Same-Direction Exposure Cap: UNBOUNDED (0=no cap; subject to asset/side/concurrent caps)\n"
        )
        _en_text = (
            f"[Current Cycle Risk Budget | Derived dynamically from available equity {_eq:.2f} USDT; never assume fixed dollar limits]:\n"
            f"- Standard Single-Order Margin: {_m_lo} ~ {_m_hi} USDT ({_lo_ratio:.0%}~{_regular_hi_ratio:.0%} equity)\n"
            f"- High-Conviction Margin Cap: {round(_m_strong_cap, 2)} USDT\n"
            f"- Single-Asset Cumulative Margin Cap: {_asset_cap} USDT ({_asset_cap_en}, execution-clamped)\n"
            f"- Max Loss per Trade: {_risk_1r_usdt} USDT / 1.0R ({_risk_1r_en}; initial leg <= {rc.max_initial_entry_risk_r():g}R)\n"
            f"- Daily Loss Circuit Breaker: -{_daily_stop} USDT ({_daily_en}, execution-clamped)\n"
            f"- Max Positions: {same_side_slots} same-side / {total_slots} concurrent (including pending open orders)\n"
            + _portfolio_budget_en
            + _exposure_cap_en
            + f"- Leverage Range: {rc.MIN_LEVERAGE:g}x ~ {rc.MAX_LEVERAGE:g}x (execution-clamped)\n"
            f"- Scale-ins: maximum {rc.MAX_SCALE_IN_COUNT}, protected principal required.\n"
            "- Decide direction, trade quality and exits independently. Only tighten existing stops.\n"
            + f"- Cooldowns: post-stop {rc.STOP_COOLDOWN_MINUTES}m · reverse-whipsaw {int(param('ASTRA_WHIPSAW_REVERSE_COOLDOWN_MINUTES') or 0)}m\n"
            f"- Portfolio Risk Limits: sum open_risk_R <= {rc.MAX_PORTFOLIO_OPEN_RISK_R:g}R | correlated sqrt(r^T Sigma r) <= {rc.MAX_CORRELATED_RISK_R:g}R\n"
            f"- Adverse Funding Hard Gate: {param('ASTRA_MAX_ADVERSE_FUNDING_PCT'):.3%}/8h\n"
        )
        return _en_text
    return text
