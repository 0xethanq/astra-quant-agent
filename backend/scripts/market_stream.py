"""公共行情 WebSocket 只读流模块：帧解析、有界 Tick 缓冲、健康账本与常驻旁车。"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tempfile
import threading
import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Sequence, Tuple

_logger = logging.getLogger(__name__)
SCHEMA_VERSION = 1
_BUFFER_MAXLEN = 256

VENUE_ENDPOINTS: Dict[str, str] = {
    "okx": "wss://ws.okx.com:8443/ws/v5/public",
    "gate": "wss://fx-ws.gateio.ws/v4/ws/usdt",
    "binance": "wss://fstream.binance.com/stream",
}

__all__ = [
    "SCHEMA_VERSION", "VENUE_ENDPOINTS", "TickBuffer", "StreamHealth", "parse_frame",
    "stream_url", "venue_symbol", "subscribe_payload", "write_snapshot", "load_snapshot",
    "probe", "run_stream_sidecar", "read_fresh_stream_prices", "read_fresh_stream_alerts",
]


def _now_ms() -> int:
    return int(time.time() * 1000)


def _num(value: Any) -> Optional[float]:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out and out not in (float("inf"), float("-inf")) else None


def venue_symbol(venue: str, symbol: str) -> str:
    """把规范写法（如 `BTC-USDT-SWAP` / `BTC_USDT` / `BTCUSDT`）翻成目标交易所原生合约名。"""
    v = str(venue or "okx").strip().lower()
    raw = str(symbol or "").strip().upper().replace("/", "-").replace("_", "-")
    raw = raw.replace("-SWAP", "").replace("-PERP", "")
    parts = [p for p in raw.split("-") if p]
    if len(parts) == 1 and parts[0].endswith("USDT") and len(parts[0]) > 4:
        base, quote = parts[0][:-4], "USDT"
    else:
        base = parts[0] if parts else "BTC"
        quote = parts[1] if len(parts) > 1 else "USDT"
    if v == "okx":
        return f"{base}-{quote}-SWAP"
    if v == "gate":
        return f"{base}_{quote}"
    if v == "binance":
        return f"{base}{quote}"
    raise KeyError(f"未知场所：{venue}")


def stream_url(venue: str, symbol: str, *, symbols: Optional[Sequence[str]] = None) -> str:
    """该所的公共行情连接地址（Binance USDⓈ-M 采用组合流 URL 直连订阅）。"""
    v = str(venue or "okx").strip().lower()
    base_url = VENUE_ENDPOINTS[v]
    if v == "binance":
        sym_list = list(symbols) if symbols else [symbol]
        streams: List[str] = []
        seen: set[str] = set()
        for sym in sym_list:
            native = venue_symbol("binance", sym).lower()
            if native in seen:
                continue
            seen.add(native)
            streams.append(f"{native}@miniTicker")
            streams.append(f"{native}@markPrice@1s")
            streams.append(f"{native}@depth5@500ms")
        if not streams:
            streams = ["btcusdt@miniTicker", "btcusdt@markPrice@1s", "btcusdt@depth5@500ms"]
        return f"{base_url}?streams={'/'.join(streams)}"
    return base_url


def subscribe_payload(venue: str, symbol: str,
                      channels: Sequence[str] = ("tickers",)) -> Optional[Dict[str, Any]]:
    """该所的订阅帧（Binance 组合流无需额外 JSON 订阅，返回 None）。"""
    v = str(venue or "okx").strip().lower()
    if v == "okx":
        chans = [str(c).strip() for c in (channels or ("tickers",)) if str(c).strip()]
        if not chans:
            chans = ["tickers"]
        return {"op": "subscribe", "args": [{"channel": ch, "instId": symbol} for ch in chans]}
    if v == "gate":
        return {
            "time": int(time.time()),
            "channel": "futures.tickers",
            "event": "subscribe",
            "payload": [symbol],
        }
    if v == "binance":
        return None
    raise KeyError(f"未知场所：{venue}")


def subscribe_payloads(venue: str, symbol: str, channels: Sequence[str] = ("tickers",)) -> List[Dict[str, Any]]:
    """Return one or more WS subscription frames for the given venue and channels."""
    if str(venue or "okx").strip().lower() == "gate":
        from astra_backend.market_data.gate_ws import build_gate_subscribe_payloads
        return build_gate_subscribe_payloads(symbol, channels)
    single = subscribe_payload(venue, symbol, channels=channels)
    return [single] if single is not None else []


def _tick(venue: str, symbol: str, price: Any, *, kind: str,
          exchange_ms: Any = None, now_ms: Optional[int] = None) -> Optional[Dict[str, Any]]:
    value = _num(price)
    if value is None or not symbol:
        return None
    local = int(now_ms if now_ms is not None else _now_ms())
    ts = _num(exchange_ms)
    return {
        "venue": venue,
        "symbol": str(symbol),
        "price": value,
        "kind": kind,
        "exchange_ms": None if ts is None else int(ts),
        "local_ms": local,
        # 链路延迟：**只在交易所给了时间戳时**才算，不给就是 None（不臆造 0）
        "latency_ms": None if ts is None else max(0, local - int(ts)),
    }


def parse_frame(venue: str, raw: Any, *, now_ms: Optional[int] = None) -> Dict[str, Any]:
    """将一帧原始数据归一化为 `{"ticks": [...], "control": str|None, "error": str|None}`（异常时记入 `error`）。"""
    out: Dict[str, Any] = {"ticks": [], "control": None, "error": None}
    try:
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8", "replace")
        payload = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(payload, dict):
            return {"ticks": [], "control": None, "error": f"非对象帧：{type(payload).__name__}"}
    except Exception as exc:
        return {"ticks": [], "control": None, "error": f"{type(exc).__name__}: {exc}"}

    try:
        if venue == "okx":
            event = payload.get("event")
            if event == "error":
                return {"ticks": [], "control": None,
                        "error": f"okx error code={payload.get('code')} msg={payload.get('msg')}"}
            if event:
                out["control"] = f"okx {event}"
            arg = payload.get("arg") if isinstance(payload.get("arg"), dict) else {}
            channel = str(arg.get("channel") or "tickers")
            for row in payload.get("data") or []:
                if not isinstance(row, dict):
                    continue
                inst = row.get("instId") or arg.get("instId")
                if channel == "books5":
                    bids = row.get("bids") or []
                    asks = row.get("asks") or []
                    b1 = _num(bids[0][0]) if bids and isinstance(bids[0], (list, tuple)) and bids[0] else None
                    a1 = _num(asks[0][0]) if asks and isinstance(asks[0], (list, tuple)) and asks[0] else None
                    mid = ((b1 + a1) * 0.5) if (b1 is not None and a1 is not None) else (b1 or a1)
                    tick = _tick("okx", inst, mid, kind="books5", exchange_ms=row.get("ts"), now_ms=now_ms)
                    if tick is not None:
                        tick["bid"] = b1
                        tick["ask"] = a1
                        tick["bids5"] = bids[:5]
                        tick["asks5"] = asks[:5]
                        out["ticks"].append(tick)
                    continue
                if channel == "trades":
                    tick = _tick("okx", inst, row.get("px"), kind="trade", exchange_ms=row.get("ts"), now_ms=now_ms)
                    if tick is not None:
                        tick["side"] = row.get("side")
                        tick["sz"] = _num(row.get("sz"))
                        out["ticks"].append(tick)
                    continue
                tick = _tick("okx", inst, row.get("last"),
                             kind="ticker", exchange_ms=row.get("ts"), now_ms=now_ms)
                if tick is None:
                    out["error"] = "okx tickers 帧里没有可解析的 last"
                else:
                    tick["bid"] = _num(row.get("bidPx"))
                    tick["ask"] = _num(row.get("askPx"))
                    out["ticks"].append(tick)

        elif venue == "gate":
            event = str(payload.get("event") or "").strip().lower()
            err_obj = payload.get("error")
            res_obj = payload.get("result")
            if err_obj or (isinstance(res_obj, dict) and str(res_obj.get("status") or "").lower() == "fail"):
                return {"ticks": [], "control": None, "error": f"gate error: {err_obj or res_obj}"}
            if event in ("subscribe", "unsubscribe", "pong"):
                out["control"] = f"gate {event}"
                return out
            if event == "update":
                gate_channel = str(payload.get("channel") or "").strip().lower()
                if gate_channel == "futures.order_book" and isinstance(res_obj, dict):
                    from astra_backend.market_data.gate_ws import parse_gate_order_book_frame
                    tick = parse_gate_order_book_frame(payload, num_fn=_num, tick_fn=_tick, now_ms=now_ms)
                    if tick is not None:
                        out["ticks"].append(tick)
                    return out
                rows = res_obj if isinstance(res_obj, list) else ([res_obj] if isinstance(res_obj, dict) else [])
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    contract = row.get("contract") or row.get("name")
                    last_px = row.get("last") if row.get("last") is not None else row.get("mark_price")
                    ts_ms = row.get("time_ms") or payload.get("time_ms")
                    tick = _tick("gate", contract, last_px, kind="ticker", exchange_ms=ts_ms, now_ms=now_ms)
                    if tick is None:
                        out["error"] = "gate futures.tickers 帧缺少可解析价格"
                    else:
                        tick["mark"] = _num(row.get("mark_price"))
                        tick["bid"] = _num(row.get("highest_bid"))
                        tick["ask"] = _num(row.get("lowest_ask"))
                        out["ticks"].append(tick)
            elif event:
                out["control"] = f"gate {event}"

        elif venue == "binance":
            data = payload.get("data") if isinstance(payload.get("data"), dict) and "stream" in payload else payload
            if "result" in data and "id" in data and "e" not in data:
                out["control"] = f"binance ack id={data.get('id')}"
                return out
            ev_type = str(data.get("e") or "").strip()
            sym = data.get("s")
            ts_ms = data.get("E") or data.get("T")
            if ev_type in ("24hrMiniTicker", "24hrTicker"):
                tick = _tick("binance", sym, data.get("c"), kind="ticker", exchange_ms=ts_ms, now_ms=now_ms)
                if tick is None:
                    out["error"] = f"binance {ev_type} 缺少收盘价 c"
                else:
                    out["ticks"].append(tick)
            elif ev_type == "markPriceUpdate":
                tick = _tick("binance", sym, data.get("p"), kind="mark", exchange_ms=ts_ms, now_ms=now_ms)
                if tick is None:
                    out["error"] = "binance markPriceUpdate 缺少标记价 p"
                else:
                    tick["mark"] = tick["price"]
                    out["ticks"].append(tick)
            elif ev_type == "trade":
                tick = _tick("binance", sym, data.get("p"), kind="trade", exchange_ms=ts_ms, now_ms=now_ms)
                if tick is None:
                    out["error"] = "binance trade 缺少成交价 p"
                else:
                    tick["sz"] = _num(data.get("q"))
                    out["ticks"].append(tick)
            elif ev_type == "depthUpdate" or (isinstance(data.get("b"), list) and isinstance(data.get("a"), list)):
                bids, asks = data.get("b") or [], data.get("a") or []
                b1 = _num(bids[0][0]) if bids and isinstance(bids[0], (list, tuple)) else None
                a1 = _num(asks[0][0]) if asks and isinstance(asks[0], (list, tuple)) else None
                mid = ((b1 + a1) * 0.5) if (b1 is not None and a1 is not None) else (b1 or a1)
                tick = _tick("binance", sym, mid, kind="books5", exchange_ms=ts_ms, now_ms=now_ms)
                if tick is not None:
                    tick.update(bid=b1, ask=a1, bids5=bids[:5], asks5=asks[:5])
                    out["ticks"].append(tick)
            elif ev_type:
                out["control"] = f"binance {ev_type}"
            else:
                out["error"] = "binance 帧缺少事件类型 e"

        else:
            return {"ticks": [], "control": None, "error": f"未知场所：{venue}"}
    except Exception as exc:          # 解析器自身异常也必须留痕，绝不上抛
        return {"ticks": [], "control": out.get("control"),
                "error": f"parse {type(exc).__name__}: {exc}"}
    return out


_CT_VAL_CACHE: Dict[str, float] = {}
_CT_VAL_CACHE_SIG: Optional[float] = None


def _ws_ct_val(venue: Any, sym: str) -> float:
    global _CT_VAL_CACHE_SIG
    if str(venue or "").lower() not in ("okx", "gate") or not sym:
        return 1.0
    try:
        from scripts.instrument_pool import POOL_FILE, load_instruments
        sig = POOL_FILE.stat().st_mtime if POOL_FILE.exists() else None
        if not _CT_VAL_CACHE or sig != _CT_VAL_CACHE_SIG:
            fresh: Dict[str, float] = {}
            for it in load_instruments() or ():
                if isinstance(it, dict) and it.get("instId"):
                    cv, iid = float(it.get("ctVal") or 1.0), str(it["instId"]).upper()
                    fresh[iid] = fresh[venue_symbol("okx", iid).upper()] = fresh[venue_symbol("gate", iid).upper()] = cv
            _CT_VAL_CACHE.clear()
            _CT_VAL_CACHE.update(fresh)
            _CT_VAL_CACHE_SIG = sig
    except Exception:
        return 1.0
    return float(_CT_VAL_CACHE.get(sym.upper()) or 1.0)


class TickBuffer:
    """每标的最近 N 条 tick 的有界环形缓冲（线程安全，按通道聚合最新状态并保留秒级价格窗口）。"""

    def __init__(self, maxlen: int = _BUFFER_MAXLEN) -> None:
        self._lock = threading.Lock()
        self._maxlen = int(maxlen)
        self._ticks: Dict[str, Deque[Dict[str, Any]]] = {}
        self._by_kind: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self._px_window: Dict[str, Deque[Tuple[int, float]]] = {}

    @staticmethod
    def key(venue: str, symbol: str) -> str:
        return f"{str(venue).lower()}:{symbol}"

    def put(self, tick: Dict[str, Any]) -> None:
        key = self.key(tick.get("venue", ""), tick.get("symbol", ""))
        kind = str(tick.get("kind") or "ticker")
        with self._lock:
            buf = self._ticks.get(key)
            if buf is None:
                buf = self._ticks[key] = deque(maxlen=self._maxlen)
            buf.append(tick)
            self._by_kind.setdefault(key, {})[kind] = tick
            px = _num(tick.get("price"))
            if px is not None and px > 0 and kind != "books5":
                tms = int(tick.get("local_ms") or 0)
                w = self._px_window.setdefault(key, deque(maxlen=1024))
                if w and (tms // 1000) == (w[-1][0] // 1000) and tms >= w[-1][0]:
                    w[-1] = (tms, px)
                else:
                    w.append((tms, px))

    def latest(self, key: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            buf = self._ticks.get(key)
            return dict(buf[-1]) if buf else None

    def age_s(self, key: str, *, now_ms: Optional[int] = None) -> Optional[float]:
        latest = self.latest(key)
        if latest is None:
            return None
        return max(0.0, (int(now_ms if now_ms is not None else _now_ms())
                         - int(latest["local_ms"])) / 1000.0)

    def keys(self) -> List[str]:
        with self._lock:
            return sorted(self._ticks)

    def sizes(self) -> Dict[str, int]:
        with self._lock:
            return {k: len(v) for k, v in self._ticks.items()}

    def latest_prices(self) -> Dict[str, Dict[str, Any]]:
        """返回按标的聚合各通道（ticker/mark/books5）后的最新报价字典。"""
        out: Dict[str, Dict[str, Any]] = {}
        with self._lock:
            kind_maps = [dict(m) for m in self._by_kind.values() if m]
        for kmap in kind_maps:
            ordered = sorted(kmap.values(), key=lambda t: int(t.get("local_ms") or 0))
            sym = str(ordered[-1].get("symbol") or "").strip()
            if not sym:
                continue
            venue = ordered[-1].get("venue")
            ct_mult = _ws_ct_val(venue, sym)
            row = out.setdefault(sym, {"venue": venue, "ts_ms": 0})
            for item in ordered:
                lms = int(item.get("local_ms") or 0)
                if lms >= int(row.get("ts_ms") or 0):
                    row["ts_ms"], row["venue"] = lms, item.get("venue")
                kind = str(item.get("kind") or "")
                px = _num(item.get("price"))
                if kind == "mark" and px is not None:
                    row["mark"] = px
                    row.setdefault("last", px)
                elif px is not None and (kind != "books5" or "last" not in row):
                    row["last"] = px
                    if item.get("mark") is not None:
                        row["mark"] = _num(item.get("mark"))
                if item.get("bid") is not None:
                    row["bid"] = _num(item.get("bid"))
                if item.get("ask") is not None:
                    row["ask"] = _num(item.get("ask"))
                if isinstance(item.get("bids5"), list) or isinstance(item.get("asks5"), list):
                    row["bid_depth_usdt"] = round(sum((_num(lv[0]) or 0.0) * (_num(lv[1]) or 0.0) * ct_mult for lv in (item.get("bids5") or ())[:5] if isinstance(lv, (list, tuple)) and len(lv) >= 2), 2)
                    row["ask_depth_usdt"] = round(sum((_num(lv[0]) or 0.0) * (_num(lv[1]) or 0.0) * ct_mult for lv in (item.get("asks5") or ())[:5] if isinstance(lv, (list, tuple)) and len(lv) >= 2), 2)
            if row.get("bid") and row.get("ask") and row["bid"] > 0:
                row["spread_bps"] = round(((row["ask"] - row["bid"]) / row["bid"]) * 10_000.0, 3)
        return out


class StreamHealth:
    """流健康账本：按场所分离记录 last_tick_ms 与 last_msg_ms，识别半开静默断流。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._frames: Dict[str, int] = {}
        self._ticks: Dict[str, int] = {}
        self._parse_errors: Dict[str, int] = {}
        self._errors: Dict[str, int] = {}
        self._reconnects: Dict[str, int] = {}
        self._last_msg_ms: Dict[str, int] = {}
        self._last_tick_ms: Dict[str, int] = {}
        self._last_error: Dict[str, str] = {}

    def note_frame(self, venue: str, *, ticks: int = 0, error: Optional[str] = None,
                   now_ms: Optional[int] = None) -> None:
        stamp = int(now_ms if now_ms is not None else _now_ms())
        with self._lock:
            self._frames[venue] = self._frames.get(venue, 0) + 1
            self._last_msg_ms[venue] = stamp
            if ticks:
                self._ticks[venue] = self._ticks.get(venue, 0) + ticks
                self._last_tick_ms[venue] = stamp
            if error:
                self._parse_errors[venue] = self._parse_errors.get(venue, 0) + 1
                self._last_error[venue] = str(error)[:200]

    def note_error(self, venue: str, detail: str, *, now_ms: Optional[int] = None) -> None:
        with self._lock:
            self._errors[venue] = self._errors.get(venue, 0) + 1
            self._last_error[venue] = str(detail)[:200]

    def note_reconnect(self, venue: str) -> None:
        with self._lock:
            self._reconnects[venue] = self._reconnects.get(venue, 0) + 1

    def staleness_s(self, venue: str, *, now_ms: Optional[int] = None) -> Optional[float]:
        """距上次**收到 tick** 的秒数；从未收到过返回 None（不是 0 —— 不可判定≠安全）。"""
        with self._lock:
            last = self._last_tick_ms.get(venue)
        if last is None:
            return None
        return max(0.0, (int(now_ms if now_ms is not None else _now_ms()) - last) / 1000.0)

    def snapshot(self, *, now_ms: Optional[int] = None) -> Dict[str, Any]:
        stamp = int(now_ms if now_ms is not None else _now_ms())
        with self._lock:
            venues = sorted(set(self._frames) | set(self._ticks) | set(self._errors))
            return {
                "schema_version": SCHEMA_VERSION,
                "written_at_ms": stamp,
                "venues": {
                    v: {
                        "frames": self._frames.get(v, 0),
                        "ticks": self._ticks.get(v, 0),
                        "parse_errors": self._parse_errors.get(v, 0),
                        "errors": self._errors.get(v, 0),
                        "reconnects": self._reconnects.get(v, 0),
                        "last_msg_ms": self._last_msg_ms.get(v),
                        "last_tick_ms": self._last_tick_ms.get(v),
                        "tick_age_s": (None if self._last_tick_ms.get(v) is None
                                       else round((stamp - self._last_tick_ms[v]) / 1000.0, 3)),
                        "last_error": self._last_error.get(v),
                    }
                    for v in venues
                },
            }


