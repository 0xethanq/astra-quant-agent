"""Gate V4 order, fill, account-book, and position-close history helpers (edition-scoped)."""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from astra_backend.math_utils import safe_float

try:
    from scripts.okx_runtime import OKXEnvironment
except ImportError:  # pragma: no cover - scripts/ on sys.path
    from okx_runtime import OKXEnvironment


def _gr():
    try:
        from scripts.venues import gate_rest as gr
    except ImportError:
        from venues import gate_rest as gr  # type: ignore[no-redef]
    return gr


def orders_history(
    *,
    inst_type: str = "SWAP",
    inst_id: str | None = None,
    state: str | None = None,
    begin: Any = None,
    end: Any = None,
    limit: int = 100,
    after: str | None = None,
    before: str | None = None,
    env: OKXEnvironment | None = None,
) -> list[dict[str, Any]]:
    gr = _gr()
    selected = gr._resolve_env(env)
    adapter = gr._adapter_for(selected)
    target = gr._norm_inst(inst_id) if inst_id else None
    lim = max(1, int(limit or 100))
    end_ms = int(after) if (after and str(after).isdigit()) else None

    out: list[dict[str, Any]] = []
    if end_ms is None:
        rows = adapter.fetch_orders_history(symbol=target, limit=lim, env=selected)
        out = [gr._normalize_order_row(r) for r in rows]
    else:
        offset = 0
        for _ in range(8):
            try:
                batch = adapter.fetch_orders_history(symbol=target, limit=lim, offset=offset, env=selected)
            except TypeError:
                batch = adapter.fetch_orders_history(symbol=target, limit=lim, env=selected) if offset == 0 else []
            if not batch:
                break
            for r in batch:
                norm = gr._normalize_order_row(r)
                u_ms = int(safe_float(norm.get("uTime") or norm.get("cTime"), 0.0))
                if u_ms > 0 and u_ms < end_ms:
                    out.append(norm)
            if len(out) >= lim or len(batch) < lim:
                break
            offset += len(batch)

    if state:
        out = [r for r in out if r.get("state") == state]
    return out[:lim]


def fills(
    *,
    inst_type: str = "SWAP",
    inst_id: str | None = None,
    begin: Any = None,
    end: Any = None,
    limit: int = 100,
    order_id: str | None = None,
    after: str | None = None,
    env: OKXEnvironment | None = None,
) -> list[dict[str, Any]]:
    gr = _gr()
    selected = gr._resolve_env(env)
    adapter = gr._adapter_for(selected)
    target = gr._norm_inst(inst_id) if inst_id else None
    rows = adapter.fetch_my_trades(symbol=target, limit=int(limit or 100), env=selected,
                                   order_id=order_id, offset=int(after or 0))
    out = []
    for r in rows:
        t_sec = safe_float(r.get("create_time_ms") or r.get("create_time"), 0.0)
        ts_ms = int(t_sec if t_sec > 1e12 else t_sec * 1000)
        sz_signed = Decimal(str(r["size"]))
        out.append({
            "instId": str(r.get("contract") or ""),
            "ordId": str(r.get("order_id") or ""),
            "tradeId": str(r["id"]) if r.get("id") is not None else "",
            "side": "buy" if sz_signed > 0 else "sell",
            "fillPx": str(r.get("price") or "0"),
            "fillSz": str(sz_signed.copy_abs()),
            "fee": str(r["fee"]) if r.get("fee") is not None else None,
            "feeCcy": r.get("fee_currency") or "USDT",
            "pointFee": r.get("point_fee"),
            "ts": str(ts_ms),
            "venue": "gate",
        })
    return out


def bills(
    *,
    inst_type: str | None = None,
    inst_id: str | None = None,
    mgn_mode: str | None = None,
    type: str | None = None,
    ccy: str | None = None,
    begin: Any = None,
    end: Any = None,
    limit: int = 100,
    before: str | None = None,
    after: str | None = None,
    env: OKXEnvironment | None = None,
) -> list[dict[str, Any]]:
    gr = _gr()
    selected = gr._resolve_env(env)
    adapter = gr._adapter_for(selected)
    rows = adapter.fetch_account_book(limit=int(limit or 100), env=selected)
    out = []
    for r in rows:
        t_sec = safe_float(r.get("time"), 0.0)
        out.append({
            "billId": str(r.get("id") or int(t_sec * 1000)),
            "ccy": "USDT",
            "type": str(r.get("type") or ""),
            "balChg": str(r.get("change") or "0"),
            "bal": str(r.get("balance") or "0"),
            "ts": str(int(t_sec * 1000)) if t_sec > 0 else "0",
            "notes": str(r.get("text") or ""),
        })
    return out


def positions_history(
    *,
    inst_type: str = "SWAP",
    inst_id: str | None = None,
    limit: int = 100,
    after: str | None = None,
    before: str | None = None,
    env: OKXEnvironment | None = None,
) -> list[dict[str, Any]]:
    gr = _gr()
    selected = gr._resolve_env(env)
    adapter = gr._adapter_for(selected)
    target = gr._norm_inst(inst_id) if inst_id else None
    to_ts = None
    if after and str(after).isdigit():
        raw_num = int(after)
        to_ts = raw_num // 1000 if raw_num > 10**12 else raw_num
    rows = adapter.fetch_position_close(
        symbol=target,
        limit=int(limit or 100),
        to_ts=to_ts,
        env=selected,
    )
    out = []
    for r in rows:
        side_raw = str(r.get("side") or "").lower()
        t_sec = safe_float(r.get("time"), 0.0)
        ts_ms = str(int(t_sec * 1000)) if t_sec > 0 else "0"
        open_sec = safe_float(r.get("first_open_time"), 0.0)
        if open_sec > 1e12:
            open_ms_val = int(open_sec)
        elif open_sec > 0:
            open_ms_val = int(open_sec * 1000)
        else:
            open_ms_val = int(t_sec * 1000) if t_sec > 0 else 0
        c_ms = str(open_ms_val) if open_ms_val > 0 else ts_ms
        lev_val = safe_float(r.get("leverage"), 0.0)
        out.append({
            "posId": str(r.get("id") or f"{r.get('contract')}_{ts_ms}"),
            "instId": str(r.get("contract") or ""),
            "direction": "long" if "long" in side_raw else "short",
            "posSide": "long" if "long" in side_raw else "short",
            "lever": gr._fmt_num(lev_val) if lev_val > 0 else "",
            "openAvgPx": str((r.get("long_price") if "long" in side_raw else r.get("short_price")) or "0"),
            "closeAvgPx": str((r.get("short_price") if "long" in side_raw else r.get("long_price")) or "0"),
            "closeTotalPos": gr._fmt_num(abs(safe_float(r.get("accum_size") or r.get("max_size"), 0.0))),
            "realizedPnl": str(r.get("pnl") or "0"),
            "fee": str(r.get("pnl_fee") or "0"),
            "fundingFee": str(r.get("pnl_fund") or "0"),
            "cTime": c_ms,
            "uTime": ts_ms,
            "text": str(r.get("text") or ""),
            "_raw": dict(r),
        })
    return out
