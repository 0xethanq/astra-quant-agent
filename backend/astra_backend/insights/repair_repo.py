"""Keep approval and ledger writes in the same trace database transaction."""

import json
import uuid
from decimal import Decimal

from astra_backend.sqlite_kit import SchemaMigrationRunner, write_transaction
from . import repair_policy
from .repository import read_order

_SCHEMA = """
CREATE TABLE IF NOT EXISTS fill_repairs (
    id TEXT PRIMARY KEY, scope TEXT NOT NULL, cid TEXT NOT NULL,
    state TEXT NOT NULL, created INTEGER NOT NULL, expires INTEGER NOT NULL,
    requester INTEGER NOT NULL, decided INTEGER, reviewer INTEGER, proof TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS pending_fill_repair ON fill_repairs(scope,cid) WHERE state='pending';
CREATE INDEX IF NOT EXISTS repair_history ON fill_repairs(scope,created DESC);
"""


def _exists(db):
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fill_repairs'"
    ).fetchone()


def _proof(raw):
    proof = json.loads(raw)
    policy = proof.get("policy") or {}
    if policy.get("version") == 1 and policy.get("level") == "dual":
        policy["level"] = "warning"
    return proof


def _get(db, scope, key):
    row = db.execute(
        """SELECT id,cid,state,created,expires,requester,decided,reviewer,proof
           FROM fill_repairs WHERE scope=? AND id=?""",
        (scope, key),
    ).fetchone()
    if not row:
        raise ValueError("repair_missing")
    return dict(row, proof=_proof(row["proof"]))


def public(item, now):
    proof = item["proof"]
    status = item["state"]
    if status == "pending" and now >= item["expires"]:
        status = "expired"
    return dict(
        id=item["id"],
        order=item["cid"],
        symbol=proof["row"]["inst_id"],
        exchange_id=proof["row"]["venue_order_id"],
        changes=proof["changes"],
        policy=proof.get("policy"),
        state=status,
        created=item["created"],
        expires=item["expires"],
        requester=item["requester"],
        decided=item["decided"],
        reviewer=item["reviewer"],
    )


def history(store, scope, now, offset):
    with store._open(readonly=True) as db:
        if not _exists(db):
            return []
        rows = db.execute(
            """SELECT id,cid,state,created,expires,requester,decided,reviewer,proof
               FROM fill_repairs WHERE scope=? ORDER BY created DESC,rowid DESC LIMIT 20 OFFSET ?""",
            (scope, offset),
        )
        return [public(dict(row, proof=_proof(row["proof"])), now) for row in rows]


def latest_applied(store, scope, cid, since):
    """The committed decision survives a crash before the operational queue update."""
    with store._open(readonly=True) as db:
        if not _exists(db):
            return None
        row = db.execute(
            """SELECT id,proof FROM fill_repairs WHERE scope=? AND cid=? AND state='applied'
               AND decided>=? ORDER BY decided DESC,rowid DESC LIMIT 1""",
            (scope, cid, since),
        ).fetchone()
        return (row["id"], json.loads(row["proof"])) if row else None


def load(store, scope, key):
    with store._open(readonly=True) as db:
        if not _exists(db):
            raise ValueError("repair_missing")
        return _get(db, scope, key)


def create(store, scope, cid, actor, proof, clock):
    SchemaMigrationRunner(store.db_path).apply(
        [
            ("001_fill_repairs", _SCHEMA),
            (
                "002_applied_repairs",
                """CREATE INDEX IF NOT EXISTS applied_repairs
            ON fill_repairs(scope,cid,decided DESC) WHERE state='applied';""",
            ),
        ]
    )
    with store._open() as db, write_transaction(db):
        now = clock()
        if read_order(db, scope, cid) != proof["row"]:
            raise ValueError("order_changed")
        db.execute(
            """UPDATE fill_repairs SET state='expired'
                   WHERE scope=? AND cid=? AND state='pending' AND expires<=?""",
            (scope, cid, now),
        )
        pending = db.execute(
            "SELECT id FROM fill_repairs WHERE scope=? AND cid=? AND state='pending'",
            (scope, cid),
        ).fetchone()
        if pending:
            item = _get(db, scope, pending["id"])
            if proof != item["proof"]:
                raise ValueError("repair_pending")
            return public(item, now)
        for change in proof["changes"].values():
            value = change["after"]
            if value is not None and Decimal(
                str(db.execute("SELECT CAST(? AS REAL)", (value,)).fetchone()[0])
            ) != Decimal(value):
                raise ValueError("repair_precision")
        state = "blocked" if proof["policy"]["level"] == "blocked" else "pending"
        if state == "blocked":
            previous = db.execute(
                """SELECT id FROM fill_repairs WHERE scope=? AND cid=? AND state='blocked'
                   AND expires>? ORDER BY created DESC LIMIT 1""",
                (scope, cid, now),
            ).fetchone()
            if previous:
                item = _get(db, scope, previous["id"])
                if item["proof"] == proof:
                    return public(item, now)
        key = uuid.uuid4().hex
        db.execute(
            """INSERT INTO fill_repairs(id,scope,cid,state,created,expires,requester,proof)
                   VALUES(?,?,?,?,?,?,?,?)""",
            (key, scope, cid, state, now, now + 600_000, actor, json.dumps(proof)),
        )
        return public(_get(db, scope, key), now)


