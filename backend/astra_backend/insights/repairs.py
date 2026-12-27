"""Approve a specific, immutable server-computed local correction."""

import hashlib
import json
from decimal import Decimal, localcontext

from . import repair_policy, repair_repo, reports
from .fills import _fmt, _number, _same_client_id, _symbols
from .repository import order_by_client_id


def _active(db, cid, at):
    item = db.get("fill_active", cid)
    if not item or item["at"] != at:
        raise ValueError("event_changed")


def dashboard(records, store):
    with records.transaction() as db:
        now = reports.now_ms()
        state = repair_policy.controls(db)
        usage = repair_repo.dashboard(store, records.scope, now)
        return dict(
            **state,
            events=db.listing("risk_event", 10),
            usage=usage,
            remaining=repair_policy.headroom(state, usage),
            checked=now,
            reset=now - now % reports.DAY + reports.DAY,
        )


def history(records, store, offset):
    now = reports.now_ms()
    items = repair_repo.history(store, records.scope, now, offset)
    pending = [item for item in items if item["state"] == "pending"]
    if pending:
        with records.transaction() as db:
            state = repair_policy.controls(db)
            count, fee = repair_repo.usage(store, records.scope, now)
        for item in pending:
            if (item["policy"] or {}).get("version") != state["version"]:
                reason = "repair_policy_changed"
            elif state["stopped"] is not None:
                reason = "risk_stopped"
            else:
                reason = repair_policy.quota_reason(
                    state["limits"], count, fee, item["changes"]
                )
            if reason:
                item["hold"] = reason
    applied = [item for item in items if item["state"] == "applied"]
    if applied:
        with records.transaction() as db:
            active = db.active_repairs([item["order"] for item in applied])
            reviews = db.repair_reviews([item["id"] for item in applied])
        for item in applied:
            item["review"] = reviews.get(item["id"])
            item["tracking"] = item["id"] in active
    return items


def fill_digest(rows):
    details = sorted(rows, key=lambda x: x["id"])
    return hashlib.sha256(json.dumps(details, sort_keys=True).encode()).hexdigest()


def _proof(records, store, cid, at):
    from scripts import okx_rest
    from scripts.okx_runtime import current_environment
    from astra_backend.editions import active_venue

    with records.transaction() as db:
        _active(db, cid, at)
    scope = records.scope
    row = order_by_client_id(store, scope, cid)
    env = current_environment()
    if (
        not row
        or env.identity != scope
        or env.venue != active_venue()
        or not row["venue_order_id"]
        or row["state"] not in ("filled", "canceled")
        or row["side"] not in ("buy", "sell")
        or (_number(row["requested_sz"]) or 0) <= 0
    ):
        raise ValueError("repair_unsafe")
    result = reports.reconcile_exchange_fills(scope, cid, store=store)
    if (
        not result["complete"]
        or not result["count"]
        or result["inconsistent_size"]
        or (result["position"] or {}).get("status") != "equal"
        or not _number(result["checks"]["fee"]["actual"])
    ):
        raise ValueError("repair_unsafe")
    try:
        detail = okx_rest.order_details(row["inst_id"], row["venue_order_id"], env=env)
    except Exception as exc:
        raise ValueError("exchange_unavailable") from exc
    if (
        not isinstance(detail, dict)
        or str(detail.get("ordId")) != row["venue_order_id"]
        or detail.get("instId") not in _symbols(row["inst_id"], env.venue)
        or detail.get("side") != row["side"]
        or detail.get("state") != row["state"]
        or (detail.get("clOrdId") and not _same_client_id(str(detail["clOrdId"]), cid))
        or _number(detail.get("accFillSz")) != _number(result["quantity"])
    ):
        raise ValueError("fill_conflict")
    changes = {}
    with localcontext() as ctx:
        ctx.prec = 80

        def add(field, after):
            before = _number(row[field])
            if before != after:
                delta = (
                    after - before if before is not None and after is not None else None
                )
                changes[field] = dict(
                    before=_fmt(before), after=_fmt(after), delta=_fmt(delta)
                )

        for field, name in (
            ("fill_px", "average"),
            ("filled_sz", "quantity"),
            ("fee_usdt", "fee"),
        ):
            add(field, _number(result["checks"][name]["actual"]))
        if "fill_px" in changes:
            planned = _number(row["planned_px"])
            slip = None
            if planned and planned > 0:
                sign = 1 if row["side"] == "buy" else -1
                slip = (
                    (_number(result["average"]) / planned - 1) * 10000 * sign
                ).quantize(Decimal("1e-8"))
            add("slippage_bps", slip)
    if not changes:
        raise ValueError("event_changed")
    digest = fill_digest(result["details"])
    return dict(
        row=row,
        changes=changes,
        at=at,
        digest=digest,
        position=result["position"],
    )


def propose(records, store, cid, at, actor):
    proof = _proof(records, store, cid, at)
    with records.transaction() as db:
        _active(db, cid, at)
        proof["policy"] = repair_policy.assess(
            proof["row"], proof["changes"], repair_policy.controls(db)
        )
        return repair_repo.create(
            store, records.scope, cid, actor, proof, reports.now_ms
        )


def decide(records, store, key, actor, approve):
    item = repair_repo.load(store, records.scope, key)
    if approve and item["state"] == "pending":
        if reports.now_ms() >= item["expires"]:
            raise ValueError("repair_closed")
        with records.transaction() as db:
            controls = repair_policy.controls(db)
            repair_policy.authorize(item, controls)
            count, fee = repair_repo.usage(store, records.scope, reports.now_ms())
            if repair_policy.quota_reason(
                controls["limits"], count, fee, item["proof"]["changes"]
            ):
                raise ValueError("risk_daily")
        fresh = _proof(records, store, item["cid"], item["proof"]["at"])
        if dict(fresh, policy=item["proof"]["policy"]) != item["proof"]:
            raise ValueError("event_changed")
        with records.transaction() as db:
            _active(db, item["cid"], item["proof"]["at"])
            state = db.get("recovery", "state") or {}
            if state.get("until", 0) > reports.now_ms():
                raise ValueError("recovery_busy")
            result = repair_repo.decide(
                store,
                records.scope,
                key,
                actor,
                True,
                reports.now_ms,
                repair_policy.controls(db),
            )
            case = db.get("fill_active", item["cid"])
            case.update(next=result["decided"], ack=None, repair_id=key)
            db.put("fill_active", item["cid"], case["next"], case)
            result["tracking"] = True
            return result
    return repair_repo.decide(store, records.scope, key, actor, approve, reports.now_ms)
