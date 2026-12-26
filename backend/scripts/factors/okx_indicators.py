"""OKX 核心量化因子的纯函数计算与常数子模块（从 ``okx_quant_factors.py`` 拆出）。"""
from __future__ import annotations

import math
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from astra_backend.math_utils import safe_float as _sf
from scripts.factors.quant_math import _calc_ema_last

MACD_FAST = 12
MACD_SLOW = 26
MACD_SIGNAL = 9
DIVERGENCE_LOOKBACK = 20
VWAP_WINDOW_15M = 96
VPVR_BUCKETS = 30
VALUE_AREA_SIGMA = 1.0
EXTREME_BAND_SIGMA = 2.0
FUNDING_CROWDED_PCT = 0.03
FUNDING_EXTREME_PCT = 0.05
OI_FLAT_THRESHOLD_PCT = 1.5
OBI_STRONG_BID_PCT = 20.0
OBI_STRONG_ASK_PCT = -20.0
CVD_DIVERGENCE_LOOKBACK = 6


def derive_series(
    raw_candles: Sequence[Sequence[Any]],
) -> Tuple[List[float], List[float], List[float], List[float]]:
    """OKX newest-first 原始 K 线 → ``(closes, highs, lows, vols)`` 时间正序。"""
    chron = list(reversed(list(raw_candles)))
    closes = [_sf(c[4]) for c in chron]
    highs = [_sf(c[2]) for c in chron]
    lows = [_sf(c[3]) for c in chron]
    vols = [_sf(c[5]) for c in chron]
    return closes, highs, lows, vols


def macd_series(
    closes: Sequence[float],
    fast: int = MACD_FAST,
    slow: int = MACD_SLOW,
    signal: int = MACD_SIGNAL,
) -> Tuple[List[float], List[float], List[float]]:
    """返回 ``(dif, dea, hist)`` 三条完整序列（用于背离检测）。"""
    if not closes:
        return [], [], []
    k_fast = 2.0 / (fast + 1)
    k_slow = 2.0 / (slow + 1)
    k_sig = 2.0 / (signal + 1)

    fast_ema = _sf(closes[0])
    slow_ema = _sf(closes[0])
    dif: List[float] = []
    for p in closes:
        px = _sf(p)
        fast_ema = px * k_fast + fast_ema * (1 - k_fast)
        slow_ema = px * k_slow + slow_ema * (1 - k_slow)
        dif.append(fast_ema - slow_ema)

    dea: List[float] = []
    sig_ema = dif[0]
    hist: List[float] = []
    for m in dif:
        sig_ema = m * k_sig + sig_ema * (1 - k_sig)
        dea.append(sig_ema)
        hist.append(m - sig_ema)
    return dif, dea, hist


def detect_divergence(
    closes: Sequence[float],
    oscillator: Sequence[float],
    lookback: int = DIVERGENCE_LOOKBACK,
    *,
    eps: float = 1e-9,
) -> str:
    """窗口内价格与振荡器（MACD 柱 / RSI）的顶底背离。"""
    eff_lb = max(1, int(lookback)) if lookback is not None else DIVERGENCE_LOOKBACK
    n = min(len(closes), len(oscillator), eff_lb)
    if n < 6:
        return "NONE"
    px = [_sf(v) for v in closes[-n:]]
    osc = [_sf(v) for v in oscillator[-n:]]
    half = n // 2

    swing_lows = [
        i for i in range(1, n - 1)
        if px[i] <= px[i - 1] and px[i] <= px[i + 1] and (px[i] < px[i - 1] or px[i] < px[i + 1])
    ]
    if len(swing_lows) >= 2:
        i_low_1, i_low_2 = swing_lows[-2], swing_lows[-1]
    else:
        i_low_1 = min(range(half), key=lambda i: px[i])
        i_low_2 = half + min(range(n - half), key=lambda i: px[half + i])
    min_recent = n // 3
    bull_idx = -1
    px_bull_tol = max(eps, abs(px[i_low_1]) * 0.001)
    osc_bull_tol = max(eps, abs(osc[i_low_1]) * 0.02)
    if i_low_2 >= min_recent and px[i_low_2] < px[i_low_1] - px_bull_tol and osc[i_low_2] > osc[i_low_1] + osc_bull_tol:
        bull_idx = i_low_2

    swing_highs = [
        i for i in range(1, n - 1)
        if px[i] >= px[i - 1] and px[i] >= px[i + 1] and (px[i] > px[i - 1] or px[i] > px[i + 1])
    ]
    if len(swing_highs) >= 2:
        i_high_1, i_high_2 = swing_highs[-2], swing_highs[-1]
    else:
        i_high_1 = max(range(half), key=lambda i: px[i])
        i_high_2 = half + max(range(n - half), key=lambda i: px[half + i])
    bear_idx = -1
    px_bear_tol = max(eps, abs(px[i_high_1]) * 0.001)
    osc_bear_tol = max(eps, abs(osc[i_high_1]) * 0.02)
    if i_high_2 >= min_recent and px[i_high_2] > px[i_high_1] + px_bear_tol and osc[i_high_2] < osc[i_high_1] - osc_bear_tol:
        bear_idx = i_high_2

    if bull_idx > bear_idx:
        return "BULLISH"
    if bear_idx > bull_idx:
        return "BEARISH"
    return "NONE"


