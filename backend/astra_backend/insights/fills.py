"""Order-level exchange evidence. No writes or order-submission dependencies."""

import logging
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext

from astra_backend.editions import EDITIONS
from .repository import open_position_sides

_log = logging.getLogger(__name__)
_WEEK = 7 * 86_400_000
_MAX_PAGES = 6


def _number(value):
    if value is None or value == "":
        return None
    try:
        text = str(value)
        if len(text) > 64:
            raise ValueError("invalid_fill_data")
        number = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError("invalid_fill_data") from exc
    if not number.is_finite() or number.adjusted() > 23 or number.as_tuple().exponent < -18:
        raise ValueError("invalid_fill_data")
    return number


def _fmt(value):
    if value is None:
        return None
    return format(value.normalize(), "f") if value else "0"


def _symbols(symbol, venue):
    # Only translate linear USDT perpetuals. Never collapse contracts by base alone.
    match = re.fullmatch(r"([A-Z0-9]+)(?:-USDT-SWAP|_USDT|USDT)", symbol)
    if not match:
        return symbol, symbol
    base = match[1]
    native = EDITIONS[venue].symbol_template.format(base=base)
    return base + "-USDT-SWAP", native


def _pages(client, env, order, now):
    rows = []
    cursor = None
    pagination = EDITIONS[env.venue].fill_pagination
    limit = 1000 if pagination == "time_window" else 100
    begin = max(0, order["created_ms"] - 60_000) if pagination == "time_window" else None
    for _ in range(_MAX_PAGES):
        end = min(now, begin + _WEEK - 1) if begin is not None else None
        batch = client.fills(inst_id=order["inst_id"], order_id=order["venue_order_id"],
                             limit=limit, after=cursor, begin=begin, end=end, env=env)
        if not isinstance(batch, list) or len(batch) > limit or not all(isinstance(r, dict) for r in batch):
            raise ValueError("invalid_fill_data")
        if len(rows) + len(batch) > 2000:
            return rows, False
        rows.extend(batch)
        if begin is not None:
            if len(batch) == limit:
                return rows, False
            if end == now:
                return rows, True
            begin = end + 1
        elif len(batch) < limit:
            return rows, True
        else:
            next_cursor = str(len(rows)) if pagination == "offset" else str(batch[-1].get("billId") or "")
            if not next_cursor or next_cursor == cursor:
                return rows, False
            cursor = next_cursor
    return rows, False


def _position(client, env, store, symbols):
    local = open_position_sides(store, env, symbols)
    current = {}
    positions = client.positions(inst_id=symbols[1], env=env)
    if not isinstance(positions, list):
        raise ValueError("invalid_position")
    for row in positions:
        if row.get("instId") not in symbols:
            raise ValueError("invalid_position")
        size = _number(row.get("pos"))
        if size is None:
            raise ValueError("invalid_position")
        if not size:
            continue
        raw_side = str(row.get("posSide") or "net").lower()
        side = ("long" if size > 0 else "short") if raw_side == "net" else raw_side
        if side not in ("long", "short") or side in current:
            raise ValueError("invalid_position")
        current[side] = _fmt(size.copy_abs())
    status = "equal" if local == sorted(current) else "different"
    if set(local) - {"long", "short"}:
        status = "unknown"
    return dict(local=local, current=current, status=status)


def _same_client_id(actual, expected):
    return actual in (expected, "t-" + expected) or (
        actual.startswith("x-") and actual.endswith("-" + expected)
    )


def _lookup_id(client, env, order, symbols):
    cid = order["client_order_id"]
    try:
        detail = client.order_details(order["inst_id"], cl_ord_id=cid, env=env)
    except Exception as exc:
        raise ValueError("exchange_unavailable") from exc
    if not isinstance(detail, dict) or not detail.get("ordId"):
        raise ValueError("missing_order_id")
    if (detail.get("instId") not in symbols
            or str(detail.get("side") or "").lower() != order["side"].lower()
            or not _same_client_id(str(detail.get("clOrdId") or ""), cid)):
        raise ValueError("fill_conflict")
    return str(detail["ordId"])


def venue_evidence(store, scope, order, now):
    from astra_backend.editions import active_venue
    from scripts import okx_rest
    from scripts.okx_runtime import current_environment

    env = current_environment()
    if env.identity != scope or env.venue != active_venue():
        raise ValueError("order_missing")
    symbols = _symbols(order["inst_id"], env.venue)
    if order["inst_id"] not in symbols:
        raise ValueError("invalid_fill_data")
    exchange_id = order["venue_order_id"] or _lookup_id(okx_rest, env, order, symbols)
    try:
        rows, complete = _pages(okx_rest, env, dict(order, venue_order_id=exchange_id), now)
    except Exception as exc:
        raise ValueError("exchange_unavailable") from exc
    try:
        position = _position(okx_rest, env, store, symbols)
    except Exception as exc:
        _log.warning("Position evidence unavailable (%s)", type(exc).__name__)
        position = None
    return rows, complete, position, exchange_id


