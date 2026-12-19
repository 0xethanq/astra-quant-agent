"""Venue-scoped public market adapters and local pure-Python technical indicator computation."""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional

_logger = logging.getLogger(__name__)
BINANCE_PUBLIC_HOST = "https://fapi.binance.com"


def _mds():
    try:
        from scripts import market_data_service as mds
    except ImportError:
        import market_data_service as mds  # type: ignore[no-redef]
    return mds


def _is_gate_edition() -> bool:
    try:
        from astra_backend.editions import get_edition

        return get_edition().venue == "gate"
    except Exception as exc:
        _logger.debug("Edition venue check failed in market_data_service: %s", exc)
        return False


def _gate_contract(inst_id: str) -> str:
    try:
        from astra_backend.exchanges.base import canonical_base

        base = canonical_base(inst_id)
        if base:
            return f"{base}_USDT"
    except Exception as exc:
        _logger.debug("Gate canonical_base fallback for %s: %s", inst_id, exc)
    return str(inst_id or "").strip().upper()


def _gate_proxies() -> Optional[Dict[str, str]]:
    try:
        from astra_backend.editions import exchange_http_proxy

        proxy = exchange_http_proxy()
        return {"http": proxy, "https": proxy} if proxy else None
    except Exception:
        return None


def _strip_utc_suffix(bar: str) -> str:
    mds = _mds()
    canon = mds.normalize_bar(bar)
    low = canon.lower()
    if low.endswith("utc8"):
        return mds.normalize_bar(canon[:-4])
    if low.endswith("utc"):
        return mds.normalize_bar(canon[:-3])
    return canon


def _gate_interval(bar: str) -> str:
    canon = _strip_utc_suffix(bar)
    mapping = {
        "1m": "1m", "5m": "5m", "15m": "15m", "30m": "30m",
        "1H": "1h", "2H": "2h", "4H": "4h", "6H": "6h", "8H": "8h", "12H": "12h",
        "1D": "1d", "1W": "7d",
    }
    if canon in mapping:
        return mapping[canon]
    low = canon.lower()
    if low == "1w":
        return "7d"
    return low


def _gate_public_get(path: str, params: Optional[Dict[str, Any]] = None, timeout: float = 4.0) -> Any:
    """Gate V4 public market REST request with health telemetry and optional HTTP proxy."""
    mds = _mds()
    session = mds.get_market_session()
    kind = mds._call_kind("get", path, venue="gate")
    url = f"https://api.gateio.ws{path}"
    started = time.time()
    try:
        resp = session.get(url, params=params, timeout=timeout, proxies=_gate_proxies())
        if resp.status_code == 200:
            mds.note_call(kind, time.time() - started, ok=True)
            return resp.json()
        reason = f"http={resp.status_code}"
        mds.note_call(kind, time.time() - started, ok=False)
        mds.note_failure(kind, mds.MarketDataResponseError(reason))
    except Exception as exc:
        mds.note_call(kind, time.time() - started, ok=False)
        mds.note_failure(kind, exc)
        mds.logger.debug("Gate public GET %s failed: %s", path, exc)
    return None


def _norm_gate_ticker(t: Dict[str, Any]) -> Dict[str, Any]:
    contract = str(t.get("contract") or "")
    last_s = str(t.get("last") or "0")
    try:
        last = float(last_s or 0.0)
    except (TypeError, ValueError):
        last = 0.0
    try:
        chg = float(t.get("change_percentage") or 0.0)
    except (TypeError, ValueError):
        chg = 0.0
    if last > 0 and chg > -100.0:
        open_24h = f"{round(last / (1.0 + chg / 100.0), 8):.8f}".rstrip("0").rstrip(".") or "0"
    else:
        open_24h = last_s
    return {
        "instId": contract,
        "instType": "SWAP",
        "last": last_s,
        "bidPx": str(t.get("highest_bid") or last_s or "0"),
        "askPx": str(t.get("lowest_ask") or last_s or "0"),
        "open24h": open_24h,
        "high24h": str(t.get("high_24h") or last_s or "0"),
        "low24h": str(t.get("low_24h") or last_s or "0"),
        "vol24h": str(t.get("volume_24h") or t.get("volume_24h_base") or "0"),
        "volCcy24h": str(t.get("volume_24h_quote") or t.get("volume_24h_usd") or "0"),
        "markPx": str(t.get("mark_price") or last_s or "0"),
        "indexPx": str(t.get("index_price") or last_s or "0"),
        "ts": str(int(time.time() * 1000)),
    }


