"""Unified end-to-end attribution store (`data/astra_trace.db`).

Correlates every live/shadow/replay trading event via explicit primary keys:
`cycle_id -> intent_id -> client_order_id -> position_uid`.
All rows are scoped by `(account_key, venue, environment)` and protected via
SQLite WAL mode + short-lived connections + process-local threading locks.

Implementation resides in `astra_backend.trace` repositories; this module is
the stable facade consumed across runtime scripts, routers, and tests.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
from pathlib import Path
import sqlite3
import threading
from typing import Any, Dict, Iterator, List, Optional, Sequence
import uuid

from astra_backend.sqlite_kit import connect_sqlite
from astra_backend.trace import decision_repo, order_intent_repo, query_repo
from astra_backend.trace.schema import (
    DDL as _DDL,
    ORDER_RECONCILE_STATES,
    apply_schema_migrations,
    default_trace_db_path,
)


class TraceStore:
    """Thread-safe SQLite WAL store for AstraQuant decision-to-PnL attribution."""

    def __init__(self, db_path: Optional[str | Path] = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else default_trace_db_path()
        self._lock = threading.Lock()
        self._ensure_schema()

    def _connect(self, *, readonly: bool = False) -> sqlite3.Connection:
        return connect_sqlite(self.db_path, timeout=5.0, foreign_keys=False, readonly=readonly)

    @contextmanager
    def _open(self, *, readonly: bool = False) -> Iterator[sqlite3.Connection]:
        conn = self._connect(readonly=readonly)
        try:
            yield conn
        finally:
            conn.close()

    def _ensure_schema(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            with self._open() as conn:
                conn.executescript(_DDL)
                apply_schema_migrations(conn)
                conn.commit()

    @staticmethod
    def make_cycle_id(account_key: str, as_of_ms: int) -> str:
        raw = f"{account_key}|{int(as_of_ms)}|{uuid.uuid4().hex[:8]}"
        return f"cyc_{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]}"

    @staticmethod
    def make_intent_id(cycle_id: str, inst_id: str, item_kind: str, action: str) -> str:
        raw = f"{cycle_id}|{inst_id}|{item_kind}|{action}"
        return f"int_{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]}"

    @staticmethod
    def make_position_uid() -> str:
        return f"pos_{uuid.uuid4().hex[:16]}"

    def record_cycle(self, **kwargs: Any) -> str:
        return decision_repo.record_cycle(self, **kwargs)

    def get_cycle(
        self,
        cycle_id: str,
        *,
        include_snapshot: bool = True,
        include_news: bool = False,
    ) -> Optional[Dict[str, Any]]:
        return decision_repo.get_cycle(
            self,
            cycle_id,
            include_snapshot=include_snapshot,
            include_news=include_news,
        )

    def list_cycles(
        self,
        *,
        account_key: Optional[str] = None,
        venue: Optional[str] = None,
        environment: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        return decision_repo.list_cycles(
            self,
            account_key=account_key,
            venue=venue,
            environment=environment,
            limit=limit,
        )

    def upsert_decision_items(self, cycle_id: str, items: Sequence[Dict[str, Any]]) -> List[str]:
        return decision_repo.upsert_decision_items(
            self,
            cycle_id,
            items,
            make_intent_id=self.make_intent_id,
        )

    def update_decision_item_status(
        self,
        intent_id: str,
        status: str,
        *,
        reject_stage: Optional[str] = None,
        reject_code: Optional[str] = None,
        reject_detail: Optional[str] = None,
    ) -> None:
        decision_repo.update_decision_item_status(
            self,
            intent_id,
            status,
            reject_stage=reject_stage,
            reject_code=reject_code,
            reject_detail=reject_detail,
        )

    def upsert_order_intent(self, **kwargs: Any) -> str:
        return order_intent_repo.upsert_order_intent(self, **kwargs)

    def update_order_intent_state(self, client_order_id: str, **updates: Any) -> None:
        order_intent_repo.update_order_intent_state(self, client_order_id, **updates)

    def apply_order_execution(self, client_order_id: str, **kwargs: Any) -> bool:
        return order_intent_repo.apply_order_execution(self, client_order_id, **kwargs)

    def list_ambiguous_or_live_intents(
        self,
        *,
        account_key: Optional[str] = None,
        venue: Optional[str] = None,
        environment: Optional[str] = None,
        states: Sequence[str] = ORDER_RECONCILE_STATES,
    ) -> List[Dict[str, Any]]:
        return order_intent_repo.list_ambiguous_or_live_intents(
            self,
            account_key=account_key,
            venue=venue,
            environment=environment,
            states=states,
        )

    def find_order_executions(
        self,
        *,
        account_key: Any,
        venue: Any,
        environment: Any,
        order_ids: Sequence[Any] = (),
        client_order_ids: Sequence[Any] = (),
    ) -> List[Dict[str, Any]]:
        return order_intent_repo.find_order_executions(
            self,
            account_key=account_key,
            venue=venue,
            environment=environment,
            order_ids=order_ids,
            client_order_ids=client_order_ids,
        )

    def open_or_resolve_position(self, **kwargs: Any) -> str:
        return order_intent_repo.open_or_resolve_position(
            self,
            make_position_uid=self.make_position_uid,
            **kwargs,
        )

    def update_position_lifecycle(self, position_uid: str, **fields: Any) -> None:
        order_intent_repo.update_position_lifecycle(self, position_uid, **fields)

    def close_position_lifecycle(self, position_uid: str, **fields: Any) -> None:
        order_intent_repo.close_position_lifecycle(self, position_uid, **fields)

    def get_open_position(
        self,
        *,
        account_key: str,
        venue: str,
        environment: str,
        inst_id: str,
        pos_side: str,
    ) -> Optional[Dict[str, Any]]:
        return query_repo.get_open_position(
            self,
            account_key=account_key,
            venue=venue,
            environment=environment,
            inst_id=inst_id,
            pos_side=pos_side,
        )

    def query_closed_positions(
        self,
        *,
        account_key: Optional[str] = None,
        venue: Optional[str] = None,
        environment: Optional[str] = None,
        inst_id: Optional[str] = None,
        strategy_version_id: Optional[str] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        return query_repo.query_closed_positions(
            self,
            account_key=account_key,
            venue=venue,
            environment=environment,
            inst_id=inst_id,
            strategy_version_id=strategy_version_id,
            limit=limit,
        )

    def trace_by_cycle(
        self,
        cycle_id: str,
        *,
        include_snapshot: bool = True,
        include_news: bool = False,
        account: str | None = None,
    ) -> Optional[Dict[str, Any]]:
        return query_repo.trace_by_cycle(
            self,
            cycle_id,
            account=account,
            include_snapshot=include_snapshot,
            include_news=include_news,
        )

    def trace_by_position(self, position_uid: str, *, include_snapshot: bool = True, account: str | None = None) -> Optional[Dict[str, Any]]:
        return query_repo.trace_by_position(
            self,
            position_uid,
            account=account,
            include_snapshot=include_snapshot,
        )


_STORE_CACHE: Dict[Path, TraceStore] = {}
_STORE_CACHE_LOCK = threading.Lock()


def get_trace_store(db_path: Optional[str | Path] = None) -> TraceStore:
    """Return a cached TraceStore singleton per resolved DB path (avoids repeated DDL locks)."""
    resolved = (Path(db_path) if db_path is not None else default_trace_db_path()).resolve()
    with _STORE_CACHE_LOCK:
        store = _STORE_CACHE.get(resolved)
        if store is None or not resolved.exists():
            store = TraceStore(db_path=resolved)
            _STORE_CACHE[resolved] = store
        return store


__all__ = [
    "ORDER_RECONCILE_STATES",
    "TraceStore",
    "default_trace_db_path",
    "get_trace_store",
]
