"""Pure options, liquidation-cluster, cross-sectional RS, and structural anchor math.

Extracted from ``scripts/factors/okx_quant_factors.py`` with zero network I/O or TTL state.
All symbols are re-exported by ``okx_quant_factors.py`` for backward compatibility.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

from astra_backend.math_utils import safe_float as _sf
import logging
_logger = logging.getLogger(__name__)

_NA = "--"


def compute_max_pain(
    oi_rows: Optional[Sequence[Dict[str, Any]]],
    *,
    forward_px: float = 0.0,
    min_oi_share: float = 0.20,
) -> Dict[str, Any]:
    """基于每档期权合约持仓量（`open-interest`）按单日最大买方赔付最小值计算 Max Pain。"""
    out: Dict[str, Any] = {
        "max_pain_price": _NA,
        "max_pain_expiry": _NA,
        "max_pain_total_oi": None,
        "max_pain_reason": "期权持仓量未取回",
    }
    rows = [r for r in (oi_rows or []) if isinstance(r, dict) and r.get("instId")]
    if not rows:
        return out

    by_exp: Dict[str, Dict[float, Dict[str, float]]] = {}
    for r in rows:
        parts = str(r.get("instId", "")).split("-")
        if len(parts) < 5:
            continue
        exp, strike_s, cp = parts[2], parts[3], parts[4].upper()
        try:
            strike = float(strike_s)
        except (TypeError, ValueError) as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            continue
        oi = _sf(r.get("oi"))
        if oi <= 0:
            continue
        slot = by_exp.setdefault(exp, {})
        side = "call" if cp.startswith("C") else "put"
        slot.setdefault(strike, {"call": 0.0, "put": 0.0})[side] += oi
    if not by_exp:
        out["max_pain_reason"] = "期权链上的持仓量全为 0"
        return out

    totals = {exp: sum(v["call"] + v["put"] for v in strikes.values()) for exp, strikes in by_exp.items()}
    max_exp = max(totals, key=lambda e: totals[e])
    nearest = min(by_exp)
    exp = nearest if totals[nearest] >= totals[max_exp] * min_oi_share else max_exp
    strikes_map = by_exp[exp]
    levels = sorted(strikes_map)

    def _payout(k: float) -> float:
        total = 0.0
        for strike in levels:
            oi = strikes_map[strike]
            if strike < k:
                total += (k - strike) * oi["call"]
            elif strike > k:
                total += (strike - k) * oi["put"]
        return total

    payouts = {k: _payout(k) for k in levels}
    best = min(payouts, key=lambda k: (payouts[k], abs(k - _sf(forward_px))))
    out.update({
        "max_pain_price": best,
        "max_pain_expiry": exp,
        "max_pain_total_oi": round(totals[exp], 2),
        "max_pain_reason": "",
    })
    return out


def compute_options_factors(
    opt_rows: Optional[Sequence[Dict[str, Any]]],
    forward_px: float,
    official_put_call_ratio: Any = None,
    oi_rows: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """ATM IV / 25d Risk Reversal 偏度 / Put-Call OI 比 / Max Pain（自算）。"""
    out = {
        "available": False,
        "reason": "无期权链数据（仅 BTC/ETH 具备完备期权市场）",
        "atm_iv_pct": _NA,
        "risk_reversal_25d_pct": _NA,
        "put_call_oi_ratio": _NA,
        "max_pain_price": _NA,
        "expiry": _NA,
    }
    rows = [r for r in (opt_rows or []) if isinstance(r, dict)]
    if official_put_call_ratio is not None:
        out["put_call_oi_ratio"] = round(_sf(official_put_call_ratio), 4)
    if not rows:
        return out

    fwd = _sf(forward_px) or _sf(rows[0].get("fwdPx"))
    if fwd <= 0:
        return out

    def _iv(row: Dict[str, Any]) -> float:
        for key in ("markVol", "bidVol", "askVol"):
            v = _sf(row.get(key))
            if v > 0:
                return v * 100.0
        return 0.0

    def _expiry_of(row: Dict[str, Any]) -> str:
        parts = str(row.get("instId", "")).split("-")
        return parts[2] if len(parts) > 2 else ""

    expiries = sorted({_expiry_of(r) for r in rows if _expiry_of(r)})
    if not expiries:
        return out
    expiry = expiries[0]
    near = [r for r in rows if _expiry_of(r) == expiry]

    atm_iv = 0.0
    best_dist = None
    call_25 = put_25 = 0.0
    best_call_dist = best_put_dist = None
    for r in near:
        delta = abs(_sf(r.get("delta")))
        iv = _iv(r)
        if iv <= 0:
            continue
        d = abs(delta - 0.5)
        if best_dist is None or d < best_dist:
            best_dist, atm_iv = d, iv
        is_call = str(r.get("instId", "")).endswith("-C")
        d25 = abs(delta - 0.25)
        if is_call and (best_call_dist is None or d25 < best_call_dist):
            best_call_dist, call_25 = d25, iv
        elif (not is_call) and (best_put_dist is None or d25 < best_put_dist):
            best_put_dist, put_25 = d25, iv

    out.update({
        "available": atm_iv > 0,
        "reason": "" if atm_iv > 0 else "期权链返回但缺少有效隐含波动率",
        "expiry": expiry,
        "atm_iv_pct": round(atm_iv, 4) if atm_iv > 0 else _NA,
        "risk_reversal_25d_pct": round(call_25 - put_25, 4) if (call_25 > 0 and put_25 > 0) else _NA,
    })
    out.update(compute_max_pain(oi_rows, forward_px=forward_px))
    return out


def summarize_liquidation_clusters(
    details: Optional[Sequence[Dict[str, Any]]],
    ct_val: float,
    price: float,
    *,
    top_n: int = 3,
) -> Dict[str, Any]:
    """把真实强平成交按价位分桶生成强平价位堆积摘要。"""
    out: Dict[str, Any] = {
        "liquidation_clusters": [],
        "liquidation_window_min": None,
        "liquidation_cluster_top": _NA,
    }
    rows = [d for d in (details or []) if isinstance(d, dict)]
    if not rows:
        return out
    cv = _sf(ct_val, 1.0) or 1.0
    px = _sf(price)
    band = max(px * 0.001, 1e-9) if px > 0 else 0.0
    buckets: Dict[Tuple[float, str], Dict[str, float]] = {}
    times: List[float] = []
    for d in rows:
        try:
            bk = float(d.get("bkPx") or 0.0)
            sz = float(d.get("sz") or 0.0)
        except (TypeError, ValueError) as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            continue
        if bk <= 0 or sz <= 0:
            continue
        side = str(d.get("posSide") or "").lower()
        key_px = round(bk / band) * band if band > 0 else bk
        slot = buckets.setdefault((key_px, side), {"usd": 0.0, "count": 0.0, "sz": 0.0, "px_sz": 0.0})
        slot["usd"] += sz * cv * bk
        slot["count"] += 1
        slot["sz"] += sz
        slot["px_sz"] += sz * bk
        try:
            times.append(float(d.get("time") or d.get("ts") or 0.0))
        except (TypeError, ValueError) as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
    if not buckets:
        return out
    ordered = sorted(buckets.items(), key=lambda kv: -kv[1]["usd"])[:top_n]
    clusters = []
    for k, v in ordered:
        avg_px = (v["px_sz"] / v["sz"]) if v["sz"] > 0 else k[0]
        clusters.append({
            "price": round(avg_px, 2),
            "side": k[1],
            "usd": round(v["usd"], 2),
            "count": int(v["count"]),
            "distance_pct": round((avg_px - px) / px * 100.0, 3) if px > 0 else None,
        })
    out["liquidation_clusters"] = clusters
    if times:
        span_ms = max(times) - min(times)
        out["liquidation_window_min"] = round(span_ms / 60000.0, 1)
    top = clusters[0]
    out["liquidation_cluster_top"] = (
        f"{top['price']}（{'多头' if top['side'] == 'long' else '空头'}强平 "
        f"{top['usd'] / 10000.0:.1f}万 U，距现价 {top['distance_pct']:+.2f}%）"
        if top.get("distance_pct") is not None else str(top["price"])
    )
    return out


def compute_btc_beta_and_residual(
    asset_closes_1h: Sequence[float],
    btc_closes_1h: Sequence[float],
    *,
    lookback_beta: int = 72,
    horizon_ret: int = 4,
    asset_ts_1h: Optional[Sequence[Any]] = None,
    btc_ts_1h: Optional[Sequence[Any]] = None,
) -> Dict[str, Any]:
    """计算标的相对 BTC 的 1H 滚动 OLS Beta 与正交 4H 残差动量（已收盘口径）。"""
    out: Dict[str, Any] = {
        "btc_beta": None,
        "ret_4h_pct": None,
        "residual_ret_4h_pct": None,
        "ret_24h_pct": None,
        "residual_ret_24h_pct": None,
    }
    a = [_sf(c) for c in (asset_closes_1h or []) if _sf(c) > 0]
    b = [_sf(c) for c in (btc_closes_1h or []) if _sf(c) > 0]
    if len(a) <= horizon_ret:
        return out
    ret_a_4h = (a[-1] - a[-1 - horizon_ret]) / a[-1 - horizon_ret] * 100.0
    out["ret_4h_pct"] = round(ret_a_4h, 3)
    ret_a_24h: Optional[float] = None
    if len(a) > 24:
        ret_a_24h = (a[-1] - a[-25]) / a[-25] * 100.0
        out["ret_24h_pct"] = round(ret_a_24h, 3)

    if len(b) <= horizon_ret:
        out["btc_beta"] = 1.0
        out["residual_ret_4h_pct"] = round(ret_a_4h, 3)
        if ret_a_24h is not None:
            out["residual_ret_24h_pct"] = round(ret_a_24h, 3)
        return out

    if len(a) == len(b) and all(abs(x - y) <= 1e-12 for x, y in zip(a[-6:], b[-6:])):
        out["btc_beta"] = 1.0
        out["residual_ret_4h_pct"] = 0.0
        if ret_a_24h is not None:
            out["residual_ret_24h_pct"] = 0.0
        return out

    sa: List[float] = []
    sb: List[float] = []
    if (
        asset_ts_1h is not None
        and btc_ts_1h is not None
        and len(asset_ts_1h) == len(asset_closes_1h)
        and len(btc_ts_1h) == len(btc_closes_1h)
    ):
        a_pairs = [(int(_sf(t)), _sf(c)) for t, c in zip(asset_ts_1h, asset_closes_1h) if _sf(c) > 0 and _sf(t) > 0]
        b_pairs = [(int(_sf(t)), _sf(c)) for t, c in zip(btc_ts_1h, btc_closes_1h) if _sf(c) > 0 and _sf(t) > 0]
        ra_map = {a_pairs[i][0]: (a_pairs[i][1] - a_pairs[i - 1][1]) / a_pairs[i - 1][1] for i in range(1, len(a_pairs))}
        rb_map = {b_pairs[i][0]: (b_pairs[i][1] - b_pairs[i - 1][1]) / b_pairs[i - 1][1] for i in range(1, len(b_pairs))}
        common_ts = sorted(set(ra_map) & set(rb_map))[-max(10, int(lookback_beta)):]
        sa = [ra_map[t] for t in common_ts]
        sb = [rb_map[t] for t in common_ts]

    if len(sa) < 10:
        ra = [(a[i] - a[i - 1]) / a[i - 1] for i in range(1, len(a))]
        rb = [(b[i] - b[i - 1]) / b[i - 1] for i in range(1, len(b))]
        m = min(len(ra), len(rb), max(10, int(lookback_beta)))
        sa = ra[-m:] if m >= 10 else []
        sb = rb[-m:] if m >= 10 else []

    m = len(sa)
    if m < 10:
        beta = 1.0
    else:
        mean_a = sum(sa) / m
        mean_b = sum(sb) / m
        var_b = sum((x - mean_b) ** 2 for x in sb)
        if var_b <= 1e-14:
            beta = 1.0
        else:
            cov = sum((sa[i] - mean_a) * (sb[i] - mean_b) for i in range(m))
            beta = max(0.0, min(2.5, cov / var_b))

    ret_b_4h = (b[-1] - b[-1 - horizon_ret]) / b[-1 - horizon_ret] * 100.0
    out["btc_beta"] = round(beta, 3)
    out["residual_ret_4h_pct"] = round(ret_a_4h - beta * ret_b_4h, 3)
    if ret_a_24h is not None and len(b) > 24:
        ret_b_24h = (b[-1] - b[-25]) / b[-25] * 100.0
        out["residual_ret_24h_pct"] = round(ret_a_24h - beta * ret_b_24h, 3)
    return out


def compute_rv_compression(
    closes_1h: Sequence[float],
    *,
    short_win: int = 6,
    long_win: int = 72,
) -> Optional[float]:
    """计算短长实现波动率比（`RV_6h / RV_72h`）。"""
    vals = [_sf(c) for c in (closes_1h or []) if _sf(c) > 0]
    if len(vals) < max(short_win + 2, 24):
        return None
    rets = [(vals[i] - vals[i - 1]) / vals[i - 1] for i in range(1, len(vals))]
    l_seg = rets[-min(len(rets), int(long_win)):]
    s_seg = rets[-int(short_win):]
    if len(l_seg) < 12 or len(s_seg) < 4:
        return None
    mean_l = sum(l_seg) / len(l_seg)
    mean_s = sum(s_seg) / len(s_seg)
    std_l = (sum((r - mean_l) ** 2 for r in l_seg) / len(l_seg)) ** 0.5
    std_s = (sum((r - mean_s) ** 2 for r in s_seg) / len(s_seg)) ** 0.5
    if std_l <= 1e-10:
        return None
    return round(std_s / std_l, 3)


def compute_spot_perp_basis_bps(swap_px: float, spot_or_index_px: float) -> Optional[float]:
    """永续合约相对现货/指数基差（bps）：`(swap - spot) / spot * 10000`。"""
    s = _sf(swap_px)
    i = _sf(spot_or_index_px)
    if s <= 0 or i <= 0:
        return None
    return round((s - i) / i * 10000.0, 2)


def assign_cross_sectional_rs_rank(
    instruments_factors: Sequence[Dict[str, Any]],
    *,
    btc_closes_1h: Optional[Sequence[float]] = None,
) -> None:
    """对标的池统一补充 BTC Beta、4H 残差动量及横截面 RS 排名（1 = 最强）。"""
    btc_series = list(btc_closes_1h or [])
    btc_ts_series: Optional[List[Any]] = None
    if not btc_series:
        for f in instruments_factors:
            nm = str(f.get("name") or f.get("instId") or "").upper()
            if nm == "BTC" or nm.startswith("BTC-"):
                rs_blk = f.get("relative_strength") or {}
                if isinstance(rs_blk, dict) and rs_blk.get("_closes_1h"):
                    btc_series = list(rs_blk["_closes_1h"])
                    if rs_blk.get("_closes_1h_ts"):
                        btc_ts_series = list(rs_blk["_closes_1h_ts"])
                    break

    scored_entries: List[Tuple[float, Dict[str, Any]]] = []
    for f in instruments_factors:
        rs = f.setdefault("relative_strength", {})
        closes_raw = rs.pop("_closes_1h", None) or []
        closes_ts_raw = rs.pop("_closes_1h_ts", None)
        if closes_raw:
            rv_ratio = compute_rv_compression(closes_raw)
            if rv_ratio is not None:
                rs["rv_ratio_6h_72h"] = rv_ratio
            beta_res = compute_btc_beta_and_residual(
                closes_raw,
                btc_series,
                asset_ts_1h=closes_ts_raw,
                btc_ts_1h=btc_ts_series,
            )
            for k, v in beta_res.items():
                if v is not None:
                    rs[k] = v
        res_ret = rs.get("residual_ret_24h_pct")
        if res_ret is None:
            res_ret = rs.get("residual_ret_4h_pct")
        if res_ret is not None:
            scored_entries.append((_sf(res_ret), f))

    scored_entries.sort(key=lambda kv: kv[0], reverse=True)
    total = len(scored_entries)
    for idx, (_val, f) in enumerate(scored_entries, start=1):
        rs = f.setdefault("relative_strength", {})
        rs["rs_rank"] = idx
        rs["pool_size"] = total


def _calc_ema_last(values: Sequence[float], period: int) -> Optional[float]:
    vals = [_sf(v) for v in (values or []) if _sf(v) > 0]
    if len(vals) < max(2, int(period)):
        return None
    k = 2.0 / (period + 1.0)
    ema = sum(vals[:period]) / period
    for v in vals[period:]:
        ema = v * k + ema * (1.0 - k)
    return ema


def _summarize_closed_bars(
    raw_bars_newest_first: Sequence[Sequence[Any]],
    *,
    max_bars: int = 3,
    label: str = "1H",
) -> str:
    rows = [r for r in (raw_bars_newest_first or []) if isinstance(r, (list, tuple)) and len(r) >= 5]
    if not rows:
        return ""
    start_idx = 0
    if len(rows) > max_bars:
        if len(rows[0]) > 8 and str(rows[0][8]) == "0":
            start_idx = 1
        elif len(rows[0]) <= 8:
            start_idx = 1
    closed = rows[start_idx:start_idx + max_bars]
    if not closed:
        return ""

    vols = []
    for r in rows[start_idx:start_idx + max_bars + 5]:
        v = _sf(r[5] if len(r) > 5 else (r[4] if len(r) == 5 else 0.0))
        if v > 0:
            vols.append(v)
    base_vol = (sum(vols[-5:]) / len(vols[-5:])) if vols else 0.0

    parts: List[str] = []
    ordered = list(reversed(closed))
    total_b = len(ordered)
    for idx, r in enumerate(ordered):
        if len(r) >= 6:
            o, h, low_px, c = _sf(r[1]), _sf(r[2]), _sf(r[3]), _sf(r[4])
            v = _sf(r[5])
        else:
            o, h, low_px, c = _sf(r[0]), _sf(r[1]), _sf(r[2]), _sf(r[3])
            v = _sf(r[4])
        if o <= 0 or c <= 0 or h < low_px:
            continue
        chg = (c - o) / o * 100.0
        span = max(h - low_px, 1e-12)
        body_pct = int(round(abs(c - o) / span * 100.0))
        upper_wick = int(round(max(0.0, h - max(o, c)) / span * 100.0))
        lower_wick = int(round(max(0.0, min(o, c) - low_px) / span * 100.0))
        wick_tag = f"下影{lower_wick}%" if lower_wick >= upper_wick else f"上影{upper_wick}%"
        vol_tag = f",量{v / base_vol:.1f}x" if base_vol > 0 and v > 0 else ""
        offset = -(total_b - idx)
        parts.append(f"{label}[{offset}]:{chg:+.2f}%(体{body_pct}%,{wick_tag}{vol_tag})")
    return " | ".join(parts)


def compute_structural_anchors(
    *,
    closes_1h: Optional[Sequence[float]] = None,
    highs_1h: Optional[Sequence[float]] = None,
    lows_1h: Optional[Sequence[float]] = None,
    raw_1h: Optional[Sequence[Sequence[Any]]] = None,
    raw_15m: Optional[Sequence[Sequence[Any]]] = None,
    closes_4h: Optional[Sequence[float]] = None,
    highs_4h: Optional[Sequence[float]] = None,
    lows_4h: Optional[Sequence[float]] = None,
    price: float = 0.0,
    atr_1h: float = 0.0,
    sl_atr_mult: float = 2.0,
    min_rr: float = 2.0,
    max_rr: float = 3.5,
) -> Dict[str, Any]:
    """计算提示词所需真实结构位（EMA21/55/200、1H/4H摆动高低、近3柱摘要、候选锚定区间）。"""
    out: Dict[str, Any] = {}
    px = _sf(price)
    c1 = [_sf(v) for v in (closes_1h or []) if _sf(v) > 0]
    h1 = [_sf(v) for v in (highs_1h or []) if _sf(v) > 0]
    l1 = [_sf(v) for v in (lows_1h or []) if _sf(v) > 0]

    for period, key in ((21, "ema21_1h"), (55, "ema55_1h"), (200, "ema200_1h")):
        val = _calc_ema_last(c1, period)
        if val is not None:
            out[key] = round(val, 6)
            if px > 0 and period in (21, 55):
                out[f"{key}_dev_pct"] = round((px - val) / val * 100.0, 2)

    if len(h1) >= 10 and len(l1) >= 10:
        w15 = min(len(h1), 15)
        out["swing_high_1h_15"] = round(max(h1[-w15:]), 6)
        out["swing_low_1h_15"] = round(min(l1[-w15:]), 6)
    if len(h1) >= 30 and len(l1) >= 30:
        w48 = min(len(h1), 48)
        out["swing_high_1h_48"] = round(max(h1[-w48:]), 6)
        out["swing_low_1h_48"] = round(min(l1[-w48:]), 6)

    c4 = [_sf(v) for v in (closes_4h or []) if _sf(v) > 0]
    h4 = [_sf(v) for v in (highs_4h or []) if _sf(v) > 0]
    l4 = [_sf(v) for v in (lows_4h or []) if _sf(v) > 0]
    ema21_4h = _calc_ema_last(c4, 21)
    if ema21_4h is not None:
        out["ema21_4h"] = round(ema21_4h, 6)
        if px > 0:
            out["ema21_4h_dev_pct"] = round((px - ema21_4h) / ema21_4h * 100.0, 2)
    if len(h4) >= 6 and len(l4) >= 6:
        out["swing_high_4h"] = round(max(h4[-min(len(h4), 24):]), 6)
        out["swing_low_4h"] = round(min(l4[-min(len(l4), 24):]), 6)

    if raw_1h:
        s1h = _summarize_closed_bars(raw_1h, max_bars=3, label="1H")
        if s1h:
            out["bar_summary_1h"] = s1h
    if raw_15m:
        s15 = _summarize_closed_bars(raw_15m, max_bars=3, label="15M")
        if s15:
            out["bar_summary_15m"] = s15

    atr_v = _sf(atr_1h)
    sl_m = max(0.8, _sf(sl_atr_mult, 2.0))
    rr_target = max(1.5, min(_sf(max_rr, 3.5), _sf(min_rr, 2.0) + 0.3))
    if px > 0 and atr_v > 0:
        sl_dist = atr_v * sl_m
        tp_dist = sl_dist * rr_target
        ema21 = _sf(out.get("ema21_1h"))
        sw_lo = _sf(out.get("swing_low_1h_15"))
        sw_hi = _sf(out.get("swing_high_1h_15"))

        long_entry = round(
            ema21 if (ema21 > 0 and ema21 <= px and (px - ema21) <= atr_v * 1.2)
            else max(px - atr_v * 0.25, px * 0.996),
            8,
        )
        long_sl_cand = long_entry - sl_dist
        if sw_lo > 0 and sw_lo < long_entry and (long_entry - sw_lo) <= sl_dist * 1.35:
            long_sl_cand = min(long_sl_cand, sw_lo - atr_v * 0.25)
        long_tp_cand = long_entry + max(tp_dist, (long_entry - long_sl_cand) * _sf(min_rr, 2.0))
        out["long_anchor"] = {
            "entry": long_entry,
            "sl": round(long_sl_cand, 8),
            "tp": round(long_tp_cand, 8),
        }

        short_entry = round(
            ema21 if (ema21 > 0 and ema21 >= px and (ema21 - px) <= atr_v * 1.2)
            else min(px + atr_v * 0.25, px * 1.004),
            8,
        )
        short_sl_cand = short_entry + sl_dist
        if sw_hi > 0 and sw_hi > short_entry and (sw_hi - short_entry) <= sl_dist * 1.35:
            short_sl_cand = max(short_sl_cand, sw_hi + atr_v * 0.25)
        short_tp_cand = short_entry - max(tp_dist, (short_sl_cand - short_entry) * _sf(min_rr, 2.0))
        if short_tp_cand > 0:
            out["short_anchor"] = {
                "entry": short_entry,
                "sl": round(short_sl_cand, 8),
                "tp": round(short_tp_cand, 8),
            }
    return out
