"""Per-order correction limits. Quantity units cancel only within the same order."""

from decimal import Decimal, localcontext
import uuid


DEFAULTS = dict(
    quantity_pct=25,
    price_bps=500,
    fee_cents=1000,
    daily_count=20,
    daily_fee=25,
    failures=3,
)


def controls(db):
    return db.get("repair_risk", "current") or dict(
        version=1, revision=1, limits=DEFAULTS.copy(), streak=0, stopped=None
    )


def update(records, revision, limits, actor, now):
    with records.transaction() as db:
        state = controls(db)
        if state["revision"] != revision:
            raise ValueError("risk_stale")
        previous = state["limits"]
        was_stopped = state["stopped"]
        if limits is None:
            if state["stopped"] is None:
                raise ValueError("risk_stale")
            state.update(stopped=None, streak=0)
        else:
            if limits.keys() != DEFAULTS.keys() or any(
                type(value) is not int or not 1 <= value <= DEFAULTS[key]
                for key, value in limits.items()
            ):
                raise ValueError("risk_invalid")
            if limits == previous:
                return state
            state.update(version=state["version"] + 1, limits=limits)
            if state["streak"] >= limits["failures"] and state["stopped"] is None:
                state["stopped"] = now
        state["revision"] += 1
        db.put("repair_risk", "current", now, state)
        db.put(
            "risk_event",
            uuid.uuid4().hex,
            now,
            dict(
                at=now,
                actor=actor,
                previous=previous,
                triggered=was_stopped is None and state["stopped"] is not None,
                action="reset" if limits is None else "save",
                limits=state["limits"],
                version=state["version"],
            ),
        )
        return state


def observe(db, status, now):
    state = controls(db)
    if state["stopped"] is not None:
        return
    state["streak"] = 0 if status == "equal" else state["streak"] + 1
    if state["streak"] >= state["limits"]["failures"]:
        state["stopped"] = now
        state["revision"] += 1
        db.put(
            "risk_event",
            uuid.uuid4().hex,
            now,
            dict(
                at=now,
                actor=None,
                action="stop",
                limits=state["limits"],
                version=state["version"],
            ),
        )
        if db.get("settings", "enabled"):
            from .monitoring import enqueue

            enqueue(
                db,
                "risk:" + uuid.uuid4().hex,
                now,
                "修复复核连续未通过，已暂停写入。请查看风险控制台。",
            )
    db.put("repair_risk", "current", now, state)


def assess(row, changes, state=None):
    limits = state["limits"] if state else DEFAULTS
    version = state["version"] if state else 1
    elevated, blocked = [], []
    with localcontext() as ctx:
        ctx.prec = 96
        if "filled_sz" in changes:
            delta = abs(Decimal(changes["filled_sz"]["delta"]))
            requested = Decimal(str(row["requested_sz"]))
            (
                blocked
                if delta * 100 > requested * limits["quantity_pct"]
                else elevated
            ).append("quantity")
        if "fill_px" in changes:
            price = changes["fill_px"]
            before = Decimal(price["before"] or "0")
            if before <= 0:
                blocked.append("baseline")
            else:
                delta = abs(Decimal(price["delta"])) * 100
                if delta * 100 > before * limits["price_bps"]:
                    blocked.append("price")
                elif delta >= before:
                    elevated.append("price")
        if "fee_usdt" in changes:
            delta = abs(Decimal(changes["fee_usdt"]["delta"]))
            if delta * 100 > limits["fee_cents"]:
                blocked.append("fee")
            elif delta >= 1:
                elevated.append("fee")
    level = "blocked" if blocked else "warning" if elevated else "standard"
    return dict(
        version=version,
        **({"limits": limits} if version != 1 else {}),
        level=level,
        blocked=blocked,
        elevated=elevated,
        requested=str(row["requested_sz"]),
    )


def authorize(item, state):
    proof = item["proof"]
    policy = proof.get("policy")
    if not policy or policy != assess(proof["row"], proof["changes"], state):
        raise ValueError("repair_policy_changed")
    if policy["level"] == "blocked":
        raise ValueError("repair_limit")
    if state["stopped"] is not None:
        raise ValueError("risk_stopped")


def quota_reason(limits, count, fee, changes):
    if count >= limits["daily_count"]:
        return "riskCountFull"
    delta = changes.get("fee_usdt", {}).get("delta")
    if fee + abs(Decimal(delta or "0")) > limits["daily_fee"]:
        return "riskFeeFull"
    return None


def headroom(state, usage):
    limits = state["limits"]
    count = limits["daily_count"] - usage["count"]
    fee = Decimal(limits["daily_fee"]) - Decimal(usage["fee"])
    streak = limits["failures"] - state["streak"]
    return dict(
        count=max(0, count),
        fee=format(max(Decimal(0), fee), "f"),
        failures=max(0, streak),
        fee_over=fee < 0,
        fee_percent=min(100, int(Decimal(usage["fee"]) * 100 / limits["daily_fee"])),
    )
