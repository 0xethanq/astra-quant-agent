"""复合 alpha 打分与信号建议 —— OKX 7 梯队量化因子版（2026-10 重构）。

## 这一版换掉了什么（以及为什么）

旧版是 8 项加权（`ADX / 主力资金 / RSI+KDJ / OBV+CMF / 盘口 / 微积分 / 定积分 / 概率论`），
其中后三项把"离散 K 线当连续质点"的导数与积分当方向证据。实盘复盘认定：
**它们噪音大、滞后、无可交易含义**，且会让模型对着 v/a/E/P 这些数字编故事。

本版把方向证据换成 `okx_factor_library.md` 的 7 梯队真实量化因子，
每项都有明确的经济学含义与可复现的触发门槛：

| # | 项 | 来源梯队 | 区间 | 触发（简） |
|---|---|---|---|---|
| 1 | 趋势结构 | 盘面 | ±15 | `adx>=22` 且 `rsi>=50` → `+15`（反向 `-15`）；低 ADX 写 `CHOP_RANGE` |
| 2 | 动量与背离 | T4 | ±25 | 柱+加速度同向 `±15`；MACD/RSI 顶底背离 `±10/±5`；RSI 区间修正 `±6` |
| 3 | 衍生品杠杆 | T0 | ±20 | OI 四象限 `±12/±6`；费率拥挤反向 `±10`；清算偏向 `±4` |
| 4 | 订单流意图 | T0.5 | ±15 | 1H CVD 方向 `±6`；Taker 买卖比 `±5`；CVD 量价背离 `±6` |
| 5 | 筹码中枢 | T3 | ±12 | VWAP 极值带 `±12`、价值区 `±6` |
| 6 | 盘口失衡 | T1 | ±10 | OBI `>=20%` → `±10`、`>=8%` → `±5` |

**注意**：`macd_hist` 只出现在第 2 项 —— 第 1 项刻意**只**看 ADX/RSI 结构，
避免同一个 MACD 柱在两处重复计分（会把动量项人为放大一倍）。

**阻尼（乘，不是减）**：1H ATR% ≥ 4.0（波动冲击）或点差 > 15bps（流动性恶化）
⇒ `*= 0.8`；两者同时命中连乘。

**方向性闸门（不是阻尼）**：`funding_crowding` 为极端时，
**只封禁拥挤方向的新单**（`EXTREME_LONG_CROWDED` → 封 `BUY_LONG`；
`EXTREME_SHORT_CROWDED` → 封 `SELL_SHORT`），
**反方向的"反拥挤"单照常放行** —— 把两个方向一起封死，恰好会封掉最该做的
那笔轧空/踩踏反转交易。

## 三条必须守住的语义

1. **缺失 ≠ 中性**：任何一项的输入字段缺失时，该项**跳过计分**（`continue`），
   绝不当 0 分计入 —— 给"没有数据"投中性票会稀释其他项的真实强度。
   `smart_money_derivatives.available=False` 时的资金流字段同理跳过。
2. **对称**：每个门槛都有严格对称的多空分支，不做"偏袒多头"的隐性倾斜。
3. **零注入面**：本模块只读入参 `factors`，不 import 任何取数模块
   （由 `tests/audit/test_directory_docs_current.py::test_factors_scoring_is_dependency_free` 钉住）。
"""

from __future__ import annotations

from typing import Any, Dict

__all__ = [
    "score_composite_alpha", "ADX_TREND_THRESHOLD", "ADX_SIGNAL_THRESHOLD",
    "SCORE_SIGNAL_THRESHOLD", "TREND_ITEM_CAP", "MOMENTUM_ITEM_CAP",
    "DERIVATIVES_ITEM_CAP", "ORDERFLOW_ITEM_CAP", "VALUE_AREA_ITEM_CAP",
    "DEPTH_ITEM_CAP", "TAKER_RATIO_HIGH", "TAKER_RATIO_LOW", "OBI_STRONG_PCT",
    "OBI_MILD_PCT", "ATR_SHOCK_PCT", "SPREAD_WIDE_BPS", "SHOCK_DAMPEN",
    "CROWDED_DIRECTION_BLOCK",
]