def classify_macd_momentum_state(macd_hist: Optional[float], macd_accel: Optional[float]) -> str:
    """MACD 柱与加速度组成的四态动能（输入缺失时返回 INSUFFICIENT_DATA）。"""
    if macd_hist is None or macd_accel is None:
        return "INSUFFICIENT_DATA"
    h = _sf(macd_hist)
    a = _sf(macd_accel)
    if h > 0:
        return "BULL_EXPANDING" if a > 0 else "BULL_EXHAUSTING"
    if h < 0:
        return "BEAR_EXPANDING" if a < 0 else "BEAR_EXHAUSTING"
    return "NEUTRAL"


def compute_macd_factors(closes_1h: Sequence[float], price: float = 0.0) -> Dict[str, Any]:
    """计算 1H MACD 因子（含柱、加速度、占现价百分比归一化指标、四态与背离）。"""
    dif, dea, hist = macd_series(closes_1h)
    px = _sf(price)
    if len(hist) < MACD_SLOW + MACD_SIGNAL:
        return {
            "macd_dif": None, "macd_dea": None, "macd_hist": None, "macd_accel": None,
            "macd_hist_pct": None, "macd_accel_pct": None,
            "macd_momentum_state": "INSUFFICIENT_DATA",
            "macd_divergence": "INSUFFICIENT_DATA",
        }
    accel = hist[-1] - hist[-2]
    return {
        "macd_dif": round(dif[-1], 10),
        "macd_dea": round(dea[-1], 10),
        "macd_hist": round(hist[-1], 10),
        "macd_accel": round(accel, 10),
        "macd_hist_pct": (round(hist[-1] / px * 100.0, 4) if px > 0 else None),
        "macd_accel_pct": (round(accel / px * 100.0, 4) if px > 0 else None),
        "macd_momentum_state": classify_macd_momentum_state(hist[-1], accel),
        "macd_divergence": detect_divergence(closes_1h, hist),
    }


def mark_momentum_missing(factors: Dict[str, Any]) -> None:
    """T4 输入缺失时将 ``trend_momentum`` 的 MACD/RSI 键显式标为缺失。"""
    tm = factors.setdefault("trend_momentum", {})
    for key in ("macd_dif", "macd_dea", "macd_hist", "macd_accel", "macd_hist_pct", "macd_accel_pct"):
        tm[key] = None
    tm["macd_momentum_state"] = "INSUFFICIENT_DATA"
    tm["macd_divergence"] = "INSUFFICIENT_DATA"
    for key in ("rsi_1h", "rsi_15m"):
        tm[key] = None
    tm["rsi_zone"] = "INSUFFICIENT_DATA"
    tm["rsi_divergence"] = "INSUFFICIENT_DATA"