def write_snapshot(path: str, payload: Dict[str, Any]) -> bool:
    """原子写快照（tmp + `os.replace`）；**绝不抛异常**，失败返回 False。"""
    try:
        target = os.fspath(path)
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=parent or ".", prefix=".ms-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, target)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError as unlink_exc:
                _logger.debug("Failed to clean temp market stream snapshot: %s", unlink_exc)
            raise
        return True
    except Exception:
        return False


def load_snapshot(path: str) -> Dict[str, Any]:
    """读快照；缺失/损坏/**版本不认识**一律返回 `{}`（调用方据此标 source_ok=0）。"""
    try:
        with open(os.fspath(path), "r", encoding="utf-8") as fh:
            payload = json.load(fh)
    except Exception:
        return {}
    if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
        return {}
    return payload


def probe(*, venues: Sequence[str] = ("okx",),
          symbol: str = "BTC-USDT-SWAP", symbol_by_venue: Optional[Dict[str, str]] = None,
          seconds: float = 10.0, snapshot_path: Optional[str] = None,
          connect_factory: Any = None, now: Any = _now_ms) -> Dict[str, Any]:
    """只读探测 OKX 公共行情流并返回健康快照（可选落盘；单个场所异常不影响其余场所）。"""
    if connect_factory is None:                     # 延迟导入：本模块被 import 时不拉网络栈
        from websockets.sync.client import connect as connect_factory   # type: ignore[no-redef]

    health = StreamHealth()
    buffer = TickBuffer()
    for venue in venues:
        sym = (symbol_by_venue or {}).get(venue) or venue_symbol(venue, symbol)
        url = stream_url(venue, sym)
        frames_before = 0
        deadline = time.time() + max(0.5, float(seconds))
        try:
            with connect_factory(url, open_timeout=8, close_timeout=3) as ws:
                payload = subscribe_payload(venue, sym)
                if payload is not None:
                    ws.send(json.dumps(payload))
                while time.time() < deadline:
                    try:
                        raw = ws.recv(timeout=max(0.2, min(2.0, deadline - time.time())))
                    except Exception:
                        break                             # 本轮该所安静：下面统一留痕
                    parsed = parse_frame(venue, raw, now_ms=now())
                    for tick in parsed["ticks"]:
                        buffer.put(tick)
                    frames_before += 1
                    health.note_frame(venue, ticks=len(parsed["ticks"]),
                                      error=parsed["error"], now_ms=now())
                if frames_before == 0:
                    health.note_error(venue, "已连接但窗口内零数据帧（订阅被静默/流被限流）",
                                      now_ms=now())
        except Exception as exc:
            health.note_error(venue, f"{type(exc).__name__}: {exc}", now_ms=now())
    cur_ms = now()
    snap = health.snapshot(now_ms=cur_ms)
    snap["buffers"] = buffer.sizes()
    snap["alerts"] = evaluate_stream_alerts(buffer, now_ms=cur_ms)
    if snapshot_path:
        snap["written"] = write_snapshot(snapshot_path, snap)
    return snap


