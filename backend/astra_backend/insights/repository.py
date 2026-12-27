"""Bounded account reads and transactional operational state."""

import json
import threading
import zlib
from contextlib import contextmanager

from astra_backend.config import resolve_data_dir
from astra_backend.trace.schema import decompress_snapshot
from astra_backend.sqlite_kit import (
    SchemaMigrationRunner,
    open_sqlite,
    write_transaction,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS operational_records(
 scope TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL,
 stamp INTEGER NOT NULL, payload TEXT NOT NULL,
 PRIMARY KEY(scope,kind,name));
CREATE INDEX IF NOT EXISTS operational_recent ON operational_records(scope,kind,stamp DESC);
"""
_lock = threading.Lock()
_MIGRATED_PATHS: set[tuple[str, int]] = set()


class Records:
    def __init__(self, scope, path=None):
        self.scope = scope
        self.path = path or resolve_data_dir() / "operational.db"
        self.path.parent.mkdir(exist_ok=True, parents=True)
        resolved = str(self.path.resolve())
        with _lock:
            cache_key = None
            try:
                if self.path.exists():
                    cache_key = (resolved, self.path.stat().st_ino)
                    if cache_key in _MIGRATED_PATHS:
                        return
            except OSError:
                cache_key = None
            SchemaMigrationRunner(self.path).apply([("001_operations", _SCHEMA)])
            try:
                if self.path.exists():
                    _MIGRATED_PATHS.add((resolved, self.path.stat().st_ino))
            except OSError:
                return

    @contextmanager
    def transaction(self):
        with open_sqlite(self.path, timeout=3) as db, write_transaction(db):
            yield Session(db, self.scope)


class Session:
    def __init__(self, db, scope):
        self.db, self.scope = db, scope

    def get(self, kind, name):
        row = self.db.execute(
            "SELECT payload FROM operational_records WHERE scope=? AND kind=? AND name=?",
            (self.scope, kind, name),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def put(self, kind, name, stamp, payload):
        self.db.execute(
            """INSERT INTO operational_records(scope,kind,name,stamp,payload) VALUES(?,?,?,?,?)
                        ON CONFLICT(scope,kind,name) DO UPDATE SET stamp=excluded.stamp,payload=excluded.payload""",
            (self.scope, kind, name, stamp, json.dumps(payload, allow_nan=False)),
        )

    def remove(self, kind, name):
        self.db.execute(
            "DELETE FROM operational_records WHERE scope=? AND kind=? AND name=?",
            (self.scope, kind, name),
        )

    def listing(self, kind, limit=100):
        return [
            json.loads(row[0])
            for row in self.db.execute(
                "SELECT payload FROM operational_records WHERE scope=? AND kind=? ORDER BY stamp DESC,name LIMIT ?",
                (self.scope, kind, limit),
            )
        ]

    def active_repairs(self, orders):
        rows = self.db.execute(
            """SELECT json_extract(payload, '$.repair_id') FROM operational_records
               WHERE scope=? AND kind='fill_active' AND name IN (SELECT value FROM json_each(?))""",
            (self.scope, json.dumps(orders)),
        )
        return {row[0] for row in rows if row[0]}

    def repair_reviews(self, keys):
        rows = self.db.execute(
            """SELECT name,payload FROM operational_records WHERE scope=? AND kind='repair_review'
               AND name IN (SELECT value FROM json_each(?))""",
            (self.scope, json.dumps(keys)),
        )
        return {row[0]: json.loads(row[1]) for row in rows}

    def recovery_page(self, resolved, offset, now, cutoff):
        counts = self.db.execute(
            """SELECT COUNT(*) AS active, COUNT(CASE WHEN stamp<=? THEN 1 END) AS due, MIN(stamp) AS earliest
               FROM operational_records WHERE scope=? AND kind='fill_active'""",
            (now, self.scope),
        ).fetchone()
        recovered = self.db.execute(
            """SELECT COUNT(*) FROM operational_records
               WHERE scope=? AND kind='fill_resolved' AND stamp>=?""",
            (self.scope, cutoff),
        ).fetchone()[0]
        if resolved:
            rows = self.db.execute(
                """SELECT payload FROM operational_records WHERE scope=? AND kind='fill_resolved' AND stamp>=?
                   ORDER BY stamp DESC, name LIMIT 20 OFFSET ?""",
                (self.scope, cutoff, offset),
            ).fetchall()
        else:
            rows = self.db.execute(
                """SELECT payload FROM operational_records WHERE scope=? AND kind='fill_active'
                   ORDER BY stamp, name LIMIT 20 OFFSET ?""",
                (self.scope, offset),
            ).fetchall()
        return dict(active=counts["active"], due=counts["due"], resolved=recovered,
                    oldest_due=counts["earliest"] if counts["due"] else None,
                    items=[json.loads(row[0]) for row in rows])

    def due_recovery(self, now):
        row = self.db.execute(
            """SELECT name FROM operational_records WHERE scope=? AND kind='fill_active'
               AND stamp<=? ORDER BY stamp, name LIMIT 1""",
            (self.scope, now),
        ).fetchone()
        return row[0] if row else None

    def prune_recoveries(self, cutoff):
        self.db.execute(
            "DELETE FROM operational_records WHERE scope=? AND kind='fill_resolved' AND stamp<?",
            (self.scope, cutoff),
        )


def next_fill_order(store, scope, start, end, cursor):
    """Keyset scan. Stable ties, account-bound, and no unfilled canceled orders."""
    venue, environment, _ = scope.split(":", 2)
    with store._open(readonly=True) as db:
        row = db.execute(
            """SELECT updated_ms, client_order_id FROM order_intents
               WHERE account_key=? AND venue=? AND environment=?
               AND updated_ms>=? AND updated_ms<=? AND (updated_ms,client_order_id)>(?,?)
               AND state IN ('filled','partially_filled','canceled','ambiguous','unresolved',
                             'submitting','submitted','accepted','live','expired','rejected')
               AND (filled_sz>0 OR state IN ('filled','partially_filled','ambiguous','unresolved','submitting','submitted'))
               ORDER BY updated_ms,client_order_id LIMIT 1""",
            (scope, venue, environment, start, end, *cursor),
        ).fetchone()
    return [row["updated_ms"], row["client_order_id"]] if row else None


def evidence(store, scope, start, end, version=None):
    """Half-open UTC windows. Signal truncation instead of presenting partial totals."""
    args = (scope, start, end)
    with store._open(readonly=True) as db:
        db.execute("BEGIN")
        cycles = db.execute(
            """SELECT cycle_id,as_of_ms,strategy_version_id,status,latency_ms,tokens_in,tokens_out
            FROM decision_cycles WHERE account_key=? AND as_of_ms>=? AND as_of_ms<? ORDER BY as_of_ms DESC LIMIT 10001""",
            args,
        )
        items = db.execute(
            """SELECT i.cycle_id,i.inst_id,i.action,i.status,i.reject_code,i.regime_label,i.intent_id
            FROM decision_items i JOIN decision_cycles c ON c.cycle_id=i.cycle_id
            WHERE c.account_key=? AND c.as_of_ms>=? AND c.as_of_ms<? AND i.item_kind='entry'
            ORDER BY c.as_of_ms DESC LIMIT 20001""",
            args,
        )
        orders = db.execute(
            """SELECT client_order_id,venue_order_id,cycle_id,intent_id,strategy_version_id,inst_id,
            side,planned_px,fill_px,requested_sz,filled_sz,fee_usdt,state,created_ms,updated_ms,intent_kind
            FROM order_intents WHERE account_key=? AND created_ms>=? AND created_ms<? ORDER BY created_ms DESC LIMIT 10001""",
            args,
        )
        positions = db.execute(
            """SELECT open_client_order_id,open_cycle_id,strategy_version_id,inst_id,open_ts_ms,
            close_ts_ms,net_pnl,funding_fee,state,position_uid FROM position_lifecycle
            WHERE account_key=? AND (close_ts_ms IS NULL OR close_ts_ms>=?) AND open_ts_ms<?
            ORDER BY open_ts_ms DESC LIMIT 10001""",
            args,
        )
        result = {}
        for key, rows, cap in [
            ("cycles", cycles, 10000),
            ("items", items, 20000),
            ("orders", orders, 10000),
            ("positions", positions, 10000),
        ]:
            result[key] = [dict(row) for row in rows]
            if len(result[key]) > cap:
                raise ValueError("window_too_large")
        # Take one snapshot in the same read transaction as the position list.
        latest = next(
            (
                c
                for c in result["cycles"]
                if not version or c["strategy_version_id"] == version
            ),
            None,
        )
        if latest and result["positions"]:
            row = db.execute(
                "SELECT snapshot_blob FROM decision_cycles WHERE account_key=? AND cycle_id=?",
                (scope, latest["cycle_id"]),
            ).fetchone()
            try:
                snapshot = decompress_snapshot(row[0]) if row else None
            except (OSError, EOFError, UnicodeError, zlib.error):
                snapshot = None
            if isinstance(snapshot, dict) and isinstance(
                snapshot.get("positions"), list
            ):
                result["marks"] = snapshot["positions"]
                result["marked_at"] = latest["as_of_ms"]
        return result


def order_by_client_id(store, scope, client_order_id):
    with store._open(readonly=True) as db:
        return read_order(db, scope, client_order_id)


def read_order(db, scope, client_order_id):
    parts = scope.split(":", 2)
    if len(parts) != 3 or not all(parts):
        return None
    row = db.execute(
        """SELECT venue,client_order_id,venue_order_id,cycle_id,intent_id,strategy_version_id,inst_id,
        side,slippage_bps,planned_px,fill_px,requested_sz,filled_sz,fee_usdt,state,created_ms,updated_ms,intent_kind
        FROM order_intents WHERE account_key=? AND client_order_id=? AND venue=? AND environment=? LIMIT 1""",
        (scope, client_order_id, *parts[:2]),
    ).fetchone()
    return dict(row) if row else None


def open_position_sides(store, env, symbols):
    with store._open(readonly=True) as db:
        rows = db.execute(
            """SELECT DISTINCT pos_side FROM position_lifecycle
               WHERE account_key=? AND venue=? AND environment=? AND inst_id IN (?, ?) AND state='open'""",
            (env.identity, env.venue, env.mode, *symbols),
        ).fetchall()
    return sorted({str(row[0]).lower() for row in rows})


def pending_orders(store, scope, cutoff):
    with store._open(readonly=True) as db:
        return [
            dict(r)
            for r in db.execute(
                """SELECT client_order_id,inst_id,updated_ms FROM order_intents
            WHERE account_key=? AND updated_ms<? AND state IN ('ambiguous','unresolved','submitting','reserving')
            ORDER BY updated_ms LIMIT 200""",
                (scope, cutoff),
            )
        ]


def inspect_database(path, deadline):
    import time

    with open_sqlite(path, readonly=True, wal=False, timeout=1) as db:
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        if db.execute("PRAGMA integrity_check(1)").fetchone()[0] != "ok":
            raise ValueError("invalid_database")
        tables = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_schema WHERE type='table' LIMIT 500"
            )
        }
        counts = {}
        for name, query in {
            "decision_cycles": "SELECT COUNT(*) FROM decision_cycles",
            "order_intents": "SELECT COUNT(*) FROM order_intents",
            "position_lifecycle": "SELECT COUNT(*) FROM position_lifecycle",
            "operational_records": "SELECT COUNT(*) FROM operational_records",
        }.items():
            if name in tables:
                counts[name] = db.execute(query).fetchone()[0]
        return counts