def mark_volume_profile_missing(factors: Dict[str, Any]) -> None:
    """T3 输入缺失时把筹码分布键显式标缺失。"""
    vp = factors.setdefault("volume_profile", {})
    for key in (
        "vwap_24h", "vwap_sigma_pct", "vah", "val", "vpvr_poc",
        "vwap_upper_1", "vwap_lower_1", "vwap_upper_2", "vwap_lower_2",
        "vwap_bias_pct", "poc_price", "poc_distance_pct", "value_area_high", "value_area_low",
    ):
        if key in vp:
            vp[key] = None
    for state_key in ("value_area_position", "vwap_extreme_band"):
        if state_key in vp:
            vp[state_key] = "INSUFFICIENT_DATA"


def classify_rsi_zone(rsi: float, trend: str) -> str:
    """情境自适应 RSI 区间（按多头/空头/震荡体制动态划分阈值）。"""
    if rsi is None:
        return "INSUFFICIENT_DATA"
    r = _sf(rsi)
    t = str(trend or "").upper()
    if "BULL" in t:
        if r > 78.0:
            return "OVERBOUGHT_NO_CHASE"
        if 65.0 < r <= 78.0:
            return "BULL_PULLBACK_LIMIT_ZONE"
        if 52.0 < r <= 65.0:
            return "BULL_HEALTHY"
        if 32.0 <= r <= 52.0:
            return "BULL_PULLBACK_BUY"
        return "BULL_DEEP_PULLBACK_WARN"
    if "BEAR" in t:
        if r < 22.0:
            return "OVERSOLD_NO_CHASE"
        if 22.0 <= r < 35.0:
            return "BEAR_PULLBACK_LIMIT_ZONE"
        if 35.0 <= r < 48.0:
            return "BEAR_HEALTHY"
        if 48.0 <= r <= 68.0:
            return "BEAR_RALLY_SELL"
        return "BEAR_DEEP_RALLY_WARN"
    if r <= 32.0:
        return "RANGE_OVERSOLD"
    if r >= 68.0:
        return "RANGE_OVERBOUGHT"
    return "NEUTRAL"


def classify_4h_macro_regime(closes_4h: Sequence[float]) -> Optional[str]:
    """统一三态慢速 4H 宏观趋势（BULL / BEAR / RANGE），数据不足返回 None。"""
    c4 = [_sf(v) for v in (closes_4h or []) if _sf(v) > 0]
    if len(c4) < 21:
        return None
    last_c = c4[-1]
    e21 = _calc_ema_last(c4, 21)
    if len(c4) >= 55:
        e55 = _calc_ema_last(c4, 55)
        if e21 is not None and e55 is not None and e55 > 0:
            gap = (e21 - e55) / e55
            if gap >= 0.004 and last_c >= e55:
                return "BULL"
            if gap <= -0.004 and last_c <= e55:
                return "BEAR"
            return "RANGE"
    e9 = _calc_ema_last(c4, 9)
    if e9 is not None and e21 is not None and e21 > 0:
        gap = (e9 - e21) / e21
        if gap >= 0.0025 and last_c >= e21:
            return "BULL"
        if gap <= -0.0025 and last_c <= e21:
            return "BEAR"
        return "RANGE"
    return None


def compute_rsi_factors(closes_1h: Sequence[float], closes_15m: Sequence[float], trend: str) -> Dict[str, Any]:
    """1H/15M RSI(14) + 情境区间 + 1H 顶底背离。"""
    def _rsi(closes: Sequence[float]) -> Optional[float]:
        vals = [_sf(c) for c in closes]
        if len(vals) < 15:
            return None
        diffs = [vals[i] - vals[i - 1] for i in range(1, len(vals))]
        gains = [d if d > 0 else 0.0 for d in diffs[-14:]]
        losses = [-d if d < 0 else 0.0 for d in diffs[-14:]]
        avg_g = sum(gains) / 14
        avg_l = sum(losses) / 14
        if avg_g == 0.0 and avg_l == 0.0:
            return 50.0
        rs = (avg_g / avg_l) if avg_l > 0 else 100.0
        return round(100.0 - (100.0 / (1.0 + rs)), 1)

    rsi_1h = _rsi(closes_1h)
    rsi_15m = _rsi(closes_15m)
    rsi_series: List[float] = []
    vals = [_sf(c) for c in closes_1h]
    for end in range(15, len(vals) + 1):
        seg = vals[:end]
        diffs = [seg[i] - seg[i - 1] for i in range(1, len(seg))]
        gains = [d if d > 0 else 0.0 for d in diffs[-14:]]
        losses = [-d if d < 0 else 0.0 for d in diffs[-14:]]
        avg_g = sum(gains) / 14
        avg_l = sum(losses) / 14
        if avg_g == 0.0 and avg_l == 0.0:
            rsi_series.append(50.0)
        else:
            rs = (avg_g / avg_l) if avg_l > 0 else 100.0
            rsi_series.append(100.0 - (100.0 / (1.0 + rs)))
    return {
        "rsi_1h": rsi_1h,
        "rsi_15m": rsi_15m,
        "rsi_zone": classify_rsi_zone(rsi_1h, trend),
        "rsi_divergence": detect_divergence(vals, rsi_series) if rsi_series else "INSUFFICIENT_DATA",
    }


