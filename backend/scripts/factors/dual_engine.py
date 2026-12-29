"""4H 双引擎确定性量化信号核心 (`S4_DONCHIAN_BREAKOUT` + `S5_TREND_PULLBACK`)。

- `S4_DONCHIAN_BREAKOUT`: 4H 收盘突破 60 根 Donchian 通道与 14D TSMOM（±3.0%），3.0×ATR4H 初始止损与 3.5×ATR4H 吊灯追踪；
- `S5_TREND_PULLBACK`: 14D TSMOM（±4.0%）+ 4H EMA21/55 对齐 + 3D 逆向回撤（±1.5%）+ 4H RSI14 复位与 BTC 宏观滤网，2.5×ATR4H 初始止损与 3.0×ATR4H 吊灯追踪。

纯计算模块：零网络 I/O、零文件状态、零交易所硬编码。
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

__all__ = [
    "SETUP_S4_BREAKOUT",
    "SETUP_S5_PULLBACK",
    "compute_4h_features",
    "evaluate_dual_engine_signal",
    "evaluate_dual_engine_pool",
]

from scripts.factors.initial_take_profit import (
    DEFAULT_MIN_NET_RR, confirmed_exit_levels, select_initial_take_profit,
)


SETUP_S4_BREAKOUT = "S4_DONCHIAN_BREAKOUT"
SETUP_S5_PULLBACK = "S5_TREND_PULLBACK"

# 两年 Walk-Forward 参数常数
S4_DONCHIAN_LEN = 60
S4_TSMOM_BARS = 84        # 14 天 = 84 × 4H
S4_MOM_MIN_PCT = 3.0
S4_SL_ATR_MULT = 3.0
S4_TRAIL_ATR_MULT = 3.5
S4_BASE_CONFIDENCE = 82.0

S5_TSMOM_MIN_PCT = 4.0
S5_PULLBACK_3D_BARS = 18  # 3 天 = 18 × 4H
S5_PULLBACK_3D_PCT = 1.5
S5_RSI_LONG_MAX = 42.0
S5_RSI_SHORT_MIN = 58.0
S5_BTC_MACRO_GUARD_PCT = 5.0
S5_SL_ATR_MULT = 2.5
S5_TRAIL_ATR_MULT = 3.0
S5_BASE_CONFIDENCE = 80.0

TREND_GUARD_V1 = "trend_guard_v1"
_GUARD_EFFICIENCY_BARS = 18
_GUARD_RANGE_EFFICIENCY = 0.25
_GUARD_RANGE_BREAKOUT_ATR = 0.25
_GUARD_SHOCK_ATR = 2.5


def _sf(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _opt_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _calc_ema(values: Sequence[float], period: int) -> Optional[float]:
    if len(values) < period or period < 2:
        return None
    alpha = 2.0 / (period + 1.0)
    ema = sum(values[:period]) / period
    for px in values[period:]:
        ema = px * alpha + ema * (1.0 - alpha)
    return ema


def _calc_wilder_atr(
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    period: int = 14,
) -> Optional[float]:
    n = len(closes)
    if n < period + 1:
        return None
    trs: List[float] = []
    for i in range(1, n):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        trs.append(max(0.0, tr))
    if len(trs) < period:
        return None
    atr = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
    return atr if atr > 0 else None


def _calc_wilder_rsi(closes: Sequence[float], period: int = 14) -> Optional[float]:
    n = len(closes)
    if n < period + 1:
        return None
    gains: List[float] = []
    losses: List[float] = []
    for i in range(1, n):
        diff = closes[i] - closes[i - 1]
        gains.append(diff if diff > 0 else 0.0)
        losses.append(-diff if diff < 0 else 0.0)
    avg_g = sum(gains[:period]) / period
    avg_l = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_g = (avg_g * (period - 1) + gains[i]) / period
        avg_l = (avg_l * (period - 1) + losses[i]) / period
    if avg_l <= 1e-12:
        return 100.0 if avg_g > 0 else 50.0
    rs = avg_g / avg_l
    return 100.0 - (100.0 / (1.0 + rs))


def _calc_wilder_adx(
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    period: int = 14,
) -> Optional[float]:
    n = len(closes)
    if n < period * 2 + 1:
        return None
    trs: List[float] = []
    plus_dm: List[float] = []
    minus_dm: List[float] = []
    for i in range(1, n):
        up = highs[i] - highs[i - 1]
        down = lows[i - 1] - lows[i]
        plus_dm.append(up if (up > down and up > 0) else 0.0)
        minus_dm.append(down if (down > up and down > 0) else 0.0)
        trs.append(max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        ))
    atr = sum(trs[:period])
    p_dm = sum(plus_dm[:period])
    m_dm = sum(minus_dm[:period])
    dx_list: List[float] = []
    for i in range(period, len(trs)):
        if i > period:
            atr = atr - (atr / period) + trs[i]
            p_dm = p_dm - (p_dm / period) + plus_dm[i]
            m_dm = m_dm - (m_dm / period) + minus_dm[i]
        if atr <= 1e-12:
            continue
        p_di = 100.0 * (p_dm / atr)
        m_di = 100.0 * (m_dm / atr)
        denom = p_di + m_di
        dx_list.append(100.0 * abs(p_di - m_di) / denom if denom > 1e-12 else 0.0)
    if len(dx_list) < period:
        return None
    adx = sum(dx_list[:period]) / period
    for dx in dx_list[period:]:
        adx = (adx * (period - 1) + dx) / period
    return adx


def _calc_bb_width_pct(closes: Sequence[float], period: int = 20) -> Optional[float]:
    if len(closes) < period:
        return None
    win = closes[-period:]
    mid = sum(win) / period
    if mid <= 1e-12:
        return None
    var = sum((x - mid) ** 2 for x in win) / period
    std = math.sqrt(max(0.0, var))
    return (4.0 * std / mid) * 100.0


def _parse_volumes_newest_first(
    raw_candles: Sequence[Sequence[Any]],
    *,
    exclude_live_bar: bool = True,
) -> List[float]:
    rows = [r for r in (raw_candles or ()) if isinstance(r, (list, tuple)) and len(r) >= 6]
    if not rows:
        return []
    is_newest_first = True
    if len(rows) >= 2:
        t0, t1 = _sf(rows[0][0], -1.0), _sf(rows[-1][0], -1.0)
        if t0 > 0 and t1 > 0 and t0 < t1:
            is_newest_first = False
    if not is_newest_first:
        rows = list(reversed(rows))
    if exclude_live_bar and len(rows) >= 2:
        newest = rows[0]
        if len(newest) <= 8 or str(newest[8]) == "0":
            rows = rows[1:]
    return [max(0.0, _sf(r[5])) for r in reversed(rows)]


def _canonical_base(raw: Any) -> str:
    try:
        from astra_backend.editions import canonical_usdt_base
        return canonical_usdt_base(raw)
    except Exception:
        text = str(raw or "").strip().upper()
        for suffix in ("-USDT-SWAP", "_USDT", "-USDT", "/USDT"):
            if text.endswith(suffix):
                return text[: -len(suffix)]
        if text.endswith("USDT") and len(text) > 4:
            return text[:-4]
        return text


def _parse_ohcl_newest_first(
    raw_candles: Sequence[Sequence[Any]],
    *,
    exclude_live_bar: bool = True,
) -> Tuple[List[float], List[float], List[float], List[float]]:
    rows = [
        r for r in (raw_candles or ())
        if isinstance(r, (list, tuple)) and len(r) >= 5
    ]
    if not rows:
        return [], [], [], []

    # 识别新->旧或旧->新：按首尾时间戳自动校验，默认交易所返回新->旧（index 0 为最新柱）
    is_newest_first = True
    if len(rows) >= 2 and len(rows[0]) >= 6 and len(rows[-1]) >= 6:
        t0 = _sf(rows[0][0], -1.0)
        t1 = _sf(rows[-1][0], -1.0)
        if t0 > 0 and t1 > 0 and t0 < t1:
            is_newest_first = False

    if not is_newest_first:
        rows = list(reversed(rows))

    # 剔除最新未闭合柱
    if exclude_live_bar and len(rows) >= 2:
        newest = rows[0]
        if len(newest) > 8:
            if str(newest[8]) == "0":
                rows = rows[1:]
        else:
            # 无 confirm 标志时（如 [ts, o, h, l, c, v] 6列数据），默认 index 0 为进行中柱
            rows = rows[1:]

    chron = list(reversed(rows))
    opens: List[float] = []
    highs: List[float] = []
    lows: List[float] = []
    closes: List[float] = []
    for c in chron:
        if len(c) >= 6:
            o, h, low_px, cl = _sf(c[1]), _sf(c[2]), _sf(c[3]), _sf(c[4])
        else:
            o, h, low_px, cl = _sf(c[0]), _sf(c[1]), _sf(c[2]), _sf(c[3])
        if cl > 0 and h > 0 and low_px > 0 and h >= low_px:
            opens.append(o)
            highs.append(h)
            lows.append(low_px)
            closes.append(cl)
    return opens, highs, lows, closes


def compute_4h_features(
    raw_candles_newest_first: Optional[Sequence[Sequence[Any]]],
    *,
    exclude_live_bar: bool = True,
) -> Dict[str, Any]:
    """从 4H K 线序列提取已闭合柱结构特征（严格无未来函数）。"""
    empty: Dict[str, Any] = {
        "bars_4h": 0,
        "close_4h": None,
        "atr_4h": None,
        "atr_4h_pct": None,
        "rsi_4h": None,
        "ema21_4h": None,
        "ema55_4h": None,
        "ret_3d_pct": None,
        "ret_14d_pct": None,
        "donchian_high_60_4h": None,
        "donchian_low_60_4h": None,
        "adx_4h": None,
        "bb_width_4h_pct": None,
        "vol_ratio_4h": None,
        "ema_spread_4h_pct": None,
        "tp_resistance_4h": [],
        "tp_support_4h": [],
        "trend_guard_4h": None,
    }
    if not raw_candles_newest_first:
        return empty

    _opens, highs, lows, closes = _parse_ohcl_newest_first(
        raw_candles_newest_first, exclude_live_bar=exclude_live_bar
    )
    vols = _parse_volumes_newest_first(
        raw_candles_newest_first, exclude_live_bar=exclude_live_bar
    )
    n = len(closes)
    if n == 0:
        return empty

    close_4h = closes[-1]
    atr_4h = _calc_wilder_atr(highs, lows, closes, period=14)
    rsi_4h = _calc_wilder_rsi(closes, period=14)
    ema21_4h = _calc_ema(closes, 21)
    ema55_4h = _calc_ema(closes, 55)
    adx_4h = _calc_wilder_adx(highs, lows, closes, period=14)
    bb_width_4h_pct = _calc_bb_width_pct(closes, period=20)
    vol_ratio_4h: Optional[float] = None
    if len(vols) >= 21:
        prior_avg_vol = sum(vols[-21:-1]) / 20.0
        if prior_avg_vol > 0:
            vol_ratio_4h = vols[-1] / prior_avg_vol
    ema_spread_4h_pct: Optional[float] = None
    if ema21_4h is not None and ema55_4h is not None and ema55_4h > 0:
        ema_spread_4h_pct = ((ema21_4h - ema55_4h) / ema55_4h) * 100.0

    ret_3d_pct: Optional[float] = None
    if n >= S5_PULLBACK_3D_BARS + 1 and closes[-(S5_PULLBACK_3D_BARS + 1)] > 0:
        ret_3d_pct = (close_4h / closes[-(S5_PULLBACK_3D_BARS + 1)] - 1.0) * 100.0

    ret_14d_pct: Optional[float] = None
    if n >= S4_TSMOM_BARS + 1 and closes[-(S4_TSMOM_BARS + 1)] > 0:
        ret_14d_pct = (close_4h / closes[-(S4_TSMOM_BARS + 1)] - 1.0) * 100.0

    donchian_high: Optional[float] = None
    donchian_low: Optional[float] = None
    # 前 60 根已闭合柱严格不含当前信号柱 [-1]，防未来函数与自包含假突破
    if n >= S4_DONCHIAN_LEN + 1:
        window_h = highs[-(S4_DONCHIAN_LEN + 1):-1]
        window_l = lows[-(S4_DONCHIAN_LEN + 1):-1]
        donchian_high = max(window_h)
        donchian_low = min(window_l)

    resistance, support = confirmed_exit_levels(highs, lows, atr_4h)
    guard = None
    if n >= _GUARD_EFFICIENCY_BARS + 2:
        previous_atr = _calc_wilder_atr(highs[:-1], lows[:-1], closes[:-1])
        if previous_atr is not None:
            # Measure the preceding market so a single breakout cannot classify its own regime.
            prior_closes = closes[-(_GUARD_EFFICIENCY_BARS + 2):-1]
            path = sum(abs(b - a) for a, b in zip(prior_closes, prior_closes[1:]))
            previous_close = closes[-2]
            true_range = max(highs[-1], previous_close) - min(lows[-1], previous_close)
            guard = {
                "previous_close": previous_close,
                "efficiency": abs(prior_closes[-1] - prior_closes[0]) / path if path else 0.0,
                "true_range_atr": true_range / previous_atr,
            }
            if n >= S4_DONCHIAN_LEN + 2:
                prior_high = max(highs[-S4_DONCHIAN_LEN - 2:-2])
                prior_low = min(lows[-S4_DONCHIAN_LEN - 2:-2])
                if previous_close > prior_high and lows[-1] <= prior_high < close_4h:
                    guard["retest_long"] = prior_high
                if previous_close < prior_low and highs[-1] >= prior_low > close_4h:
                    guard["retest_short"] = prior_low
    return {
        "tp_resistance_4h": resistance,
        "tp_support_4h": support,
        "trend_guard_4h": guard,
        "bars_4h": n,
        "close_4h": round(close_4h, 8),
        "atr_4h": round(atr_4h, 8) if atr_4h is not None else None,
        "atr_4h_pct": round(atr_4h / close_4h * 100.0, 4) if (atr_4h is not None and close_4h > 0) else None,
        "rsi_4h": round(rsi_4h, 2) if rsi_4h is not None else None,
        "ema21_4h": round(ema21_4h, 8) if ema21_4h is not None else None,
        "ema55_4h": round(ema55_4h, 8) if ema55_4h is not None else None,
        "ret_3d_pct": round(ret_3d_pct, 3) if ret_3d_pct is not None else None,
        "ret_14d_pct": round(ret_14d_pct, 3) if ret_14d_pct is not None else None,
        "donchian_high_60_4h": round(donchian_high, 8) if donchian_high is not None else None,
        "donchian_low_60_4h": round(donchian_low, 8) if donchian_low is not None else None,
        "adx_4h": round(adx_4h, 2) if adx_4h is not None else None,
        "bb_width_4h_pct": round(bb_width_4h_pct, 3) if bb_width_4h_pct is not None else None,
        "vol_ratio_4h": round(vol_ratio_4h, 3) if vol_ratio_4h is not None else None,
        "ema_spread_4h_pct": round(ema_spread_4h_pct, 3) if ema_spread_4h_pct is not None else None,
    }


def _extract_features_from_package(pkg: Dict[str, Any]) -> Dict[str, Any]:
    """从数据包（或因子快照条目）汇总 4H 结构特征；必要时即时计算 `recent_4h`。"""
    qf = pkg.get("quant_factors") if isinstance(pkg.get("quant_factors"), dict) else {}
    vc = (pkg.get("volatility_channel") if isinstance(pkg.get("volatility_channel"), dict) else None) or (
        qf.get("volatility_channel") if isinstance(qf.get("volatility_channel"), dict) else {}
    )
    tm = (pkg.get("trend_momentum") if isinstance(pkg.get("trend_momentum"), dict) else None) or (
        qf.get("trend_momentum") if isinstance(qf.get("trend_momentum"), dict) else {}
    )
    f4 = pkg.get("features_4h") if isinstance(pkg.get("features_4h"), dict) else {}

    merged = {
        "bars_4h": int(f4.get("bars_4h") or pkg.get("bars_4h") or tm.get("bars_4h") or 0),
        "close_4h": _opt_float(f4.get("close_4h") or pkg.get("close_4h") or tm.get("close_4h")),
        "atr_4h": _opt_float(f4.get("atr_4h") or pkg.get("atr_4h") or vc.get("atr_4h")),
        "atr_4h_pct": _opt_float(f4.get("atr_4h_pct") or pkg.get("atr_4h_pct") or vc.get("atr_4h_pct")),
        "rsi_4h": _opt_float(f4.get("rsi_4h") or pkg.get("rsi_4h") or tm.get("rsi_4h")),
        "ema21_4h": _opt_float(f4.get("ema21_4h") or pkg.get("ema21_4h") or tm.get("ema21_4h")),
        "ema55_4h": _opt_float(f4.get("ema55_4h") or pkg.get("ema55_4h") or tm.get("ema55_4h")),
        "ret_3d_pct": _opt_float(f4.get("ret_3d_pct") if f4.get("ret_3d_pct") is not None else (
            pkg.get("ret_3d_pct") if pkg.get("ret_3d_pct") is not None else tm.get("ret_3d_pct")
        )),
        "ret_14d_pct": _opt_float(f4.get("ret_14d_pct") if f4.get("ret_14d_pct") is not None else (
            pkg.get("ret_14d_pct") if pkg.get("ret_14d_pct") is not None else tm.get("ret_14d_pct")
        )),
        "donchian_high_60_4h": _opt_float(
            f4.get("donchian_high_60_4h") or pkg.get("donchian_high_60_4h") or tm.get("donchian_high_60_4h")
        ),
        "donchian_low_60_4h": _opt_float(
            f4.get("donchian_low_60_4h") or pkg.get("donchian_low_60_4h") or tm.get("donchian_low_60_4h")
        ),
        "adx_4h": _opt_float(f4.get("adx_4h") or pkg.get("adx_4h") or tm.get("adx_4h")),
        "bb_width_4h_pct": _opt_float(f4.get("bb_width_4h_pct") or pkg.get("bb_width_4h_pct") or vc.get("bb_width_4h_pct")),
        "vol_ratio_4h": _opt_float(f4.get("vol_ratio_4h") or pkg.get("vol_ratio_4h")),
        "ema_spread_4h_pct": _opt_float(f4.get("ema_spread_4h_pct") or pkg.get("ema_spread_4h_pct")),
    }
    for key in ("tp_resistance_4h", "tp_support_4h", "trend_guard_4h"):
        merged[key] = next((source[key] for source in (f4, pkg, tm) if source.get(key) is not None), None)
    if (merged["ret_14d_pct"] is None or merged.get("trend_guard_4h") is None) and isinstance(pkg.get("recent_4h"), Sequence) and len(pkg["recent_4h"]) >= 85:
        computed = compute_4h_features(pkg["recent_4h"])
        for k, v in computed.items():
            if merged.get(k) is None or (k == "bars_4h" and merged["bars_4h"] == 0):
                merged[k] = v
    return merged


def trend_guard_quote_ok(price: Any, bounds: Any) -> bool:
    """Apply the frozen signal bounds to a live or replay entry quote."""
    if not isinstance(bounds, dict):
        return False
    low, high = _opt_float(bounds.get("low")), _opt_float(bounds.get("high"))
    return low is not None and high is not None and low < _sf(price) < high


def _trend_entry_guard(features, *, price, close, atr, action, setup, breakout):
    evidence = features.get("trend_guard_4h")
    if not isinstance(evidence, dict):
        evidence = {}
    previous = _opt_float(evidence.get("previous_close"))
    efficiency = _opt_float(evidence.get("efficiency"))
    true_range_atr = _opt_float(evidence.get("true_range_atr"))
    if previous is None or efficiency is None or true_range_atr is None:
        return None, "missing_data", "行情保护：已收盘的 4H 结构数据不足"
    if true_range_atr >= _GUARD_SHOCK_ATR or abs(price - close) >= _GUARD_SHOCK_ATR * atr:
        return None, "volatility_shock", "行情保护：4H 波动冲击，暂停开仓"

    is_long = action == "BUY_LONG"
    direction = 1 if is_long else -1
    in_range = efficiency < _GUARD_RANGE_EFFICIENCY
    vol_ratio = _opt_float(features.get("vol_ratio_4h"))
    if setup == SETUP_S4_BREAKOUT:
        if in_range and vol_ratio is not None and vol_ratio >= 1.35:
            breakout_pad = 0.1 * atr
        else:
            breakout_pad = _GUARD_RANGE_BREAKOUT_ATR * atr if in_range else 0.0
        boundary = breakout + direction * breakout_pad
        if direction * (close - boundary) <= 0:
            return None, "weak_range_breakout", "行情保护：震荡箱体的突破幅度不足"
        reason = "breakout_failed", "行情保护：现价已失守 4H 突破确认线"
    else:
        if in_range:
            return None, "range_pullback", "行情保护：箱体震荡中暂停顺势回撤入场"
        boundary = previous
        if direction * (close - boundary) <= 0:
            return None, "pullback_unconfirmed", "行情保护：回撤后尚无顺势收盘确认"
        reason = "pullback_unconfirmed", "行情保护：现价已失守回撤确认线"

    low = max(0.0, close - _GUARD_SHOCK_ATR * atr)
    high = close + _GUARD_SHOCK_ATR * atr
    bounds = {"low": max(low, boundary) if is_long else low,
              "high": high if is_long else min(high, boundary)}
    if not trend_guard_quote_ok(price, bounds):
        code, detail = reason
        return None, code, detail
    return bounds, "", ""


def evaluate_dual_engine_signal(
    features: Dict[str, Any],
    *,
    price: float,
    precision: int = 2,
    btc_ret_14d_pct: Optional[float] = None,
    inst_id: str = "",
    name: str = "",
    min_net_rr: float = DEFAULT_MIN_NET_RR,
    max_gross_rr: float = 0.0,
    entry_policy: str = "original",
) -> Dict[str, Any]:
    """按严格 4H 双引擎规则评估单标的信号（S4 突破优先，S5b 回撤次之）。"""
    px = _sf(price)
    prec = max(0, int(precision if precision is not None else 2))
    atr_4h = _opt_float(features.get("atr_4h"))
    close_4h = _opt_float(features.get("close_4h"))
    ret_14d = _opt_float(features.get("ret_14d_pct"))
    ret_3d = _opt_float(features.get("ret_3d_pct"))
    rsi_4h = _opt_float(features.get("rsi_4h"))
    ema21 = _opt_float(features.get("ema21_4h"))
    ema55 = _opt_float(features.get("ema55_4h"))
    dc_hi = _opt_float(features.get("donchian_high_60_4h"))
    dc_lo = _opt_float(features.get("donchian_low_60_4h"))
    bars_4h = int(features.get("bars_4h") or 0)
    btc_14d = _opt_float(btc_ret_14d_pct)

    metrics = {
        "bars_4h": bars_4h,
        "close_4h": close_4h,
        "atr_4h": atr_4h,
        "atr_4h_pct": features.get("atr_4h_pct"),
        "rsi_4h": rsi_4h,
        "ema21_4h": ema21,
        "ema55_4h": ema55,
        "ret_3d_pct": ret_3d,
        "ret_14d_pct": ret_14d,
        "donchian_high_60_4h": dc_hi,
        "donchian_low_60_4h": dc_lo,
        "btc_ret_14d_pct": btc_14d,
    }

    def _wait(reason: str) -> Dict[str, Any]:
        return {
            "triggered": False,
            "instId": inst_id,
            "name": name,
            "action": "WAIT",
            "setup_type": "NONE",
            "confidence": 0.0,
            "entry_price": 0.0,
            "stop_loss_price": 0.0,
            "take_profit_price": 0.0,
            "sl_atr_mult": 0.0,
            "trail_atr_mult": 0.0,
            "atr_4h": atr_4h or 0.0,
            "summary_reason": reason,
            "factor_evidence": reason,
            "metrics": metrics,
        }

    if px <= 0 or atr_4h is None or atr_4h <= 0 or close_4h is None or close_4h <= 0:
        return _wait("4H 行情或 ATR4H 缺失，跳过信号判定")
    if ret_14d is None or dc_hi is None or dc_lo is None:
        return _wait(f"4H 历史样本不足 ({bars_4h}/85 根)，等待补齐")

    action = "WAIT"
    setup_type = "NONE"
    sl_mult = 0.0
    trail_mult = 0.0
    conf = 0.0
    summary = ""
    evidence = ""

    adx_4h = _opt_float(features.get("adx_4h"))
    vol_ratio_4h = _opt_float(features.get("vol_ratio_4h"))
    atr_4h_pct = _opt_float(features.get("atr_4h_pct"))

    # 引擎 A: S4 Donchian-60 突破 + 14D TSMOM
    if close_4h > dc_hi and ret_14d > S4_MOM_MIN_PCT:
        action = "BUY_LONG"
        setup_type = SETUP_S4_BREAKOUT
        sl_mult = S4_SL_ATR_MULT
        trail_mult = S4_TRAIL_ATR_MULT
        conf = S4_BASE_CONFIDENCE
        if adx_4h is not None:
            if adx_4h >= 22.0 and (vol_ratio_4h is None or vol_ratio_4h >= 1.2):
                conf = min(90.0, conf + 3.0)
            elif adx_4h < 15.0:
                conf = max(72.0, conf - 4.0)
        summary = f"4H收盘突破60柱新高({close_4h:g}>{dc_hi:g})且14D动量{ret_14d:+.1f}%"
        evidence = (
            f"S4突破做多: 4H收盘={close_4h:g}, Donchian60高={dc_hi:g}, "
            f"14D={ret_14d:+.2f}%, ATR4H={atr_4h:g}, 止损3.0×ATR4H/吊灯3.5×ATR4H"
        )
    elif close_4h < dc_lo and ret_14d < -S4_MOM_MIN_PCT:
        action = "SELL_SHORT"
        setup_type = SETUP_S4_BREAKOUT
        sl_mult = S4_SL_ATR_MULT
        trail_mult = S4_TRAIL_ATR_MULT
        conf = S4_BASE_CONFIDENCE
        if adx_4h is not None:
            if adx_4h >= 22.0 and (vol_ratio_4h is None or vol_ratio_4h >= 1.2):
                conf = min(90.0, conf + 3.0)
            elif adx_4h < 15.0:
                conf = max(72.0, conf - 4.0)
        summary = f"4H收盘跌破60柱新低({close_4h:g}<{dc_lo:g})且14D动量{ret_14d:+.1f}%"
        evidence = (
            f"S4破位做空: 4H收盘={close_4h:g}, Donchian60低={dc_lo:g}, "
            f"14D={ret_14d:+.2f}%, ATR4H={atr_4h:g}, 止损3.0×ATR4H/吊灯3.5×ATR4H"
        )

    entry_guard = None
    if entry_policy == "dual_enhanced_v1":
        from astra_backend.brain.trend_enhanced import confirm_trend

        context = features.get("trend_guard_4h")
        if not isinstance(context, dict):
            return _wait("增强双引擎缺少已收盘结构")
        confirmation = confirm_trend(
            breakout=action != "WAIT", close=close_4h, price=px, atr=atr_4h,
            fast=ema21, slow=ema55, retest=context.get("retest_long" if ret_14d > 0 else "retest_short"),
            adx=adx_4h, volume=vol_ratio_4h, momentum=ret_14d, btc=btc_14d,
            channel_high=dc_hi, channel_low=dc_lo, shock=context.get("true_range_atr"),
        )
        if confirmation is None:
            return _wait("增强双引擎未通过趋势、量能、BTC 或报价确认")
        direction, conf, entry_guard = confirmation
        if action == "WAIT":
            action = "BUY_LONG" if direction == 1 else "SELL_SHORT"
            setup_type = SETUP_S5_PULLBACK
            sl_mult, trail_mult = S5_SL_ATR_MULT, S5_TRAIL_ATR_MULT
            summary = "4H 突破后回踩通道边界并收稳"
            evidence = f"S5 {action} retest={entry_guard['low' if direction == 1 else 'high']}, close={close_4h:g}"
        evidence += f"；ADX={adx_4h:g}, 量比={vol_ratio_4h:g}, BTC14D={btc_14d:g}%"

    # 引擎 B: S5b 14D 趋势 + 3D 回撤 + 4H RSI 复位 + BTC 宏观滤网
    if action == "WAIT" and None not in (ema21, ema55, rsi_4h, ret_3d):
        s5_long = (
            ret_14d > S5_TSMOM_MIN_PCT
            and ema21 > ema55
            and rsi_4h <= S5_RSI_LONG_MAX
            and ret_3d < -S5_PULLBACK_3D_PCT
        )
        s5_short = (
            ret_14d < -S5_TSMOM_MIN_PCT
            and ema21 < ema55
            and rsi_4h >= S5_RSI_SHORT_MIN
            and ret_3d > S5_PULLBACK_3D_PCT
        )
        if (s5_long or s5_short) and atr_4h_pct is not None and atr_4h_pct >= 6.0:
            return _wait(f"S5b 波动率过高暂停回撤承接 (ATR4H%={atr_4h_pct:.2f}% >= 6.0%)")
        if s5_long:
            if btc_14d is not None and btc_14d <= -S5_BTC_MACRO_GUARD_PCT:
                return _wait(f"S5b 多头回撤受 BTC 14D 宏观滤网拦截 (BTC_14D={btc_14d:+.1f}% <= -5%)")
            action = "BUY_LONG"
            setup_type = SETUP_S5_PULLBACK
            sl_mult = S5_SL_ATR_MULT
            trail_mult = S5_TRAIL_ATR_MULT
            conf = S5_BASE_CONFIDENCE + (2.0 if adx_4h is not None and adx_4h >= 22.0 else 0.0)
            summary = f"14D多头趋势({ret_14d:+.1f}%)中3D回踩({ret_3d:+.1f}%)+RSI4H={rsi_4h:.1f}"
            evidence = (
                f"S5b顺势低吸: 14D={ret_14d:+.2f}%, 3D={ret_3d:+.2f}%, RSI4H={rsi_4h:.1f}, "
                f"EMA21({ema21:g})>EMA55({ema55:g}), BTC_14D={btc_14d if btc_14d is not None else 'N/A'}"
            )
        elif s5_short:
            if btc_14d is not None and btc_14d >= S5_BTC_MACRO_GUARD_PCT:
                return _wait(f"S5b 空头反抽受 BTC 14D 宏观滤网拦截 (BTC_14D={btc_14d:+.1f}% >= +5%)")
            action = "SELL_SHORT"
            setup_type = SETUP_S5_PULLBACK
            sl_mult = S5_SL_ATR_MULT
            trail_mult = S5_TRAIL_ATR_MULT
            conf = S5_BASE_CONFIDENCE + (2.0 if adx_4h is not None and adx_4h >= 22.0 else 0.0)
            summary = f"14D空头趋势({ret_14d:+.1f}%)中3D反抽({ret_3d:+.1f}%)+RSI4H={rsi_4h:.1f}"
            evidence = (
                f"S5b顺势高空: 14D={ret_14d:+.2f}%, 3D={ret_3d:+.2f}%, RSI4H={rsi_4h:.1f}, "
                f"EMA21({ema21:g})<EMA55({ema55:g}), BTC_14D={btc_14d if btc_14d is not None else 'N/A'}"
            )

    if action == "WAIT":
        r3_txt = f"{ret_3d:+.1f}%" if ret_3d is not None else "--"
        rsi_txt = f"{rsi_4h:.1f}" if rsi_4h is not None else "--"
        return _wait(f"无4H双引擎信号 (14D={ret_14d:+.1f}%, 3D={r3_txt}, RSI4H={rsi_txt})")

    is_long = action == "BUY_LONG"
    entry_px = round(px, prec)
    sl_dist = sl_mult * atr_4h
    sl_px = round(px - sl_dist if is_long else px + sl_dist, prec)
    if is_long and sl_px <= 0:
        sl_px = round(px * 0.5, prec)
    levels_key = "tp_resistance_4h" if is_long else "tp_support_4h"
    tp_plan = {"atr_4h": atr_4h, "levels": features.get(levels_key) or [],
               "min_net_rr": min_net_rr, "max_gross_rr": max_gross_rr, "precision": prec}
    target, reason = select_initial_take_profit(entry=entry_px, stop=sl_px, is_long=is_long, plan=tp_plan)
    if target is None:
        return _wait(f"{setup_type} 已触发，初始止盈不可用：{reason}")

    if entry_policy == TREND_GUARD_V1:
        entry_guard, code, reason = _trend_entry_guard(
            features, price=px, close=close_4h, atr=atr_4h, action=action,
            setup=setup_type, breakout=dc_hi if is_long else dc_lo,
        )
        if code:
            return {**_wait(reason), "entry_guard_block": code}
    evidence += f"；初始止盈 {target['source']}，净盈亏比 {target['net_rr']:g}R"

    return {
        "triggered": True,
        "instId": inst_id,
        "name": name,
        "action": action,
        "setup_type": setup_type,
        "confidence": conf,
        "entry_price": entry_px,
        "stop_loss_price": sl_px,
        "take_profit_price": target["price"],
        "initial_tp_plan": tp_plan,
        "initial_tp": target,
        **({"entry_guard": entry_guard} if entry_guard else {}),
        "sl_atr_mult": sl_mult,
        "trail_atr_mult": trail_mult,
        "atr_4h": round(atr_4h, 8),
        "summary_reason": summary,
        "factor_evidence": evidence,
        "metrics": metrics,
    }


def evaluate_dual_engine_pool(
    packages: Sequence[Dict[str, Any]],
    *,
    min_net_rr: float = DEFAULT_MIN_NET_RR,
    max_gross_rr: float = 0.0,
    entry_policy: str = "original",
) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]], Optional[float]]:
    """扫描全标的池并返回 `(signals_by_inst, triggered_candidates, btc_ret_14d_pct)`。"""
    feats_by_inst: Dict[str, Dict[str, Any]] = {}
    btc_ret_14d: Optional[float] = None

    for pkg in packages or ():
        if not isinstance(pkg, dict) or not pkg.get("instId"):
            continue
        inst_id = str(pkg["instId"])
        feats = _extract_features_from_package(pkg)
        feats_by_inst[inst_id] = feats
        base = _canonical_base(pkg.get("name") or inst_id)
        if base == "BTC" and feats.get("ret_14d_pct") is not None:
            btc_ret_14d = float(feats["ret_14d_pct"])

    signals_by_inst: Dict[str, Dict[str, Any]] = {}
    triggered: List[Dict[str, Any]] = []
    for pkg in packages or ():
        if not isinstance(pkg, dict) or not pkg.get("instId"):
            continue
        inst_id = str(pkg["instId"])
        sig = evaluate_dual_engine_signal(
            feats_by_inst.get(inst_id, {}),
            price=_sf(pkg.get("price")),
            precision=int(pkg["precision"]) if pkg.get("precision") is not None else 2,
            min_net_rr=min_net_rr,
            max_gross_rr=max_gross_rr,
            entry_policy=entry_policy,
            btc_ret_14d_pct=btc_ret_14d,
            inst_id=inst_id,
            name=str(pkg.get("name") or _canonical_base(inst_id) or inst_id),
        )
        signals_by_inst[inst_id] = sig
        if sig.get("triggered"):
            triggered.append(sig)

    triggered.sort(
        key=lambda s: (
            0 if s.get("setup_type") == SETUP_S4_BREAKOUT else 1,
            -abs(_sf((s.get("metrics") or {}).get("ret_14d_pct"))),
        )
    )
    return signals_by_inst, triggered, btc_ret_14d
