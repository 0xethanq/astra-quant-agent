"""Cached factor snapshot indexing and offline package assembly."""
from __future__ import annotations

import json
import os
import time
from typing import Any, Callable, Dict, Optional

from astra_backend.math_utils import safe_float

QUANT_FACTOR_TIERS = (
    "trend_momentum",
    "volatility_channel",
    "volume_money_flow",
    "microstructure",
    "smart_money_derivatives",
    "volume_profile",
    "options_structure",
)

FOUR_STATE_REGIMES = {
    "TREND_EXPANSION",
    "SQUEEZE_BREAKOUT",
    "CHOP_MEAN_REVERSION",
    "VOL_SHOCK_CHAOS",
}


def load_factor_snapshot_index_impl(
    *,
    path: Optional[str] = None,
    max_age_seconds: Optional[float] = None,
    default_path_fn: Callable[[], str],
) -> Dict[str, Dict[str, Any]]:
    """Read factor snapshot once and index entries by ``instId``."""
    target = path or default_path_fn()
    try:
        with open(target, "r", encoding="utf-8") as f:
            snap = json.load(f)
    except Exception:
        return {}
    if not isinstance(snap, dict):
        return {}
    if max_age_seconds is not None:
        now = time.time()
        ts_val: Optional[float] = None
        raw_ts = snap.get("timestamp")
        if raw_ts is not None:
            try:
                ts_val = float(raw_ts)
            except (TypeError, ValueError):
                ts_val = None
        if ts_val is None or ts_val <= 0:
            try:
                ts_val = os.path.getmtime(target)
            except OSError:
                return {}
        age = now - ts_val
        if age < -60.0 or age > float(max_age_seconds):
            return {}
    instruments = snap.get("instruments")
    if not isinstance(instruments, list):
        return {}
    index: Dict[str, Dict[str, Any]] = {}
    for entry in instruments:
        if isinstance(entry, dict) and entry.get("instId"):
            index[str(entry["instId"])] = entry
    return index


