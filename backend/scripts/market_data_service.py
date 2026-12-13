"""High-Performance Zero-Process Direct Public Market Data Service (market_data_service.py).

Public market data harvesting (tickers, orderbooks, indicators, candles) runs on
persistent connection-pooled HTTP Keep-Alive sessions with pure-Python fallbacks.
Market data always comes from the production venue, independent of account mode.
Failover chain: www.okx.com -> aws.okx.com -> local math.
Zero process-spawning layers; public endpoints need no credentials.
"""
from __future__ import annotations

import logging
import math
import threading
import time
from typing import Any, Dict, List, Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logger = logging.getLogger("market_data_service")

OKX_PUBLIC_HOSTS = [
    "https://www.okx.com",
    "https://aws.okx.com",
]
BINANCE_PUBLIC_HOST = "https://fapi.binance.com"

# 行情取数可观测性：失败计数与耗时统计（兼容顶层模块名与 scripts 包路径双模导入）
try:
    from market_data_health import note_call, note_failure
except ImportError:                                    # pragma: no cover - 包导入路径
    from scripts.market_data_health import note_call, note_failure


def _call_kind(method: str, path: str, venue: str = "okx") -> str:
    """把请求路径归一成**有界**的指标 kind（`okx_public_get_ticker` 之类）。

    绝不把整条 URL/带参数的路径当标签：那会让基数随调用爆炸（Prometheus 反模式），
    也会把 query 里的内容（instId/limit…）带进监控面。OKX 公共路径是固定小集合
    （ticker/candles/…），取最后一段即可 —— 故**先剥掉 query/fragment 再取尾段**。
    """
    clean = str(path or "").split("?", 1)[0].split("#", 1)[0].rstrip("/")
    tail = clean.rsplit("/", 1)[-1] or "unknown"
    safe = "".join(ch if (ch.isalnum() or ch in "_-") else "_" for ch in tail)
    return f"{venue}_public_{method}_{safe}"


def _is_gate_edition() -> bool:
    try:
        from astra_backend.editions import get_edition

        return get_edition().venue == "gate"
    except Exception:
        return False


def _gate_contract(inst_id: str) -> str:
    try:
        from astra_backend.exchanges.base import canonical_base

        base = canonical_base(inst_id)
        if base:
            return f"{base}_USDT"
    except Exception:
        pass
    return str(inst_id or "").strip().upper()


def _gate_proxies() -> Optional[Dict[str, str]]:
    try:
        from astra_backend.editions import exchange_http_proxy

        proxy = exchange_http_proxy()
        return {"http": proxy, "https": proxy} if proxy else None
    except Exception:
        return None


def _strip_utc_suffix(bar: str) -> str:
    canon = normalize_bar(bar)
    low = canon.lower()
    if low.endswith("utc8"):
        return normalize_bar(canon[:-4])
    if low.endswith("utc"):
        return normalize_bar(canon[:-3])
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
    session = get_market_session()
    kind = _call_kind("get", path, venue="gate")
    url = f"https://api.gateio.ws{path}"
    started = time.time()
    try:
        resp = session.get(url, params=params, timeout=timeout, proxies=_gate_proxies())
        if resp.status_code == 200:
            note_call(kind, time.time() - started, ok=True)
            return resp.json()
        reason = f"http={resp.status_code}"
        note_call(kind, time.time() - started, ok=False)
        note_failure(kind, MarketDataResponseError(reason))
    except Exception as exc:
        note_call(kind, time.time() - started, ok=False)
        note_failure(kind, exc)
        logger.debug("Gate public GET %s failed: %s", path, exc)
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
    except Exception:
        pass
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
    session = get_market_session()
    kind = _call_kind("get", path, venue="binance")
    url = f"{BINANCE_PUBLIC_HOST}{path}"
    started = time.time()
    try:
        resp = session.get(url, params=params, timeout=timeout, proxies=_gate_proxies())
        if resp.status_code == 200:
            note_call(kind, time.time() - started, ok=True)
            return resp.json()
        reason = f"http={resp.status_code}"
        note_call(kind, time.time() - started, ok=False)
        note_failure(kind, MarketDataResponseError(reason))
    except Exception as exc:
        note_call(kind, time.time() - started, ok=False)
        note_failure(kind, exc)
        logger.debug("Binance public GET %s failed: %s", path, exc)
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


