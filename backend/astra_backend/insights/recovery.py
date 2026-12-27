"""Durable per-account fill review. The only writes are operational records."""

import uuid

from astra_backend.trace_store import get_trace_store
from . import repair_policy, repair_repo, repairs, reports
from .repository import next_fill_order, order_by_client_id

_INTERVAL = 30_000
_LEASE = 300_000
_BACKOFF = (300_000, 900_000, 3_600_000, 21_600_000)
_ERRORS = {
    "order_missing", "missing_order_id", "order_changed", "exchange_unavailable",
    "invalid_fill_data", "fill_conflict",
}


def _health(state, enabled, now):
    if not enabled:
        return "off"
    if state.get("automatic") and state.get("until", 0) > now:
        return "running"
    if state.get("failed"):
        return "failed"
    last = state.get("tick") or state.get("started")
    if not last or now - last >= 3 * _INTERVAL:
        return "stalled"
    return "healthy" if state.get("tick") else "starting"


def overview(records, resolved=False, offset=0):
    with records.transaction() as db:
        now = reports.now_ms()
        page = db.recovery_page(resolved, offset, now, now - 30 * reports.DAY)
        state = db.get("recovery", "state") or {}
        enabled = bool(db.get("settings", "auto_fills"))
        return dict(
            **page, enabled=enabled, health=_health(state, enabled, now),
            notify=bool(db.get("settings", "enabled")),
            running=state.get("until", 0) > now, tick=state.get("tick"),
            last=state.get("last"), checked=state.get("checked", 0),
            environment=records.scope.split(":")[1],
        )


def configure(records, enabled):
    with records.transaction() as db:
        now = reports.now_ms()
        if enabled and not db.get("settings", "auto_fills"):
            state = db.get("recovery", "state") or {}
            state.update(started=now, tick=None, failed=False, next=0)
            state.setdefault("cursor", [now - reports.DAY, ""])
            db.put("recovery", "state", now, state)
        db.put("settings", "auto_fills", now, enabled)
        if not enabled:
            state = db.get("recovery", "state") or {}
            if state.get("automatic"):
                state.update(token=None, until=0)
                db.put("recovery", "state", now, state)
    return {"enabled": enabled}


def acknowledge(records, key, at):
    with records.transaction() as db:
        item = db.get("fill_active", key)
        if not item or item["at"] != at:
            raise ValueError("event_changed")
        if not item.get("ack"):
            item["ack"] = reports.now_ms()
            db.put("fill_active", key, item["next"], item)
    return {"ack": item["ack"]}


def _claim(records, automatic):
    with records.transaction() as db:
        now = reports.now_ms()
        state = db.get("recovery", "state") or {}
        if automatic and (not db.get("settings", "auto_fills") or state.get("next", 0) > now):
            return None
        if state.get("until", 0) > now:
            if automatic:
                return None
            raise ValueError("recovery_busy")
        state.update(token=uuid.uuid4().hex, automatic=automatic, until=now + _LEASE)
        db.put("recovery", "state", now, state)
        return state, db.due_recovery(now)


def _measure(store, scope, cid, prior, repair=None):
    row = order_by_client_id(store, scope, cid)
    if not row and not prior:
        raise ValueError("order_missing")
    identity = dict(id=cid, symbol=row["inst_id"] if row else prior["symbol"],
                    cycle=row["cycle_id"] if row else prior["cycle"])
    try:
        result = reports.reconcile_exchange_fills(scope, cid, store=store)
    except ValueError as exc:
        reason = str(exc)
        if reason not in _ERRORS:
            raise
        return dict(**identity, status="different" if reason == "fill_conflict" else "unknown",
                    reasons=[reason])
    reasons = []
    position = result["position"]
    status = result["status"]
    if not result["complete"]:
        reasons.append("fillLimited")
    if not result["count"]:
        reasons.append("noExchangeFills")
    if result["pending"]:
        reasons.append("fillPending")
    if result["inconsistent_size"]:
        reasons.append("fillSizeConflict")
    if repair and result["complete"] and result["count"]:
        proof = repair[1]
        if (result["exchange_id"] != proof["row"]["venue_order_id"]
                or repairs.fill_digest(result["details"]) != proof["digest"]):
            reasons.append("repairTradesChanged")
            status = "different"
    if position and position["status"] == "different":
        reasons.append("positionCheck")
        status = "different"
    elif (repair or (prior and prior.get("position_gap"))) and (not position or position["status"] != "equal"):
        reasons.append("positionUnavailable")
        if status == "equal":
            status = "unknown"
    return dict(**identity, status=status, reasons=reasons, checks=result["checks"],
                fees=result["fees"], position=position, count=result["count"],
                exchange_id=result["exchange_id"])


