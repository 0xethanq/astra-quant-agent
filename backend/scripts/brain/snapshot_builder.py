"""Canonical Market Snapshot v2 builder shared across live brain, replay, and shadow."""
from __future__ import annotations

import hashlib
import json
import time
from typing import Any, Dict, List, Optional

from astra_backend.math_utils import safe_float

__all__ = [
    "SCHEMA_VERSION",
    "build_canonical_market_snapshot",
    "compute_thesis_drift",
    "render_snapshot_delta_section",
]

SCHEMA_VERSION = "canonical_market_snapshot_v2"


def _opt_num(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, str) and val.strip() in ("", "--", "N/A", "null", "None"):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if num == num and num not in (float("inf"), float("-inf")) else None


def _norm_pos_side(pos: Dict[str, Any]) -> str:
    raw_side = str(pos.get("side") or "").strip().lower()
    raw_ps = str(pos.get("posSide", "net")).strip().lower()
    signed_raw = _opt_num(pos.get("size_signed"))
    if signed_raw is None:
        signed_raw = _opt_num(pos.get("pos")) or 0.0
    if "short" in raw_side or ("short" in raw_ps and raw_ps != "net") or signed_raw < 0:
        return "short"
    return "long"


def _extract_btc_beta(pkg: Optional[Dict[str, Any]]) -> float:
    if not isinstance(pkg, dict):
        return 1.0
    rs = pkg.get("relative_strength") if isinstance(pkg.get("relative_strength"), dict) else {}
    beta = _opt_num(rs.get("btc_beta"))
    if beta is None:
        mc = pkg.get("macro_cross") if isinstance(pkg.get("macro_cross"), dict) else {}
        beta = _opt_num(mc.get("btc_beta_72h"))
    return float(beta if beta is not None else 1.0)


def _norm_notional_usd(pos: Dict[str, Any], pkg: Optional[Dict[str, Any]]) -> float:
    explicit = _opt_num(pos.get("notionalUsd"))
    if explicit is None:
        explicit = _opt_num(pos.get("notional"))
    if explicit is not None and abs(explicit) > 0:
        return round(abs(explicit), 4)
    sz = abs(_opt_num(pos.get("pos")) or _opt_num(pos.get("amount")) or 0.0)
    ct_val = _opt_num(pos.get("ctVal")) or _opt_num(pos.get("ct_val"))
    if ct_val is None and isinstance(pkg, dict):
        ct_val = _opt_num(pkg.get("ctVal"))
    ct_eff = ct_val if (ct_val is not None and ct_val > 0) else 1.0
    px = (
        _opt_num(pos.get("markPx"))
        or _opt_num(pos.get("mark_price"))
        or _opt_num(pos.get("avgPx"))
        or _opt_num(pos.get("entry_price"))
        or (_opt_num((pkg or {}).get("price")) if isinstance(pkg, dict) else None)
        or 0.0
    )
    return round(sz * ct_eff * max(0.0, px), 4)