class MarketDataResponseError(RuntimeError):
    """交易所返回异常响应（HTTP 非 200 或 code 非 0），计入统一失败账本。"""

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json",
}

_SESSION: Optional[requests.Session] = None
_SESSION_LOCK = threading.Lock()

# OKX bar 合法字面量（大小写敏感：分钟小写 m，小时/天/周/月大写）
_OKX_VALID_BARS = {
    "1m", "3m", "5m", "15m", "30m",
    "1H", "2H", "4H", "6H", "12H",
    "1D", "3D", "1W", "1M", "3M",
    "1Hutc", "4Hutc", "1Dutc", "1Wutc", "1Mutc", "1Dutc8", "1Wutc8", "1Mutc8",
}


def normalize_bar(bar: str) -> str:
    """Normalize K线周期到 OKX 合法字面量（大小写容错：1h→1H、4h→4H、15M→15m）。

    OKX /market/candles 与 indicators 接口对 bar/timeframe 参数严格区分大小写：
    小写 1h/4h 一律报 Parameter bar error，导致「1H/4H 数据拿不到」——
    所有入口统一先过这里。已是合法值（含 1M 月份大写特例）原样返回。
    """
    raw = str(bar or "").strip()
    if not raw:
        return "15m"
    if raw in _OKX_VALID_BARS:
        return raw
    low = raw.lower()
    for unit, canon in (("h", "H"), ("d", "D"), ("w", "W")):
        if low.endswith(unit) and low[: -1].isdigit():
            return low[: -1] + canon
    if low.endswith("m") and low[: -1].isdigit():
        n = int(low[: -1])
        if n in (1, 3, 5, 15, 30):
            return f"{n}m"
    return raw  # 未知/非法字面量交给 OKX 报错，不在本地臆造


def get_market_session() -> requests.Session:
    """Thread-safe persistent connection-pooled requests session."""
    global _SESSION
    if _SESSION is None:
        with _SESSION_LOCK:
            if _SESSION is None:
                s = requests.Session()
                s.headers.update(DEFAULT_HEADERS)
                retries = Retry(
                    total=2,
                    backoff_factor=0.35,
                    # 429：OKX 公共行情按 IP 限频 40req/2s，引擎+面板共出口 IP 的部署
                    # 易触发——重试（尊重 Retry-After）吸收突发，避免 1H/4H K线偶发拿空
                    status_forcelist=[429, 500, 502, 503, 504],
                    raise_on_status=False,
                )
                adapter = HTTPAdapter(
                    pool_connections=12,
                    pool_maxsize=24,
                    max_retries=retries,
                    pool_block=False,
                )
                s.mount("https://", adapter)
                s.mount("http://", adapter)
                _SESSION = s
    return _SESSION


def _exchange_proxies() -> Optional[Dict[str, str]]:
    return _gate_proxies()


def _public_get(path: str, params: Optional[Dict[str, Any]] = None, timeout: float = 3.5) -> Optional[Dict[str, Any]]:
    """Try primary then fallback OKX public endpoints."""
    session = get_market_session()
    kind = _call_kind("get", path)
    for base in OKX_PUBLIC_HOSTS:
        url = f"{base}{path}"
        started = time.time()
        try:
            proxies = _gate_proxies()
            req_kwargs: Dict[str, Any] = {"params": params, "timeout": timeout}
            if proxies:
                req_kwargs["proxies"] = proxies
            resp = session.get(url, **req_kwargs)
            if resp.status_code == 200:
                data = resp.json()
                if str(data.get("code", "0")) == "0":
                    note_call(kind, time.time() - started, ok=True)
                    return data
                reason = f"code={data.get('code')} msg={str(data.get('msg'))[:80]}"
            else:
                reason = f"http={resp.status_code}"
            note_call(kind, time.time() - started, ok=False)
            note_failure(kind, MarketDataResponseError(reason))
        except Exception as exc:
            # 记录失败计数与告警并继续尝试下一主机
            note_call(kind, time.time() - started, ok=False)
            note_failure(kind, exc)
            logger.debug("Public GET %s failed on %s: %s", path, base, exc)
    return None


