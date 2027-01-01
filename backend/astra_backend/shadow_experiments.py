"""Ephemeral comparison identities and passive prices for simulation only."""
from __future__ import annotations

import hashlib
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from astra_backend.exchanges.base import canonical_base


def experiment_ids(primary, activated_at):
    if not primary:
        return {}
    token = hashlib.sha256(f"{primary}|{activated_at}".encode()).hexdigest()[:20]
    return {mode: f"sim-{mode}-{token}" for mode in ("mirror", "half", "lock", "confirm")}


def passive_quote(entry, reference, bid, ask, tick, stop, target, *, long, half):
    """Return an exact passive limit or reject. Never convert a bad quote to IOC."""
    try:
        values = [Decimal(str(v)) for v in (entry, reference, bid, ask, tick, stop, target)]
        if not all(x.is_finite() and x > 0 for x in values):
            return None
        entry, reference, bid, ask, tick, stop, target = values
        if bid >= ask or not (entry < min(reference, ask) if long else entry > max(reference, bid)):
            return None
        raw = (entry + reference) / 2 if half else entry
        px = (raw / tick).to_integral_value(rounding=ROUND_FLOOR if long else ROUND_CEILING) * tick
        if long:
            return px if stop < px < target and px < ask else None
        return px if target < px < stop and px > bid else None
    except (ArithmeticError, ValueError):
        return None


def reprice_plan(plan, packages, specs, *, half, min_rr):
    """Copy only affected decisions. Feed quotes back through plan validation and risk sizing."""
    if not isinstance(plan, dict) or not isinstance(plan.get("decisions"), dict):
        return plan, {}
    decisions = dict(plan["decisions"])
    quotes = {}
    for p in packages:
        iid = p["instId"]
        d = decisions.get(iid)
        if (not isinstance(d, dict) or d.get("action") not in {"BUY_LONG", "SELL_SHORT"}
                or d.get("execution_style") != "pullback_limit" or d.get("playbook") != "trend_continuation"):
            continue
        spec = specs.get(canonical_base(iid)) or {}
        market = p.get("_primary_market") or p
        px = passive_quote(d.get("entry_price"), market.get("price"), p.get("bidPx"), p.get("askPx"),
                           spec.get("tickSz") or spec.get("tick_size") or p.get("tickSz"),
                           d.get("stop_loss_price"), d.get("take_profit_price"),
                           long=d["action"] == "BUY_LONG", half=half)
        if px is not None:
            reward = abs(Decimal(str(d["take_profit_price"])) - px)
            risk = abs(px - Decimal(str(d["stop_loss_price"])))
            if reward < risk * Decimal(str(min_rr)):
                px = None
        quotes[iid] = {"original": str(d.get("entry_price")), "adjusted": str(px) if px else None}
        if px is None:
            decisions[iid] = {"action": "WAIT", "summary_reason": "passive_quote_rejected"}
        else:
            decisions[iid] = {**d, "entry_price": format(px, "f")}
    return {**plan, "decisions": decisions}, quotes


def guard_simulated_entries(plan, instruments, pauses, adapter, *, as_of_ms, now_ms, release_bars):
    """Advance G independently for this virtual ledger. No live pause store or watch tokens."""
    from dataclasses import asdict

    from astra_backend.direction_review.evidence import CORE, SIDES, Pause, advance, classify, timing_issue
    from astra_backend.replay.loader import _list_open_orders
    from astra_backend.sandbox.adapter import SandboxExchangeAdapter

    if not isinstance(adapter, SandboxExchangeAdapter):
        raise TypeError("Shadow direction checks require a sandbox")

    pool = {}
    for row in instruments:
        bars = row.get("closed_15m_evidence") or []
        closes = [[item[0], Decimal(str(item[1]))] for item in bars
                  if isinstance(item, (list, tuple)) and len(item) == 2 and type(item[1]) in (int, float, Decimal)]
        pool[canonical_base(row["instId"])] = {**row, "closed_15m_evidence": closes if len(closes) == len(bars) else []}
    issue = timing_issue(pool, as_of_ms, now_ms)
    decisions = dict(plan.get("decisions") or {})
    blocked = {}
    for symbol in CORE:
        iid = pool.get(symbol, {}).get("instId")
        entry = decisions.get(iid)
        action = entry.get("action") if isinstance(entry, dict) else None
        for side in SIDES.values():
            proposed = SIDES.get(action) == side
            key = f"{symbol}:{side}"
            prior = Pause(**pauses.get(key, {}))
            nxt, reason = advance(prior, classify(pool, symbol, side), completed_ms=now_ms,
                                  issue=issue, proposed=proposed, release_bars=release_bars)
            pauses[key] = asdict(nxt)
            if nxt.since_ms is not None:
                for order in _list_open_orders(adapter):
                    if order["base"] == symbol and order["pos_side"] == side:
                        adapter.cancel_order(order["symbol"], order_id=order["order_id"])
            if proposed and reason != "baseline":
                blocked[iid] = reason
                decisions[iid] = {"action": "WAIT", "summary_reason": f"direction_pause:{reason}"}
    return {**plan, "decisions": decisions}, blocked