def compute_vwap_volume_profile(
    raw_candles_15m: Sequence[Sequence[Any]],
    price: float,
    *,
    window: int = VWAP_WINDOW_15M,
    buckets: int = VPVR_BUCKETS,
) -> Dict[str, Any]:
    """24H 滚动 VWAP 统计分布 + VPVR 筹码密集峰。"""
    closes, highs, lows, vols = derive_series(raw_candles_15m)
    n = min(len(closes), window)
    out: Dict[str, Any] = {
        "vwap_24h": None, "vwap_sigma_pct": None, "vah": None, "val": None,
        "vpvr_poc": None, "value_area_position": "INSUFFICIENT_DATA",
        "vwap_extreme_band": "INSUFFICIENT_DATA",
    }
    if n < 10:
        return out
    closes, highs, lows, vols = closes[-n:], highs[-n:], lows[-n:], vols[-n:]
    typ = [(highs[i] + lows[i] + closes[i]) / 3.0 for i in range(n)]
    total_v = sum(vols)
    if total_v <= 0:
        return out

    vwap = sum(typ[i] * vols[i] for i in range(n)) / total_v
    var = sum(vols[i] * (typ[i] - vwap) ** 2 for i in range(n)) / total_v
    sigma = var ** 0.5
    sigma_pct = (sigma / vwap * 100.0) if vwap > 0 else 0.0

    lo, hi = min(lows), max(highs)
    poc = 0.0
    if hi > lo and buckets > 0:
        width = (hi - lo) / buckets
        hist = [0.0] * buckets
        for i in range(n):
            idx = int((typ[i] - lo) / width)
            idx = 0 if idx < 0 else (buckets - 1 if idx >= buckets else idx)
            hist[idx] += vols[i]
        best = max(range(buckets), key=lambda k: hist[k])
        poc = lo + (best + 0.5) * width

    px = _sf(price)
    pos = "NEUTRAL"
    band = "NONE"
    if vwap > 0 and sigma > 0 and px > 0:
        z = (px - vwap) / sigma
        if z >= EXTREME_BAND_SIGMA:
            band = "UPPER_EXTREME"
        elif z <= -EXTREME_BAND_SIGMA:
            band = "LOWER_EXTREME"
        elif z >= VALUE_AREA_SIGMA:
            band = "UPPER_VALUE_AREA"
        elif z <= -VALUE_AREA_SIGMA:
            band = "LOWER_VALUE_AREA"
        else:
            band = "INSIDE_VALUE_AREA"
        if px > vwap:
            pos = "ABOVE_VWAP"
        elif px < vwap:
            pos = "BELOW_VWAP"

    return {
        "vwap_24h": round(vwap, 6),
        "vwap_sigma_pct": round(sigma_pct, 4),
        "vah": round(vwap + VALUE_AREA_SIGMA * sigma, 6),
        "val": round(vwap - VALUE_AREA_SIGMA * sigma, 6),
        "vpvr_poc": round(poc, 6),
        "value_area_position": pos,
        "vwap_extreme_band": band,
    }


