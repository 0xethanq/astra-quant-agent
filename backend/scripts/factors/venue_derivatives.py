"""Multi-venue USDT perpetual public derivatives snapshot for factor tiers.

Provides normalized T0 derivatives metrics (funding rate, OI USD & 1H OI change,
retail/top-trader long-short ratios, liquidation clusters where supported, and
mark/index prices) for ``ASTRA_EDITION=gate`` and ``ASTRA_EDITION=binance``.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

try:
    import scripts.market_data_service as _mds
except ImportError:  # pragma: no cover - scripts/ directly on sys.path
    import market_data_service as _mds

from astra_backend.math_utils import safe_float

logger = logging.getLogger("venue_derivatives")


def _liq_row_to_okx_shape(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Map one Gate ``liq_orders`` item into OKX-shaped liquidation detail dict."""
    if not isinstance(raw, dict):
        return None
    size_signed = safe_float(raw.get("size"), 0.0)
    if size_signed == 0.0:
        size_signed = safe_float(raw.get("order_size"), 0.0)
    if size_signed == 0.0:
        return None
    # On Gate, closing/liquidating a long sells (< 0); closing a short buys (> 0)
    pos_side = "long" if size_signed < 0 else "short"
    t_sec = safe_float(raw.get("time"), 0.0)
    ts_ms = int(t_sec if t_sec > 1e12 else t_sec * 1000)
    px = raw.get("fill_price") or raw.get("order_price") or raw.get("price") or "0"
    return {
        "posSide": pos_side,
        "sz": str(abs(size_signed)),
        "bkPx": str(px),
        "ts": str(ts_ms),
    }


def fetch_gate_taker_volume(
    inst_id: str,
    period: str = "5m",
    limit: int = 12,
    *,
    timeout: float = 4.0,
) -> Optional[List[List[str]]]:
    """Fetch Gate ``/api/v4/futures/usdt/contract_stats`` normalized as OKX ``[ts, sellVol, buyVol]`` rows."""
    contract = _mds._gate_contract(inst_id)
    if not contract:
        return None
    p_low = str(period or "5m").strip().lower()
    gate_interval = "1h" if p_low == "1h" else p_low
    rows = _mds._gate_public_get(
        "/api/v4/futures/usdt/contract_stats",
        params={"contract": contract, "interval": gate_interval, "limit": limit},
        timeout=timeout,
    )
    if not isinstance(rows, list) or not rows:
        return None
    valid = [r for r in rows if isinstance(r, dict)]
    valid.sort(key=lambda r: safe_float(r.get("time"), 0.0), reverse=True)
    out: List[List[str]] = []
    for row in valid:
        t_raw = safe_float(row.get("time"), 0.0)
        ts_ms = int(t_raw if t_raw > 1e12 else t_raw * 1000)
        if ts_ms <= 0:
            continue
        buy_v = safe_float(row.get("long_taker_size"), 0.0)
        sell_v = safe_float(row.get("short_taker_size"), 0.0)
        if buy_v <= 0 and sell_v <= 0:
            lsr = safe_float(row.get("lsr_taker"), 0.0)
            if lsr > 0:
                buy_v, sell_v = lsr, 1.0
            else:
                continue
        out.append([str(ts_ms), f"{sell_v:.2f}", f"{buy_v:.2f}"])
    return out or None


