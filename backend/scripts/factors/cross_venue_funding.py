"""Keyless cross-venue perpetual funding-rate and mark-basis reference signal.

Read-only market telemetry shared conceptually with TradeSkill's ``funding_scanner.py``.
Normalizes 1h/4h/8h perpetual funding rates across Hyperliquid, OKX, Gate, Bitget,
Binance, and Bybit to an equivalent 8h rate (%) and annualized APR (%), without any
exchange credentials or order-routing dependencies.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import time
from typing import Any, Dict, Iterable, Optional
import urllib.error
import urllib.request

from astra_backend.config import is_testing_env
from astra_backend.editions import exchange_http_proxy
from astra_backend.exchanges.base import canonical_base
import logging
_logger = logging.getLogger(__name__)

ALL_VENUES = ("hyperliquid", "okx", "gate", "bitget", "binance", "bybit")
OKX_HOSTS = ("https://www.okx.com", "https://aws.okx.com")
RETRYABLE_HTTP_STATUS = frozenset({429, 500, 502, 503, 504})
HOURS_PER_YEAR = 24.0 * 365.0
USER_AGENT = "AstraQuant-CrossVenueFunding/1.0"


def _to_float(value: Any, default: float = 0.0) -> float:
    if value is None or value == "":
        return default
    try:
        num = float(value)
        return num if math.isfinite(num) else default
    except (TypeError, ValueError):
        return default


def _parse_retry_after(headers: Any, attempt: int) -> float:
    default = 0.25 * (2 ** attempt)
    if headers is None:
        return default
    try:
        raw = headers.get("Retry-After") if hasattr(headers, "get") else None
        if raw is None:
            return default
        return max(0.0, min(5.0, float(str(raw).strip())))
    except (TypeError, ValueError):
        return default


def _open_url(req: urllib.request.Request, timeout: float):
    proxy = exchange_http_proxy()
    if proxy:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        return opener.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def _http_json(url: str, *, data: dict | None = None, timeout: float = 8.0, retries: int = 2) -> Any:
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    body = None
    if data is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(data).encode("utf-8")
    method = "POST" if body is not None else "GET"
    attempts = max(1, int(retries) + 1)
    testing = is_testing_env()
    last_err: Exception | None = None
    for attempt in range(attempts):
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with _open_url(req, timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code in RETRYABLE_HTTP_STATUS and attempt + 1 < attempts:
                last_err = exc
                if not testing:
                    time.sleep(_parse_retry_after(getattr(exc, "headers", None), attempt))
                continue
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt + 1 < attempts:
                last_err = exc
                if not testing:
                    time.sleep(0.25 * (2 ** attempt))
                continue
            raise
    assert last_err is not None
    raise last_err


def normalize_funding_to_8h(rate_decimal: float, interval_hours: float = 8.0) -> float:
    """Normalize a per-settlement decimal funding rate to equivalent 8h percentage (%)."""
    hrs = interval_hours if interval_hours and interval_hours > 0 else 8.0
    return round(float(rate_decimal) * (8.0 / hrs) * 100.0, 6)


def compute_cross_venue_carry(venue_entries: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Summarize cross-venue 8h funding spread, APR spread, and mark-price basis (bps)."""
    clean: Dict[str, Dict[str, Any]] = {}
    for venue, row in (venue_entries or {}).items():
        if not isinstance(row, dict):
            continue
        r8 = _to_float(row.get("rate_8h_pct"), float("nan"))
        if not math.isfinite(r8):
            continue
        mark = _to_float(row.get("mark_price"), 0.0)
        clean[str(venue)] = {
            "rate_8h_pct": round(r8, 6),
            "apr_pct": round(r8 * (HOURS_PER_YEAR / 8.0), 2),
            "interval_h": _to_float(row.get("interval_h"), 8.0) or 8.0,
            "mark_price": round(mark, 8) if mark > 0 else None,
        }
    if not clean:
        return {"venues": {}, "venue_count": 0}
    ranked = sorted(clean.items(), key=lambda kv: kv[1]["rate_8h_pct"])
    long_v, long_row = ranked[0]
    short_v, short_row = ranked[-1]
    spread_8h = round(short_row["rate_8h_pct"] - long_row["rate_8h_pct"], 6)
    apr_spread = round(spread_8h * (HOURS_PER_YEAR / 8.0), 2)
    basis_bps: Optional[float] = None
    lm = long_row.get("mark_price") or 0.0
    sm = short_row.get("mark_price") or 0.0
    if lm > 0 and sm > 0:
        basis_bps = round(((sm - lm) / lm) * 10_000.0, 2)
    return {
        "venues": clean,
        "venue_count": len(clean),
        "best_long_venue": long_v,
        "best_short_venue": short_v,
        "min_rate_8h_pct": long_row["rate_8h_pct"],
        "max_rate_8h_pct": short_row["rate_8h_pct"],
        "spread_8h_pct": spread_8h,
        "apr_spread_pct": apr_spread,
        "basis_bps": basis_bps,
    }