def compute_cvd_factors(
    taker_rows_5m: Optional[Sequence[Sequence[Any]]],
    taker_rows_1h: Optional[Sequence[Sequence[Any]]],
    closes_1h: Sequence[float],
    *,
    lookback: int = CVD_DIVERGENCE_LOOKBACK,
) -> Dict[str, Any]:
    """主动成交净差（CVD）与 Taker 买卖比，并按 1H 量价方向判背离。"""
    out: Dict[str, Any] = {
        "cvd_5m_usd": None, "cvd_1h_usd": None, "taker_buy_sell_ratio": None,
        "cvd_divergence": "INSUFFICIENT_DATA",
    }

    def _row_delta(row: Sequence[Any]) -> Tuple[float, float]:
        sell = _sf(row[1]) if len(row) > 1 else 0.0
        buy = _sf(row[2]) if len(row) > 2 else 0.0
        return buy, sell

    if taker_rows_5m:
        buy, sell = _row_delta(taker_rows_5m[0])
        out["cvd_5m_usd"] = round(buy - sell, 2)
    if taker_rows_1h:
        buy, sell = _row_delta(taker_rows_1h[0])
        if len(taker_rows_1h) >= 2:
            b1, s1 = _row_delta(taker_rows_1h[1])
            if (b1 + s1) > 0 and (buy + sell) < 0.15 * (b1 + s1):
                buy, sell = b1, s1
        out["cvd_1h_usd"] = round(buy - sell, 2)
        out["taker_buy_sell_ratio"] = round(buy / sell, 4) if sell > 0 else None
        if (buy + sell) > 0:
            out["cvd_vol_ratio_1h"] = round((buy - sell) / (buy + sell), 4)

    rows_src_1h = list(taker_rows_1h or [])
    if len(rows_src_1h) > len(closes_1h) and len(closes_1h) >= 4:
        rows_src_1h = rows_src_1h[1:]
    rows = list(reversed(rows_src_1h))
    n = min(len(rows), len(closes_1h), lookback + 1)
    if n >= 4:
        out["cvd_divergence"] = "NONE"
        seg_rows = rows[-n:]
        seg_px = [_sf(c) for c in list(closes_1h)[-n:]]
        deltas = [buy - sell for buy, sell in (_row_delta(r) for r in seg_rows)]
        cvd_delta = sum(deltas)
        px_delta = seg_px[-1] - seg_px[0]
        if px_delta > 0 and cvd_delta < 0:
            out["cvd_divergence"] = "BEARISH"
        elif px_delta < 0 and cvd_delta > 0:
            out["cvd_divergence"] = "BULLISH"
    return out


def classify_funding_crowding(funding_rate_pct: Optional[float]) -> str:
    """资金费率拥挤度：``|rate|`` 超门槛即标记（年化 0.03% ≈ 32.9%）。"""
    if funding_rate_pct is None:
        return "INSUFFICIENT_DATA"
    r = _sf(funding_rate_pct)
    if r >= FUNDING_EXTREME_PCT:
        return "EXTREME_LONG_CROWDED"
    if r <= -FUNDING_EXTREME_PCT:
        return "EXTREME_SHORT_CROWDED"
    if r >= FUNDING_CROWDED_PCT:
        return "LONG_CROWDED"
    if r <= -FUNDING_CROWDED_PCT:
        return "SHORT_CROWDED"
    return "NEUTRAL"


def classify_derivatives_quadrant(
    price_chg_pct: Optional[float],
    oi_chg_pct: Optional[float],
    *,
    flat: float = OI_FLAT_THRESHOLD_PCT,
) -> str:
    """价变 × ΔOI 的四象限（区分“真突破”与“踩踏虚动”）。"""
    if price_chg_pct is None or oi_chg_pct is None:
        return "INSUFFICIENT_DATA"
    p = _sf(price_chg_pct)
    o = _sf(oi_chg_pct)
    if abs(o) < flat:
        return "NEUTRAL"
    if p >= 0 and o > 0:
        return "LONG_BUILDUP"
    if p >= 0 and o < 0:
        return "SHORT_COVERING"
    if p < 0 and o > 0:
        return "SHORT_BUILDUP"
    return "LONG_LIQUIDATION"