def _is_binance_edition() -> bool:
    try:
        from astra_backend.editions import get_edition

        return get_edition().venue == "binance"
    except Exception:
        return False


def _binance_symbol(inst_id: str) -> str:
    try:
        from astra_backend.exchanges.base import canonical_base

        base = canonical_base(inst_id)
        if base:
            return f"{base}USDT"
    except Exception as exc:
        _logger.debug("Binance canonical_base fallback for %s: %s", inst_id, exc)
    return str(inst_id or "").strip().upper()


def _binance_interval(bar: str) -> str:
    canon = _strip_utc_suffix(bar)
    if canon == "1M":
        return "1M"
    mapping = {
        "1m": "1m", "3m": "3m", "5m": "5m", "15m": "15m", "30m": "30m",
        "1H": "1h", "2H": "2h", "4H": "4h", "6H": "6h", "8H": "8h", "12H": "12h",
        "1D": "1d", "3D": "3d", "1W": "1w",
    }
    return mapping.get(canon, canon.lower())


def _binance_public_get(
    path: str,
    params: Optional[Dict[str, Any]] = None,
    timeout: float = 4.0,
) -> Any:
    """Fetch Binance USDⓈ-M market data and analytics from production."""
    mds = _mds()
    session = mds.get_market_session()
    kind = mds._call_kind("get", path, venue="binance")
    url = f"{BINANCE_PUBLIC_HOST}{path}"
    started = time.time()
    try:
        resp = session.get(url, params=params, timeout=timeout, proxies=_gate_proxies())
        if resp.status_code == 200:
            mds.note_call(kind, time.time() - started, ok=True)
            return resp.json()
        reason = f"http={resp.status_code}"
        mds.note_call(kind, time.time() - started, ok=False)
        mds.note_failure(kind, mds.MarketDataResponseError(reason))
    except Exception as exc:
        mds.note_call(kind, time.time() - started, ok=False)
        mds.note_failure(kind, exc)
        mds.logger.debug("Binance public GET %s failed: %s", path, exc)
    return None


def _norm_binance_ticker(t: Dict[str, Any]) -> Dict[str, Any]:
    symbol = str(t.get("symbol") or "").upper()
    last_s = str(t.get("lastPrice") or "0")
    return {
        "instId": symbol,
        "instType": "SWAP",
        "last": last_s,
        "bidPx": str(t.get("bidPrice") or last_s or "0"),
        "askPx": str(t.get("askPrice") or last_s or "0"),
        "open24h": str(t.get("openPrice") or last_s or "0"),
        "high24h": str(t.get("highPrice") or last_s or "0"),
        "low24h": str(t.get("lowPrice") or last_s or "0"),
        "vol24h": str(t.get("volume") or "0"),
        "volCcy24h": str(t.get("quoteVolume") or "0"),
        "markPx": str(t.get("markPrice") or last_s or "0"),
        "indexPx": str(t.get("indexPrice") or last_s or "0"),
        "ts": str(int(t.get("closeTime") or time.time() * 1000)),
    }


