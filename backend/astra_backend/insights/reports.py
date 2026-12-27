"""Read-only summaries. None means missing evidence, never a zero balance."""

import time
from collections import Counter
from datetime import datetime
from decimal import Decimal, InvalidOperation

from astra_backend.strategy_workbench import list_versions
from astra_backend.trace_store import get_trace_store
from .repository import evidence, order_by_client_id

DAY = 86_400_000


def now_ms():
    return time.time_ns() // 1_000_000


def quality(source, stamp, now, ttl, complete=True):
    status = (
        "missing"
        if not stamp
        else "partial"
        if not complete or stamp > now
        else "stale"
        if now - stamp > ttl
        else "current"
    )
    return dict(source=source, last_success_ms=stamp, status=status, ttl_ms=ttl)


def amount(value):
    if value is None:
        return None
    number = Decimal(str(value))
    return number if number.is_finite() else None


def reconcile(data, end=None, version=None):
    positions = {
        p["open_client_order_id"]: p
        for p in data["positions"]
        if p["open_client_order_id"]
    }
    cycles = {
        c["cycle_id"]
        for c in data["cycles"]
        if not version or c["strategy_version_id"] == version
    }
    duplicates = Counter(
        o["venue_order_id"] for o in data["orders"] if o["venue_order_id"]
    )
    result = []
    for o in data["orders"]:
        pos = positions.get(o["client_order_id"])
        reasons = []
        if version and o["strategy_version_id"] != version:
            reasons.append("unassigned")
        if o["cycle_id"] not in cycles:
            reasons.append("unmatched_cycle")
        if o["state"] != "filled":
            reasons.append(o["state"])
        if not o["venue_order_id"]:
            reasons.append("missing_order_id")
        elif duplicates[o["venue_order_id"]] > 1:
            reasons.append("duplicate_reference")
        planned, fill, size = map(
            amount, (o["planned_px"], o["fill_px"], o["filled_sz"])
        )
        drift = None
        if not planned or planned <= 0:
            reasons.append("missing_plan")
        elif fill and fill > 0 and o["side"].lower() in ("buy", "sell"):
            drift = (
                (fill - planned)
                * (1 if o["side"].lower() == "buy" else -1)
                * 10000
                / planned
            )
        if (size or o["state"] == "filled") and (
            not fill or fill <= 0 or not size or size <= 0
        ):
            reasons.append("missing_fill")
        if size and size < (amount(o["requested_sz"]) or size):
            reasons.append("partial_fill")
        if o["intent_kind"] == "entry" and size and not pos:
            reasons.append("unmatched_position")
        settled = (
            pos and pos["close_ts_ms"] and (end is None or pos["close_ts_ms"] < end)
        )
        result.append(
            dict(
                id=o["client_order_id"],
                exchange_id=o["venue_order_id"],
                cycle=o["cycle_id"],
                symbol=o["inst_id"],
                side=o["side"],
                state=o["state"],
                at=o["created_ms"],
                level="order",
                planned=str(planned) if planned else None,
                filled=str(fill) if fill else None,
                quantity=str(size) if size is not None else None,
                requested=str(o["requested_sz"])
                if o["requested_sz"] is not None
                else None,
                fee=str(o["fee_usdt"]) if o["fee_usdt"] is not None else None,
                funding=str(pos["funding_fee"])
                if settled and pos["funding_fee"] is not None
                else None,
                net=str(pos["net_pnl"])
                if settled and pos["net_pnl"] is not None
                else None,
                adverse_bps=str(round(drift, 3)) if drift is not None else None,
                issues=reasons,
            )
        )
    return result