def classify_elite_divergence(retail_ratio: Optional[float], elite_ratio: Optional[float]) -> str:
    """散户全网账户多空比与精英账户比的分歧诊断。"""
    if retail_ratio is None or elite_ratio is None:
        return "INSUFFICIENT_DATA"
    r = _sf(retail_ratio, 1.0)
    e = _sf(elite_ratio, 1.0)
    if r > 1.6 and e < 0.95:
        return "RETAIL_TRAP"
    if r < 0.8 and e > 1.25:
        return "SMART_ACCUMULATION"
    if r > 1.1 and e > 1.1:
        return "ALIGNED_LONG"
    if r < 0.9 and e < 0.9:
        return "ALIGNED_SHORT"
    return "NEUTRAL"


def summarize_liquidations(
    liq_details: Optional[Sequence[Dict[str, Any]]],
    ct_val: float,
    *,
    window_hours: float = 4.0,
    oi_usd: Optional[float] = None,
    now_ms: Optional[float] = None,
) -> Tuple[Optional[float], Optional[float], str]:
    """清算明细 → ``(long_liq_usd, short_liq_usd, bias)``。"""
    long_usd = 0.0
    short_usd = 0.0
    if ct_val is None or _sf(ct_val) <= 0:
        return None, None, "INSUFFICIENT_DATA"
    cv = _sf(ct_val)
    rows = [r for r in (liq_details or []) if isinstance(r, dict)]
    if window_hours and window_hours > 0 and rows:
        ts_vals = [t_val for r in rows if (t_val := _sf(r.get("time") or r.get("ts"))) > 0]
        ref_ms = float(now_ms) if (now_ms is not None and _sf(now_ms) > 0) else (max(ts_vals) if ts_vals else 0.0)
        if ref_ms > 0:
            cutoff_ms = ref_ms - float(window_hours) * 3600.0 * 1000.0
            rows = [
                r for r in rows
                if (_sf(r.get("time") or r.get("ts")) <= 0 or _sf(r.get("time") or r.get("ts")) >= cutoff_ms)
            ]
    for row in rows:
        sz = _sf(row.get("sz"))
        px = _sf(row.get("bkPx"))
        notional = abs(sz) * cv * px
        if str(row.get("posSide")).lower() == "long":
            long_usd += notional
        elif str(row.get("posSide")).lower() == "short":
            short_usd += notional
    min_abs = _sf(oi_usd) * 0.0002 if (oi_usd is not None and _sf(oi_usd) > 0) else 0.0
    if long_usd > short_usd * 1.5 and long_usd > min_abs:
        bias = "LONG_CASCADE"
    elif short_usd > long_usd * 1.5 and short_usd > min_abs:
        bias = "SHORT_SQUEEZE"
    else:
        bias = "BALANCED"
    return round(long_usd, 2), round(short_usd, 2), bias


def annualized_basis_pct(futures_px: float, index_px: float, exp_time_ms: Any, now_ms: Any) -> float:
    """季度交割合约基差年化率（%）。到期不足一天或价格非法 ⇒ 0.0。"""
    f = _sf(futures_px)
    i = _sf(index_px)
    exp = _sf(exp_time_ms)
    now = _sf(now_ms) or time.time() * 1000.0
    if f <= 0 or i <= 0 or exp <= now:
        return 0.0
    days = (exp - now) / 86400000.0
    if days < 0.5:
        return 0.0
    return round((f - i) / i * 100.0 * (365.0 / days), 4)