def fetch_gate_derivatives_snapshot(
    ccy: str,
    inst_id: str,
    *,
    timeout: float = 4.0,
) -> Dict[str, Any]:
    """Fetch Gate V4 T0 derivatives snapshot matching ``okx_quant_factors`` contract."""
    snap: Dict[str, Any] = {
        "funding_rate_pct": None,
        "next_funding_rate_pct": None,
        "oi_usd": None,
        "oi_series_usd": None,
        "long_short_ratio": None,
        "elite_account_ratio": None,
        "elite_position_ratio": None,
        "liquidation_details": None,
        "mark_price": None,
        "index_price": None,
        "available": False,
    }
    base = str(ccy or "").upper().strip()
    contract = _mds._gate_contract(inst_id)
    if not base or not contract:
        return snap

    # 1. Contract metadata (funding_rate, funding_rate_indicative, mark/index, OI)
    contract_info = _mds._gate_public_get(f"/api/v4/futures/usdt/contracts/{contract}", timeout=timeout)
    if isinstance(contract_info, dict) and contract_info.get("name"):
        snap["available"] = True
        fr = contract_info.get("funding_rate")
        if fr not in (None, ""):
            snap["funding_rate_pct"] = round(safe_float(fr) * 100.0, 4)
        nfr = contract_info.get("funding_rate_indicative")
        if nfr not in (None, ""):
            snap["next_funding_rate_pct"] = round(safe_float(nfr) * 100.0, 4)
        mark_px = safe_float(contract_info.get("mark_price") or contract_info.get("last_price"), 0.0)
        index_px = safe_float(contract_info.get("index_price"), 0.0)
        if mark_px > 0:
            snap["mark_price"] = mark_px
        if index_px > 0:
            snap["index_price"] = index_px
        total_sz = safe_float(contract_info.get("total_size"), 0.0)
        mult = safe_float(contract_info.get("quanto_multiplier"), 1.0)
        if total_sz > 0 and mark_px > 0:
            snap["oi_usd"] = round(total_sz * mult * mark_px, 2)

    # 2. Ticker fallback for mark_price / index_price / total_size if contract call missed fields
    if snap["mark_price"] is None or snap["index_price"] is None:
        tickers = _mds._gate_public_get(
            "/api/v4/futures/usdt/tickers",
            params={"contract": contract},
            timeout=timeout,
        )
        if isinstance(tickers, list) and tickers and isinstance(tickers[0], dict):
            t0 = tickers[0]
            snap["available"] = True
            if snap["mark_price"] is None and safe_float(t0.get("mark_price")) > 0:
                snap["mark_price"] = safe_float(t0.get("mark_price"))
            if snap["index_price"] is None and safe_float(t0.get("index_price")) > 0:
                snap["index_price"] = safe_float(t0.get("index_price"))
            if snap["funding_rate_pct"] is None and t0.get("funding_rate") not in (None, ""):
                snap["funding_rate_pct"] = round(safe_float(t0.get("funding_rate")) * 100.0, 4)
            if snap["next_funding_rate_pct"] is None and t0.get("funding_rate_indicative") not in (None, ""):
                snap["next_funding_rate_pct"] = round(safe_float(t0.get("funding_rate_indicative")) * 100.0, 4)

    # 3. Contract stats (1h OI series & long/short account/top-trader ratios)
    stats = _mds._gate_public_get(
        "/api/v4/futures/usdt/contract_stats",
        params={"contract": contract, "interval": "1h", "limit": 12},
        timeout=timeout,
    )
    if isinstance(stats, list) and stats:
        valid_stats = [r for r in stats if isinstance(r, dict)]
        valid_stats.sort(key=lambda r: safe_float(r.get("time"), 0.0), reverse=True)
        if valid_stats:
            snap["available"] = True
            oi_series: List[float] = []
            for row in valid_stats[:6]:
                oi_u = safe_float(row.get("open_interest_usd"), 0.0)
                if oi_u > 0:
                    oi_series.append(oi_u)
            if oi_series:
                snap["oi_series_usd"] = oi_series
                if snap["oi_usd"] is None:
                    snap["oi_usd"] = oi_series[0]
            latest = valid_stats[0]
            lsr = safe_float(latest.get("lsr_account"), 0.0)
            if lsr > 0:
                snap["long_short_ratio"] = lsr
            top_acct = safe_float(latest.get("top_lsr_account"), 0.0)
            if top_acct > 0:
                snap["elite_account_ratio"] = top_acct
            top_size = safe_float(latest.get("top_lsr_size"), 0.0)
            if top_size > 0:
                snap["elite_position_ratio"] = top_size
            lsr_taker = safe_float(latest.get("lsr_taker"), 0.0)
            if lsr_taker > 0:
                snap["taker_buy_sell_ratio"] = lsr_taker

    # 4. Public recent liquidations (best-effort; empty list on quiet testnet/markets)
    liq_rows = _mds._gate_public_get(
        "/api/v4/futures/usdt/liq_orders",
        params={"contract": contract, "limit": 100},
        timeout=timeout,
    )
    if isinstance(liq_rows, list) and liq_rows:
        mapped = [row for row in (_liq_row_to_okx_shape(r) for r in liq_rows) if row is not None]
        if mapped:
            snap["liquidation_details"] = mapped

    return snap


def _sort_binance_data_rows(rows: Any) -> List[Dict[str, Any]]:
    if not isinstance(rows, list):
        return []
    valid = [r for r in rows if isinstance(r, dict)]
    valid.sort(key=lambda r: safe_float(r.get("timestamp"), 0.0), reverse=True)
    return valid


def fetch_binance_taker_volume(
    inst_id: str,
    period: str = "5m",
    limit: int = 12,
    *,
    price: float = 0.0,
    timeout: float = 4.0,
) -> Optional[List[List[str]]]:
    """Fetch Binance ``/futures/data/takerlongshortRatio`` normalized as OKX ``[ts, sellVol, buyVol]`` rows."""
    symbol = _mds._binance_symbol(inst_id)
    if not symbol:
        return None
    p_low = str(period or "5m").strip().lower()
    bn_period = "1h" if p_low == "1h" else p_low
    rows = _mds._binance_public_get(
        "/futures/data/takerlongshortRatio",
        params={"symbol": symbol, "period": bn_period, "limit": limit},
        timeout=timeout,
    )
    valid = _sort_binance_data_rows(rows)
    if not valid:
        return None
    mult = safe_float(price, 0.0) if safe_float(price, 0.0) > 0 else 1.0
    out: List[List[str]] = []
    for row in valid:
        ts_ms = int(safe_float(row.get("timestamp"), 0.0))
        sell_v = safe_float(row.get("sellVol"), 0.0) * mult
        buy_v = safe_float(row.get("buyVol"), 0.0) * mult
        if ts_ms > 0:
            out.append([str(ts_ms), f"{sell_v:.2f}", f"{buy_v:.2f}"])
    return out or None