def compute_thesis_drift(
    position: Dict[str, Any],
    pkg: Optional[Dict[str, Any]],
    *,
    as_of_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """Compute pre-chewed holding health & hypothesis drift metrics for a live position."""
    pos = position if isinstance(position, dict) else {}
    pkg_d = pkg if isinstance(pkg, dict) else {}
    side = _norm_pos_side(pos)
    sign = 1.0 if side == "long" else -1.0

    entry_px = _opt_num(pos.get("entryPx")) or _opt_num(pos.get("avgPx")) or _opt_num(pos.get("entry_price"))
    init_sl = _opt_num(pos.get("initialStopPx")) or _opt_num(pos.get("initial_sl_px"))
    cur_px = (
        _opt_num(pos.get("markPx"))
        or _opt_num(pos.get("mark_price"))
        or _opt_num(pkg_d.get("price"))
    )
    hwm = _opt_num(pos.get("highWaterMark"))
    lwm = _opt_num(pos.get("lowWaterMark"))

    r_denom = None
    if entry_px and init_sl and abs(entry_px - init_sl) > 0:
        r_denom = abs(entry_px - init_sl)

    unrealized_r: Optional[float] = None
    mfe_r: Optional[float] = None
    mae_r: Optional[float] = None
    give_back_r: Optional[float] = None

    if r_denom and entry_px and cur_px and cur_px > 0:
        unrealized_r = round(sign * (cur_px - entry_px) / r_denom, 4)
        fav_px = hwm if side == "long" else lwm
        adv_px = lwm if side == "long" else hwm
        if fav_px is not None and fav_px > 0:
            mfe_r = round(sign * (fav_px - entry_px) / r_denom, 4)
        if adv_px is not None and adv_px > 0:
            mae_r = round(sign * (adv_px - entry_px) / r_denom, 4)
        if mfe_r is not None and mfe_r > 0:
            give_back_r = round(max(0.0, mfe_r - unrealized_r), 4)

    hold_hours: Optional[float] = None
    entry_ts_raw = _opt_num(pos.get("entryTs")) or _opt_num(pos.get("open_ts_ms"))
    entry_sec = 0.0
    if entry_ts_raw and entry_ts_raw > 0:
        entry_sec = entry_ts_raw / 1000.0 if entry_ts_raw > 1e12 else entry_ts_raw
        now_sec = (float(as_of_ms) / 1000.0) if as_of_ms else time.time()
        hold_hours = round(max(0.0, (now_sec - entry_sec) / 3600.0), 2)

    stop_px = (
        _opt_num(pos.get("trailingStopPx"))
        or _opt_num(pos.get("trailingSl"))
        or _opt_num(pos.get("current_sl_px"))
        or init_sl
    )
    atr_val = _opt_num(pkg_d.get("atr_1h")) or _opt_num(pkg_d.get("atr")) or _opt_num(pos.get("atr"))
    dist_to_stop_atr: Optional[float] = None
    if cur_px and cur_px > 0 and stop_px and stop_px > 0 and atr_val and atr_val > 0:
        dist = (cur_px - stop_px) if side == "long" else (stop_px - cur_px)
        dist_to_stop_atr = round(dist / atr_val, 3)

    entry_regime = str(pos.get("entry_regime") or "").strip() or None
    current_regime = str(pos.get("current_regime") or pkg_d.get("market_regime") or "").strip() or None
    regime_migrated = bool(entry_regime and current_regime and entry_regime != current_regime)

    struct_1h = str(pkg_d.get("structure_1h") or "").upper()
    structure_1h_flipped = bool(
        (side == "long" and "BEAR" in struct_1h)
        or (side == "short" and "BULL" in struct_1h)
    )

    qf = pkg_d.get("quant_factors") if isinstance(pkg_d.get("quant_factors"), dict) else {}
    vmf = qf.get("volume_money_flow") if isinstance(qf.get("volume_money_flow"), dict) else {}
    cvd_1h = _opt_num(vmf.get("cvd_1h_usd"))
    cvd_flipped = bool(
        cvd_1h is not None
        and ((side == "long" and cvd_1h < 0) or (side == "short" and cvd_1h > 0))
    )

    entry_score = _opt_num(pos.get("entry_score"))
    live_score = _opt_num(pos.get("live_alpha_score"))
    if live_score is None:
        live_score = _opt_num(pkg_d.get("composite_alpha_score")) or _opt_num(qf.get("composite_alpha_score"))
    alpha_delta = (
        round(live_score - entry_score, 2)
        if (entry_score is not None and live_score is not None)
        else None
    )

    from scripts.trader.holding_health import holding_health

    health = holding_health(
        {**pos, "entryPx": entry_px, "initialStopPx": init_sl, "entryTs": entry_sec},
        mark=cur_px or 0.0, is_long=side == "long",
        now=(float(as_of_ms) / 1000.0) if as_of_ms else time.time(),
        atr_1h=_opt_num(pkg_d.get("atr_1h")) or 0.0,
    )
    if (structure_1h_flipped and cvd_flipped) or (dist_to_stop_atr is not None and dist_to_stop_atr <= 0.25):
        severity = "INVALIDATED"
    elif (
        structure_1h_flipped
        or cvd_flipped
        or regime_migrated
        or health["position_stagnation"]
        or health["adverse_reversal_warning"]
        or (give_back_r is not None and give_back_r >= 0.65)
    ):
        severity = "WARNING"
    else:
        severity = "NONE"

    return {
        "side": side,
        "unrealized_r": unrealized_r,
        "mfe_r": mfe_r,
        "mae_r": mae_r,
        "give_back_r": give_back_r,
        "hold_hours": hold_hours,
        "max_hold_hours": health["max_hold_hours"],
        "position_stagnation": health["position_stagnation"],
        "time_stop_due": health["time_stop_due"],
        "adverse_reversal_warning": health["adverse_reversal_warning"],
        "profit_giveback_warning": health["profit_giveback_warning"],
        "dist_to_stop_atr": dist_to_stop_atr,
        "entry_regime": entry_regime,
        "current_regime": current_regime,
        "regime_migrated": regime_migrated,
        "structure_1h_flipped": structure_1h_flipped,
        "cvd_flipped": cvd_flipped,
        "alpha_delta": alpha_delta,
        "drift_severity": severity,
    }


def _instrument_data_availability(
    pkg: Dict[str, Any],
    *,
    has_news: bool,
) -> Dict[str, bool]:
    qf = pkg.get("quant_factors") if isinstance(pkg.get("quant_factors"), dict) else {}
    smd = qf.get("smart_money_derivatives") if isinstance(qf.get("smart_money_derivatives"), dict) else {}
    vmf = qf.get("volume_money_flow") if isinstance(qf.get("volume_money_flow"), dict) else {}
    ms = qf.get("microstructure") if isinstance(qf.get("microstructure"), dict) else {}
    op = qf.get("options_structure") if isinstance(qf.get("options_structure"), dict) else {}

    candles_ok = (
        pkg.get("data_quality") == "valid"
        or bool(pkg.get("macro_4h") and pkg.get("structure_1h"))
        or bool(pkg.get("recent_1h") or pkg.get("features_4h"))
    )
    price = _opt_num(pkg.get("price")) or 0.0
    bid = _opt_num(pkg.get("bidPx")) or 0.0
    ask = _opt_num(pkg.get("askPx")) or 0.0
    bbo_ok = price > 0 and bid > 0 and ask >= bid

    derivatives_ok = bool(
        smd.get("available")
        or pkg.get("funding_rate_available")
        or _opt_num(smd.get("oi_usd")) is not None
        or _opt_num(pkg.get("fundingRate")) is not None
    )
    orderflow_ok = bool(
        _opt_num(vmf.get("cvd_1h_usd")) is not None
        or _opt_num(vmf.get("taker_buy_sell_ratio")) is not None
        or (pkg.get("takerNetUsd") not in (None, "", "--", "N/A"))
    )
    options_ok = str(op.get("available", "")).lower() == "true" or bool(op.get("available") is True)
    micro_ok = bool(
        ms.get("available")
        or _opt_num(ms.get("spread_bps")) is not None
        or _opt_num(pkg.get("spread_bps")) is not None
    )
    return {
        "candles": candles_ok,
        "bbo": bbo_ok,
        "derivatives": derivatives_ok,
        "orderflow": orderflow_ok,
        "options": options_ok,
        "microstructure": micro_ok,
        "news": has_news,
    }


def _compute_pool_macro_fallback(packages: List[Dict[str, Any]]) -> Dict[str, Any]:
    for pk in packages:
        mo = pk.get("macro_overlay") or pk.get("pool_macro")
        if isinstance(mo, dict) and mo:
            return dict(mo)
    btc_4h = "--"
    bull_n = 0
    valid_n = 0
    for pk in packages:
        m4 = str(pk.get("macro_4h") or "")
        nm = str(pk.get("name") or pk.get("instId") or "").upper()
        if nm.startswith("BTC") and m4:
            btc_4h = "BULL" if "BULL" in m4 else ("BEAR" if "BEAR" in m4 else "RANGE")
        if m4:
            valid_n += 1
            if "BULL" in m4:
                bull_n += 1
    bull_pct = round(bull_n / valid_n * 100.0, 1) if valid_n else None
    tone = "BALANCED"
    if bull_pct is not None:
        tone = "RISK_ON" if bull_pct >= 60.0 else ("RISK_OFF" if bull_pct <= 35.0 else "BALANCED")
    return {
        "btc_4h_regime": btc_4h,
        "pool_bull_pct": bull_pct,
        "macro_risk_tone": tone,
        "btc_25d_skew": None,
    }


def build_canonical_market_snapshot(
    *,
    account_key: str = "default",
    venue: str = "okx",
    environment: str = "unknown",
    as_of_ms: Optional[int] = None,
    packages: Optional[List[Dict[str, Any]]] = None,
    active_positions: Optional[List[Dict[str, Any]]] = None,
    pending_orders: Optional[List[Dict[str, Any]]] = None,
    usdt_available: Optional[float] = None,
    macro_sentiment: Optional[str] = None,
    news_briefs: Optional[List[Any]] = None,
    news_events: Optional[List[Dict[str, Any]]] = None,
    memory_lessons: str = "",
    strategy_version_id: Optional[str] = None,
    trigger_type: str = "scheduled",
) -> Dict[str, Any]:
    """Assemble deterministic JSON-serializable point-in-time CanonicalMarketSnapshot v2."""
    from astra_backend.market_evidence import instrument_evidence, market_fingerprint

    ts_ms = int(as_of_ms if as_of_ms is not None else time.time() * 1000)
    pkgs = [p for p in (packages or []) if isinstance(p, dict)]
    pkg_by_inst = {str(p.get("instId") or ""): p for p in pkgs if p.get("instId")}

    news_list = list(news_briefs or [])
    events = list(news_events or [])
    has_news = bool(news_list or events)

    instruments_out: List[Dict[str, Any]] = []
    for p in pkgs:
        if environment == "shadow" and isinstance(p.get("_primary_market"), dict):
            instruments_out.append(dict(p["_primary_market"]))
            continue
        qf = p.get("quant_factors") if isinstance(p.get("quant_factors"), dict) else {}
        instruments_out.append({
            **instrument_evidence(p, ts_ms),
            "instId": str(p.get("instId") or ""),
            "name": str(p.get("name") or ""),
            "type": str(p.get("type") or "crypto"),
            "tier": p.get("tier"),
            "price": _opt_num(p.get("price")),
            "bidPx": _opt_num(p.get("bidPx")),
            "askPx": _opt_num(p.get("askPx")),
            "chg24h": _opt_num(p.get("chg24h")),
            "atr_15m": _opt_num(p.get("atr_15m")),
            "atr_1h": _opt_num(p.get("atr_1h") or p.get("atr")),
            "atr_4h": _opt_num(p.get("atr_4h")),
            "rsi_15m": _opt_num(p.get("rsi_15m") or p.get("rsi")),
            "rsi_1h": _opt_num(p.get("rsi_1h")),
            "adx_1h": _opt_num(p.get("adx_1h")),
            "macro_4h": p.get("macro_4h"),
            "structure_1h": p.get("structure_1h"),
            "market_regime": p.get("market_regime"),
            "market_regime_4state": p.get("market_regime_4state"),
            "composite_alpha_score": _opt_num(p.get("composite_alpha_score")),
            "signal_recommendation": p.get("signal_recommendation"),
            "features_4h": p.get("features_4h") if isinstance(p.get("features_4h"), dict) else None,
            "structural_anchors": p.get("structural_anchors") if isinstance(p.get("structural_anchors"), dict) else None,
            **({"range_setup_15m": p["range_setup_15m"]} if "range_setup_15m" in p else {}),
            **({"closed_15m_evidence": p["entry_watch_closes"]} if "entry_watch_closes" in p else {}),
            "relative_strength": p.get("relative_strength") if isinstance(p.get("relative_strength"), dict) else None,
            "smart_money": p.get("smart_money") if isinstance(p.get("smart_money"), dict) else None,
            "quant_factors": qf if qf else None,
            "data_quality": str(p.get("data_quality") or "invalid"),
            "data_availability": _instrument_data_availability(p, has_news=has_news),
        })

    pos_in = [pos for pos in (active_positions or []) if isinstance(pos, dict)]
    positions_out: List[Dict[str, Any]] = []
    net_btc_beta = 0.0
    total_notional = 0.0
    for pos in pos_in:
        iid = str(pos.get("instId") or pos.get("symbol") or "")
        pkg = pkg_by_inst.get(iid)
        side = _norm_pos_side(pos)
        sign = 1.0 if side == "long" else -1.0
        notional = _norm_notional_usd(pos, pkg)
        beta = _extract_btc_beta(pkg)
        net_btc_beta += sign * notional * beta
        total_notional += notional
        drift = compute_thesis_drift(pos, pkg, as_of_ms=ts_ms)
        positions_out.append({
            "position_uid": pos.get("position_uid"),
            "instId": iid,
            "venue": str(pos.get("venue") or venue),
            "side": side,
            "pos_side": str(pos.get("posSide", "net")).lower(),
            "pos": _opt_num(pos.get("pos") or pos.get("amount")),
            "ctVal": _opt_num(pos.get("ctVal") or pos.get("ct_val") or (pkg or {}).get("ctVal")),
            "avgPx": _opt_num(pos.get("avgPx") or pos.get("entry_price")),
            "markPx": _opt_num(pos.get("markPx") or pos.get("mark_price") or (pkg or {}).get("price")),
            "notionalUsd": notional if notional > 0 else None,
            "margin": _opt_num(pos.get("margin") or pos.get("imr")),
            "leverage": safe_float(pos.get("lever") or pos.get("leverage"), 1.0),
            "upl": _opt_num(pos.get("upl") or pos.get("unrealized_pnl")),
            "uplRatio": _opt_num(pos.get("uplRatio")),
            "trailingStopPx": _opt_num(pos.get("trailingStopPx") or pos.get("trailingSl")),
            "takeProfitPx": _opt_num(pos.get("takeProfitPx")),
            "protection_status": pos.get("protectionStatus") or pos.get("protection_status"),
            "thesis_card": pos.get("thesis_card") if isinstance(pos.get("thesis_card"), dict) else None,
            "thesis_drift": drift,
        })

    pend_out = [dict(o) for o in (pending_orders or []) if isinstance(o, dict)]
    macro_overlay = _compute_pool_macro_fallback(pkgs)

    snapshot: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "as_of_ms": ts_ms,
        "account": {
            "account_key": str(account_key),
            "venue": str(venue),
            "environment": str(environment),
            "strategy_version_id": strategy_version_id,
            "usdt_available": _opt_num(usdt_available),
            "total_notional_usd": round(total_notional, 2),
            "net_btc_beta_usdt": round(net_btc_beta, 2),
        },
        "macro_overlay": macro_overlay,
        "instruments": instruments_out,
        "market_fingerprint": market_fingerprint(instruments_out),
        "positions": positions_out,
        "pending_orders": pend_out,
        "context": {
            "trigger_type": str(trigger_type),
            "macro_sentiment": macro_sentiment,
            "news_count": len(news_list),
            "news_briefs": news_list[:10],
            "memory_chars": len(str(memory_lessons or "")),
            **({"news_events": events} if events else {}),
        },
    }
    hash_payload = json.dumps(
        {
            "account": snapshot["account"],
            "macro_overlay": macro_overlay,
            "instruments": instruments_out,
            "positions": positions_out,
            "pending_orders": pend_out,
            **({"news_events": events} if events else {}),
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    ).encode("utf-8")
    snapshot["snapshot_hash"] = hashlib.sha256(hash_payload).hexdigest()[:24]
    return snapshot


def render_snapshot_delta_section(snapshot: Dict[str, Any]) -> str:
    """Render concise position thesis-drift & data-degradation warnings for LLM context."""
    if not isinstance(snapshot, dict):
        return ""
    lines: List[str] = []
    for p in snapshot.get("positions") or []:
        if not isinstance(p, dict):
            continue
        drift = p.get("thesis_drift") if isinstance(p.get("thesis_drift"), dict) else {}
        sev = str(drift.get("drift_severity") or "NONE")
        if sev == "NONE":
            continue
        iid = str(p.get("instId") or "")
        flags: List[str] = []
        if drift.get("structure_1h_flipped"):
            flags.append("1H结构已反转")
        if drift.get("cvd_flipped"):
            flags.append("1H_CVD流向反转")
        if drift.get("regime_migrated"):
            flags.append(f"体制迁移({drift.get('entry_regime')}→{drift.get('current_regime')})")
        if drift.get("dist_to_stop_atr") is not None:
            flags.append(f"距止损={drift['dist_to_stop_atr']}ATR")
        if drift.get("position_stagnation"):
            flags.append(f"无推进 {drift.get('hold_hours')}h / {drift.get('max_hold_hours')}h")
        if drift.get("adverse_reversal_warning"):
            flags.append(f"不利变动 {drift.get('unrealized_r')}R")
        if drift.get("give_back_r") is not None and drift["give_back_r"] >= 0.65:
            flags.append(f"利润回吐={drift['give_back_r']}R")
        lines.append(f"- [{sev}] {iid}({drift.get('side', '--')}): " + ", ".join(flags))

    degraded = []
    for inst in snapshot.get("instruments") or []:
        if not isinstance(inst, dict):
            continue
        avail = inst.get("data_availability") or {}
        missing = [k for k in ("candles", "bbo", "derivatives", "orderflow") if not avail.get(k)]
        if missing:
            degraded.append(f"{inst.get('name') or inst.get('instId')}:缺{'/'.join(missing)}")
    if degraded:
        lines.append("- 数据降级标的: " + " ; ".join(degraded[:8]))
    return "\n".join(lines)
