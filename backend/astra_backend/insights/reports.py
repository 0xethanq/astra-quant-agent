"""Read-only summaries. None means missing evidence, never a zero balance."""

import time
from collections import Counter
from datetime import datetime
from decimal import Decimal, InvalidOperation

from astra_backend.strategy_workbench import list_versions
from astra_backend.trace_store import get_trace_store
from .repository import evidence, order_by_client_id
from .fills import compare_fills, venue_evidence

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
        requested = amount(o["requested_sz"])
        fee = amount(o["fee_usdt"])
        if size and size < (requested or size):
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
                filled=format(fill, "f") if fill else None,
                quantity=format(size, "f") if size is not None else None,
                requested=format(requested, "f") if requested is not None else None,
                fee=format(fee, "f") if fee else None,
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


def reconcile_exchange_fills(scope, client_order_id, *, store=None, fetch_fills=None):
    """Rebuild a comparison from one account snapshot without writing to the ledger."""
    store = store or get_trace_store()
    order = order_by_client_id(store, scope, client_order_id)
    if not order:
        raise ValueError("order_missing")
    exchange_id = order["venue_order_id"]
    if not order["inst_id"] or (not exchange_id and fetch_fills is not None):
        raise ValueError("missing_order_id")
    if fetch_fills is None:
        rows, complete, position, exchange_id = venue_evidence(store, scope, order, now_ms())
    else:
        try:
            rows = fetch_fills(order["inst_id"])
        except Exception as exc:
            raise ValueError("exchange_unavailable") from exc
        complete, position = True, None
    # Do not claim a match against a snapshot superseded during network I/O.
    if order_by_client_id(store, scope, client_order_id) != order:
        raise ValueError("order_changed")
    result = compare_fills(dict(order, venue_order_id=exchange_id), rows, complete)
    result["position"] = position
    checked_ms = now_ms()
    result["checked_ms"] = checked_ms
    return result