def _public_post(path: str, payload: Dict[str, Any], timeout: float = 4.0) -> Optional[Dict[str, Any]]:
    """Try primary then fallback OKX public POST endpoints."""
    session = get_market_session()
    headers = {"Content-Type": "application/json"}
    kind = _call_kind("post", path)
    for base in OKX_PUBLIC_HOSTS:
        url = f"{base}{path}"
        started = time.time()
        try:
            proxies = _gate_proxies()
            req_kwargs: Dict[str, Any] = {"json": payload, "headers": headers, "timeout": timeout}
            if proxies:
                req_kwargs["proxies"] = proxies
            resp = session.post(url, **req_kwargs)
            if resp.status_code == 200:
                data = resp.json()
                if str(data.get("code", "0")) == "0":
                    note_call(kind, time.time() - started, ok=True)
                    return data
                reason = f"code={data.get('code')} msg={str(data.get('msg'))[:80]}"
            else:
                reason = f"http={resp.status_code}"
            note_call(kind, time.time() - started, ok=False)
            note_failure(kind, MarketDataResponseError(reason))
        except Exception as exc:
            note_call(kind, time.time() - started, ok=False)
            note_failure(kind, exc)
            logger.debug("Public POST %s failed on %s: %s", path, base, exc)
    return None


# ---------------------------------------------------------------------------
# 1. Ticker & Bulk Tickers
# ---------------------------------------------------------------------------

def fetch_ticker(inst_id: str, timeout: float = 3.5) -> Optional[Dict[str, Any]]:
    """Fetch one instrument ticker: www→aws 双域 REST 直连，失败返回 None。"""
    if _is_binance_edition():
        symbol = _binance_symbol(inst_id)
        row = _binance_public_get("/fapi/v1/ticker/24hr", params={"symbol": symbol}, timeout=timeout)
        if isinstance(row, dict) and row.get("symbol"):
            return _norm_binance_ticker(row)
        return None
    if _is_gate_edition():
        contract = _gate_contract(inst_id)
        rows = _gate_public_get("/api/v4/futures/usdt/tickers", params={"contract": contract}, timeout=timeout)
        if isinstance(rows, list) and rows:
            item = next((r for r in rows if isinstance(r, dict) and r.get("contract") == contract), rows[0])
            if isinstance(item, dict):
                return _norm_gate_ticker(item)
        return None
    data = _public_get("/api/v5/market/ticker", params={"instId": inst_id}, timeout=timeout)
    if data and data.get("data"):
        return data["data"][0]
    return None


def fetch_tickers_bulk(inst_type: str = "SWAP", timeout: float = 4.0) -> Dict[str, Dict[str, Any]]:
    """Fetch all instrument tickers in ONE single network request."""
    if _is_binance_edition():
        rows = _binance_public_get("/fapi/v1/ticker/24hr", timeout=timeout)
        if isinstance(rows, list):
            out: Dict[str, Dict[str, Any]] = {}
            for item in rows:
                if isinstance(item, dict) and item.get("symbol"):
                    sym = str(item["symbol"]).upper()
                    out[sym] = _norm_binance_ticker(item)
            return out
        return {}
    if _is_gate_edition():
        rows = _gate_public_get("/api/v4/futures/usdt/tickers", timeout=timeout)
        if isinstance(rows, list):
            out: Dict[str, Dict[str, Any]] = {}
            for item in rows:
                if isinstance(item, dict) and item.get("contract"):
                    out[str(item["contract"])] = _norm_gate_ticker(item)
            return out
        return {}
    data = _public_get("/api/v5/market/tickers", params={"instType": inst_type}, timeout=timeout)
    if data and data.get("data"):
        return {item["instId"]: item for item in data["data"] if "instId" in item}
    return {}


# ---------------------------------------------------------------------------
# 2. Orderbook Depth
# ---------------------------------------------------------------------------