def _fetch_hyperliquid(symbols: set[str], timeout: float) -> Dict[str, Dict[str, Any]]:
    data = _http_json("https://api.hyperliquid.xyz/info", data={"type": "metaAndAssetCtxs"}, timeout=timeout)
    if not isinstance(data, list) or len(data) < 2:
        return {}
    universe = (data[0] or {}).get("universe") or []
    ctxs = data[1] or []
    out: Dict[str, Dict[str, Any]] = {}
    for meta, ctx in zip(universe, ctxs):
        base = canonical_base(str((meta or {}).get("name") or ""))
        if not base or (symbols and base not in symbols):
            continue
        fr = _to_float((ctx or {}).get("funding"), float("nan"))
        if not math.isfinite(fr):
            continue
        out[base] = {
            "rate_8h_pct": normalize_funding_to_8h(fr, 1.0),
            "interval_h": 1.0,
            "mark_price": _to_float((ctx or {}).get("markPx"), 0.0),
        }
    return out


def _fetch_okx_single(base: str, timeout: float) -> Optional[Dict[str, Any]]:
    inst = f"{base}-USDT-SWAP"
    for host in OKX_HOSTS:
        try:
            res = _http_json(f"{host}/api/v5/public/funding-rate?instId={inst}", timeout=timeout)
            rows = (res or {}).get("data") or []
            if not rows:
                continue
            r0 = rows[0]
            fr = _to_float(r0.get("fundingRate"), float("nan"))
            if not math.isfinite(fr):
                continue
            ft = _to_float(r0.get("fundingTime"), 0.0)
            nft = _to_float(r0.get("nextFundingTime"), 0.0)
            interval_h = max(1.0, min(24.0, round((nft - ft) / 3_600_000.0, 2))) if nft > ft > 0 else 8.0
            mk = _http_json(f"{host}/api/v5/public/mark-price?instType=SWAP&instId={inst}", timeout=timeout)
            mrows = (mk or {}).get("data") or []
            mark_px = _to_float(mrows[0].get("markPx"), 0.0) if mrows else 0.0
            return {
                "rate_8h_pct": normalize_funding_to_8h(fr, interval_h),
                "interval_h": interval_h,
                "mark_price": mark_px,
            }
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            continue
    return None


def _fetch_okx(symbols: set[str], timeout: float) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    targets = sorted(symbols)
    if not targets:
        return out
    with ThreadPoolExecutor(max_workers=min(4, len(targets))) as pool:
        futs = {pool.submit(_fetch_okx_single, base, timeout): base for base in targets}
        for fut in as_completed(futs):
            base = futs[fut]
            try:
                row = fut.result()
                if row:
                    out[base] = row
            except Exception as exc:
                _logger.debug("OKX funding fetch skipped for %s: %s", base, exc)
    return out


def _fetch_gate(symbols: set[str], timeout: float) -> Dict[str, Dict[str, Any]]:
    rows = _http_json("https://api.gateio.ws/api/v4/futures/usdt/contracts", timeout=timeout)
    if not isinstance(rows, list):
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        name = str((r or {}).get("name") or "")
        if not name.endswith("_USDT"):
            continue
        base = canonical_base(name)
        if not base or (symbols and base not in symbols):
            continue
        fr = _to_float(r.get("funding_rate"), float("nan"))
        if not math.isfinite(fr):
            continue
        interval_sec = _to_float(r.get("funding_interval"), 28800.0)
        interval_h = max(1.0, interval_sec / 3600.0) if interval_sec > 0 else 8.0
        out[base] = {
            "rate_8h_pct": normalize_funding_to_8h(fr, interval_h),
            "interval_h": interval_h,
            "mark_price": _to_float(r.get("mark_price") or r.get("last_price"), 0.0),
        }
    return out


def _fetch_binance(symbols: set[str], timeout: float) -> Dict[str, Dict[str, Any]]:
    rows = _http_json("https://fapi.binance.com/fapi/v1/premiumIndex", timeout=timeout)
    if not isinstance(rows, list):
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        sym = str((r or {}).get("symbol") or "")
        if not sym.endswith("USDT"):
            continue
        base = canonical_base(sym)
        if not base or (symbols and base not in symbols):
            continue
        fr = _to_float(r.get("lastFundingRate"), float("nan"))
        if not math.isfinite(fr):
            continue
        out[base] = {
            "rate_8h_pct": normalize_funding_to_8h(fr, 8.0),
            "interval_h": 8.0,
            "mark_price": _to_float(r.get("markPrice"), 0.0),
        }
    return out


