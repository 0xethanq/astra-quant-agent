"""Unified SQLite connection, WAL/PRAGMA, transaction, and migration helpers."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import logging
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterable, Iterator, Sequence

_logger = logging.getLogger(__name__)
_WAL_INITIALIZED_LOCK = threading.Lock()
_WAL_INITIALIZED_PATHS: set[str] = set()


def connect_sqlite(
    db_path: Path | str,
    *,
    timeout: float = 10.0,
    readonly: bool = False,
    wal: bool = True,
    synchronous: str = "NORMAL",
    foreign_keys: bool = True,
    row_factory: Any = sqlite3.Row,
) -> sqlite3.Connection:
    """Create a configured SQLite connection with unified PRAGMA settings."""
    path_str = str(db_path)
    is_memory = path_str == ":memory:" or path_str.startswith("file::memory:")
    resolved_key = ""
    if not is_memory:
        p = Path(path_str)
        if not readonly:
            p.parent.mkdir(parents=True, exist_ok=True)
        resolved_key = str(p.resolve())

    existed_before = (not is_memory) and Path(resolved_key).exists()
    if readonly and not is_memory:
        uri = f"file:{resolved_key}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=timeout)
    else:
        conn = sqlite3.connect(path_str, timeout=timeout)

    if row_factory is not None:
        conn.row_factory = row_factory

    busy_ms = max(100, int(float(timeout) * 1000))
    conn.execute(f"PRAGMA busy_timeout={busy_ms};")
    if not readonly:
        if wal and not is_memory:
            need_wal = (not existed_before) or (resolved_key not in _WAL_INITIALIZED_PATHS)
            if need_wal:
                conn.execute("PRAGMA journal_mode=WAL;")
                with _WAL_INITIALIZED_LOCK:
                    _WAL_INITIALIZED_PATHS.add(resolved_key)
        if synchronous in {"OFF", "NORMAL", "FULL", "EXTRA"}:
            conn.execute(f"PRAGMA synchronous={synchronous};")
        if foreign_keys:
            conn.execute("PRAGMA foreign_keys=ON;")
    return conn


@contextmanager
def open_sqlite(
    db_path: Path | str,
    *,
    timeout: float = 10.0,
    readonly: bool = False,
    wal: bool = True,
    synchronous: str = "NORMAL",
    foreign_keys: bool = True,
    row_factory: Any = sqlite3.Row,
) -> Iterator[sqlite3.Connection]:
    """Open a SQLite connection with consistent PRAGMA settings and guaranteed close."""
    conn = connect_sqlite(
        db_path,
        timeout=timeout,
        readonly=readonly,
        wal=wal,
        synchronous=synchronous,
        foreign_keys=foreign_keys,
        row_factory=row_factory,
    )
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def write_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run an explicit BEGIN IMMEDIATE transaction with automatic commit/rollback."""
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception as rollback_exc:  # noqa: BLE001
            _logger.warning("SQLite rollback failed while handling transaction error: %s", rollback_exc)
        raise


def sql_placeholders(count: int) -> str:
    """Return a validated SQL placeholder list `?, ?, ...` for parameterized IN clauses."""
    if count <= 0:
        raise ValueError("sql_placeholders requires count >= 1")
    return ",".join("?" for _ in range(count))


def select_columns(table: str, columns: Sequence[str], allowed_columns: frozenset[str]) -> str:
    """Validate column identifiers against a static whitelist before building SELECT."""
    clean_cols: list[str] = []
    for col in columns:
        if col not in allowed_columns:
            raise ValueError(f"Disallowed column {col!r} for table {table!r}")
        clean_cols.append(col)
    return ", ".join(clean_cols)


def _split_sql_statements(sql: str) -> list[str]:
    """Split a migration script into individual SQL statements using sqlite3.complete_statement."""
    statements: list[str] = []
    buf: list[str] = []
    for line in str(sql or "").splitlines(keepends=True):
        buf.append(line)
        candidate = "".join(buf).strip()
        if candidate and sqlite3.complete_statement(candidate):
            statements.append(candidate)
            buf.clear()
    rem = "".join(buf).strip()
    if rem:
        statements.append(rem)
    return statements


class SchemaMigrationRunner:
    """Lightweight versioned SQLite migration runner using a `schema_migrations` table."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)

    def apply(self, migrations: Iterable[tuple[str, str]]) -> list[str]:
        """Apply `(version, sql)` migrations idempotently and return newly applied versions."""
        applied_now: list[str] = []
        with open_sqlite(self.db_path, timeout=15.0, synchronous="FULL") as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version TEXT PRIMARY KEY,
                    checksum TEXT NOT NULL,
                    applied_at TEXT NOT NULL
                )
                """
            )
            conn.commit()
            existing = {
                str(row["version"]): str(row["checksum"])
                for row in conn.execute("SELECT version, checksum FROM schema_migrations").fetchall()
            }
            for version, sql in migrations:
                checksum = hashlib.sha256(sql.encode("utf-8")).hexdigest()
                if version in existing:
                    if existing[version] != checksum:
                        raise RuntimeError(
                            f"Checksum mismatch for applied migration {version}: "
                            f"expected {existing[version]}, got {checksum}"
                        )
                    continue
                stmts = _split_sql_statements(sql)
                with write_transaction(conn):
                    for stmt in stmts:
                        conn.execute(stmt)
                    conn.execute(
                        "INSERT INTO schema_migrations(version, checksum, applied_at) VALUES (?, ?, ?)",
                        (version, checksum, datetime.now(timezone.utc).isoformat()),
                    )
                applied_now.append(version)
        return applied_now
