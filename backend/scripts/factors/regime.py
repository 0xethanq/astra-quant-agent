"""4 态市场体制分类、波动率挤压识别与跨资产宏观叠加层（Phase 2）。

纯计算模块，零网络 I/O：
1. 激活 `volatility_channel.bb_squeeze` 与 `volatility_channel.volatility_regime`；
2. 基于 4H 趋势、ADX、布林带宽收缩与实现波动率比（`RV_6h / RV_72h`）划分 4 态体制：
   - `TREND_EXPANSION`（趋势扩张）
   - `SQUEEZE_BREAKOUT`（压缩突破）
   - `CHOP_MEAN_REVERSION`（震荡均值回归）
   - `VOL_SHOCK_CHAOS`（波动冲击混沌）
3. `compute_pool_macro_overlay(results)`：汇总 BTC 4H 体制、BTC 25d 期权偏度及标的池广度，
   为全部标的提供一致的跨资产宏观风险状态。
"""
from __future__ import annotations

from typing import Any, Dict, Optional, Sequence

__all__ = [
    "classify_market_regime",
    "compute_pool_macro_overlay",
]


def _sf(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        f = float(val)
    except (TypeError, ValueError):
        return default
    return f if f == f and abs(f) != float("inf") else default


def classify_market_regime(
    factors: Dict[str, Any],
    *,
    bb_width_history: Optional[Sequence[float]] = None,
) -> str:
    """识别 4 态市场体制并同步写入 `bb_squeeze` / `volatility_regime` / `market_regime`。"""
    tm = factors.get("trend_momentum") if isinstance(factors.get("trend_momentum"), dict) else {}
    vc = factors.setdefault("volatility_channel", {})
    mf = factors.get("volume_money_flow") if isinstance(factors.get("volume_money_flow"), dict) else {}
    sm = factors.get("smart_money_derivatives") if isinstance(factors.get("smart_money_derivatives"), dict) else {}
    rs = factors.get("relative_strength") if isinstance(factors.get("relative_strength"), dict) else {}

    bb_w = _sf(vc.get("bb_width_1h"), -1.0)
    if 0.0 < bb_w < 0.25:
        bb_w *= 100.0
    rv_ratio = _sf(rs.get("rv_ratio_6h_72h"), -1.0)
    atr_1h_pct = _sf(vc.get("atr_1h_pct"), -1.0)
    adx = _sf(tm.get("adx_1h"), -1.0)
    macro_4h = str(tm.get("macro_4h_regime") or "").upper()
    vol_ratio_15m = _sf(mf.get("vol_ratio_15m"), -1.0)
    oi_chg = abs(_sf(sm.get("oi_chg_1h_pct"), 0.0))

    # 1. 波动率压缩判定（激活 bb_squeeze）
    squeeze = False
    if bb_w > 0:
        hist = [_sf(x, -1.0) for x in (bb_width_history or ()) if _sf(x, -1.0) > 0]
        hist = [(x * 100.0 if x < 0.25 else x) for x in hist]
        if len(hist) >= 10:
            sorted_h = sorted(hist)
            pct15 = sorted_h[max(0, int(len(sorted_h) * 0.15) - 1)]
            squeeze = bb_w <= pct15
        else:
            squeeze = bb_w <= 2.5
    if 0 < rv_ratio < 0.70 and 0.0 < bb_w <= 3.5:
        squeeze = True
    vc["bb_squeeze"] = bool(squeeze)

    # 2. 波动率体制（激活 volatility_regime）
    if atr_1h_pct >= 4.0 or rv_ratio >= 2.2:
        vol_regime = "SHOCK"
    elif squeeze or (0 < rv_ratio < 0.75):
        vol_regime = "LOW_SQUEEZE"
    elif rv_ratio >= 1.35 or atr_1h_pct >= 2.2:
        vol_regime = "EXPANDING"
    else:
        vol_regime = "NORMAL"
    vc["volatility_regime"] = vol_regime

    # 3. 4 态交易体制判定
    if vol_regime == "SHOCK":
        regime = "VOL_SHOCK_CHAOS"
    elif squeeze and (vol_ratio_15m >= 1.5 or oi_chg >= 1.5):
        regime = "SQUEEZE_BREAKOUT"
    elif adx >= 22.0 and macro_4h in ("BULL", "BEAR"):
        regime = "TREND_EXPANSION"
    elif (0 <= adx < 20.0) or macro_4h == "RANGE":
        regime = "CHOP_MEAN_REVERSION"
    elif adx >= 22.0:
        regime = "TREND_EXPANSION"
    else:
        regime = "CHOP_MEAN_REVERSION"

    factors["market_regime"] = regime
    return regime


def compute_pool_macro_overlay(results: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """聚合全池跨资产宏观风向标，并挂载到每个标的的 `macro_overlay`。"""
    btc_4h = "UNKNOWN"
    btc_25d_rr: Optional[float] = None
    btc_iv_pct: Optional[float] = None
    above_vwap = 0
    below_vwap = 0
    pos_cvd = 0
    neg_cvd = 0
    bull_4h = 0
    bear_4h = 0
    total = 0

    for f in results or ():
        if not isinstance(f, dict):
            continue
        total += 1
        nm = str(f.get("name") or f.get("instId") or "").upper()
        tm = f.get("trend_momentum") if isinstance(f.get("trend_momentum"), dict) else {}
        vp = f.get("volume_profile") if isinstance(f.get("volume_profile"), dict) else {}
        mf = f.get("volume_money_flow") if isinstance(f.get("volume_money_flow"), dict) else {}
        op = f.get("options_structure") if isinstance(f.get("options_structure"), dict) else {}

        m4 = str(tm.get("macro_4h_regime") or "").upper()
        if m4 == "BULL":
            bull_4h += 1
        elif m4 == "BEAR":
            bear_4h += 1

        if nm == "BTC" or nm.startswith("BTC-"):
            if m4:
                btc_4h = m4
            if op.get("available"):
                if op.get("risk_reversal_25d_pct") is not None:
                    btc_25d_rr = _sf(op.get("risk_reversal_25d_pct"), None)  # type: ignore[arg-type]
                if op.get("atm_iv_pct") is not None:
                    btc_iv_pct = _sf(op.get("atm_iv_pct"), None)  # type: ignore[arg-type]

        vpos = str(vp.get("value_area_position") or "")
        if vpos == "ABOVE_VWAP":
            above_vwap += 1
        elif vpos == "BELOW_VWAP":
            below_vwap += 1

        cvd = _sf(mf.get("cvd_1h_usd"), 0.0)
        if cvd > 0:
            pos_cvd += 1
        elif cvd < 0:
            neg_cvd += 1

    breadth_bull_pct = round(bull_4h / total * 100.0, 1) if total > 0 else 0.0
    breadth_bear_pct = round(bear_4h / total * 100.0, 1) if total > 0 else 0.0
    if btc_4h == "BEAR" and breadth_bear_pct >= 55.0:
        tone = "RISK_OFF"
    elif btc_4h == "BULL" and breadth_bull_pct >= 55.0:
        tone = "RISK_ON"
    else:
        tone = "NEUTRAL"

    overlay: Dict[str, Any] = {
        "btc_4h_regime": btc_4h,
        "btc_25d_skew": btc_25d_rr,
        "btc_atm_iv_pct": btc_iv_pct,
        "pool_bull_pct": breadth_bull_pct,
        "pool_bear_pct": breadth_bear_pct,
        "above_vwap_count": above_vwap,
        "below_vwap_count": below_vwap,
        "positive_cvd_count": pos_cvd,
        "negative_cvd_count": neg_cvd,
        "macro_risk_tone": tone,
    }
    for f in results or ():
        if isinstance(f, dict):
            f["macro_overlay"] = dict(overlay)
    return overlay