#: 第 1 项趋势过滤门槛（写 `trend_regime`）
ADX_TREND_THRESHOLD = 22.0
#: 信号建议的 ADX 门槛 —— **与上者不同**（20 vs 22），不要合并
ADX_SIGNAL_THRESHOLD = 20.0
#: 信号建议的 |score| 门槛
SCORE_SIGNAL_THRESHOLD = 45.0

#: 各分项区间上限（注释里的区间必须与实际累加对得上）
TREND_ITEM_CAP = 15.0
MOMENTUM_ITEM_CAP = 25.0
DERIVATIVES_ITEM_CAP = 20.0
ORDERFLOW_ITEM_CAP = 15.0
VALUE_AREA_ITEM_CAP = 12.0
DEPTH_ITEM_CAP = 10.0

#: Taker 买卖比强/弱门槛
TAKER_RATIO_HIGH = 1.15
TAKER_RATIO_LOW = 0.87
#: OBI 强/中门槛（%）
OBI_STRONG_PCT = 20.0
OBI_MILD_PCT = 8.0
#: 1H ATR% 达到该值视为波动冲击（阻尼）
ATR_SHOCK_PCT = 4.0
#: 点差超过该 bps 视为流动性恶化（阻尼）
SPREAD_WIDE_BPS = 15.0
#: 波动冲击 / 流动性恶化时的阻尼系数
SHOCK_DAMPEN = 0.8
#: 费率极端拥挤 ⇒ **只封禁拥挤方向**的新单（反拥挤单照常放行）
CROWDED_DIRECTION_BLOCK = {
    "EXTREME_LONG_CROWDED": "BUY_LONG",
    "EXTREME_SHORT_CROWDED": "SELL_SHORT",
}

_MISSING = object()


def _pick(block: Any, key: str, default: Any = _MISSING) -> Any:
    """从因子块里取数；块不存在或键不存在 ⇒ `_MISSING`（调用方跳过该项）。"""
    if not isinstance(block, dict) or key not in block:
        return default
    value = block.get(key)
    if value is None or value == "" or value == "--":
        return default
    return value


def _num(value: Any, default: float = 0.0) -> float:
    """宽松数值化：不可转 / 非有限 / 占位符 ⇒ `default`。"""
    if value is _MISSING or value is None:
        return default
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    return f if f == f and abs(f) != float("inf") else default


def _cap(value: float, limit: float) -> float:
    return max(-limit, min(limit, value))


