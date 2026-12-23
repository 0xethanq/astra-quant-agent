"""Gate.io futures WebSocket L2 orderbook subscription and normalization helpers."""
from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional, Sequence


def build_gate_subscribe_payloads(
    symbol: str,
    channels: Sequence[str] = ("tickers",),
    *,
    now_s: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Build Gate futures WS subscribe payloads for tickers and optional 5-level orderbook."""
    ts = int(now_s if now_s is not None else time.time())
    chans = [str(c).strip() for c in (channels or ("tickers",)) if str(c).strip()]
    out: List[Dict[str, Any]] = [
        {"time": ts, "channel": "futures.tickers", "event": "subscribe", "payload": [symbol]}
    ]
    if any(c in ("books5", "order_book", "futures.order_book") for c in chans):
        out.append({
            "time": ts,
            "channel": "futures.order_book",
            "event": "subscribe",
            "payload": [symbol, "5", "0"],
        })
    return out


def _norm_gate_level(lvl: Any) -> Optional[List[str]]:
    if isinstance(lvl, dict):
        p_val = lvl.get("p") if lvl.get("p") is not None else lvl.get("price")
        s_val = lvl.get("s") if lvl.get("s") is not None else lvl.get("size")
        return [str(p_val), str(s_val)] if p_val is not None and s_val is not None else None
    if isinstance(lvl, (list, tuple)) and len(lvl) >= 2:
        return [str(lvl[0]), str(lvl[1])]
    return None


def parse_gate_order_book_frame(
    payload: Dict[str, Any],
    *,
    num_fn: Callable[[Any], Optional[float]],
    tick_fn: Callable[..., Optional[Dict[str, Any]]],
    now_ms: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Normalize a Gate ``futures.order_book`` update frame into a ``books5`` tick."""
    res_obj = payload.get("result")
    if not isinstance(res_obj, dict):
        return None
    contract = res_obj.get("contract") or res_obj.get("name")
    bids5 = [x for x in (_norm_gate_level(lv) for lv in (res_obj.get("bids") or [])[:5]) if x is not None]
    asks5 = [x for x in (_norm_gate_level(lv) for lv in (res_obj.get("asks") or [])[:5]) if x is not None]
    b1 = num_fn(bids5[0][0]) if bids5 else None
    a1 = num_fn(asks5[0][0]) if asks5 else None
    mid = ((b1 + a1) * 0.5) if (b1 is not None and a1 is not None) else (b1 or a1)
    ts_ms = res_obj.get("t") or res_obj.get("time_ms") or payload.get("time_ms")
    tick = tick_fn("gate", contract, mid, kind="books5", exchange_ms=ts_ms, now_ms=now_ms)
    if tick is None:
        return None
    tick["bid"] = b1
    tick["ask"] = a1
    tick["bids5"] = bids5
    tick["asks5"] = asks5
    return tick