def compute_depth_factors(
    depth: Optional[Dict[str, Any]],
    price: float,
    *,
    ct_val: float = 1.0,
    top_n: int = 20,
    min_multi_order_levels: int = 3,
) -> Dict[str, Any]:
    """计算订单簿失衡度、深度比与点差 bps。"""
    out: Dict[str, Any] = {
        "bid_ask_depth_ratio": None, "depth_ratio_20": None, "obi_pct": None,
        "obi_robust_pct": None, "depth_reliable": False,
        "depth_note": "盘口未取回", "spread_bps": None,
        "depth_bias": "INSUFFICIENT_DATA",
    }
    if not isinstance(depth, dict):
        return out
    bids = [b for b in (depth.get("bids") or []) if isinstance(b, (list, tuple)) and len(b) >= 2]
    asks = [a for a in (depth.get("asks") or []) if isinstance(a, (list, tuple)) and len(a) >= 2]
    if not bids or not asks:
        out["depth_note"] = "盘口单侧为空"
        return out

    def _sz(rows: Sequence[Sequence[Any]], n: int) -> float:
        return sum(_sf(r[1]) for r in rows[:n])

    def _robust(rows: Sequence[Sequence[Any]]) -> Tuple[float, int]:
        total, levels = 0.0, 0
        for r in rows[:top_n]:
            n_orders = int(_sf(r[3])) if len(r) > 3 else 0
            if n_orders >= min_multi_order_levels:
                total += _sf(r[1])
                levels += 1
        return total, levels

    bid5, ask5 = _sz(bids, 5), _sz(asks, 5)
    bid20, ask20 = _sz(bids, top_n), _sz(asks, top_n)
    out["bid_ask_depth_ratio"] = round(bid5 / ask5, 4) if ask5 > 0 else None
    out["depth_ratio_20"] = round(bid20 / ask20, 4) if ask20 > 0 else None
    denom = bid20 + ask20
    if denom > 0:
        obi = (bid20 - ask20) / denom * 100.0
        out["obi_pct"] = round(obi, 2)
        out["depth_bias"] = "NEUTRAL"
        if obi >= OBI_STRONG_BID_PCT:
            out["depth_bias"] = "STRONG_BID"
        elif obi <= OBI_STRONG_ASK_PCT:
            out["depth_bias"] = "STRONG_ASK"

    rb, rb_levels = _robust(bids)
    ra, ra_levels = _robust(asks)
    best_bid = _sf(bids[0][0])
    best_ask = _sf(asks[0][0])
    px = _sf(price) or ((best_bid + best_ask) / 2.0)
    if best_bid > 0 and best_ask > 0 and px > 0:
        out["spread_bps"] = round((best_ask - best_bid) / px * 10000.0, 4)

    has_order_counts = any(len(r) > 3 and _sf(r[3]) > 0 for r in bids[:top_n] + asks[:top_n])
    if rb + ra > 0:
        out["obi_robust_pct"] = round((rb - ra) / (rb + ra) * 100.0, 2)
    if rb_levels >= 3 and ra_levels >= 3 and rb > 0 and ra > 0:
        out["depth_reliable"] = True
        out["depth_note"] = ""
    elif not has_order_counts and px > 0 and len(bids) >= 5 and len(asks) >= 5:
        ct_mult = _sf(ct_val) if _sf(ct_val) > 0 else 1.0

        def _dw_sum(rows: Sequence[Sequence[Any]]) -> Tuple[float, float]:
            w_sum, usd_50bps = 0.0, 0.0
            for r in rows[:top_n]:
                rpx = _sf(r[0])
                rsz = _sf(r[1])
                if rpx <= 0 or rsz <= 0:
                    continue
                dist = abs(rpx - px) / px
                w = math.exp(-400.0 * dist)
                w_sum += rsz * w
                if dist <= 0.005:
                    usd_50bps += rsz * ct_mult * rpx
            return w_sum, usd_50bps

        wb, bid_usd_50 = _dw_sum(bids)
        wa, ask_usd_50 = _dw_sum(asks)
        if wb + wa > 0:
            out["obi_robust_pct"] = round((wb - wa) / (wb + wa) * 100.0, 2)
        out["depth_usd_50bps"] = round(bid_usd_50 + ask_usd_50, 2)
        if bid_usd_50 >= 2500.0 and ask_usd_50 >= 2500.0:
            out["depth_reliable"] = True
            out["depth_note"] = "distance_weighted"
        else:
            out["depth_note"] = "50bps 盘口美元深度不足，距离加权 OBI 暂不作方向证据"
    else:
        out["depth_note"] = (
            f"盘口厚度由单笔可撤挂单支配（多笔档 买{rb_levels}/卖{ra_levels} < 3）"
            "⇒ OBI 不可作为方向证据"
        )
    return out