def build_package_from_cached_sources_impl(
    item: Dict[str, Any],
    *,
    prefetched_factor: Optional[Dict[str, Any]] = None,
    snapshot_entry: Optional[Dict[str, Any]] = None,
    enrich_anchors_fn: Callable[[Dict[str, Any]], None],
) -> Optional[Dict[str, Any]]:
    """Assemble an instrument package from prefetched factors and factor snapshot."""
    if not isinstance(item, dict) or not item.get("instId"):
        return None
    if not isinstance(prefetched_factor, dict) or not prefetched_factor.get("market_data_valid"):
        return None
    if not isinstance(snapshot_entry, dict):
        return None

    tm = snapshot_entry.get("trend_momentum")
    ms = snapshot_entry.get("microstructure")
    smd = snapshot_entry.get("smart_money_derivatives")
    if not (isinstance(tm, dict) and isinstance(ms, dict) and isinstance(smd, dict)):
        return None

    vc = snapshot_entry.get("volatility_channel") if isinstance(snapshot_entry.get("volatility_channel"), dict) else {}
    mf = snapshot_entry.get("volume_money_flow") if isinstance(snapshot_entry.get("volume_money_flow"), dict) else {}

    try:
        price = float(prefetched_factor.get("price") or 0.0)
    except (TypeError, ValueError):
        return None
    if price <= 0:
        return None

    try:
        bid_px = float(prefetched_factor.get("bidPx") or ms.get("bid_px") or price)
        ask_px = float(prefetched_factor.get("askPx") or ms.get("ask_px") or price)
    except (TypeError, ValueError):
        return None
    if bid_px <= 0 or ask_px < bid_px:
        return None

    t1_bull = prefetched_factor.get("trend_1h_bullish")
    t1_bear = prefetched_factor.get("trend_1h_bearish")
    if t1_bull is None and t1_bear is None:
        return None
    if t1_bull and not t1_bear:
        structure_1h = "1H_SWING_BULL"
    elif t1_bear and not t1_bull:
        structure_1h = "1H_SWING_BEAR"
    else:
        structure_1h = "1H_SWING_CHOP"

    t4_bull = prefetched_factor.get("trend_4h_bullish")
    t4_bear = prefetched_factor.get("trend_4h_bearish")
    if t4_bull is None and t4_bear is None:
        return None
    if t4_bull and not t4_bear:
        macro_4h = "4H_MACRO_BULL (大级别多头通道)"
    elif t4_bear and not t4_bull:
        macro_4h = "4H_MACRO_BEAR (大级别空头承压)"
    else:
        macro_4h = "4H_MACRO_RANGE (大级别区间震荡)"

    adx_val = tm.get("adx_1h")
    try:
        adx_v = float(adx_val or 0.0)
    except (TypeError, ValueError):
        adx_v = 0.0

    if "BULL" in macro_4h and "BULL" in structure_1h and adx_v >= 20.0:
        market_regime: Optional[str] = "STRONG_TREND_BULL"
    elif "BEAR" in macro_4h and "BEAR" in structure_1h and adx_v >= 20.0:
        market_regime = "STRONG_TREND_BEAR"
    elif "RANGE" in macro_4h or "CHOP" in structure_1h or (0.0 < adx_v < 20.0):
        market_regime = "CHOP_RANGE"
    else:
        market_regime = "TRANSITION"

    atr_1h = round(float(prefetched_factor.get("atr_1h") or vc.get("atr_1h") or 0.0), 4)
    atr_15m = round(float(prefetched_factor.get("atr_15m") or 0.0), 4)
    atr = atr_1h if atr_1h > 0 else round(float(prefetched_factor.get("atr") or 0.0), 4)

    rsi_15m = tm.get("rsi_15m") if tm.get("rsi_15m") is not None else prefetched_factor.get("rsi")
    rsi_1h = tm.get("rsi_1h")
    vwap_bias = tm.get("vwap_bias_pct") if tm.get("vwap_bias_pct") is not None else prefetched_factor.get("vwap_bias")
    macd_hist = tm.get("macd_hist") if tm.get("macd_hist") is not None else prefetched_factor.get("macd_hist")
    macd_accel = tm.get("macd_accel") if tm.get("macd_accel") is not None else prefetched_factor.get("macd_accel")
    vol_ratio = prefetched_factor.get("vol_ratio") if prefetched_factor.get("vol_ratio") is not None else mf.get("vol_ratio")
    obv_flow = prefetched_factor.get("obv_flow") or mf.get("obv_flow") or "NEUTRAL"

    chg24h = snapshot_entry.get("chg24h")
    if chg24h is None:
        chg24h = prefetched_factor.get("change24h", 0.0)

    if smd.get("available"):
        smart_money = {
            "available": True,
            "weighted_long_pct": smd.get("weighted_long_pct", "--"),
            "net_flow_usdt": smd.get("smart_money_flow_usd", mf.get("taker_net_usd", "--")),
            "avg_long_entry": smd.get("avg_long_entry", "--"),
            "avg_short_entry": smd.get("avg_short_entry", "--"),
            "top_win_rate": smd.get("top_win_rate", "--"),
        }
    else:
        smart_money = {
            "available": False,
            "reason": "Top100 加权多空比/净流无公开 V5 等价接口；持仓方向证据改用 OKX 官方 top-trader 的精英账户比/精英持仓比（见 T0 衍生品梯队）",
            "weighted_long_pct": "--",
            "net_flow_usdt": "--",
            "avg_long_entry": "--",
            "avg_short_entry": "--",
            "top_win_rate": "--",
        }

    quant_factors = {
        tier: snapshot_entry[tier]
        for tier in QUANT_FACTOR_TIERS
        if isinstance(snapshot_entry.get(tier), dict)
    }

    pkg: Dict[str, Any] = {
        "instId": str(item["instId"]),
        "name": str(item.get("name") or prefetched_factor.get("name") or ""),
        "ccy": str(item.get("ccy") or ""),
        "type": item.get("type", prefetched_factor.get("type", "crypto")),
        "precision": item.get("precision", prefetched_factor.get("precision", 4)),
        "tier": prefetched_factor.get("tier") or item.get("tier", "tier_2_momentum"),
        "sl_atr_mult": prefetched_factor.get("sl_atr_mult") if prefetched_factor.get("sl_atr_mult") is not None else item.get("sl_atr_mult"),
        "price": price,
        "chg24h": chg24h,
        "bidPx": bid_px,
        "askPx": ask_px,
        "fundingRate": smd.get("funding_rate_pct") if smd.get("funding_rate_pct") is not None else "--",
        "funding_rate_available": smd.get("funding_rate_pct") is not None,
        "oiUsd": smd.get("oi_usd") or "--",
        "vol24h": prefetched_factor.get("vol24h", 0.0),
        "lsRatio": smd.get("long_short_ratio") if smd.get("long_short_ratio") is not None else "--",
        "takerNetUsd": mf.get("taker_net_usd") or "--",
        "spread_bps": ms.get("spread_bps") if ms.get("spread_bps") is not None else "--",
        "atr": atr,
        "atr_1h": atr_1h,
        "atr_15m": atr_15m,
        "rsi": rsi_15m if rsi_15m is not None else 50.0,
        "rsi_15m": rsi_15m,
        "rsi_1h": rsi_1h,
        "vwap_bias": vwap_bias if vwap_bias is not None else 0.0,
        "macd_hist": macd_hist if macd_hist is not None else 0.0,
        "macd_accel": macd_accel if macd_accel is not None else 0.0,
        "vol_ratio": vol_ratio,
        "obv_flow": obv_flow,
        "adx_1h": adx_val if adx_val is not None else 0.0,
        "structure_1h": structure_1h,
        "macro_4h": macro_4h,
        "market_regime": market_regime,
        "range_setup_15m": prefetched_factor.get("range_setup_15m"),
        "range_bars_15m": prefetched_factor.get("range_bars_15m") or [],
        "bars_1h": prefetched_factor.get("bars_1h") or [],
        "trend_4h_bar_open_ms": prefetched_factor.get("trend_4h_bar_open_ms"),
        "entry_watch_closes": [
            (int(safe_float(bar[0])), safe_float(bar[4]))
            for bar in (prefetched_factor.get("range_bars_15m") or ())[-12:]
        ],
        "smart_money": smart_money,
        "quant_factors": quant_factors,
        "recent_15m": [],
        "recent_1h": [],
        "recent_4h": [],
        "data_quality": "valid",
        "source": "cached_prefetched_and_snapshot",
    }
    for spec_key in ("ctVal", "minSz", "lotSz", "tickSz", "max_leverage", "trend_guard_4h", "position"):
        val = prefetched_factor.get(spec_key)
        if val is None:
            val = item.get(spec_key)
        if val is not None:
            pkg[spec_key] = val
    for meta_key in ("composite_alpha_score", "signal_recommendation",
                     "relative_strength", "structural_anchors", "macro_overlay"):
        if snapshot_entry.get(meta_key) is not None:
            pkg[meta_key] = snapshot_entry[meta_key]
    snap_mr = str(snapshot_entry.get("market_regime") or "").strip()
    if snap_mr in FOUR_STATE_REGIMES:
        pkg["market_regime_4state"] = snap_mr
        pkg["market_regime"] = snap_mr
    features_4h = {
        "bars_4h": int(tm.get("bars_4h") or 0),
        "close_4h": tm.get("close_4h"),
        "atr_4h": vc.get("atr_4h") if vc.get("atr_4h") is not None else prefetched_factor.get("atr_4h"),
        "atr_4h_pct": vc.get("atr_4h_pct") if vc.get("atr_4h_pct") is not None else prefetched_factor.get("atr_4h_pct"),
        "rsi_4h": tm.get("rsi_4h") if tm.get("rsi_4h") is not None else prefetched_factor.get("rsi_4h"),
        "ema21_4h": tm.get("ema21_4h") if tm.get("ema21_4h") is not None else prefetched_factor.get("ema21_4h"),
        "ema55_4h": tm.get("ema55_4h") if tm.get("ema55_4h") is not None else prefetched_factor.get("ema55_4h"),
        "ret_3d_pct": tm.get("ret_3d_pct") if tm.get("ret_3d_pct") is not None else prefetched_factor.get("ret_3d_pct"),
        "ret_14d_pct": tm.get("ret_14d_pct") if tm.get("ret_14d_pct") is not None else prefetched_factor.get("ret_14d_pct"),
        "donchian_high_60_4h": tm.get("donchian_high_60_4h") if tm.get("donchian_high_60_4h") is not None else prefetched_factor.get("donchian_high_60_4h"),
        "donchian_low_60_4h": tm.get("donchian_low_60_4h") if tm.get("donchian_low_60_4h") is not None else prefetched_factor.get("donchian_low_60_4h"),
    }
    for level_key in ("tp_resistance_4h", "tp_support_4h"):
        levels = prefetched_factor.get(level_key)
        features_4h[level_key] = levels if levels is not None else tm.get(level_key)
    pkg["features_4h"] = features_4h
    for k4, v4 in features_4h.items():
        if v4 is not None:
            pkg[k4] = v4
    enrich_anchors_fn(pkg)
    return pkg