def evaluate_stream_alerts(
    buffer: TickBuffer,
    *,
    depeg_pct: float = 0.015,
    btc_crash_pct: float = -3.0,
    window_ms: int = 900_000,
    now_ms: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """检查内存流式缓冲中是否存在稳定币脱锚或 BTC 闪崩（<= window_ms）。"""
    ts = int(now_ms if now_ms is not None else _now_ms())
    alerts: List[Dict[str, Any]] = []
    with buffer._lock:
        snapshot_keys = list(buffer._ticks.keys())
        by_key = {k: list(buffer._ticks[k]) for k in snapshot_keys}
        px_win = {k: list(buffer._px_window.get(k) or ()) for k in snapshot_keys}

    try:
        from astra_backend.exchanges.base import canonical_base as _cbase
    except Exception:
        def _cbase(s):
            return str(s or "").split("-")[0].split("_")[0].upper()

    for _k, series in by_key.items():
        if not series:
            continue
        last_t = series[-1]
        sym = str(last_t.get("symbol") or "").upper()
        base = _cbase(sym)
        last_px = float(last_t.get("price") or 0.0)
        if last_px <= 0:
            continue
        if base in {"USDC", "USDT", "DAI"} and abs(last_px - 1.0) >= float(depeg_pct):
            alerts.append({
                "type": "stablecoin_depeg",
                "symbol": sym,
                "price": last_px,
                "ts_ms": ts,
                "detail": f"稳定币 {sym} 偏离锚定价 {last_px:.4f} (>={depeg_pct*100:.2f}%)",
            })
        if base == "BTC":
            cutoff = ts - max(60_000, int(window_ms))
            pts_src = px_win.get(_k)
            win_pts = (
                [px_v for t_v, px_v in pts_src if t_v >= cutoff and px_v > 0]
                if pts_src
                else [float(x.get("price") or 0.0) for x in series if int(x.get("local_ms") or ts) >= cutoff and float(x.get("price") or 0.0) > 0]
            )
            if len(win_pts) >= 2:
                hi = max(win_pts)
                drop = (last_px - hi) / hi * 100.0
                if drop <= float(btc_crash_pct):
                    alerts.append({
                        "type": "btc_flash_crash",
                        "symbol": sym,
                        "price": last_px,
                        "drop_pct": round(drop, 2),
                        "ts_ms": ts,
                        "detail": f"流式监测 BTC {window_ms // 60000}m 窗口回撤 {drop:.2f}%",
                    })
    return alerts


def _resolve_active_venue() -> str:
    try:
        from astra_backend.editions import active_venue
        v = str(active_venue() or "okx").strip().lower()
        return v if v in VENUE_ENDPOINTS else "okx"
    except Exception:
        return "okx"


def _resolve_pool_symbols(venue: str, limit: int = 20) -> Tuple[str, ...]:
    try:
        from scripts.instrument_pool import load_instruments
        items = load_instruments()
        syms = [
            venue_symbol(venue, str(it.get("instId") or ""))
            for it in items
            if isinstance(it, dict) and it.get("instId")
        ]
        dedup = list(dict.fromkeys(syms))[: max(1, int(limit))]
        if dedup:
            return tuple(dedup)
    except Exception as exc:
        _logger.debug("Fallback default stream symbols due to %s", exc)
    return (venue_symbol(venue, "BTC-USDT-SWAP"), venue_symbol(venue, "ETH-USDT-SWAP"))


def run_stream_sidecar(
    *,
    venue: Optional[str] = None,
    symbols: Optional[Sequence[str]] = None,
    channels: Sequence[str] = ("tickers", "books5"),
    snapshot_path: Optional[str] = None,
    stop_event: Optional[threading.Event] = None,
    connect_factory: Any = None,
    max_reconnects: Optional[int] = None,
    recv_timeout_s: float = 2.0,
    flush_interval_s: float = 3.0,
    now: Any = _now_ms,
) -> Dict[str, Any]:
    """常驻自动重连行情流旁车：按当前交易所专版订阅公共流并写入健康+预警+最新价快照。"""
    if connect_factory is None:
        from websockets.sync.client import connect as connect_factory  # type: ignore[no-redef]

    v = str(venue or _resolve_active_venue()).strip().lower()
    if v not in VENUE_ENDPOINTS:
        v = "okx"
    sub_symbols = tuple(
        venue_symbol(v, s) for s in (symbols if symbols is not None else _resolve_pool_symbols(v))
    )
    if not sub_symbols:
        sub_symbols = (venue_symbol(v, "BTC-USDT-SWAP"),)

    def _pool_sig() -> float:
        try:
            from scripts.instrument_pool import POOL_FILE
            return os.path.getmtime(str(POOL_FILE)) if os.path.exists(str(POOL_FILE)) else 0.0
        except Exception:
            return 0.0

    pool_mtime = _pool_sig() if symbols is None else 0.0
    health = StreamHealth()
    buffer = TickBuffer()
    reconnects = 0
    backoff = 1.0

    while True:
        if stop_event is not None and stop_event.is_set():
            break
        if max_reconnects is not None and reconnects > int(max_reconnects):
            break
        if symbols is None:
            cur_mtime = _pool_sig()
            if cur_mtime != pool_mtime:
                pool_mtime = cur_mtime
                sub_symbols = tuple(venue_symbol(v, s) for s in _resolve_pool_symbols(v)) or sub_symbols
        url = stream_url(v, sub_symbols[0], symbols=sub_symbols)
        try:
            with connect_factory(url, open_timeout=8, close_timeout=3) as ws:
                backoff = 1.0
                for sym in sub_symbols:
                    for pl in subscribe_payloads(v, sym, channels=channels):
                        ws.send(json.dumps(pl))
                def _flush(cur_ms: int) -> Dict[str, Any]:
                    snap = {**health.snapshot(now_ms=cur_ms), "buffers": buffer.sizes(),
                            "alerts": evaluate_stream_alerts(buffer, now_ms=cur_ms), "latest_prices": buffer.latest_prices()}
                    if snapshot_path:
                        write_snapshot(snapshot_path, snap)
                    return snap
                last_flush = 0.0
                last_rx_mono = last_ping_mono = time.monotonic()
                stale_break_s = max(30.0, float(recv_timeout_s) * 3.0)
                ping_after_s = max(10.0, stale_break_s * 0.5)
                while stop_event is None or not stop_event.is_set():
                    if symbols is None and _pool_sig() != pool_mtime:
                        break
                    try:
                        raw = ws.recv(timeout=recv_timeout_s)
                    except TimeoutError as exc:
                        now_mono = time.monotonic()
                        idle_s = now_mono - last_rx_mono
                        if idle_s >= stale_break_s:
                            health.note_error(v, f"ws_idle_timeout:{idle_s:.1f}s", now_ms=now())
                            break
                        if idle_s >= ping_after_s and (now_mono - last_ping_mono) >= ping_after_s:
                            try:
                                if v == "okx": ws.send("ping")
                                elif v == "gate": ws.send(json.dumps({"time": int(time.time()), "channel": "futures.ping"}))
                                last_ping_mono = now_mono
                            except Exception:
                                break
                        if snapshot_path and (now_mono - last_flush) >= flush_interval_s:
                            _flush(now())
                            last_flush = now_mono
                        _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
                        continue
                    except Exception:
                        break
                    last_rx_mono = time.monotonic()
                    cur_ms = now()
                    parsed = parse_frame(v, raw, now_ms=cur_ms)
                    for tick in parsed["ticks"]:
                        buffer.put(tick)
                    health.note_frame(v, ticks=len(parsed["ticks"]), error=parsed["error"], now_ms=cur_ms)
                    if snapshot_path and (time.monotonic() - last_flush) >= flush_interval_s:
                        _flush(cur_ms)
                        last_flush = time.monotonic()
        except Exception as exc:
            health.note_error(v, f"{type(exc).__name__}: {exc}", now_ms=now())
        reconnects += 1
        health.note_reconnect(v)
        if max_reconnects is not None and reconnects > int(max_reconnects): break
        if stop_event is not None and stop_event.wait(min(30.0, backoff)): break
        if stop_event is None: time.sleep(min(30.0, backoff))
        backoff = min(30.0, backoff * 2.0)

    final_ms = now()
    final_snap = {**health.snapshot(now_ms=final_ms), "buffers": buffer.sizes(),
                  "alerts": evaluate_stream_alerts(buffer, now_ms=final_ms), "latest_prices": buffer.latest_prices()}
    if snapshot_path:
        final_snap["written"] = write_snapshot(snapshot_path, final_snap)
    return final_snap


def _default_stream_health_path() -> str:
    try:
        from astra_backend.config import resolve_data_dir
        return os.path.join(str(resolve_data_dir()), "market_stream_health.json")
    except Exception:
        return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "market_stream_health.json")


