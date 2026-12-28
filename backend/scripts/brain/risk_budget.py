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
    from scripts.trader.confidence_sizing import confidence_tier_plan, describe_tier

    param = rc.trading_parameter
    tiers = confidence_tier_plan()
    total_slots, same_side_slots = rc.effective_max_positions(len(TARGET_INSTRUMENTS))
    chandelier_enabled = (strategy["exit_policy"] == "chandelier" if strategy
                          else param("ASTRA_CHANDELIER_4H_EXIT"))
    macro_gate = "- 大盘逆势过滤已关闭。\n"
    if rc.macro_counter_filter_enabled():
        macro_gate = (
            f"- 逆 BTC/ETH 大盘 4H 的山寨币入场: 置信度 >= {rc.COUNTER_4H_MIN_CONFIDENCE:g}%"
            f"，风险缩放 {rc.COUNTER_4H_RISK_SCALE:g}x。"
            "顺标的自身 4H 趋势的首次开仓"
            f"可按 {rc.macro_counter_min_confidence():g}% 门槛评估，仍使用上述风险缩放。\n"
        )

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
    min_stop_atr = rc.minimum_stop_loss_atr_multiplier()
    stop_floor = (
        f"- 初始止损硬下限: 入场价与止损的距离 ≥ {min_stop_atr:g} × max(标的 ATR, 1H ATR, 入场价 × 波动分层地板)。"
        f"地板比例为 {', '.join(f'{tier}={ratio:.1%}' for tier, ratio in rc.ATR_FLOOR_RATIOS.items())}，"
        f"缺省 {rc.effective_atr_floor_ratio():.1%}。"
        "止损放在交易结构失效位之外。若到最近合理止盈位的盈亏比仍不足，输出 WAIT。\n"
        if min_stop_atr > 0 else ""
    )
    if tiers and min_stop_atr > 0:
        stop_floor = (f"- 分档止损硬下限: 入场价与结构止损距离 ≥ {min_stop_atr:g} × max(真实 1H ATR, 入场价 × 0.3%)。"
                      "到最近合理目标的扣费后空间不足时输出 WAIT。\n")
    _conf_lo = float(rc.MIN_ENTRY_CONFIDENCE or 0.0)
    if tiers and len(tiers) >= 3:
        _mid_th = float(tiers[1]["confidence_range"][0])
        _high_th = float(tiers[2]["confidence_range"][0])
        _conf_hi = min(92.0, max(_high_th + 10.0, _conf_lo + 25.0))
        _conf_band_zh = (
            f"- 置信度标定带: {_conf_lo:.0f}% ~ {_conf_hi:.0f}% "
            f"(试探 {_conf_lo:g}~{_mid_th:g}% / 常规 {_mid_th:g}~{_high_th:g}% / 主攻 ≥{_high_th:g}%；"
            f"请按信号共振强度客观拉开分差，下沿 {_conf_lo:g}% 为物理硬门禁)\n"
        )
        _conf_band_en = (
            f"calibration band {_conf_lo:.0f}%~{_conf_hi:.0f}%; "
            f"probe {_conf_lo:g}~{_mid_th:g}% / standard {_mid_th:g}~{_high_th:g}% / high >={_high_th:g}%; "
            f"score objectively by confluence"
        )
    else:
        _conf_hi = min(95.0, _conf_lo + 15.0)
        _conf_band_zh = (
            f"- 置信度标定带: {_conf_lo:.0f}% ~ {_conf_hi:.0f}% "
            f"(下沿=执行层新开仓门禁 {rc.MIN_ENTRY_CONFIDENCE:.0f}%，低于下沿必被物理拦截)\n"
        )
        _conf_band_en = f"calibration band {_conf_lo:.0f}%~{_conf_hi:.0f}%"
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
        + f"- 最长持仓时间: {rc.TIME_STOP_HOURS:g} 小时 (以无进展为条件，当前有利位移不超过 {rc.TIME_STOP_ATR_BAND:g}×真实 ATR 时触发，包含亏损仓)\n"
        f"- 单笔杠杆区间: {rc.MIN_LEVERAGE:g}x ~ {rc.MAX_LEVERAGE:g}x (在区间内按信号强度自主裁决；区间外执行层自动钳制)\n"
        f"- 盈亏比 R:R 硬底线: {rc.MIN_RISK_REWARD_RATIO:.1f} (低于此值的报价执行层物理拒绝；高置信度高期望满足 ≥1.2 绝对底线可弹性放行)\n"
        f"- 目标盈亏比 R:R: {max(1.5, float(rc.MIN_RISK_REWARD_RATIO or 0.0)):.1f} ~ {rc.MAX_RISK_REWARD_RATIO:.1f} "
        f"(上限 {rc.MAX_RISK_REWARD_RATIO:.1f}；低于硬底线一律被拒，超出上限执行层自动平滑收窄钳制，防止止盈过远)\n"
        f"- 单笔止盈止损宽度: 基准止损 {rc.STOP_LOSS_ATR_MULT:g}x 1H ATR，最大止盈宽度 ≤ {rc.MAX_TAKE_PROFIT_ATR:g}x 1H ATR (超出上限执行层自动平滑收窄至合理波段)\n"
        + stop_floor
        + _conf_band_zh
        + f"- 新开仓最低置信度门禁: {rc.MIN_ENTRY_CONFIDENCE:g}% (低于此值禁止新开仓)\n"
        + (
            "- 金字塔加仓: 已禁用 (最大加仓次数 0，在途持仓仅可 HOLD/UPDATE_SL/CLOSE_MARKET)\n"
            if rc.MAX_SCALE_IN_COUNT <= 0 else
            f"- 金字塔加仓门禁: 最多 {rc.MAX_SCALE_IN_COUNT} 次 · 底仓浮盈 ≥ {rc.MIN_SCALE_IN_PROFIT_RATIO:.1%} 且已保本 · 置信度 ≥ {rc.MIN_SCALE_IN_CONFIDENCE:g}%\n"
        )
        + (
            f"- 分批止盈机制: 【已启用】(底仓浮盈达到 {rc.SCALE_OUT_TRIGGER_ATR:g}x ATR 时，执行层自动市价平仓 {rc.SCALE_OUT_RATIO:.0%} 锁定现金利润并提损保本；模型可让剩余仓位充分奔跑博取大波段)\n"
            if rc.SCALE_OUT_ENABLED and not chandelier_enabled else
            "- 分批止盈机制: 【已禁用】(全仓奔跑至目标止盈位或触发动态追踪止损)\n"
        )
        + f"- 止损后同标的冷静期: {rc.STOP_COOLDOWN_MINUTES} 分钟 · 反手防洗盘冷静期: {int(param('ASTRA_WHIPSAW_REVERSE_COOLDOWN_MINUTES') or 0)} 分钟\n"
        + f"- 组合在途风险预算上限: Σ open_risk_R <= {rc.MAX_PORTFOLIO_OPEN_RISK_R:g}R (含在途开仓订单，已保本/锁利仓位计 0R)\n"
        + f"- 组合相关性联合在险风险上限: sqrt(r^T Σ r) <= {rc.MAX_CORRELATED_RISK_R:g}R (防高相关标的同向集中踩踏)\n"
        + f"- 逆标的自身 4H 趋势: 置信度 >= {rc.COUNTER_4H_MIN_CONFIDENCE:g}% 且风险缩放 {rc.COUNTER_4H_RISK_SCALE:g}x\n"
        + macro_gate
        + f"- AI 主动平仓冷却 {param('ASTRA_AI_CLOSE_MIN_HOLD_MINUTES'):g} 分钟，AI 主动止盈最低浮盈 {param('ASTRA_AI_CLOSE_MIN_PROFIT_R'):g}R，紧急豁免门槛 {param('ASTRA_AI_CLOSE_EMERGENCY_CONFIDENCE'):g}%。\n"
        f"- 不利资金费率硬上限: 单期绝对值 > {param('ASTRA_MAX_ADVERSE_FUNDING_PCT'):.3%}/8h 自动拒开逆费率方向新单（含模拟盘畸形费率）。\n"
        f"- 智能委托看距市价 {param('ASTRA_SMART_MARKET_DIST_PCT'):.2%} 和高置信度 {param('ASTRA_SMART_MARKET_CONFIDENCE'):g}%。"
        f"限价穿价上限 {param('ASTRA_MAX_PRICE_CROSS_PCT'):.2%}、偏离上限 {param('ASTRA_MAX_PRICE_FAR_PCT'):.2%}。"
        f"执行盘口偏离上限 {param('ASTRA_MAX_VENUE_PRICE_DRIFT_PCT'):.2%}、点差上限 {param('ASTRA_MAX_VENUE_SPREAD_PCT'):.2%}（盘口两项 0 为关闭）。\n"
        f"- 止盈调整至少 {param('ASTRA_TP_AMEND_MIN_STEP_ATR'):g}×ATR，"
        f"收紧止盈目标{'开启' if param('ASTRA_TP_ALLOW_ADVERSE') else '关闭'}，"
        f"交易所双腿保护{'开启' if param('ASTRA_SCALE_OUT_LEGS_ENABLED') else '关闭'}。\n"
        + f"- 限价挂单生命周期: TTL {rc.LIMIT_ORDER_TTL_MINUTES} 分钟 / 偏离现价 > {rc.LIMIT_ORDER_DRIFT_ATR:g}x ATR 自动撤单\n"
        + f"- 纯 4H 吊灯追踪退出: {'已开启 (全仓 4H ATR 吊灯追踪，禁用提前分批，仍执行已配置的无进展退出)' if chandelier_enabled else '未开启 (沿用 1H 阶梯棘轮)'}"
    )
    if tiers:
        text += "\n- 置信度分档由执行层计算，最高档仍受组合余量、结构、成本及标的杠杆上限约束。"
        text += "".join(f"\n  - {describe_tier(row)}" for row in tiers)
    else:
        text += "\n- 置信度分档关闭，常规档门槛、主攻档门槛及试探档风险上限停用。"
    if rc.TIME_STOP_HOURS > 0 and param("ASTRA_TIME_DECAY_STOP_R") > 0:
        text += (f"\n- 持仓半程无推进时，已配置的保护线为 -{param('ASTRA_TIME_DECAY_STOP_R'):g}R，"
                 "执行层仅在止损仍位于价格安全侧时单向收紧。")
    else:
        text += "\n- 半程无进展保护关闭。"
    text += ("\n- 持仓复评关注 position_stagnation、adverse_reversal_warning 和 profit_giveback_warning；"
             "确认滞涨或结构失效后，可在满足持仓指令置信度与云端保护校验时减仓、收紧止损或退出。")
    if _eq < 200.0:
        text += (
            "\n- ⚠️ 小资金账户提示: 可用余额偏小，按百分比推导的保证金可能低于部分永续合约的交易所最小下单名义价值"
            "（如高单价币种 BTC 一张合约的名义价值就可能超过账户余额）。"
            "优先选择最小名义价值与账户风险预算匹配的标的，允许保留空余仓位；"
            "绝不允许通过压缩止损距离或降低盈亏比来迁就资金规模。"
            f"若某标的在当前余额下无法同时满足最小下单量、止损呼吸空间与 R:R≥{rc.MIN_RISK_REWARD_RATIO:.1f}，该标的必须输出 WAIT 并说明资金不匹配。"
        )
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
        _macro_gate_en = (
            f"- Macro Counter-Trend Filter: alt entries against BTC/ETH 4H require confidence >= {rc.COUNTER_4H_MIN_CONFIDENCE:g}% "
            f"(first aligned own-4H leg >= {rc.macro_counter_min_confidence():g}%) & risk scale {rc.COUNTER_4H_RISK_SCALE:g}x\n"
            if rc.macro_counter_filter_enabled() else
            "- Macro Counter-Trend Filter: DISABLED\n"
        )
        _pyramid_en = (
            "- Scale-In Pyramiding: DISABLED (max scale-ins 0; open positions allow HOLD/UPDATE_SL/CLOSE_MARKET only)\n"
            if rc.MAX_SCALE_IN_COUNT <= 0 else
            f"- Scale-In Pyramiding: max {rc.MAX_SCALE_IN_COUNT}x · base PnL >= {rc.MIN_SCALE_IN_PROFIT_RATIO:.1%} & at breakeven · confidence >= {rc.MIN_SCALE_IN_CONFIDENCE:g}%\n"
        )
        _scale_en = (
            f"- Scale-Out Partial TP: ENABLED (at +{rc.SCALE_OUT_TRIGGER_ATR:g}x ATR, realize {rc.SCALE_OUT_RATIO:.0%} and move SL to breakeven)\n"
            if rc.SCALE_OUT_ENABLED and not chandelier_enabled else
            "- Scale-Out Partial TP: DISABLED (trail full size via OCO / ratchet)\n"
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
            + f"- Time Stop Horizon: {rc.TIME_STOP_HOURS:g} hours (triggers when favorable excursion <= {rc.TIME_STOP_ATR_BAND:g}x ATR)\n"
            f"- Leverage Range: {rc.MIN_LEVERAGE:g}x ~ {rc.MAX_LEVERAGE:g}x (execution-clamped)\n"
            f"- Minimum R:R Floor: {rc.MIN_RISK_REWARD_RATIO:.1f} (target {max(1.5, float(rc.MIN_RISK_REWARD_RATIO or 0.0)):.1f} ~ {rc.MAX_RISK_REWARD_RATIO:.1f})\n"
            f"- SL / TP Width Baseline: SL {rc.STOP_LOSS_ATR_MULT:g}x 1H ATR (floor >= {min_stop_atr:g}x ATR), max TP <= {rc.MAX_TAKE_PROFIT_ATR:g}x 1H ATR\n"
            f"- Minimum Entry Confidence Gate: {rc.MIN_ENTRY_CONFIDENCE:g}% ({_conf_band_en})\n"
            + _pyramid_en
            + _scale_en
            + f"- Cooldowns: post-stop {rc.STOP_COOLDOWN_MINUTES}m · reverse-whipsaw {int(param('ASTRA_WHIPSAW_REVERSE_COOLDOWN_MINUTES') or 0)}m\n"
            f"- Portfolio Risk Limits: sum open_risk_R <= {rc.MAX_PORTFOLIO_OPEN_RISK_R:g}R | correlated sqrt(r^T Sigma r) <= {rc.MAX_CORRELATED_RISK_R:g}R\n"
            f"- Counter-4H Rule: confidence >= {rc.COUNTER_4H_MIN_CONFIDENCE:g}% & scale {rc.COUNTER_4H_RISK_SCALE:g}x\n"
            + _macro_gate_en
            + f"- AI Active Close Gates: cooldown {param('ASTRA_AI_CLOSE_MIN_HOLD_MINUTES'):g}m · min profit {param('ASTRA_AI_CLOSE_MIN_PROFIT_R'):g}R · emergency bypass >= {param('ASTRA_AI_CLOSE_EMERGENCY_CONFIDENCE'):g}%\n"
            f"- Adverse Funding Hard Gate: |funding| > {param('ASTRA_MAX_ADVERSE_FUNDING_PCT'):.3%}/8h blocks counter-funding entries\n"
            f"- Limit TTL: {rc.LIMIT_ORDER_TTL_MINUTES}m / drift > {rc.LIMIT_ORDER_DRIFT_ATR:g}x ATR\n"
            f"- 4H Chandelier Exit: {'ENABLED' if chandelier_enabled else 'DISABLED (1H ratchet)'}"
        )
        if tiers:
            _en_text += "\n- Confidence Tiers: " + " | ".join(
                f"{row.get('tier', 'tier')}: {row['confidence_range'][0]:g}-{row['confidence_range'][1]:g}%"
                f" ({row.get('execution_bias', '')}, {row.get('risk_scale_r', 0):g}R)"
                for row in tiers
            )
        if _eq < 200.0:
            _en_text += (
                "\n- Small-Account Notice: available balance is small vs some min contract notionals; "
                f"pick instruments fitting R:R >= {rc.MIN_RISK_REWARD_RATIO:.1f} cleanly or output WAIT without shrinking stops."
            )
        return _en_text
    return text
