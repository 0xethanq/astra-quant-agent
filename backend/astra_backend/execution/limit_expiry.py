"""Check frozen entry deadlines under the watchdog's shared trade execution lock."""
from __future__ import annotations

import time

from scripts.trader.order_execution import OPEN_STATES, TERMINAL_STATES, order_execution_fields

_MAX_AGE_MS = 6 * 60 * 60_000
_LIMIT_TYPES = {"limit", "post_only"}


def frozen_ttl_ms(plan):
    value = plan.get("limit_ttl_ms")
    return value if type(value) is int and 0 < value <= _MAX_AGE_MS else None


def _due_entries(intents, account, now_ms):
    for item in intents:
        if not isinstance(item, dict) or not isinstance(plan := item.get("entry_plan"), dict):
            continue
        ts = item.get("ts")
        ttl = frozen_ttl_ms(plan)
        if (not account or plan.get("account") != account or not ttl or type(ts) is not int
                or not ttl <= now_ms - ts <= _MAX_AGE_MS or item.get("side") not in ("buy", "sell")):
            continue
        ids = (plan.get("client_order_id"), plan.get("order_id"), item.get("instId"))
        if all(isinstance(x, str) and x.strip() for x in ids):
            yield ids, (item["side"], ttl, plan.get("venue_client_order_id") or ids[0])


def matches_entry(row, symbol, order_id, client_id, side):
    return (bool(client_id) and isinstance(row, dict) and row.get("instId") == symbol and row.get("side") == side
            and row.get("ordId") == order_id and row.get("clOrdId") == client_id
            and row.get("ordType") in _LIMIT_TYPES and str(row.get("reduceOnly")).lower() in ("false", "0"))


def check_limit_expiry(*, intents, environment, rest, now_ms, deadline, store=None):
    due = dict(_due_entries(intents, environment.identity, now_ms))
    if not due or time.monotonic() >= deadline:
        return []
    if store is None:
        from astra_backend.trace_store import get_trace_store
        store = get_trace_store()
    rows = store.list_ambiguous_or_live_intents(
        account_key=environment.identity, venue=environment.venue, environment=environment.mode,
        states=("live", "accepted", "submitted", "partially_filled"),
    )
    results = []
    # Rotate the starting point so an unavailable endpoint cannot starve later orders.
    candidates = [r for r in rows if (r["client_order_id"], r["venue_order_id"], r["inst_id"]) in due
                  and r["intent_kind"] == "entry" and r["order_type"] in _LIMIT_TYPES]
    offset = (now_ms // 30_000) % max(1, len(candidates))
    for trace in (candidates[offset:] + candidates[:offset])[:3]:
        if time.monotonic() >= deadline:
            break
        cid, oid, iid = trace["client_order_id"], trace["venue_order_id"], trace["inst_id"]
        side, ttl_ms, venue_cid = due[cid, oid, iid]
        if side != trace["side"]:
            continue
        result = {"instId": iid, "ordId": oid, "state": "unconfirmed", "cancel_requested": False}
        results.append(result)
        try:
            row = rest.order_details(iid, oid, env=environment)
            if not matches_entry(row, iid, oid, venue_cid, side):
                continue
            fields = order_execution_fields(row)
            if fields.get("state") in OPEN_STATES:
                created_ms = int(row.get("cTime") or 0)
                if not ttl_ms <= now_ms - created_ms <= _MAX_AGE_MS or time.monotonic() >= deadline:
                    continue
                result["overdue_ms"] = now_ms - created_ms - ttl_ms
                if not store.apply_order_execution(cid, venue_order_id=oid, checked_ms=now_ms, **fields):
                    continue
                result["cancel_requested"] = True
                rest.cancel_order(iid, oid, env=environment)
                if time.monotonic() >= deadline:
                    continue
                row = rest.order_details(iid, oid, env=environment)
                if not matches_entry(row, iid, oid, venue_cid, side):
                    continue
                fields = order_execution_fields(row)
            if fields.get("state") in TERMINAL_STATES and "filled_sz" in fields:
                if store.apply_order_execution(cid, venue_order_id=oid, checked_ms=now_ms, **fields):
                    result["state"] = fields["state"]
        except Exception as exc:
            result["error"] = type(exc).__name__
    return results
