"""Layer 0 历史行情、资金费率与 OI 批量入库脚本（支持 OKX / Binance / Gate，存入 MarketReplayWarehouse）。"""
from __future__ import annotations

import argparse
import json
import logging
import sys

_logger = logging.getLogger(__name__)
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[2]
for _p in (str(ROOT), str(ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from astra_backend.exchanges.base import canonical_base
from astra_backend.sandbox.data_warehouse import DEFAULT_DB_PATH, MarketReplayWarehouse

_SUPPORTED_VENUES = ("okx", "binance", "gate")
_BAR_MS = {
    "1m": 60_000,
    "5m": 5 * 60_000,
    "15m": 15 * 60_000,
    "30m": 30 * 60_000,
    "1h": 60 * 60_000,
    "4h": 4 * 60 * 60_000,
    "1d": 24 * 60 * 60_000,
}


def _bar_duration_ms(bar: str) -> int:
    return _BAR_MS.get(str(bar or "15m").strip().lower(), 15 * 60_000)


def _dynamic_max_pages(
    *,
    now_ms: int,
    cutoff_ms: int,
    bar_ms: int,
    page_limit: int,
    default_max: int,
    hard_cap: int = 600,
) -> int:
    span = max(bar_ms, int(now_ms - cutoff_ms))
    needed_bars = (span // max(1, bar_ms)) + 4
    needed_pages = (needed_bars + max(1, page_limit) - 1) // max(1, page_limit) + 2
    return max(2, min(hard_cap, max(default_max, needed_pages)))


def _http_get_json(
    hosts: Sequence[str],
    path: str,
    params: Dict[str, Any],
    timeout: float = 8.0,
    headers: Optional[Dict[str, str]] = None,
) -> Any:
    qs = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    hdrs = {"User-Agent": "Mozilla/5.0", **(headers or {})}
    for host in hosts:
        url = f"{host.rstrip('/')}{path}?{qs}" if qs else f"{host.rstrip('/')}{path}"
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            _logger.debug("Skipping unreachable warehouse host %s: %s", host, exc)
            continue
    return None


def _okx_public_json(path: str, params: Dict[str, Any], timeout: float = 8.0, *, simulated: bool = False) -> List[Any]:
    headers = {"x-simulated-trading": "1"} if simulated else None
    payload = _http_get_json(
        ("https://openapi.okx.com", "https://www.okx.com"),
        path,
        params,
        timeout=timeout,
        headers=headers,
    )
    if isinstance(payload, dict) and payload.get("code") == "0":
        data = payload.get("data")
        return list(data) if isinstance(data, list) else []
    return []


def _binance_public_json(path: str, params: Dict[str, Any], timeout: float = 8.0, *, testnet: bool = False) -> List[Any]:
    hosts = ("https://testnet.binancefuture.com",) if testnet else ("https://fapi.binance.com",)
    payload = _http_get_json(hosts, path, params, timeout=timeout)
    return list(payload) if isinstance(payload, list) else []


def _gate_public_json(path: str, params: Dict[str, Any], timeout: float = 8.0, *, testnet: bool = False) -> List[Any]:
    hosts = ("https://fx-api-testnet.gateio.ws/api/v4",) if testnet else ("https://api.gateio.ws/api/v4",)
    payload = _http_get_json(hosts, path, params, timeout=timeout)
    return list(payload) if isinstance(payload, list) else []


def _binance_symbol(inst_id: str) -> str:
    return f"{canonical_base(inst_id)}USDT"


def _gate_contract(inst_id: str) -> str:
    return f"{canonical_base(inst_id)}_USDT"


def _lower_interval(bar: str) -> str:
    b = str(bar or "15m").strip()
    if b in {"1M", "1W", "1D", "1d"}:
        return "1d" if b in {"1D", "1d"} else b.lower()
    return b.lower()


def _paginate_backwards(
    *,
    max_pages: int,
    cutoff_ms: int,
    fetch_page: Callable[[int, Optional[int]], List[Any]],
    extract_ts_record: Callable[[Any], Optional[Tuple[int, Any]]],
    use_sleep: bool,
) -> List[Any]:
    seen: Dict[int, Any] = {}
    cursor: Optional[int] = None
    for page in range(max_pages):
        rows = fetch_page(page, cursor)
        if not rows:
            break
        oldest_ts: Optional[int] = None
        added = 0
        for row in rows:
            parsed = extract_ts_record(row)
            if parsed is None:
                continue
            ts_ms, rec = parsed
            oldest_ts = ts_ms if oldest_ts is None else min(oldest_ts, ts_ms)
            if ts_ms not in seen:
                added += 1
            seen[ts_ms] = rec
        if oldest_ts is None or oldest_ts <= cutoff_ms or added == 0:
            break
        next_cursor = oldest_ts - 1
        if cursor is not None and next_cursor >= cursor:
            break
        cursor = next_cursor
        if use_sleep:
            time.sleep(0.08)
    return [seen[k] for k in sorted(seen.keys()) if k >= cutoff_ms]


def fetch_paginated_okx_candles(
    inst_id: str,
    bar: str = "1H",
    *,
    days: int = 90,
    max_pages: int = 120,
    mark: bool = False,
    cutoff_ms: Optional[int] = None,
    request_fn=None,
) -> List[List[Any]]:
    """分页拉取 OKX 历史 K 线（时间正序 `[[ts_ms, o, h, l, c, v], ...]`）。"""
    req = request_fn or _okx_public_json
    now_ms = int(time.time() * 1000)
    eff_cutoff = int(cutoff_ms) if cutoff_ms is not None else (now_ms - int(max(1, days) * 86400 * 1000))
    eff_max_pages = _dynamic_max_pages(
        now_ms=now_ms,
        cutoff_ms=eff_cutoff,
        bar_ms=_bar_duration_ms(bar),
        page_limit=100,
        default_max=max_pages if cutoff_ms is None else 2,
    )
    seen: Dict[int, List[Any]] = {}
    after: Optional[str] = None
    history_path = "/api/v5/market/history-mark-price-candles" if mark else "/api/v5/market/history-candles"
    recent_path = "/api/v5/market/mark-price-candles" if mark else "/api/v5/market/candles"

    for page in range(eff_max_pages):
        params: Dict[str, Any] = {"instId": inst_id, "bar": bar, "limit": 100}
        if after is not None:
            params["after"] = after
        rows = req(recent_path if page == 0 else history_path, params)
        if not rows and page == 0:
            rows = req(history_path, params)
        if not rows:
            break
        oldest_ts = None
        added = 0
        for c in rows:
            try:
                ts_ms = int(c[0])
                oldest_ts = ts_ms if oldest_ts is None else min(oldest_ts, ts_ms)
                if len(c) >= (6 if mark else 9) and str(c[-1]) != "1":
                    continue
                volume = 0.0 if mark or len(c) <= 5 else float(c[5])
                rec = [ts_ms, float(c[1]), float(c[2]), float(c[3]), float(c[4]), volume]
            except (ValueError, TypeError, IndexError) as exc:
                _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
                continue
            if ts_ms not in seen:
                added += 1
            seen[ts_ms] = rec
        if oldest_ts is None or oldest_ts <= eff_cutoff or str(oldest_ts) == after or added == 0:
            break
        after = str(oldest_ts)
        if request_fn is None:
            time.sleep(0.08)

    return [seen[k] for k in sorted(seen.keys()) if k >= eff_cutoff]


def fetch_okx_funding_history(
    inst_id: str,
    *,
    days: int = 90,
    max_pages: int = 15,
    cutoff_ms: Optional[int] = None,
    request_fn=None,
) -> List[Dict[str, Any]]:
    """拉取 OKX 历史资金费率序列。"""
    req = request_fn or _okx_public_json
    now_ms = int(time.time() * 1000)
    eff_cutoff = int(cutoff_ms) if cutoff_ms is not None else (now_ms - int(max(1, days) * 86400 * 1000))
    by_ts: Dict[int, Dict[str, Any]] = {}
    after: Optional[str] = None
    for _ in range(max_pages):
        params: Dict[str, Any] = {"instId": inst_id, "limit": 100}
        if after is not None:
            params["after"] = after
        rows = req("/api/v5/public/funding-rate-history", params)
        if not rows:
            break
        oldest = None
        added = 0
        for r in rows:
            try:
                ts_ms = int(r.get("fundingTime") or 0)
            except (TypeError, ValueError) as exc:
                _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
                continue
            if ts_ms <= 0:
                continue
            if ts_ms not in by_ts:
                added += 1
            by_ts[ts_ms] = r
            if oldest is None or ts_ms < oldest:
                oldest = ts_ms
        if oldest is None or oldest <= eff_cutoff or added == 0:
            break
        after = str(oldest)
        if request_fn is None:
            time.sleep(0.08)
    return [by_ts[k] for k in sorted(by_ts.keys()) if k >= eff_cutoff]


def fetch_okx_oi_history(
    inst_id: str,
    bar: str = "1H",
    *,
    days: int = 90,
    max_pages: int = 30,
    cutoff_ms: Optional[int] = None,
    request_fn=None,
) -> List[Dict[str, Any]]:
    """拉取 OKX 历史持仓量 (OI USD) 序列。"""
    req = request_fn or _okx_public_json
    now_ms = int(time.time() * 1000)
    eff_cutoff = int(cutoff_ms) if cutoff_ms is not None else (now_ms - int(max(1, days) * 86400 * 1000))

    def fetch_page(_page: int, cursor: Optional[int]) -> List[Any]:
        params: Dict[str, Any] = {"instId": inst_id, "period": bar, "limit": 100}
        if cursor is not None:
            params["end"] = str(cursor)
        return req("/api/v5/rubik/stat/contracts/open-interest-history", params)

    def parse_row(row: Any) -> Optional[Tuple[int, Dict[str, Any]]]:
        try:
            if isinstance(row, dict):
                ts_ms = int(row.get("ts_ms") or row.get("ts") or 0)
                oi_usd = float(row.get("oi_usd") or row.get("oiUsd") or row.get("oi") or 0.0)
            else:
                ts_ms = int(row[0])
                oi_usd = float(row[3] if len(row) > 3 else row[1])
        except (TypeError, ValueError, IndexError):
            return None
        if ts_ms <= 0:
            return None
        return ts_ms, {"ts_ms": ts_ms, "oi_usd": oi_usd}

    return _paginate_backwards(
        max_pages=max_pages,
        cutoff_ms=eff_cutoff,
        fetch_page=fetch_page,
        extract_ts_record=parse_row,
        use_sleep=request_fn is None,
    )


def fetch_paginated_binance_candles(
    inst_id: str,
    bar: str = "1H",
    *,
    days: int = 90,
    max_pages: int = 120,
    mark: bool = False,
    cutoff_ms: Optional[int] = None,
    request_fn=None,
) -> List[List[Any]]:
    """分页拉取 Binance USD-M Futures 历史 K 线或标记价格 K 线。"""
    req = request_fn or _binance_public_json
    now_ms = int(time.time() * 1000)
    eff_cutoff = int(cutoff_ms) if cutoff_ms is not None else (now_ms - int(max(1, days) * 86400 * 1000))
    eff_max_pages = _dynamic_max_pages(
        now_ms=now_ms,
        cutoff_ms=eff_cutoff,
        bar_ms=_bar_duration_ms(bar),
        page_limit=1500,
        default_max=max_pages if cutoff_ms is None else 2,
    )
    path = "/fapi/v1/markPriceKlines" if mark else "/fapi/v1/klines"
    symbol = _binance_symbol(inst_id)
    interval = _lower_interval(bar)

    def fetch_page(_page: int, cursor: Optional[int]) -> List[Any]:
        params: Dict[str, Any] = {"symbol": symbol, "interval": interval, "limit": 1500}
        if cursor is not None:
            params["endTime"] = int(cursor)
        return req(path, params)

    def parse_row(c: Any) -> Optional[Tuple[int, List[Any]]]:
        try:
            ts_ms = int(c[0])
            if len(c) > 6 and int(c[6]) > now_ms:
                return None
            vol = 0.0 if mark or len(c) <= 5 else float(c[5])
            return ts_ms, [ts_ms, float(c[1]), float(c[2]), float(c[3]), float(c[4]), vol]
        except (TypeError, ValueError, IndexError):
            return None

    return _paginate_backwards(
        max_pages=eff_max_pages,
        cutoff_ms=eff_cutoff,
        fetch_page=fetch_page,
        extract_ts_record=parse_row,
        use_sleep=request_fn is None,
    )


def fetch_binance_funding_history(
    inst_id: str,
    *,
    days: int = 90,
    max_pages: int = 20,
    cutoff_ms: Optional[int] = None,
    request_fn=None,
) -> List[Dict[str, Any]]:
    """拉取 Binance Futures 历史资金费率。"""
    req = request_fn or _binance_public_json
    now_ms = int(time.time() * 1000)
    eff_cutoff = int(cutoff_ms) if cutoff_ms is not None else (now_ms - int(max(1, days) * 86400 * 1000))
    symbol = _binance_symbol(inst_id)

    def fetch_page(_page: int, cursor: Optional[int]) -> List[Any]:
        params: Dict[str, Any] = {"symbol": symbol, "limit": 1000}
        if cursor is not None:
            params["endTime"] = int(cursor)
        return req("/fapi/v1/fundingRate", params)

    def parse_row(r: Any) -> Optional[Tuple[int, Dict[str, Any]]]:
        try:
            ts_ms = int(r["fundingTime"])
            rate = float(r["fundingRate"])
        except (TypeError, ValueError, KeyError):
            return None
        if ts_ms <= 0:
            return None
        return ts_ms, {"ts_ms": ts_ms, "funding_rate": rate, "realized_rate": rate}

    return _paginate_backwards(
        max_pages=max_pages,
        cutoff_ms=eff_cutoff,
        fetch_page=fetch_page,
        extract_ts_record=parse_row,
        use_sleep=request_fn is None,
    )


def fetch_binance_oi_history(
    inst_id: str,
    bar: str = "1h",
    *,
    days: int = 30,
    max_pages: int = 20,
    cutoff_ms: Optional[int] = None,
    request_fn=None,
) -> List[Dict[str, Any]]:
    """拉取 Binance Futures 历史未平仓合约价值 (OI USD)。"""
    req = request_fn or _binance_public_json
    now_ms = int(time.time() * 1000)
    eff_cutoff = int(cutoff_ms) if cutoff_ms is not None else (now_ms - int(max(1, days) * 86400 * 1000))
    symbol = _binance_symbol(inst_id)
    period = _lower_interval(bar)

    def fetch_page(_page: int, cursor: Optional[int]) -> List[Any]:
        params: Dict[str, Any] = {"symbol": symbol, "period": period, "limit": 500}
        if cursor is not None:
            params["endTime"] = int(cursor)
        return req("/futures/data/openInterestHist", params)

    def parse_row(r: Any) -> Optional[Tuple[int, Dict[str, Any]]]:
        try:
            ts_ms = int(r.get("timestamp") or 0)
            oi_usd = float(r.get("sumOpenInterestValue") or r.get("sumOpenInterest") or 0.0)
        except (TypeError, ValueError, AttributeError):
            return None
        if ts_ms <= 0:
            return None
        return ts_ms, {"ts_ms": ts_ms, "oi_usd": oi_usd}

    return _paginate_backwards(
        max_pages=max_pages,
        cutoff_ms=eff_cutoff,
        fetch_page=fetch_page,
        extract_ts_record=parse_row,
        use_sleep=request_fn is None,
    )


def fetch_paginated_gate_candles(
    inst_id: str,
    bar: str = "1H",
    *,
    days: int = 90,
    max_pages: int = 120,
    mark: bool = False,
    cutoff_ms: Optional[int] = None,
    request_fn=None,
) -> List[List[Any]]:
    """分页拉取 Gate.io USDT 永续 K 线或标记价格 K 线。"""
    req = request_fn or _gate_public_json
    now_ms = int(time.time() * 1000)
    eff_cutoff = int(cutoff_ms) if cutoff_ms is not None else (now_ms - int(max(1, days) * 86400 * 1000))
    eff_max_pages = _dynamic_max_pages(
        now_ms=now_ms,
        cutoff_ms=eff_cutoff,
        bar_ms=_bar_duration_ms(bar),
        page_limit=1000,
        default_max=max_pages if cutoff_ms is None else 2,
    )
    base_contract = _gate_contract(inst_id)
    contract = f"mark_{base_contract}" if mark else base_contract
    interval = _lower_interval(bar)

    def fetch_page(_page: int, cursor: Optional[int]) -> List[Any]:
        params: Dict[str, Any] = {"contract": contract, "interval": interval, "limit": 1000}
        if cursor is not None:
            params["to"] = int(cursor // 1000)
        return req("/futures/usdt/candlesticks", params)

    def parse_row(r: Any) -> Optional[Tuple[int, List[Any]]]:
        try:
            if isinstance(r, dict):
                t_raw = int(r["t"])
                ts_ms = t_raw * 1000 if t_raw < 1_000_000_000_000 else t_raw
                vol = 0.0 if mark else float(r.get("v") or 0.0)
                return ts_ms, [ts_ms, float(r["o"]), float(r["h"]), float(r["l"]), float(r["c"]), vol]
            t_raw = int(r[0])
            ts_ms = t_raw * 1000 if t_raw < 1_000_000_000_000 else t_raw
            vol = 0.0 if mark or len(r) <= 5 else float(r[5])
            return ts_ms, [ts_ms, float(r[1]), float(r[2]), float(r[3]), float(r[4]), vol]
        except (TypeError, ValueError, KeyError, IndexError):
            return None

    return _paginate_backwards(
        max_pages=eff_max_pages,
        cutoff_ms=eff_cutoff,
        fetch_page=fetch_page,
        extract_ts_record=parse_row,
        use_sleep=request_fn is None,
    )


def fetch_gate_funding_history(
    inst_id: str,
    *,
    days: int = 90,
    max_pages: int = 20,
    cutoff_ms: Optional[int] = None,
    request_fn=None,
) -> List[Dict[str, Any]]:
    """拉取 Gate.io USDT 永续历史资金费率。"""
    req = request_fn or _gate_public_json
    now_ms = int(time.time() * 1000)
    eff_cutoff = int(cutoff_ms) if cutoff_ms is not None else (now_ms - int(max(1, days) * 86400 * 1000))
    contract = _gate_contract(inst_id)

    def fetch_page(_page: int, cursor: Optional[int]) -> List[Any]:
        params: Dict[str, Any] = {"contract": contract, "limit": 1000}
        if cursor is not None:
            params["to"] = int(cursor // 1000)
        return req("/futures/usdt/funding_rate", params)

    def parse_row(r: Any) -> Optional[Tuple[int, Dict[str, Any]]]:
        try:
            t_raw = int(r.get("t") or 0)
            ts_ms = t_raw * 1000 if t_raw < 1_000_000_000_000 else t_raw
            rate = float(r.get("r"))
        except (TypeError, ValueError, AttributeError):
            return None
        if ts_ms <= 0:
            return None
        return ts_ms, {"ts_ms": ts_ms, "funding_rate": rate, "realized_rate": rate}

    return _paginate_backwards(
        max_pages=max_pages,
        cutoff_ms=eff_cutoff,
        fetch_page=fetch_page,
        extract_ts_record=parse_row,
        use_sleep=request_fn is None,
    )


def fetch_gate_oi_history(
    inst_id: str,
    bar: str = "1H",
    *,
    days: int = 30,
    max_pages: int = 20,
    cutoff_ms: Optional[int] = None,
    request_fn=None,
) -> List[Dict[str, Any]]:
    """拉取 Gate.io USDT 永续历史持仓量 (OI USD)。"""
    req = request_fn or _gate_public_json
    now_ms = int(time.time() * 1000)
    eff_cutoff = int(cutoff_ms) if cutoff_ms is not None else (now_ms - int(max(1, days) * 86400 * 1000))
    contract = _gate_contract(inst_id)
    interval = _lower_interval(bar)

    def fetch_page(_page: int, cursor: Optional[int]) -> List[Any]:
        params: Dict[str, Any] = {"contract": contract, "interval": interval, "limit": 100}
        if cursor is not None:
            params["to"] = int(cursor // 1000)
        return req("/futures/usdt/contract_stats", params)

    def parse_row(r: Any) -> Optional[Tuple[int, Dict[str, Any]]]:
        try:
            t_raw = int(r.get("time") or r.get("t") or 0)
            ts_ms = t_raw * 1000 if t_raw < 1_000_000_000_000 else t_raw
            oi_usd = float(r.get("open_interest_usd") or r.get("open_interest") or 0.0)
        except (TypeError, ValueError, AttributeError):
            return None
        if ts_ms <= 0:
            return None
        return ts_ms, {"ts_ms": ts_ms, "oi_usd": oi_usd}

    return _paginate_backwards(
        max_pages=max_pages,
        cutoff_ms=eff_cutoff,
        fetch_page=fetch_page,
        extract_ts_record=parse_row,
        use_sleep=request_fn is None,
    )


def _venue_key(venue: str, environment: str) -> str:
    if venue == "okx":
        return "okx-demo" if environment == "demo" else "okx"
    if venue == "binance":
        return "binance-testnet" if environment == "demo" else "binance"
    return "gate-testnet" if environment == "demo" else "gate"


def history_fetchers(venue: str):
    """Select the existing public data readers for one venue."""
    fetchers = {
        "okx": (fetch_paginated_okx_candles, fetch_okx_funding_history, fetch_okx_oi_history),
        "binance": (fetch_paginated_binance_candles, fetch_binance_funding_history, fetch_binance_oi_history),
        "gate": (fetch_paginated_gate_candles, fetch_gate_funding_history, fetch_gate_oi_history),
    }
    return fetchers[venue]


def ingest_universe_history(
    warehouse: Optional[MarketReplayWarehouse] = None,
    *,
    symbols: Optional[Sequence[str]] = None,
    bars: Sequence[str] = ("15m", "1H", "4H"),
    days: int = 90,
    include_funding: bool = True,
    include_mark: bool = False,
    include_oi: bool = False,
    oi_bar: str = "1H",
    venue: str = "okx",
    environment: str = "live",
    incremental: bool = False,
    request_fn=None,
) -> Dict[str, Any]:
    """批量抓取标的池多周期 K 线、标记价、资金费率与 OI 存入本地 SQLite Replay Warehouse。"""
    v = str(venue or "okx").strip().lower()
    if v not in _SUPPORTED_VENUES:
        raise ValueError(f"Unsupported venue {venue!r}; expected one of {_SUPPORTED_VENUES}")
    if environment not in {"live", "demo"}:
        raise ValueError("Environment must be live or demo")

    venue_key = _venue_key(v, environment)
    req_fn = request_fn
    if req_fn is None and environment == "demo":
        if v == "okx":
            def req_fn(path, params):
                return _okx_public_json(path, params, simulated=True)
        elif v == "binance":
            def req_fn(path, params):
                return _binance_public_json(path, params, testnet=True)
        else:
            def req_fn(path, params):
                return _gate_public_json(path, params, testnet=True)

    wh = warehouse or MarketReplayWarehouse(DEFAULT_DB_PATH)
    if symbols is None:
        from instrument_pool import load_instruments
        symbols = [item["instId"] for item in load_instruments() if item.get("instId")]

    candle_fn, funding_fn, oi_fn = history_fetchers(v)

    now_ms = int(time.time() * 1000)
    default_cutoff = now_ms - int(max(1, days) * 86400 * 1000)
    summary: Dict[str, Any] = {
        "venue": venue_key,
        "days": int(days),
        "environment": environment,
        "incremental": bool(incremental),
        "symbols": {},
    }
    for sym in symbols:
        sym_stat: Dict[str, int] = {}
        for bar in bars:
            b_ms = _bar_duration_ms(bar)
            c_cutoff: Optional[int] = None
            if incremental:
                latest = wh.latest_candle_ts(venue_key, sym, bar)
                if latest is not None:
                    c_cutoff = max(default_cutoff, latest - 2 * b_ms)
            candles = candle_fn(sym, bar=bar, days=days, cutoff_ms=c_cutoff, request_fn=req_fn)
            sym_stat[f"candles_{bar.lower()}"] = wh.ingest_candles(venue_key, sym, bar, candles)
            if include_mark:
                m_cutoff: Optional[int] = None
                if incremental:
                    m_latest = wh.latest_candle_ts(f"{venue_key}-mark", sym, bar)
                    if m_latest is not None:
                        m_cutoff = max(default_cutoff, m_latest - 2 * b_ms)
                marks = candle_fn(sym, bar=bar, days=days, mark=True, cutoff_ms=m_cutoff, request_fn=req_fn)
                sym_stat[f"marks_{bar.lower()}"] = wh.ingest_candles(f"{venue_key}-mark", sym, bar, marks)
        if include_funding:
            f_cutoff: Optional[int] = None
            if incremental:
                f_latest = wh.latest_funding_ts(venue_key, sym)
                if f_latest is not None:
                    f_cutoff = max(default_cutoff, f_latest - 8 * 3600 * 1000)
            funding = funding_fn(sym, days=days, cutoff_ms=f_cutoff, request_fn=req_fn)
            sym_stat["funding"] = wh.ingest_funding_history(venue_key, sym, funding)
        if include_oi:
            oi_cutoff: Optional[int] = None
            if incremental:
                oi_latest = wh.latest_oi_ts(venue_key, sym, oi_bar)
                if oi_latest is not None:
                    oi_cutoff = max(default_cutoff, oi_latest - 2 * _bar_duration_ms(oi_bar))
            oi_rows = oi_fn(sym, bar=oi_bar, days=days, cutoff_ms=oi_cutoff, request_fn=req_fn)
            sym_stat[f"oi_{oi_bar.lower()}"] = wh.ingest_oi_history(venue_key, sym, oi_bar, oi_rows)
        summary["symbols"][sym] = sym_stat
    return summary


def _default_ingest_venue() -> str:
    from astra_backend.editions import active_venue

    v = active_venue("okx")
    return v if v in _SUPPORTED_VENUES else "okx"


def main() -> None:
    parser = argparse.ArgumentParser(description="Ingest 90-180d multi-venue history into MarketReplayWarehouse")
    parser.add_argument("--venue", choices=_SUPPORTED_VENUES, default=_default_ingest_venue(), help="Target exchange venue")
    parser.add_argument("--days", type=int, default=90, help="Lookback days (default 90)")
    parser.add_argument("--bars", default="15m,1H,4H", help="Comma-separated bars")
    parser.add_argument("--symbols", default="", help="Comma-separated instIds (empty = pool)")
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH), help="Warehouse SQLite path")
    parser.add_argument("--environment", choices=("live", "demo"), default="live")
    parser.add_argument("--mark-prices", action="store_true", help="Store separate mark-price candles")
    parser.add_argument("--incremental", action="store_true", help="Incremental tail sync (capped at 7d)")
    parser.add_argument("--oi-history", action="store_true", help="Ingest historical Open Interest (USD) series")
    parser.add_argument("--oi-bar", default="1H", help="OI granularity (default 1H)")
    args = parser.parse_args()

    wh = MarketReplayWarehouse(Path(args.db))
    syms = [s.strip() for s in args.symbols.split(",") if s.strip()] or None
    bars = [b.strip() for b in args.bars.split(",") if b.strip()]
    eff_days = min(int(args.days), 7) if args.incremental else int(args.days)
    res = ingest_universe_history(
        wh,
        symbols=syms,
        bars=bars,
        days=eff_days,
        include_mark=args.mark_prices,
        include_oi=args.oi_history,
        oi_bar=args.oi_bar,
        venue=args.venue,
        environment=args.environment,
        incremental=bool(args.incremental),
    )
    from astra_backend.logging_setup import get_stdout_logger

    res["incremental"] = bool(args.incremental)
    res["oi_history_requested"] = bool(args.oi_history)
    get_stdout_logger(__name__).info("%s", json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