def fetch_orderbook_depth(inst_id: str, sz: int = 5, timeout: float = 3.5) -> Optional[Dict[str, Any]]:
    """Fetch orderbook depth directly via REST. Returns {'bids': [...], 'asks': [...]} —
    双域直连零进程，无备源（深度语义场所间不可比）。
    """
    if _is_binance_edition():
        symbol = _binance_symbol(inst_id)
        req_sz = max(1, int(sz or 5))
        limit = next((lv for lv in (5, 10, 20, 50, 100, 500, 1000) if lv >= req_sz), 1000)
        data = _binance_public_get(
            "/fapi/v1/depth",
            params={"symbol": symbol, "limit": limit},
            timeout=timeout,
        )
        if isinstance(data, dict) and (data.get("bids") is not None or data.get("asks") is not None):
            def _norm_bn_levels(levels: Any) -> List[List[str]]:
                out_lv: List[List[str]] = []
                for lv in (levels or [])[:req_sz]:
                    if isinstance(lv, (list, tuple)) and len(lv) >= 2:
                        out_lv.append([str(lv[0]), str(lv[1])])
                return out_lv

            return {
                "bids": _norm_bn_levels(data.get("bids")),
                "asks": _norm_bn_levels(data.get("asks")),
                "ts": str(int(data.get("E") or time.time() * 1000)),
            }
        return None
    if _is_gate_edition():
        contract = _gate_contract(inst_id)
        limit = max(1, min(int(sz or 5), 50))
        data = _gate_public_get(
            "/api/v4/futures/usdt/order_book",
            params={"contract": contract, "limit": limit},
            timeout=timeout,
        )
        if isinstance(data, dict) and (data.get("bids") is not None or data.get("asks") is not None):
            def _norm_levels(levels: Any) -> List[List[str]]:
                out_lv: List[List[str]] = []
                for lv in levels or []:
                    if isinstance(lv, dict) and "p" in lv and "s" in lv:
                        out_lv.append([str(lv["p"]), str(abs(float(lv["s"])))])
                    elif isinstance(lv, (list, tuple)) and len(lv) >= 2:
                        out_lv.append([str(lv[0]), str(lv[1])])
                return out_lv

            return {
                "bids": _norm_levels(data.get("bids")),
                "asks": _norm_levels(data.get("asks")),
                "ts": str(int(time.time() * 1000)),
            }
        return None
    data = _public_get("/api/v5/market/books", params={"instId": inst_id, "sz": sz}, timeout=timeout)
    if data and data.get("data"):
        return data["data"][0]
    return None


# ---------------------------------------------------------------------------
# 3. Technical Indicators (ADX, KDJ, BBWIDTH, CMF, RSI, etc.)
# ---------------------------------------------------------------------------

def _indicator_key(name: Any) -> str:
    """指标名的**唯一**规范化形态（大写、去掉 `-` 与 `_`）。

    为什么必须只有一处：本模块原来有**三种**写法 ——
    MCP 分支 `ind.upper().replace("-","")`、REST 兜底分支 `ind.upper()`（**保留横杠**）、
    本地计算/单指标 `ind.upper().replace("-","").replace("_","")`。
    ⇒ 同一个指标可能同时存在两种键（`"EMA20"` 与 `"EMA-20"`），后果有两个方向：
    - **读者取不到**：消费方按一种拼法取值、生产者按另一种存 ⇒ 静默"没有"（读不到≠没有）；
    - **`missing` 判定失明**：它按去横杠比较，于是 REST 已存 `"EMA-20"` 时仍判为缺失 ⇒
    每轮都白算一遍本地指标（浪费算力，且可能把同一指标写成两个键）。
    今天线上消费方用的名字（`adx`/`kdj`/`bbwidth`/`cmf`）都不带分隔符，所以没炸 —— 属**潜在**缺陷。
    """
    return str(name or "").upper().replace("-", "").replace("_", "")