def _review(db, key, result, now, automatic):
    from .monitoring import enqueue

    prior = db.get("repair_review", key) or {}
    status = result["status"]
    attempt = dict(at=now, status=status, reasons=result["reasons"], automatic=automatic)
    review = dict(attempts=prior.get("attempts", 0) + 1,
                  recent=[attempt, *prior.get("recent", [])[:9]])
    db.put("repair_review", key, now, review)
    repair_policy.observe(db, status, now)
    if status != "equal" and db.get("settings", "enabled"):
        enqueue(db, "repair:" + key, now,
                f"修复复核未通过 · {result['symbol']} · 请查看差异修复审批记录")
    return review["attempts"]


def _record(db, result, now, repair=None, automatic=False):
    from .monitoring import enqueue

    key = result["id"]
    old = db.get("fill_active", key)
    different = result["status"] == "different"
    recovered = result["status"] == "equal"
    if recovered and not old:
        return
    old = old or {}
    level = 0 if recovered else 2 if different else 1
    # An unavailable observation cannot erase an earlier confirmed discrepancy.
    if not recovered:
        level = max(level, old.get("level", 0))
    changed = level != old.get("level")
    attempts = old.get("attempts", 0) + 1
    position = result.get("position")
    position_gap = (position["status"] == "different" if position and position["status"] != "unknown"
                    else old.get("position_gap", False))
    item = dict(
        key=key, symbol=result["symbol"], cycle=result["cycle"], level=level,
        at=now if changed else old["at"], first=old.get("first", now),
        ack=None if changed and not recovered else old.get("ack"),
        attempts=attempts, last=now, evidence=result, position_gap=position_gap,
        problem=result if not old or (different and changed) else old["problem"],
    )
    retry = attempts
    if repair:
        retry = _review(db, repair[0], result, now, automatic)
        item["repair_id"] = repair[0]
        if retry == 1 and not recovered:
            item["ack"] = None
    if recovered:
        db.remove("fill_active", key)
        db.put("fill_resolved", uuid.uuid4().hex, now, item)
    else:
        due = now + _BACKOFF[min(retry - 1, len(_BACKOFF) - 1)]
        item["next"] = due
        db.put("fill_active", key, due, item)
    if changed and (not repair or recovered) and db.get("settings", "enabled"):
        message = ("已恢复", "待核对", "有差异")[level]
        enqueue(db, "fills:" + uuid.uuid4().hex, now,
                f"成交核对 · {item['symbol']} · {message} · 详见交易台账差异恢复中心")


def run(records, client_order_id=None, *, automatic=False):
    """Claim one slot, fetch outside the transaction, then fence stale workers."""
    claim = _claim(records, automatic)
    if not claim:
        return None
    state, due = claim
    token = state["token"]
    try:
        now = reports.now_ms()
        store = get_trace_store()
        cid = client_order_id
        cursor = None
        if not cid:
            if not due or not state.get("retry_next"):
                # Only the initial scan has a 24-hour lookback. Never age out a queued tie.
                previous = state.get("cursor", [now - reports.DAY, ""])
                cursor = next_fill_order(store, records.scope, previous[0], now - _INTERVAL, previous)
            cid = cursor[1] if cursor else due
        with records.transaction() as db:
            prior = db.get("fill_active", cid) if cid else None
        repair = repair_repo.latest_applied(store, records.scope, cid, prior["first"]) if prior else None
        if repair:
            with records.transaction() as db:
                review = db.get("repair_review", repair[0])
            if review and review["recent"][0]["status"] == "equal":
                repair = None  # A later incident must not change a verified correction.
        result = _measure(store, records.scope, cid, prior, repair) if cid else None
        with records.transaction() as db:
            now = reports.now_ms()
            current = db.get("recovery", "state")
            if current.get("token") != token or current["until"] <= now:
                raise ValueError("event_changed")
            if result:
                _record(db, result, now, repair, automatic)
                current["checked"] = current.get("checked", 0) + 1
                current["last"] = dict(at=now, symbol=result["symbol"], status=result["status"])
            if automatic:
                current.update(tick=now, failed=False, next=now + _INTERVAL)
            if cursor:
                current["cursor"] = cursor
            if not client_order_id:
                current["retry_next"] = bool(cursor)
            current.update(token=None, until=0)
            db.put("recovery", "state", now, current)
            db.prune_recoveries(now - 30 * reports.DAY)
        return {"status": result["status"] if result else "idle"}
    except Exception:
        with records.transaction() as db:
            current = db.get("recovery", "state")
            if current.get("token") == token:
                current.update(token=None, until=0)
                if automatic:
                    current["failed"] = True
                db.put("recovery", "state", reports.now_ms(), current)
        raise