def _local_math_indicators(
    inst_id: str,
    indicators: List[str],
    bar: str = "1H",
    rows: Optional[List[List[str]]] = None,
) -> Dict[str, Dict[str, str]]:
    """末级兜底：用本地蜡烛纯 Python 计算 ADX/KDJ/BBWIDTH/CMF。"""
    mds = _mds()
    if rows is None:
        rows = mds.fetch_candles(inst_id, bar=bar, limit=120)
    if not rows:
        return {}
    try:
        try:
            from scripts.factors.closed_bars import strip_live_forming_bars as _strip_live_mds
        except ImportError:
            from factors.closed_bars import strip_live_forming_bars as _strip_live_mds
        _bar_ms_fn = getattr(mds, "_bar_duration_ms", None)
        _iv_ms = _bar_ms_fn(bar) if callable(_bar_ms_fn) else 3600_000
        chron, _ = _strip_live_mds(rows, interval_ms=_iv_ms)
        if not chron:
            chron = list(reversed(rows))
        highs = [float(r[2]) for r in chron]
        lows = [float(r[3]) for r in chron]
        closes = [float(r[4]) for r in chron]
        vols = [float(r[5]) for r in chron]
    except (ValueError, IndexError):
        return {}

    result: Dict[str, Dict[str, str]] = {}
    for ind in indicators:
        key = mds._indicator_key(ind)
        try:
            if key == "ADX" and len(closes) >= 30:
                trs, pdms, ndms = [], [], []
                for i in range(1, len(closes)):
                    tr = max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
                    up, dn = highs[i] - highs[i - 1], lows[i - 1] - lows[i]
                    trs.append(tr)
                    pdms.append(up if (up > dn and up > 0) else 0.0)
                    ndms.append(dn if (dn > up and dn > 0) else 0.0)
                p = 14
                atr = sum(trs[:p])
                pdm = sum(pdms[:p])
                ndm = sum(ndms[:p])
                dxs = []
                for i in range(p, len(trs)):
                    atr = atr - atr / p + trs[i]
                    pdm = pdm - pdm / p + pdms[i]
                    ndm = ndm - ndm / p + ndms[i]
                    pdi = 100.0 * pdm / atr if atr > 0 else 0.0
                    ndi = 100.0 * ndm / atr if atr > 0 else 0.0
                    denom = pdi + ndi
                    dxs.append(100.0 * abs(pdi - ndi) / denom if denom > 0 else 0.0)
                if len(dxs) >= p:
                    adx = sum(dxs[:p]) / p
                    for dx in dxs[p:]:
                        adx = (adx * (p - 1) + dx) / p
                    result["ADX"] = {"adx": f"{adx:.2f}"}
            elif key == "KDJ" and len(closes) >= 9:
                k = d = 50.0
                for i in range(8, len(closes)):
                    hh = max(highs[i - 8: i + 1])
                    ll = min(lows[i - 8: i + 1])
                    rsv = (closes[i] - ll) / (hh - ll) * 100.0 if hh > ll else 50.0
                    k = (2.0 * k + rsv) / 3.0
                    d = (2.0 * d + k) / 3.0
                j = 3.0 * k - 2.0 * d
                result["KDJ"] = {"k": f"{k:.2f}", "d": f"{d:.2f}", "j": f"{j:.2f}"}
            elif key in ("BBWIDTH", "BBANDWIDTH") and len(closes) >= 20:
                window = closes[-20:]
                mid = sum(window) / 20.0
                sd = (sum((x - mid) ** 2 for x in window) / 20.0) ** 0.5
                if mid > 0:
                    result["BBWIDTH"] = {"bbWidth": f"{(4.0 * sd / mid * 100.0):.2f}"}
            elif key == "CMF" and len(closes) >= 21:
                num = den = 0.0
                for i in range(-20, 0):
                    rng = highs[i] - lows[i]
                    mf = ((closes[i] - lows[i]) - (highs[i] - closes[i])) / rng if rng > 0 else 0.0
                    num += mf * vols[i]
                    den += vols[i]
                result["CMF"] = {"cmf": f"{(num / den):.4f}" if den > 0 else "0.0000"}
        except Exception as exc:
            mds.logger.debug("Local indicator %s failed for %s: %s", key, inst_id, exc)
    return result
