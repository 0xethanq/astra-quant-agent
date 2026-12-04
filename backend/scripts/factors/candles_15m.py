"""15M K 线技术指标计算（ATR、RSI、VWAP 偏离、量比、OBV）。

仅消费调用方传入的 `raw_candles`，不主动发起行情请求：
1. OKX K 线为倒序（newest-first），计算前须 `reversed` 转为时间正序；
2. 字段索引为 `c[2]=high, c[3]=low, c[4]=close, c[5]=volume`；
3. ATR 采用 14 周期简单移动平均；RSI 在 `avg_l == 0` 时记为 `rs = 100.0`；
4. `price > 0` 与 `v_sum > 0` 为独立除零守卫。
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

__all__ = ["derive_candle_series", "compute_15m_indicators"]

#: K 线列索引（OKX: [ts, open, high, low, close, vol, ...]）
_COL_HIGH = 2
_COL_LOW = 3
_COL_CLOSE = 4
_COL_VOL = 5


def derive_candle_series(raw_candles: List[Any], *, safe_float
                         ) -> Tuple[List[float], List[float], List[float], List[float]]:
    """`raw_candles` → `(closes, highs, lows, vols)`，**时间正序**。

    ⚠️ `reversed(...)` 是必须的：OKX 返回 newest-first。忘了 reverse 不会报错，
    只会让 ATR/RSI/OBV 全部按反向时间计算。
    """
    closes = [safe_float(c[_COL_CLOSE]) for c in reversed(raw_candles)]
    highs = [safe_float(c[_COL_HIGH]) for c in reversed(raw_candles)]
    lows = [safe_float(c[_COL_LOW]) for c in reversed(raw_candles)]
    vols = [safe_float(c[_COL_VOL]) for c in reversed(raw_candles)]
    return closes, highs, lows, vols


def _strip_unclosed_head(raw_candles: List[Any]) -> Tuple[List[Any], bool]:
    """仅当首根带 `confirm=="0"` 且后续存在 `confirm=="1"` 已收盘 K 线时剥离未收盘头。"""
    if (
        len(raw_candles) > 15
        and len(raw_candles[0]) > 8
        and str(raw_candles[0][8]) == "0"
        and any(len(c) > 8 and str(c[8]) == "1" for c in raw_candles[1:])
    ):
        return raw_candles[1:], True
    return raw_candles, False


def compute_15m_indicators(raw_candles: List[Any], factors: Dict[str, Any], *,
                           safe_float) -> Tuple[
                               List[float], List[float], List[float], List[float]]:
    """按原顺序写入 15M 指标，返回派生序列。

    调用方保证 `raw_candles` 非空且 `len >= 15`（门面里的判断是 `>= 15`）。
    """
    closed_candles, stripped_head = _strip_unclosed_head(list(raw_candles))
    closes, highs, lows, vols = derive_candle_series(closed_candles, safe_float=safe_float)

    # ATR 14
    tr_list = []
    for i in range(1, len(closes)):
        tr = max(highs[i] - lows[i], abs(highs[i] - closes[i-1]), abs(lows[i] - closes[i-1]))
        tr_list.append(tr)
    if len(tr_list) >= 14:
        atr = sum(tr_list[-14:]) / 14
        factors["volatility_channel"]["atr_14"] = round(atr, 4)
        if factors["price"] > 0:
            factors["volatility_channel"]["atr_pct"] = round(atr / factors["price"] * 100, 2)

    # RSI 14（全平零波动时返回 50.0 中性值，不再产出 99.0 假超买）
    diffs = [closes[i] - closes[i-1] for i in range(1, len(closes))]
    gains = [d if d > 0 else 0 for d in diffs]
    losses = [-d if d < 0 else 0 for d in diffs]
    if len(gains) >= 14:
        avg_g = sum(gains[-14:]) / 14
        avg_l = sum(losses[-14:]) / 14
        if avg_g == 0 and avg_l == 0:
            factors["trend_momentum"]["rsi_14"] = 50.0
        else:
            rs = (avg_g / avg_l) if avg_l > 0 else 100.0
            factors["trend_momentum"]["rsi_14"] = round(100.0 - (100.0 / (1.0 + rs)), 1)
    else:
        # ★ 不足 14 根算不出 RSI ⇒ 显式缺失。默认块的 `rsi_14=50.0` 会被
        #   打分侧读成"中性偏多"（`rsi >= 50 ⇒ +15` 趋势分）—— 那 15 分是假的。
        factors["trend_momentum"]["rsi_14"] = None

    # VWAP Bias（price 缺失/为 0 时不得计算 `(0 - vwap)/vwap = -100%` 假偏离）
    pv_sum = sum(closes[i] * vols[i] for i in range(len(closes)))
    v_sum = sum(vols)
    cur_px = float(factors.get("price") or 0.0)
    if v_sum > 0 and cur_px > 0:
        vwap = pv_sum / v_sum
        factors["trend_momentum"]["vwap_bias_pct"] = round((cur_px - vwap) / vwap * 100, 2)
    else:
        # ★ 成交量合计为 0 或现价无效 ⇒ 算不出 VWAP：显式缺失，不用默认 0.0 或 -100%
        factors["trend_momentum"]["vwap_bias_pct"] = None

    # Vol Ratio（最后一根已收盘的量 vs 它前面 5 根均量）
    if stripped_head:
        if len(vols) >= 6:
            avg_v5 = sum(vols[-6:-1]) / 5
            if avg_v5 > 0:
                factors["volume_money_flow"]["vol_ratio_15m"] = round(vols[-1] / avg_v5, 2)
    elif len(vols) >= 7:
        avg_v5 = sum(vols[-7:-2]) / 5
        if avg_v5 > 0:
            factors["volume_money_flow"]["vol_ratio_15m"] = round(vols[-2] / avg_v5, 2)

    # OBV
    obv = 0
    for i in range(1, len(closes)):
        if closes[i] > closes[i-1]: obv += vols[i]
        elif closes[i] < closes[i-1]: obv -= vols[i]
    factors["volume_money_flow"]["obv_flow"] = "BULL_FLOW" if obv > 0 else ("BEAR_FLOW" if obv < 0 else "NEUTRAL")

    return closes, highs, lows, vols


def mark_15m_missing(factors: Dict[str, Any]) -> None:
    """15M K 线不可用时将派生因子显式置为 None，避免保留默认值参与打分。"""
    tm = factors.setdefault("trend_momentum", {})
    for key in ("rsi_14", "vwap_bias_pct", "vol_ratio", "ema21_slope_pct"):
        tm[key] = None
    vc = factors.setdefault("volatility_channel", {})
    for key in ("atr_14", "atr_pct", "atr", "atr_15m"):
        vc[key] = None
    mf = factors.setdefault("volume_money_flow", {})
    mf["obv_flow"] = "INSUFFICIENT_DATA"
    mf["vol_ratio_15m"] = None


__all__ = ["derive_candle_series", "compute_15m_indicators", "mark_15m_missing"]