def read_fresh_stream_prices(max_age_s: float = 30.0, path: Optional[str] = None, *, now_ms: Optional[int] = None) -> Dict[str, Dict[str, Any]]:
    """安全只读获取 WS 旁车最新价格表；缺失/陈旧/损坏静默返回空字典以回退 REST。"""
    snap = load_snapshot(path or _default_stream_health_path())
    cur_ms = int(now_ms if now_ms is not None else _now_ms())
    written_ms = _num(snap.get("written_at_ms")) if isinstance(snap, dict) else None
    raw_prices = snap.get("latest_prices") if isinstance(snap, dict) else None
    if written_ms is None or ((cur_ms - written_ms) / 1000.0) > max(0.0, float(max_age_s)) or not isinstance(raw_prices, dict):
        return {}
    return {str(sym): dict(info) for sym, info in raw_prices.items()
            if isinstance(info, dict) and (_num(info.get("last")) or 0.0) > 0
            and _num(info.get("ts_ms")) is not None
            and ((cur_ms - float(_num(info.get("ts_ms")) or 0.0)) / 1000.0) <= max(0.0, float(max_age_s))}


def read_fresh_stream_alerts(max_age_s: float = 180.0, path: Optional[str] = None, *, now_ms: Optional[int] = None) -> List[Dict[str, Any]]:
    """安全只读获取 WS 旁车新鲜黑天鹅告警；缺失/陈旧/损坏静默返回空列表。"""
    snap = load_snapshot(path or _default_stream_health_path())
    if not isinstance(snap, dict): return []
    cur_ms = int(now_ms if now_ms is not None else _now_ms())
    return [dict(al) for al in (snap.get("alerts") or [])
            if isinstance(al, dict) and _num(al.get("ts_ms")) is not None
            and 0.0 <= ((cur_ms - float(_num(al.get("ts_ms")) or 0.0)) / 1000.0) <= max(0.0, float(max_age_s))]


def _main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="ASTRA 公共行情流只读探测（不常驻、不下单）")
    parser.add_argument("--probe", action="store_true", help="连接 OKX 公共流收若干秒")
    parser.add_argument("--seconds", type=float, default=10.0)
    parser.add_argument("--symbol", default="BTC-USDT-SWAP")
    parser.add_argument("--venues", default="okx")
    parser.add_argument("--snapshot", default="")
    args = parser.parse_args(list(argv) if argv is not None else None)
    if not args.probe:
        parser.print_help()
        return 0
    from astra_backend.logging_setup import get_stdout_logger
    snap = probe(venues=[v.strip() for v in args.venues.split(",") if v.strip()],
                 symbol=args.symbol, seconds=args.seconds, snapshot_path=args.snapshot or None)
    get_stdout_logger(__name__).info("%s", json.dumps(snap, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":       # pragma: no cover - 手动探测入口
    sys.exit(_main())