def _fetch_bybit(symbols: set[str], timeout: float) -> Dict[str, Dict[str, Any]]:
    res = _http_json("https://api.bybit.com/v5/market/tickers?category=linear", timeout=timeout)
    rows = ((res or {}).get("result") or {}).get("list") or []
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        sym = str((r or {}).get("symbol") or "")
        if not sym.endswith("USDT"):
            continue
        base = canonical_base(sym)
        if not base or (symbols and base not in symbols):
            continue
        fr = _to_float(r.get("fundingRate"), float("nan"))
        if not math.isfinite(fr):
            continue
        interval_h = max(1.0, _to_float(r.get("fundingIntervalHour"), 8.0))
        out[base] = {
            "rate_8h_pct": normalize_funding_to_8h(fr, interval_h),
            "interval_h": interval_h,
            "mark_price": _to_float(r.get("markPrice") or r.get("lastPrice"), 0.0),
        }
    return out


def _fetch_bitget(symbols: set[str], timeout: float) -> Dict[str, Dict[str, Any]]:
    res = _http_json("https://api.bitget.com/api/v2/mix/market/tickers?productType=USDT-FUTURES", timeout=timeout)
    rows = (res or {}).get("data") or []
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        sym = str((r or {}).get("symbol") or "")
        if not sym.endswith("USDT"):
            continue
        base = canonical_base(sym)
        if not base or (symbols and base not in symbols):
            continue
        fr = _to_float(r.get("fundingRate"), float("nan"))
        if not math.isfinite(fr):
            continue
        out[base] = {
            "rate_8h_pct": normalize_funding_to_8h(fr, 8.0),
            "interval_h": 8.0,
            "mark_price": _to_float(r.get("markPrice") or r.get("lastPr"), 0.0),
        }
    return out


_FETCHERS = {
    "hyperliquid": _fetch_hyperliquid,
    "okx": _fetch_okx,
    "gate": _fetch_gate,
    "binance": _fetch_binance,
    "bybit": _fetch_bybit,
    "bitget": _fetch_bitget,
}


def collect_cross_venue_funding(
    symbols: Iterable[str],
    *,
    venues: Iterable[str] = ALL_VENUES,
    timeout: float = 8.0,
) -> Dict[str, Any]:
    """Concurrently fetch keyless cross-venue funding rates and compute carry spreads per base symbol."""
    target_syms = {canonical_base(s) for s in symbols if canonical_base(s)}
    selected_venues = [v for v in venues if v in _FETCHERS]
    per_venue: Dict[str, Dict[str, Dict[str, Any]]] = {}
    errors: Dict[str, str] = {}

    if selected_venues:
        with ThreadPoolExecutor(max_workers=len(selected_venues)) as pool:
            futs = {pool.submit(_FETCHERS[v], target_syms, timeout): v for v in selected_venues}
            for fut in as_completed(futs):
                venue = futs[fut]
                try:
                    per_venue[venue] = fut.result() or {}
                except Exception as exc:
                    errors[venue] = str(exc)

    by_symbol: Dict[str, Dict[str, Any]] = {}
    for sym in sorted(target_syms):
        entries = {v: rows[sym] for v, rows in per_venue.items() if sym in rows}
        if entries:
            by_symbol[sym] = compute_cross_venue_carry(entries)

    return {
        "updated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "symbols": by_symbol,
        "errors": errors,
    }


def load_cross_venue_funding_map(path: str | os.PathLike[str]) -> Dict[str, Dict[str, Any]]:
    """Read cross_venue_funding.json safely; returns {} when missing or malformed."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    symbols = raw.get("symbols")
    if not isinstance(symbols, dict):
        return {}
    return {
        canonical_base(k): v
        for k, v in symbols.items()
        if canonical_base(k) and isinstance(v, dict)
    }


def refresh_cross_venue_funding_snapshot(output_path: Optional[str | os.PathLike[str]] = None) -> Dict[str, Any]:
    """Collect active instrument pool funding spreads and atomically persist ``cross_venue_funding.json``."""
    from astra_backend.config import resolve_data_dir
    from astra_backend.market_data.snapshot_schema import atomic_write_snapshot
    from scripts.instrument_pool import load_instruments

    instruments = load_instruments() or []
    syms = [str(it.get("instId") or it.get("name") or "") for it in instruments if isinstance(it, dict)]
    payload = collect_cross_venue_funding(syms)
    target = str(output_path) if output_path is not None else str(resolve_data_dir() / "cross_venue_funding.json")
    atomic_write_snapshot(target, payload)
    return payload


if __name__ == "__main__":
    refresh_cross_venue_funding_snapshot()
