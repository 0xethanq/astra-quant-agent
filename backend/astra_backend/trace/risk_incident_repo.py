"""Account-scoped incident history in the trace database. One observation per completed cycle."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3

from astra_backend.sqlite_kit import SchemaMigrationRunner, open_sqlite, write_transaction

Scope = tuple[str, str, str]

_MIGRATIONS = (("risk_incidents_001", """
CREATE TABLE risk_incidents (
    account_key TEXT NOT NULL, venue TEXT NOT NULL, environment TEXT NOT NULL,
    started_ms INTEGER NOT NULL, last_ms INTEGER NOT NULL, recovered_ms INTEGER,
    initial_reason TEXT NOT NULL, last_reason TEXT NOT NULL, peak_level INTEGER NOT NULL,
    cycles INTEGER NOT NULL, blocked_count INTEGER NOT NULL, max_gap_ms INTEGER NOT NULL,
    PRIMARY KEY(account_key,venue,environment,started_ms)
);
CREATE UNIQUE INDEX risk_incidents_open ON risk_incidents(account_key,venue,environment)
    WHERE recovered_ms IS NULL;
CREATE TABLE risk_observations (
    account_key TEXT NOT NULL, venue TEXT NOT NULL, environment TEXT NOT NULL,
    at_ms INTEGER NOT NULL, started_ms INTEGER, reason TEXT NOT NULL, budget_pct INTEGER NOT NULL,
    transition TEXT NOT NULL, prior_reason TEXT, blocked_json TEXT NOT NULL,
    PRIMARY KEY(account_key,venue,environment,at_ms),
    FOREIGN KEY(account_key,venue,environment,started_ms)
        REFERENCES risk_incidents(account_key,venue,environment,started_ms)
);
CREATE INDEX risk_observations_timeline
    ON risk_observations(account_key,venue,environment,started_ms,at_ms);
"""),)


def _installed(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='risk_observations'").fetchone() is not None


def _initialize(path: Path) -> None:
    try:
        SchemaMigrationRunner(path).apply(_MIGRATIONS)
    except (sqlite3.IntegrityError, sqlite3.OperationalError):
        # Another worker may have committed the migration between discovery and BEGIN.
        with open_sqlite(path, timeout=1, readonly=True) as conn:
            if not _installed(conn):
                raise
        SchemaMigrationRunner(path).apply(_MIGRATIONS)


def append(path: Path, scope: Scope, at_ms: int, reason: str, level: int, budget: int,
           blocked: list[dict], *, suspended: bool) -> bool:
    evidence = json.dumps(blocked, separators=(",", ":"))
    with open_sqlite(path, timeout=1) as conn:
        if not _installed(conn):
            _initialize(path)
        with write_transaction(conn):
            previous = conn.execute(
                """SELECT at_ms FROM risk_observations WHERE account_key=? AND venue=? AND environment=?
                   ORDER BY at_ms DESC LIMIT 1""", scope).fetchone()
            if previous and previous["at_ms"] >= at_ms:
                return False
            current = conn.execute(
                """SELECT started_ms,last_ms,last_reason FROM risk_incidents
                   WHERE account_key=? AND venue=? AND environment=? AND recovered_ms IS NULL""", scope).fetchone()
            started = None
            transition = "suspended" if suspended else "normal"
            if current:
                started = current["started_ms"]
                recovered = not suspended and level == 0
                if not suspended:
                    transition = "recovered" if recovered else "observed"
                conn.execute(
                    """UPDATE risk_incidents SET last_ms=?, recovered_ms=?, last_reason=?,
                       peak_level=MAX(peak_level,?), cycles=cycles+1, blocked_count=blocked_count+?,
                       max_gap_ms=MAX(max_gap_ms,?)
                       WHERE account_key=? AND venue=? AND environment=? AND started_ms=?""",
                    (at_ms, at_ms if recovered else None, current["last_reason"] if recovered or suspended else reason,
                     0 if suspended else level, len(blocked), at_ms-current["last_ms"], *scope, started))
            elif not suspended and level:
                started = at_ms
                transition = "opened"
                conn.execute(
                    """INSERT INTO risk_incidents
                       (account_key,venue,environment,started_ms,last_ms,initial_reason,last_reason,
                        peak_level,cycles,blocked_count,max_gap_ms) VALUES (?,?,?,?,?,?,?,?,1,?,0)""",
                    (*scope, at_ms, at_ms, reason, reason, level, len(blocked)))
            conn.execute(
                """INSERT INTO risk_observations
                   (account_key,venue,environment,at_ms,started_ms,reason,budget_pct,transition,prior_reason,blocked_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (*scope, at_ms, started, reason, budget, transition, current["last_reason"] if current else None, evidence))
    return True


def history(path: Path, scope: Scope, *, before: int | None, status: str, peak: int | None,
            limit: int, incident_id: int | None, before_event: int | None, event_limit: int):
    if not path.is_file():
        return None
    with open_sqlite(path, timeout=1, readonly=True) as conn:
        conn.execute("BEGIN")
        if not _installed(conn):
            return None
        latest = conn.execute(
            """SELECT at_ms FROM risk_observations WHERE account_key=? AND venue=? AND environment=?
               ORDER BY at_ms DESC LIMIT 1""", scope).fetchone()
        if not latest:
            return None
        items = conn.execute(
            """SELECT started_ms,last_ms,recovered_ms,initial_reason,last_reason,peak_level,cycles,blocked_count,max_gap_ms
               FROM risk_incidents WHERE account_key=? AND venue=? AND environment=? AND started_ms<?
               AND (?='all' OR (?='open' AND recovered_ms IS NULL) OR (?='recovered' AND recovered_ms IS NOT NULL))
               AND (? IS NULL OR peak_level=?) ORDER BY started_ms DESC LIMIT ?""",
            (*scope, before or 2**63-1, status, status, status, peak, peak, limit+1)).fetchall()
        selected = incident_id or (items[0]["started_ms"] if items else None)
        events = []
        if selected:
            events = conn.execute(
                """SELECT at_ms,reason,budget_pct,transition,prior_reason,blocked_json FROM risk_observations
                   WHERE account_key=? AND venue=? AND environment=? AND started_ms=? AND at_ms<?
                   ORDER BY at_ms DESC LIMIT ?""",
                (*scope, selected, before_event or 2**63-1, event_limit+1)).fetchall()
        return latest["at_ms"], items, selected, events