def compare_fills(order, rows, complete):
    with localcontext() as ctx:
        ctx.prec = 96
        return _compare(order, rows, complete)


def _compare(order, rows, complete):
    if not isinstance(rows, list) or len(rows) > 2000:
        raise ValueError("invalid_fill_data")
    exchange_id = str(order["venue_order_id"])
    symbol = order["inst_id"]
    seen = {}
    fees = {}
    details = []
    total = value = Decimal(0)
    duplicates = 0
    fees_known = True
    symbols = _symbols(symbol, order["venue"])
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid_fill_data")
        if str(row.get("ordId") or row.get("orderId") or "") != exchange_id:
            continue
        if not row.get("instId"):
            raise ValueError("invalid_fill_data")
        if row["instId"] not in symbols:
            continue
        if (row.get("venue") and row["venue"] != order["venue"]) or (
            row.get("side") and str(row["side"]).lower() != order["side"].lower()
        ):
            raise ValueError("fill_conflict")
        client_id = str(row.get("clOrdId") or row.get("clientOrderId") or "")
        if client_id and not _same_client_id(client_id, order["client_order_id"]):
            raise ValueError("fill_conflict")
        raw_id = row.get("tradeId", row.get("id"))
        tid = str(raw_id).strip() if isinstance(raw_id, (str, int)) and not isinstance(raw_id, bool) else ""
        px = _number(row.get("fillPx", row.get("price")))
        qty = _number(row.get("fillSz", row.get("size")))
        fee = _number(row.get("fee"))
        points = _number(row.get("pointFee"))
        currency = str(row.get("feeCcy") or row.get("currency") or "").strip().upper()
        if not tid or len(tid) > 128 or not px or px <= 0 or not qty or qty <= 0:
            raise ValueError("invalid_fill_data")
        if currency and not re.fullmatch("[A-Z0-9]{1,16}", currency):
            raise ValueError("invalid_fill_data")
        signature = (px, qty, fee, currency, points)
        if tid in seen:
            if seen[tid] != signature:
                raise ValueError("fill_conflict")
            duplicates += 1
            continue
        seen[tid] = signature
        total += qty
        value += px * qty
        if fee is None or not currency:
            fees_known = False
        else:
            fees[currency] = fees.get(currency, Decimal(0)) + fee
        if points:
            fees["POINT"] = fees.get("POINT", Decimal(0)) + points
        stamp = str(row.get("fillTime") or row.get("ts") or "")
        details.append(dict(id=tid, price=_fmt(px), size=_fmt(qty), fee=_fmt(fee), currency=currency,
                            points=_fmt(points), at=int(stamp) if re.fullmatch(r"[0-9]{1,15}", stamp) else None))

    avg = (value / total).quantize(Decimal("1e-18"), rounding=ROUND_HALF_UP) if total else None
    local_qty = _number(order["filled_sz"])
    local_price = _number(order["fill_px"])
    local_fee = _number(order["fee_usdt"])
    requested = _number(order["requested_sz"])
    # The legacy ledger defaults fee_usdt to zero even if no fee was reported.
    fee_usdt = fees.get("USDT") if fees_known and set(fees) == {"USDT"} else None
    checks = {}
    for key, local, actual in (
        ("quantity", local_qty, total if seen else None),
        ("average", local_price or None, avg),
        ("fee", local_fee or None, fee_usdt),
    ):
        delta = actual - local if complete and local is not None and actual is not None else None
        checks[key] = dict(local=_fmt(local), actual=_fmt(actual), delta=_fmt(delta),
                           status="unknown" if delta is None else "different" if delta else "equal")
    statuses = {c["status"] for c in checks.values()}
    pending = order["state"] not in {"filled", "canceled", "rejected"}
    status = "unknown" if "unknown" in statuses or pending else "equal"
    inconsistent_size = bool(complete and total and (
        order["state"] == "rejected" or (requested and (
            total > requested or (order["state"] == "filled" and total != requested)
        ))
    ))
    if inconsistent_size or "different" in statuses:
        status = "different"
    return dict(
        inconsistent_size=inconsistent_size, pending=pending,
        order_id=order["client_order_id"], exchange_id=exchange_id, symbol=symbol, source="exchange",
        count=len(seen), duplicates=duplicates, average=_fmt(avg), quantity=_fmt(total),
        matches=checks["quantity"]["status"] == "equal",
        fees=" / ".join(f"{_fmt(amount)} {ccy}" for ccy, amount in sorted(fees.items())),
        complete=complete, checks=checks, status=status, details=details,
    )