def floating(data, positions, end):
    """Only report marks for the exact set of attributable positions still open at the end."""
    wanted = {
        p["position_uid"]: p
        for p in positions
        if not p["close_ts_ms"] or p["close_ts_ms"] >= end
    }
    stamp = data.get("marked_at")
    if not wanted or not stamp:
        return None
    seen = set()
    total = Decimal(0)
    for mark in data.get("marks", []):
        if not isinstance(mark, dict) or not isinstance(mark.get("position_uid"), str):
            continue
        uid = mark["position_uid"]
        if uid not in wanted:
            continue
        position = wanted[uid]
        if (
            uid in seen
            or mark.get("instId") != position["inst_id"]
            or position["open_ts_ms"] > stamp
        ):
            return None
        try:
            value = amount(mark.get("upl"))
        except InvalidOperation:
            return None
        if value is None:
            return None
        total += value
        seen.add(uid)
    return str(total) if seen == wanted.keys() else None


def summary(data, start, end, version=None):
    cycles = [
        c for c in data["cycles"] if not version or c["strategy_version_id"] == version
    ]
    ids = {c["cycle_id"] for c in cycles}
    items = [i for i in data["items"] if i["cycle_id"] in ids]
    blocks = Counter(
        i["reject_code"] or "unknown"
        for i in items
        if i["status"] in ("blocked", "rejected")
    )
    positions = [
        p
        for p in data["positions"]
        if p["open_ts_ms"] >= start
        and (
            not version
            or (p["strategy_version_id"] == version and p["open_cycle_id"] in ids)
        )
    ]
    closed = [p for p in positions if p["close_ts_ms"] and p["close_ts_ms"] < end]
    pnls = [amount(p["net_pnl"]) for p in closed]
    linked = sum(
        o["cycle_id"] in ids and (not version or o["strategy_version_id"] == version)
        for o in data["orders"]
    )
    return dict(
        start=start,
        end=end,
        version=version,
        cycles=len(cycles),
        decisions=len(items),
        blocks=dict(blocks),
        regimes=dict(Counter(i["regime_label"] or "unknown" for i in items)),
        orders=linked,
        unassigned_orders=len(data["orders"]) - linked,
        carried=sum(p["open_ts_ms"] < start for p in data["positions"]),
        unassigned_positions=sum(p["open_ts_ms"] >= start for p in data["positions"])
        - len(positions),
        closed=len(closed),
        floating=floating(data, positions, end),
        marked_at=data.get("marked_at"),
        open=len(positions) - len(closed),
        net=str(sum(pnls, Decimal(0))) if pnls and None not in pnls else None,
        tokens=sum((c["tokens_in"] or 0) + (c["tokens_out"] or 0) for c in cycles),
        latest=cycles[0]["as_of_ms"] if cycles else None,
        recent=[
            dict(id=c["cycle_id"], at=c["as_of_ms"], state=c["status"])
            for c in cycles[:30]
        ],
    )


def activation_windows(scope, now):
    history = list_versions(scope)["activation_history"]
    windows = []
    end = now
    for h in history:
        start = int(datetime.fromisoformat(h["at"]).timestamp() * 1000)
        if h.get("to_version") and start < end:
            windows.append(dict(start=start, end=end, version=h["to_version"]))
        end = start
    return windows


def report(
    scope, hours, activation=None, issues_only=False, offset=0, *, now=None, store=None
):
    now = now or now_ms()
    store = store or get_trace_store()
    windows = activation_windows(scope, now)
    start, end, version = now - hours * 3600000, now, None
    if activation is not None:
        chosen = next((w for w in windows if w["start"] == activation), None)
        if not chosen:
            raise ValueError("activation_missing")
        start, version = chosen["start"], chosen["version"]
        end = min(start + hours * 3600000, chosen["end"])
    data = evidence(store, scope, start, end, version)
    metrics = summary(data, start, end, version)
    prior = None
    if activation is not None:
        previous = next((w for w in windows if w["end"] == start), None)
        if previous:
            left = previous["start"]
            right = min(previous["end"], left + end - start)
            prior = summary(
                evidence(store, scope, left, right, previous["version"]),
                left,
                right,
                previous["version"],
            )
    rows = reconcile(data, end, version)
    flagged = [r for r in rows if r["issues"]]
    filtered = flagged if issues_only else rows
    return dict(
        windows=windows,
        prior=prior,
        environment=" / ".join(scope.split(":")[:2]) if scope.count(":") == 2 else None,
        metrics=metrics,
        orders=filtered[offset : offset + 50],
        total=len(filtered),
        flagged=len(flagged),
        quality=quality(
            "trace",
            metrics["latest"],
            end,
            3600000,
            not (metrics["unassigned_orders"] or metrics["unassigned_positions"]),
        ),
    )