def score_composite_alpha(factors: Dict[str, Any]) -> float:
    """就地写入 `trend_regime` / `composite_alpha_score` / `signal_recommendation`。

    返回最终分数（**阻尼之后**的值，即写入的那个数）。
    """
    score = 0.0

    tm = factors.get("trend_momentum") if isinstance(factors.get("trend_momentum"), dict) else {}
    vc = factors.get("volatility_channel") if isinstance(factors.get("volatility_channel"), dict) else {}
    mf = factors.get("volume_money_flow") if isinstance(factors.get("volume_money_flow"), dict) else {}
    ms = factors.get("microstructure") if isinstance(factors.get("microstructure"), dict) else {}
    sm = factors.get("smart_money_derivatives") if isinstance(factors.get("smart_money_derivatives"), dict) else {}
    vp = factors.get("volume_profile") if isinstance(factors.get("volume_profile"), dict) else {}
    rs = factors.get("relative_strength") if isinstance(factors.get("relative_strength"), dict) else {}

    adx_raw = _pick(tm, "adx_1h")
    adx = _num(adx_raw)
    # ★ 2026-10「不许假数据」：RSI 缺失时**不许**用 50.0 兜底 ——
    #   50.0 会让下面趋势项凭空加分（趋势分本来就是在判方向，
    #   拿"中性=50"当方向证据是编造）。缺失 ⇒ 本项不计分。
    rsi_14_raw = _pick(tm, "rsi_14")
    rsi_1h_raw = _pick(tm, "rsi_1h")
    _rsi_1h_is_default = (
        rsi_1h_raw is not _MISSING
        and _num(rsi_1h_raw) == 50.0
        and str(tm.get("rsi_zone") or "NEUTRAL") in ("NEUTRAL", "INSUFFICIENT_DATA")
        and str(tm.get("rsi_divergence") or "NONE") in ("NONE", "INSUFFICIENT_DATA")
        and str(tm.get("macd_momentum_state") or "NEUTRAL") in ("NEUTRAL", "INSUFFICIENT_DATA")
    )
    if rsi_1h_raw is not _MISSING and not _rsi_1h_is_default:
        rsi = rsi_1h_raw
    elif rsi_14_raw is not _MISSING:
        rsi = rsi_14_raw
    else:
        rsi = _MISSING

    # ---------------------------------------------------------------------
    # 1. 趋势结构 (盘面 + 4H 宏观顺势防追高杀跌) —— ±15
    #    2026-12 多周期实证校准（250天 4H + 60天 1H 回测）：
    #    - 存在 `macro_4h_regime`（慢速 4H EMA21/EMA55）时以大势方向为基底，
    #      但当 1H RSI 进入超买(>64)/超卖(<36)时线性衰减至 0，严禁极端追单；
    #    - 无 4H 宏观键时沿用 ADX + RSI 连续斜坡（50±8 饱和至 ±15），且在
    #      RSI > 68 / < 32 时衰减（反追单），保持严格对称与"缺失 ≠ 中性"。
    # ---------------------------------------------------------------------
    score_trend = 0.0
    macro_4h_raw = _pick(tm, "macro_4h_regime")
    macro_4h = str(macro_4h_raw).upper() if macro_4h_raw is not _MISSING else ""
    rsi_val = _num(rsi) if (rsi is not _MISSING and rsi is not None) else None

    if adx_raw is _MISSING:
        tm["trend_regime"] = "INSUFFICIENT_DATA"
    elif adx >= ADX_TREND_THRESHOLD:
        tm["trend_regime"] = "STRONG_TREND"
    else:
        tm["trend_regime"] = "CHOP_RANGE"

    if macro_4h == "BULL":
        if rsi_val is None or rsi_val <= 64.0:
            score_trend += TREND_ITEM_CAP
        elif rsi_val < 70.0:
            score_trend += TREND_ITEM_CAP * ((70.0 - rsi_val) / 6.0)
    elif macro_4h == "BEAR":
        if rsi_val is None or rsi_val >= 36.0:
            score_trend -= TREND_ITEM_CAP
        elif rsi_val > 30.0:
            score_trend -= TREND_ITEM_CAP * ((rsi_val - 30.0) / 6.0)
    elif macro_4h == "RANGE":
        score_trend = 0.0
    elif adx_raw is not _MISSING and adx >= ADX_TREND_THRESHOLD and rsi_val is not None:
        rsi_slope = max(-1.0, min(1.0, (rsi_val - 50.0) / 8.0))
        taper = 1.0
        if rsi_val > 68.0:
            taper = max(0.0, (76.0 - rsi_val) / 8.0)
        elif rsi_val < 32.0:
            taper = max(0.0, (rsi_val - 24.0) / 8.0)
        score_trend += TREND_ITEM_CAP * rsi_slope * taper
    score += _cap(score_trend, TREND_ITEM_CAP)

    # ---------------------------------------------------------------------
    # 2. 动量、背离与顺大势回调时机 (T4) —— ±25
    #    - 震荡市（CHOP_RANGE）对滞后 MACD 追单降权 50%（±7.5），
    #      超买(>68)禁追多、超卖(<32)禁追空时 MACD 追单归零；
    #    - 提高 `rsi_zone` 回调/反弹回归与禁追修正权重至 ±10。
    # ---------------------------------------------------------------------
    score_mom = 0.0
    hist_v = _pick(tm, "macd_hist")
    accel_v = _pick(tm, "macd_accel")
    if hist_v is not _MISSING and accel_v is not _MISSING:
        h = _num(hist_v)
        a = _num(accel_v)
        in_chop = (adx_raw is not _MISSING and adx < ADX_TREND_THRESHOLD)
        macd_weight = 7.5 if in_chop else 15.0
        if h > 0 and a > 0 and (rsi_val is None or rsi_val <= 68.0):
            score_mom += macd_weight
        elif h < 0 and a < 0 and (rsi_val is None or rsi_val >= 32.0):
            score_mom -= macd_weight
    mdiv = _pick(tm, "macd_divergence")
    if mdiv is not _MISSING:
        if str(mdiv) == "BULLISH":
            score_mom += 10.0
        elif str(mdiv) == "BEARISH":
            score_mom -= 10.0
    rdiv = _pick(tm, "rsi_divergence")
    if rdiv is not _MISSING:
        if str(rdiv) == "BULLISH":
            score_mom += 5.0
        elif str(rdiv) == "BEARISH":
            score_mom -= 5.0
    zone = _pick(tm, "rsi_zone")
    zone_s = str(zone) if zone is not _MISSING else ""
    if zone is not _MISSING:
        if zone_s in ("BULL_PULLBACK_BUY", "RANGE_OVERSOLD"):
            score_mom += 10.0
        elif zone_s in ("BEAR_RALLY_SELL", "RANGE_OVERBOUGHT"):
            score_mom -= 10.0
        elif zone_s == "BULL_PULLBACK_LIMIT_ZONE":
            score_mom -= 3.0           # 轻度提示勿市价追高，但保留顺势回踩限价埋伏空间
        elif zone_s == "BEAR_PULLBACK_LIMIT_ZONE":
            score_mom += 3.0           # 轻度提示勿市价地板追空，但保留顺势反抽限价埋伏空间
        elif zone_s == "OVERBOUGHT_NO_CHASE":
            score_mom -= 10.0          # 极端超买禁追：强抑制追多
        elif zone_s == "OVERSOLD_NO_CHASE":
            score_mom += 10.0          # 极端超卖禁追空：强抑制追空
    score += _cap(score_mom, MOMENTUM_ITEM_CAP)

    # ---------------------------------------------------------------------
    # 3. 衍生品杠杆与持仓异动 (T0) —— ±20
    # ---------------------------------------------------------------------
    score_deriv = 0.0
    quadrant = _pick(sm, "oi_price_quadrant")
    if quadrant is not _MISSING:
        q = str(quadrant)
        if q == "LONG_BUILDUP":            # 价涨 + OI 增：主力真开多
            score_deriv += 12.0
        elif q == "SHORT_BUILDUP":         # 价跌 + OI 增：主力真压盘
            score_deriv -= 12.0
        elif q == "SHORT_COVERING":        # 价涨 + OI 减：空头回补的虚涨
            score_deriv -= 6.0
        elif q == "LONG_LIQUIDATION":      # 价跌 + OI 减：多头踩踏出清
            score_deriv += 6.0
    crowding = _pick(sm, "funding_crowding")
    if crowding is not _MISSING:
        c = str(crowding)
        if c == "LONG_CROWDED":
            score_deriv -= 6.0
        elif c == "EXTREME_LONG_CROWDED":
            score_deriv -= 10.0
        elif c == "SHORT_CROWDED":
            score_deriv += 6.0
        elif c == "EXTREME_SHORT_CROWDED":
            score_deriv += 10.0
    liq_bias = _pick(sm, "liquidation_bias")
    if liq_bias is not _MISSING:
        lb = str(liq_bias)
        if lb == "SHORT_SQUEEZE":          # 空头被轧空 ⇒ 短线上行动能
            score_deriv += 4.0
        elif lb == "LONG_CASCADE":         # 多头连环爆仓 ⇒ 短线下行压力
            score_deriv -= 4.0
    elite_div = _pick(sm, "elite_divergence")
    if elite_div is not _MISSING:
        ed = str(elite_div)
        if ed == "SMART_ACCUMULATION":
            score_deriv += 4.0
        elif ed == "RETAIL_TRAP":
            score_deriv -= 4.0
    score += _cap(score_deriv, DERIVATIVES_ITEM_CAP)

    # ---------------------------------------------------------------------
    # 4. 订单流与 CVD 意图 (T0.5) —— ±15
    # ---------------------------------------------------------------------
    score_flow = 0.0
    cvd_vol_r = _pick(mf, "cvd_vol_ratio_1h")
    cvd_1h = _pick(mf, "cvd_1h_usd")
    if cvd_vol_r is not _MISSING:
        # 成交额归一化 CVD 连续得分：|imbalance| >= 0.20 饱和到 ±6 分
        score_flow += _cap(_num(cvd_vol_r) / 0.20 * 6.0, 6.0)
    elif cvd_1h is not _MISSING:
        v = _num(cvd_1h)
        if v > 0:
            score_flow += 6.0
        elif v < 0:
            score_flow -= 6.0
    taker = _pick(mf, "taker_buy_sell_ratio")
    if taker is not _MISSING:
        t = _num(taker, 1.0)
        if t >= TAKER_RATIO_HIGH:
            score_flow += 5.0
        elif t <= TAKER_RATIO_LOW:
            score_flow -= 5.0
    cvd_div = _pick(mf, "cvd_divergence")
    if cvd_div is not _MISSING:
        cd = str(cvd_div)
        if cd == "BULLISH":
            score_flow += 6.0
        elif cd == "BEARISH":
            score_flow -= 6.0
    score += _cap(score_flow, ORDERFLOW_ITEM_CAP)

    # ---------------------------------------------------------------------
    # 5. 筹码中枢与均值回归 (T3) —— ±12（强趋势扩张期弱化逆势 VWAP 惩罚，避免扼杀真突破）
    #    注：regime 由外部 `classify_market_regime` 预先写入 `factors["market_regime"]`，
    #    本模块保持零注入面（不 import 其他因子模块）。
    # ---------------------------------------------------------------------
    regime_4state = str(factors.get("market_regime") or "")
    score_vp = 0.0
    band = _pick(vp, "vwap_extreme_band")
    if band is not _MISSING:
        b = str(band)
        if b == "LOWER_EXTREME":
            score_vp += 12.0
        elif b == "UPPER_EXTREME":
            score_vp -= 12.0
        elif b == "LOWER_VALUE_AREA":
            score_vp += 6.0
        elif b == "UPPER_VALUE_AREA":
            score_vp -= 6.0
        if regime_4state == "TREND_EXPANSION":
            score_vp *= 0.5
    score += _cap(score_vp, VALUE_AREA_ITEM_CAP)

    # ---------------------------------------------------------------------
    # 6. 盘口微观失衡 (T1) —— ±10
    # ---------------------------------------------------------------------
    score_depth = 0.0
    # ⚠️ 只有 `depth_reliable` 为真才认 OBI 这份证据。2026-10 实测：OKX 永续的
    # **触价档**会被单笔可撤挂单支配（买一在 3~574 张间跳变），但**极端失衡本身
    # 可能是真的**（实测全簿 买17.7 vs 卖1786 张 ⇒ −98% 属实）。
    # 故这里不是"砍掉极端值"，而是"不可信就整项按缺失"（不加也不扣）——
    # 与"缺失≠中性"纪律一致：不给方向分，也不谎称盘口是平衡的。
    reliable = _pick(ms, "depth_reliable")
    if reliable is not _MISSING and str(reliable).lower() in ("true", "1"):
        obi = _pick(ms, "obi_robust_pct")
        if obi is _MISSING:
            obi = _pick(ms, "obi_pct")
        if obi is not _MISSING:
            o = _num(obi)
            if o >= OBI_STRONG_PCT:
                score_depth += 10.0
            elif o >= OBI_MILD_PCT:
                score_depth += 5.0
            elif o <= -OBI_STRONG_PCT:
                score_depth -= 10.0
            elif o <= -OBI_MILD_PCT:
                score_depth -= 5.0
    score += _cap(score_depth, DEPTH_ITEM_CAP)

    # ---------------------------------------------------------------------
    # 7. 横截面 24H 残差均值回归与期现基差（存在才计分，缺失不影响旧基线）—— ±8
    #    60天 1H 实证：4H 残差追涨 IC=-0.0669（负向噪音），而 24H 残差反向均值回归
    #    `-residual_ret_24h_pct` 的 +24h IC=+0.2069，故改用 24H 残差反追单计分。
    # ---------------------------------------------------------------------
    score_rs = 0.0
    res_ret_24h = _pick(rs, "residual_ret_24h_pct")
    if res_ret_24h is not _MISSING:
        rr24 = _num(res_ret_24h)
        score_rs += _cap((-rr24 / 3.5) * 6.0, 6.0)
    sp_bps = _pick(rs, "perp_spot_basis_bps")
    if sp_bps is not _MISSING:
        bps = _num(sp_bps)
        # 温和正基差（现货强于合约倒挂时反向，合约轻微溢价确认需求；过高正基差拥挤反向）
        if abs(bps) >= 3.0:
            score_rs += -3.0 if bps >= 25.0 else (3.0 if bps <= -25.0 else _cap(bps / 10.0, 3.0))
    score += _cap(score_rs, 8.0)

    # ---------------------------------------------------------------------
    # 阻尼：波动冲击（1H ATR% ≥ 4.0 或短长实现波动率陡增 ≥ 2.2）或流动性恶化（点差 > 15bps）⇒ ×0.8（单次阻尼）。
    # **费率拥挤不参与阻尼** —— 它走下面的方向性闸门，
    # 否则"反拥挤"那笔最该做的交易会被连分一起缩掉。
    # ---------------------------------------------------------------------
    atr_pct_1h = _num(_pick(vc, "atr_1h_pct"))
    spread_bps = _num(_pick(ms, "spread_bps"))
    rv_ratio = _num(_pick(rs, "rv_ratio_6h_72h"))
    if atr_pct_1h >= ATR_SHOCK_PCT or spread_bps > SPREAD_WIDE_BPS or rv_ratio >= 2.2:
        score *= SHOCK_DAMPEN

    factors["composite_alpha_score"] = round(score, 1)

    # ---------------------------------------------------------------------
    # 决策建议：五道门（分数 / ADX / 仅封拥挤方向 / 防极值追单 / 4H 宏观顺势硬门）
    # ---------------------------------------------------------------------
    crowded_block = CROWDED_DIRECTION_BLOCK.get(str(_pick(sm, "funding_crowding", "")))
    band_s = str(band) if band is not _MISSING else ""
    long_overextended = (
        (rsi_val is not None and rsi_val > 78.0)
        or zone_s == "OVERBOUGHT_NO_CHASE"
        or (band_s == "UPPER_EXTREME" and regime_4state != "TREND_EXPANSION")
    )
    short_overextended = (
        (rsi_val is not None and rsi_val < 22.0)
        or zone_s == "OVERSOLD_NO_CHASE"
        or (band_s == "LOWER_EXTREME" and regime_4state != "TREND_EXPANSION")
    )
    chop_long_reversion = (
        regime_4state == "CHOP_MEAN_REVERSION"
        and band_s == "LOWER_EXTREME"
        and zone_s in ("RANGE_OVERSOLD", "BULL_PULLBACK_BUY")
        and adx > 0.0
        and adx < ADX_SIGNAL_THRESHOLD
    )
    chop_short_reversion = (
        regime_4state == "CHOP_MEAN_REVERSION"
        and band_s == "UPPER_EXTREME"
        and zone_s in ("RANGE_OVERBOUGHT", "BEAR_RALLY_SELL")
        and adx > 0.0
        and adx < ADX_SIGNAL_THRESHOLD
    )
    long_ok = (score >= SCORE_SIGNAL_THRESHOLD and (adx >= ADX_SIGNAL_THRESHOLD or chop_long_reversion)
               and crowded_block != "BUY_LONG"
               and not long_overextended
               and macro_4h != "BEAR")
    short_ok = (score <= -SCORE_SIGNAL_THRESHOLD and (adx >= ADX_SIGNAL_THRESHOLD or chop_short_reversion)
                and crowded_block != "SELL_SHORT"
                and not short_overextended
                and macro_4h != "BULL")
    if long_ok:
        factors["signal_recommendation"] = "BUY_LONG"
    elif short_ok:
        factors["signal_recommendation"] = "SELL_SHORT"
    else:
        factors["signal_recommendation"] = "WAIT"

    return score