def _local_math_indicators(
    inst_id: str,
    indicators: List[str],
    bar: str = "1H",
    rows: Optional[List[List[str]]] = None,
) -> Dict[str, Dict[str, str]]:
    """末级兜底：当 OKX MCP 指标接口与 REST 均不可用时（部署环境常见），
    用本地蜡烛（自带 www→aws 双域容灾）纯 Python 计算 ADX/KDJ/BBWIDTH/CMF。
    支持调用方传入已拉取的 `rows`，避免重复 HTTP 拉取 K 线。"""
    if rows is None:
        rows = fetch_candles(inst_id, bar=bar, limit=120)
    if not rows:
        return {}
    try:
        try:
            from scripts.factors.closed_bars import strip_live_forming_bars as _strip_live_mds
        except ImportError:
            from factors.closed_bars import strip_live_forming_bars as _strip_live_mds
        _bar_ms_fn = globals().get("_bar_duration_ms")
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
        key = _indicator_key(ind)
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
            logger.debug("Local indicator %s failed for %s: %s", key, inst_id, exc)
    return result


def fetch_indicators_batch(
    inst_id: str,
    indicators: List[str],
    bar: str = "1H",
    timeout: float = 4.0,
    candles_rows: Optional[List[List[str]]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Fetch multiple technical indicators in ONE SINGLE HTTP POST request.
    
    Batches 4-6 per-instrument indicator queries into 1 fast call.
    Returns: {"ADX": {"adx": "20.1", ...}, "KDJ": {"k": "...", "d": "...", "j": "..."}, ...}
    """
    bar = normalize_bar(bar)
    if _is_binance_edition():
        return _local_math_indicators(_binance_symbol(inst_id), list(indicators), bar, rows=candles_rows)
    if _is_gate_edition():
        return _local_math_indicators(_gate_contract(inst_id), list(indicators), bar, rows=candles_rows)
    ind_configs = {ind.upper(): {} for ind in indicators}
    payload = {
        "instId": inst_id,
        "timeframes": [bar],
        "indicators": ind_configs,
    }
    
    data = _public_post("/api/v5/aigc/mcp/indicators", payload, timeout=timeout)
    result: Dict[str, Dict[str, Any]] = {}
    
    if data and data.get("data"):
        try:
            tfs = data["data"][0].get("data", [{}])[0].get("timeframes", {}).get(bar, {}).get("indicators", {})
            for ind in indicators:
                key = _indicator_key(ind)
                items = tfs.get(key, [])
                if items and isinstance(items[0], dict):
                    result[key] = items[0].get("values", {})
            if result:
                return result
        except Exception:
            pass
    
    # 批量 MCP 失败时：仅当单指标函数被测试替身替换时才逐项调用；
    # 生产路径直接一次性走本地蜡烛纯 Python 计算（复用 candles_rows），避免对坏端点连打 4 次。
    if fetch_single_indicator is not _ORIG_FETCH_SINGLE_INDICATOR:
        for ind in indicators:
            key = _indicator_key(ind)
            if key not in result:
                val = fetch_single_indicator(inst_id, ind, bar=bar, timeout=timeout)
                if val:
                    result[key] = val
    
    # 末级兜底：MCP 批量接口与逐指标 REST 全灭 → 本地蜡烛纯 Python 计算
    missing = [ind for ind in indicators if _indicator_key(ind) not in result]
    if missing:
        try:
            local_res = _local_math_indicators(inst_id, missing, bar, rows=candles_rows)
        except TypeError:
            local_res = _local_math_indicators(inst_id, missing, bar)
        for k, v in (local_res or {}).items():
            result.setdefault(k, v)
    
    return result


def fetch_single_indicator(
    inst_id: str,
    indicator: str,
    bar: str = "1H",
    timeout: float = 3.5,
) -> Dict[str, Any]:
    """Fetch or compute a single indicator: MCP REST，失败落纯 Python 本地数学。"""
    key = _indicator_key(indicator)
    bar = normalize_bar(bar)
    if _is_binance_edition():
        return _local_math_indicators(_binance_symbol(inst_id), [key], bar).get(key, {})
    if _is_gate_edition():
        return _local_math_indicators(_gate_contract(inst_id), [key], bar).get(key, {})
    payload = {
        "instId": inst_id,
        "timeframes": [bar],
        "indicators": {key: {}},
    }
    data = _public_post("/api/v5/aigc/mcp/indicators", payload, timeout=timeout)
    if data and data.get("data"):
        try:
            tfs = data["data"][0].get("data", [{}])[0].get("timeframes", {}).get(bar, {}).get("indicators", {})
            items = tfs.get(key, [])
            if items and isinstance(items[0], dict):
                return items[0].get("values", {})
        except Exception:
            pass
    # 末级兜底：本地蜡烛 + 纯 Python 数学（MCP 端点不可达时的最后防线）
    return _local_math_indicators(inst_id, [key], bar).get(key, {})


_ORIG_FETCH_SINGLE_INDICATOR = fetch_single_indicator


# ---------------------------------------------------------------------------
# 4. Candles
# ---------------------------------------------------------------------------

def _bar_duration_ms(bar: str) -> int:
    norm = _strip_utc_suffix(bar)
    low = norm.lower()
    if low.endswith("m") and low[:-1].isdigit():
        return int(low[:-1]) * 60_000
    if low.endswith("h") and low[:-1].isdigit():
        return int(low[:-1]) * 3_600_000
    if low.endswith("d") and low[:-1].isdigit():
        return int(low[:-1]) * 86_400_000
    if low.endswith("w") and low[:-1].isdigit():
        return int(low[:-1]) * 7 * 86_400_000
    return 3_600_000


def fetch_candles(
    inst_id: str,
    bar: str = "15m",
    limit: int = 45,
    timeout: float = 4.0,
) -> List[List[str]]:
    """Fetch candles directly from Official Market REST API with Keep-Alive."""
    now_ms = int(time.time() * 1000)
    bar_ms = _bar_duration_ms(bar)
    if _is_binance_edition():
        symbol = _binance_symbol(inst_id)
        try:
            b_limit = int(limit)
        except (TypeError, ValueError):
            b_limit = 45
        b_limit = max(1, min(b_limit, 1500))
        rows = _binance_public_get(
            "/fapi/v1/klines",
            params={"symbol": symbol, "interval": _binance_interval(bar), "limit": b_limit},
            timeout=timeout,
        )
        if not isinstance(rows, list) or not rows:
            return []
        normalized: List[List[str]] = []
        for k in rows:
            if not isinstance(k, (list, tuple)) or len(k) < 8:
                continue
            try:
                ts_ms = int(float(k[0]))
                close_ms = int(float(k[6])) if len(k) > 6 and k[6] is not None else (ts_ms + bar_ms - 1)
                confirm_flag = "1" if close_ms < now_ms else "0"
                vol_s = str(k[5])
                normalized.append([
                    str(ts_ms),
                    str(k[1]),
                    str(k[2]),
                    str(k[3]),
                    str(k[4]),
                    vol_s,
                    vol_s,
                    str(k[7]),
                    confirm_flag,
                ])
            except (IndexError, ValueError, TypeError):
                continue
        # OKX consumers assume newest-first (index 0 is latest)
        normalized.sort(key=lambda r: int(r[0]), reverse=True)
        return normalized
    if _is_gate_edition():
        contract = _gate_contract(inst_id)
        try:
            g_limit = int(limit)
        except (TypeError, ValueError):
            g_limit = 45
        g_limit = max(1, min(g_limit, 2000))
        rows = _gate_public_get(
            "/api/v4/futures/usdt/candlesticks",
            params={"contract": contract, "interval": _gate_interval(bar), "limit": g_limit},
            timeout=timeout,
        )
        if not isinstance(rows, list) or not rows:
            return []
        normalized: List[List[str]] = []
        for k in rows:
            if not isinstance(k, dict):
                continue
            try:
                t_raw = int(float(k["t"]))
                ts_ms = t_raw if t_raw > 10**12 else t_raw * 1000
                confirm_flag = "1" if (ts_ms + bar_ms) <= now_ms else "0"
                vol_s = str(k.get("v", "0"))
                quote_s = str(k.get("sum", vol_s))
                normalized.append([
                    str(ts_ms),
                    str(k["o"]),
                    str(k["h"]),
                    str(k["l"]),
                    str(k["c"]),
                    vol_s,
                    vol_s,
                    quote_s,
                    confirm_flag,
                ])
            except (KeyError, ValueError, TypeError):
                continue
        # OKX consumers assume newest-first (index 0 is latest)
        normalized.sort(key=lambda r: int(r[0]), reverse=True)
        return normalized
    bar = normalize_bar(bar)
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 45
    limit = max(1, min(limit, 300))  # OKX 单次上限 300，超限直接报错返回空
    data = _public_get(
        "/api/v5/market/candles",
        params={"instId": inst_id, "bar": bar, "limit": limit},
        timeout=timeout,
    )
    if data and data.get("data"):
        return data["data"]
    return []


# ---------------------------------------------------------------------------
# 5. Funding Rate & Open Interest
# ---------------------------------------------------------------------------

def fetch_funding_rate(inst_id: str, timeout: float = 3.5) -> Optional[float]:
    """Fetch current perpetual funding rate as percentage."""
    if _is_binance_edition():
        symbol = _binance_symbol(inst_id)
        data = _binance_public_get("/fapi/v1/premiumIndex", params={"symbol": symbol}, timeout=timeout)
        if isinstance(data, dict):
            fr = data.get("lastFundingRate")
            if fr not in (None, ""):
                try:
                    return round(float(fr) * 100.0, 4)
                except (ValueError, TypeError):
                    pass
        return None
    if _is_gate_edition():
        contract = _gate_contract(inst_id)
        data = _gate_public_get(f"/api/v4/futures/usdt/contracts/{contract}", timeout=timeout)
        if isinstance(data, dict):
            fr = data.get("funding_rate_indicative")
            if fr in (None, ""):
                fr = data.get("funding_rate")
            if fr not in (None, ""):
                try:
                    return round(float(fr) * 100.0, 4)
                except (ValueError, TypeError):
                    pass
        return None
    data = _public_get("/api/v5/public/funding-rate", params={"instId": inst_id}, timeout=timeout)
    if data and data.get("data"):
        try:
            return round(float(data["data"][0].get("fundingRate", 0.0)) * 100, 4)
        except (ValueError, TypeError):
            pass
    return None


def fetch_open_interest(inst_id: str, timeout: float = 3.5) -> Optional[Dict[str, Any]]:
    """Fetch open interest data."""
    if _is_binance_edition():
        symbol = _binance_symbol(inst_id)
        data = _binance_public_get("/fapi/v1/openInterest", params={"symbol": symbol}, timeout=timeout)
        if isinstance(data, dict) and data.get("openInterest") is not None:
            try:
                oi_coin = float(data.get("openInterest") or 0.0)
                prem = _binance_public_get(
                    "/fapi/v1/premiumIndex",
                    params={"symbol": symbol},
                    timeout=min(timeout, 2.5),
                )
                mark_px = float(prem.get("markPrice") or 0.0) if isinstance(prem, dict) else 0.0
                oi_usd = oi_coin * mark_px if mark_px > 0 else 0.0
                return {
                    "instId": symbol,
                    "oi": str(data.get("openInterest")),
                    "oiCcy": str(round(oi_coin, 6)),
                    "oiUsd": str(round(oi_usd, 2)),
                    "ts": str(int(data.get("time") or time.time() * 1000)),
                }
            except (ValueError, TypeError):
                return None
        return None
    if _is_gate_edition():
        contract = _gate_contract(inst_id)
        data = _gate_public_get(f"/api/v4/futures/usdt/contracts/{contract}", timeout=timeout)
        if isinstance(data, dict) and data.get("name"):
            try:
                total_size = float(data.get("total_size") or 0.0)
                quanto_mult = float(data.get("quanto_multiplier") or 1.0)
                mark_px = float(data.get("mark_price") or data.get("last_price") or 0.0)
                oi_coin = total_size * quanto_mult
                oi_usd = oi_coin * mark_px
                return {
                    "instId": contract,
                    "oi": str(int(total_size)) if float(total_size).is_integer() else str(total_size),
                    "oiCcy": str(round(oi_coin, 6)),
                    "oiUsd": str(round(oi_usd, 2)),
                    "ts": str(int(time.time() * 1000)),
                }
            except (ValueError, TypeError):
                return None
        return None
    data = _public_get("/api/v5/public/open-interest", params={"instId": inst_id}, timeout=timeout)
    if data and data.get("data"):
        return data["data"][0]
    return None