def _fmt_decimal(value: Decimal) -> str:
    norm = value.normalize()
    text = format(norm, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def reconcile_exchange_fills(scope, client_order_id, *, store=None, fetch_fills=None):
    """Read-only fill reconciliation against the active venue for one scoped order."""
    store = store or get_trace_store()
    order = order_by_client_id(store, scope, client_order_id)
    if not order:
        raise ValueError("order_missing")
    exchange_id = str(order.get("venue_order_id") or "").strip()
    symbol = str(order.get("inst_id") or "").strip()
    if not exchange_id:
        raise ValueError("missing_order_id")

    if fetch_fills is None:
        from scripts import okx_rest

        def fetch_fills(inst_id: str):
            return okx_rest.fills(inst_id=inst_id, limit=100)

    try:
        raw_rows = fetch_fills(symbol) or []
    except Exception as exc:
        raise ValueError("exchange_unavailable") from exc

    matched_rows = [
        r
        for r in raw_rows
        if isinstance(r, dict)
        and str(r.get("ordId") or r.get("orderId") or "").strip() == exchange_id
        and (
            not r.get("instId")
            or str(r.get("instId")).strip() == symbol
        )
    ]

    seen: dict[str, tuple[Decimal, Decimal, Decimal, str]] = {}
    fees: dict[str, Decimal] = {}
    total_qty = Decimal(0)
    total_val = Decimal(0)
    duplicates = 0

    for row in matched_rows:
        trade_id = str(row.get("tradeId") or row.get("id") or "").strip()
        ccy = str(row.get("feeCcy") or row.get("currency") or "USDT").strip().upper()
        try:
            px = amount(row.get("fillPx") if row.get("fillPx") is not None else row.get("price"))
            qty = amount(row.get("fillSz") if row.get("fillSz") is not None else row.get("size"))
            fee_val = amount(row.get("fee") if row.get("fee") is not None else "0")
        except InvalidOperation as exc:
            raise ValueError("invalid_fill_data") from exc
        if not trade_id or px is None or qty is None or fee_val is None or px <= 0 or qty <= 0:
            raise ValueError("invalid_fill_data")
        sig = (px, qty, fee_val, ccy)
        if trade_id in seen:
            if seen[trade_id] != sig:
                raise ValueError("fill_conflict")
            duplicates += 1
            continue
        seen[trade_id] = sig
        total_qty += qty
        total_val += px * qty
        fees[ccy] = fees.get(ccy, Decimal(0)) + fee_val

    order_qty = amount(order.get("filled_sz")) if order.get("filled_sz") is not None else None
    avg_px = (total_val / total_qty).quantize(Decimal("0.000000000001")) if total_qty > 0 else None
    fee_str = " / ".join(
        f"{_fmt_decimal(val)} {ccy}" for ccy, val in sorted(fees.items())
    )
    return dict(
        order_id=client_order_id,
        exchange_id=exchange_id,
        symbol=symbol,
        source="exchange",
        count=len(seen),
        duplicates=duplicates,
        average=_fmt_decimal(avg_px) if avg_px is not None else None,
        quantity=_fmt_decimal(total_qty),
        matches=bool(len(seen) > 0 and order_qty is not None and order_qty == total_qty),
        fees=fee_str,
    )
