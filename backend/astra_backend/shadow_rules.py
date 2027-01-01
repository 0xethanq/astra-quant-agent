"""Experimental rules for virtual positions and unsubmitted pullback candidates."""
from decimal import Decimal as D, InvalidOperation, ROUND_CEILING, ROUND_FLOOR

from astra_backend.exchanges.base import canonical_base
from astra_backend.sandbox.adapter import SandboxExchangeAdapter

QUARTER = 900_000
FIVE_MIN = 300_000


def _number(value):
    try:
        n = D(str(value))
    except InvalidOperation:
        return None
    return n if n.is_finite() else None


def lock_price(entry, initial, mark, tick, *, long):
    """Use only the completed mark close. Tighten-only amendments retain the peak."""
    entry, initial, mark, tick = map(_number, (entry, initial, mark, tick))
    if not all(v and v > 0 for v in (entry, initial, mark, tick)):
        return None
    sign = 1 if long else -1
    risk = sign * (entry - initial)
    move = sign * (mark - entry)
    if risk <= 0 or move < D(".75") * risk:
        return None
    floor = entry * D(".003")
    if move >= D("2.5") * risk:
        floor = max(floor, move - risk)
    elif move >= D("1.8") * risk:
        floor = max(floor, risk * D(".9"))
    elif move >= D("1.2") * risk:
        floor = max(floor, risk * D(".4"))
    px = ((entry + sign * floor) / tick).to_integral_value(
        rounding=ROUND_CEILING if long else ROUND_FLOOR
    ) * tick
    return px if px > 0 and sign * (mark - px) > 0 else None


def apply_lock(adapter, session, marks, end_ms):
    if not isinstance(adapter, SandboxExchangeAdapter):
        raise TypeError("Profit protection requires a sandbox")
    if end_ms % FIVE_MIN:
        return
    by_base = {canonical_base(iid): bar for iid, bar in marks.items()}
    for pos in adapter.positions():
        base, side = pos["base"], pos["side"]
        bar = by_base.get(base)
        if not bar or pos["opened_ts_ms"] >= end_ms - 60_000:
            continue
        spec = adapter._instrument_specs.get(base) or {}
        stop = lock_price(pos["entry_price"], pos["initial_sl_px"], bar["close"],
                          spec.get("tickSz") or spec.get("tick_size"), long=side == "long")
        if stop and adapter.amend_protection(base, side, sl_px=stop, tighten_only=True):
            session["lock_count"] = session.get("lock_count", 0) + 1
            session["last_lock"] = dict(base=base, side=side, stop=str(stop), end_ms=end_ms)


def _confirmed(watch, pkg, now_ms):
    from astra_backend.shadow_matching import _closed_bars

    # Exclude the candidate's partially observed quarter. Reject holes and expired setups.
    start = (watch["at"] + QUARTER - 1) // QUARTER * QUARTER
    end = now_ms // QUARTER * QUARTER
    if end <= start:
        return "await_close", []
    bars = _closed_bars(pkg.get("range_bars_15m"), start - QUARTER, now_ms, QUARTER)
    if any(ts not in bars for ts in range(start - QUARTER, end, QUARTER)):
        return "missing_bars", []
    long = watch["action"] == "BUY_LONG"
    sign = 1 if long else -1
    extreme = "low" if long else "high"
    anchor = D(watch["anchor"])
    touched = False
    for ts in range(start, end, QUARTER):
        bar = bars[ts]
        if D(bar["low"]) <= D(watch["low"]) or D(bar["high"]) >= D(watch["high"]):
            return "invalidated", []
        if sign * (D(bar[extreme]) - anchor) <= 0:
            touched = True
    if not touched:
        return "await_touch", []
    last, prev = bars[end - QUARTER], bars[end - 2 * QUARTER]
    votes = []
    if sign * (D(last["close"]) - anchor) > 0:
        votes.append("reclaim")
    if sign * (D(last[extreme]) - D(prev[extreme])) > 0:
        votes.append("structure")
    momentum = pkg.get("trend_momentum") or {}
    hist, accel = (_number(momentum.get(k)) for k in ("macd_hist", "macd_accel"))
    if hist is not None and accel is not None and sign * hist < 0 < sign * accel:
        votes.append("macd")
    flow = _number((pkg.get("volume_money_flow") or {}).get("cvd_5m_usd"))
    prior = _number(watch["flow"])
    if flow is not None and prior is not None and sign * flow > max(0, sign * prior):
        votes.append("flow")
    return ("confirmed" if len(votes) >= 2 else "await_votes"), votes


def confirm_pullbacks(plan, packages, watches, *, now_ms, min_rr, quotes):
    """Only a fresh, same-side AI quote can pass. Never submit the stored observation."""
    decisions = dict(plan["decisions"])
    audit = {}
    for pkg in packages:
        iid = pkg["instId"]
        d = decisions.get(iid)
        watch = watches.get(iid)
        if watch and not 0 <= now_ms - watch["at"] <= 4 * QUARTER:
            watches.pop(iid)
            watch = None
        if not isinstance(d, dict) or d.get("action") not in ("BUY_LONG", "SELL_SHORT"):
            continue
        if d.get("execution_style") != "pullback_limit" or d.get("playbook") != "trend_continuation":
            watches.pop(iid, None)
            continue
        if not (quotes.get(iid) or {}).get("adjusted"):
            decisions[iid] = {"action": "WAIT", "summary_reason": "pullback:missing_quote"}
            continue
        entry, stop, target = (D(str(d[k])) for k in ("entry_price", "stop_loss_price", "take_profit_price"))
        if not watch or watch["action"] != d["action"]:
            watches[iid] = dict(at=now_ms, action=d["action"], anchor=str(entry),
                                low=str(min(stop, target)), high=str(max(stop, target)),
                                flow=str((pkg.get("volume_money_flow") or {}).get("cvd_5m_usd")))
            reason, votes = "watch", []
        else:
            reason, votes = _confirmed(watch, pkg, now_ms)
            if reason in ("confirmed", "invalidated", "missing_bars"):
                watches.pop(iid)
            net_rr = _number(d.get("net_rr_after_cost"))
            if reason == "confirmed" and (net_rr is None or net_rr < D(str(min_rr))):
                reason = "net_rr"
        audit[iid] = {"result": reason, "votes": votes}
        summary = "pullback:" + reason + " " + ",".join(votes)
        decisions[iid] = {**(d if reason == "confirmed" else {"action": "WAIT"}), "summary_reason": summary}
    return {**plan, "decisions": decisions}, audit