def fetch_binance_derivatives_snapshot(
    ccy: str,
    inst_id: str,
    *,
    timeout: float = 4.0,
) -> Dict[str, Any]:
    """Fetch Binance USDⓈ-M T0 derivatives snapshot matching ``okx_quant_factors`` contract."""
    snap: Dict[str, Any] = {
        "funding_rate_pct": None,
        "next_funding_rate_pct": None,
        "oi_usd": None,
        "oi_series_usd": None,
        "long_short_ratio": None,
        "elite_account_ratio": None,
        "elite_position_ratio": None,
        "liquidation_details": None,
        "mark_price": None,
        "index_price": None,
        "available": False,
    }
    base = str(ccy or "").upper().strip()
    symbol = _mds._binance_symbol(inst_id)
    if not base or not symbol:
        return snap

    # 1. Mark price, index price & funding rate from premiumIndex
    prem = _mds._binance_public_get(
        "/fapi/v1/premiumIndex",
        params={"symbol": symbol},
        timeout=timeout,
    )
    if isinstance(prem, dict) and (prem.get("symbol") or prem.get("markPrice") or prem.get("lastFundingRate") is not None):
        snap["available"] = True
        fr = prem.get("lastFundingRate")
        if fr not in (None, ""):
            fr_pct = round(safe_float(fr) * 100.0, 4)
            snap["funding_rate_pct"] = fr_pct
            snap["next_funding_rate_pct"] = fr_pct
        mark_px = safe_float(prem.get("markPrice"), 0.0)
        index_px = safe_float(prem.get("indexPrice"), 0.0)
        if mark_px > 0:
            snap["mark_price"] = mark_px
        if index_px > 0:
            snap["index_price"] = index_px

    # 2. Current open interest
    oi_res = _mds._binance_public_get(
        "/fapi/v1/openInterest",
        params={"symbol": symbol},
        timeout=timeout,
    )
    if isinstance(oi_res, dict) and oi_res.get("openInterest") is not None:
        snap["available"] = True
        oi_coin = safe_float(oi_res.get("openInterest"), 0.0)
        ref_px = safe_float(snap.get("mark_price") or snap.get("index_price"), 0.0)
        if oi_coin > 0 and ref_px > 0:
            snap["oi_usd"] = round(oi_coin * ref_px, 2)

    # 3. Analytics series (/futures/data/* live analytics endpoints on fapi.binance.com)
    oi_hist = _mds._binance_public_get(
        "/futures/data/openInterestHist",
        params={"symbol": symbol, "period": "1h", "limit": 12},
        timeout=timeout,
    )
    valid_oi = _sort_binance_data_rows(oi_hist)
    if valid_oi:
        snap["available"] = True
        oi_series = [
            safe_float(r.get("sumOpenInterestValue"), 0.0)
            for r in valid_oi[:6]
            if safe_float(r.get("sumOpenInterestValue"), 0.0) > 0
        ]
        if oi_series:
            snap["oi_series_usd"] = oi_series
            if snap["oi_usd"] is None:
                snap["oi_usd"] = round(oi_series[0], 2)

    glsr = _mds._binance_public_get(
        "/futures/data/globalLongShortAccountRatio",
        params={"symbol": symbol, "period": "1h", "limit": 2},
        timeout=timeout,
    )
    valid_glsr = _sort_binance_data_rows(glsr)
    if valid_glsr:
        snap["available"] = True
        ls_val = safe_float(valid_glsr[0].get("longShortRatio"), 0.0)
        if ls_val > 0:
            snap["long_short_ratio"] = ls_val

    tla = _mds._binance_public_get(
        "/futures/data/topLongShortAccountRatio",
        params={"symbol": symbol, "period": "1h", "limit": 2},
        timeout=timeout,
    )
    valid_tla = _sort_binance_data_rows(tla)
    if valid_tla:
        snap["available"] = True
        acct_val = safe_float(valid_tla[0].get("longShortRatio"), 0.0)
        if acct_val > 0:
            snap["elite_account_ratio"] = acct_val

    tlp = _mds._binance_public_get(
        "/futures/data/topLongShortPositionRatio",
        params={"symbol": symbol, "period": "1h", "limit": 2},
        timeout=timeout,
    )
    valid_tlp = _sort_binance_data_rows(tlp)
    if valid_tlp:
        snap["available"] = True
        pos_val = safe_float(valid_tlp[0].get("longShortRatio"), 0.0)
        if pos_val > 0:
            snap["elite_position_ratio"] = pos_val

    return snap