DAY = 86_400_000


def _usage(db, scope, today):
    rows = db.execute(
        """SELECT json_extract(proof,'$.changes.fee_usdt.delta') FROM fill_repairs
           WHERE scope=? AND state='applied' AND decided>=? AND decided<?""",
        (scope, today, today + DAY),
    ).fetchall()
    return len(rows), sum((abs(Decimal(row[0] or "0")) for row in rows), Decimal(0))


def usage(store, scope, now):
    with store._open(readonly=True) as db:
        if not _exists(db):
            return 0, Decimal(0)
        return _usage(db, scope, now - now % DAY)


def dashboard(store, scope, now):
    today = now - now % DAY
    days = {
        today - i * DAY: dict(day=today - i * DAY, applied=0, blocked=0)
        for i in range(6, -1, -1)
    }
    with store._open(readonly=True) as db:
        if not _exists(db):
            return dict(count=0, fee="0", days=list(days.values()))
        count, fee = _usage(db, scope, today)
        rows = db.execute(
            """SELECT (decided / 86400000)*86400000 AS day,state,COUNT(*) AS n FROM fill_repairs
               WHERE scope=? AND state='applied' AND decided>=? AND decided<? GROUP BY day
               UNION ALL
               SELECT (created / 86400000)*86400000 AS day,state,COUNT(*) AS n FROM fill_repairs
               WHERE scope=? AND state='blocked' AND created>=? AND created<? GROUP BY day""",
            (scope, today - 6 * DAY, today + DAY) * 2,
        )
        for row in rows:
            days[row["day"]][row["state"]] = row["n"]
    return dict(count=count, fee=format(fee, "f"), days=list(days.values()))


def decide(store, scope, key, actor, approve, clock, controls=None):
    with store._open() as db, write_transaction(db):
        now = clock()
        item = _get(db, scope, key)
        target = "applied" if approve else "rejected"
        if item["state"] == target:
            return public(item, now)
        if item["state"] != "pending" or now >= item["expires"]:
            raise ValueError("repair_closed")
        if approve:
            if controls is None:
                raise ValueError("repair_policy_changed")
            repair_policy.authorize(item, controls)
            count, fee = _usage(db, scope, now - now % DAY)
            if repair_policy.quota_reason(
                controls["limits"], count, fee, item["proof"]["changes"]
            ):
                raise ValueError("risk_daily")
            proof, cid = item["proof"], item["cid"]
            row = read_order(db, scope, cid)
            if row != proof["row"]:
                raise ValueError("order_changed")
            values = {
                field: change["after"] for field, change in proof["changes"].items()
            }
            db.execute(
                """UPDATE order_intents SET fill_px=?,filled_sz=?,fee_usdt=?,slippage_bps=?,updated_ms=?
                          WHERE account_key=? AND client_order_id=?""",
                (
                    values.get("fill_px", row["fill_px"]),
                    values.get("filled_sz", row["filled_sz"]),
                    values.get("fee_usdt", row["fee_usdt"]),
                    values.get("slippage_bps", row["slippage_bps"]),
                    now,
                    scope,
                    cid,
                ),
            )
            saved = read_order(db, scope, cid)
            for field, value in values.items():
                if value is None and saved[field] is None:
                    continue
                if (
                    saved[field] is None
                    or value is None
                    or Decimal(str(saved[field])) != Decimal(value)
                ):
                    raise ValueError("repair_precision")
        db.execute(
            "UPDATE fill_repairs SET state=?,reviewer=?,decided=? WHERE scope=? AND id=? AND state='pending'",
            (target, actor, now, scope, key),
        )
        return public(_get(db, scope, key), now)
