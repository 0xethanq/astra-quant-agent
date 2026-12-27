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
        row = db.execute(
            """SELECT client_order_id,venue_order_id,cycle_id,intent_id,strategy_version_id,inst_id,
            side,planned_px,fill_px,requested_sz,filled_sz,fee_usdt,state,created_ms,updated_ms,intent_kind
            FROM order_intents WHERE account_key=? AND client_order_id=? LIMIT 1""",
            (scope, client_order_id),
        ).fetchone()
        return dict(row) if row else None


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
