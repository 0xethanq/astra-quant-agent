"""Unified end-to-end attribution store (`data/astra_trace.db`).

Correlates every live/shadow/replay trading event via explicit primary keys:
`cycle_id -> intent_id -> client_order_id -> position_uid`.
All rows are scoped by `(account_key, venue, environment)` and protected via
SQLite WAL mode + short-lived connections + process-local threading locks.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

ROOT = Path(__file__).resolve().parents[1]

_INIT_GUARD = threading.Lock()


def default_trace_db_path() -> Path:
    explicit = str(os.environ.get("ASTRA_TRACE_DB") or "").strip()
    if explicit:
        return Path(explicit)
    data_dir = str(os.environ.get("ASTRA_DATA_DIR") or "").strip()
    if data_dir:
        return Path(data_dir) / "astra_trace.db"
    from astra_backend.trading_settings import config_path

    return config_path(ROOT).with_name("astra_trace.db")


def _json_dumps(value: Any) -> Optional[str]:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _json_loads(raw: Any) -> Any:
    if raw in (None, ""):
        return None
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _compress_snapshot(snapshot: Any) -> tuple[str, bytes]:
    if snapshot is None:
        raw_bytes = b"{}"
    elif isinstance(snapshot, (bytes, bytearray)):
        raw_bytes = bytes(snapshot)
    elif isinstance(snapshot, str):
        raw_bytes = snapshot.encode("utf-8")
    else:
        raw_bytes = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    digest = hashlib.sha256(raw_bytes).hexdigest()[:24]
    return digest, gzip.compress(raw_bytes, compresslevel=6)


def _decompress_snapshot(blob: Any) -> Any:
    if not blob:
        return None
    raw = gzip.decompress(bytes(blob)).decode("utf-8")
    try:
        return json.loads(raw)
    except ValueError:
        return raw


_DDL = """
CREATE TABLE IF NOT EXISTS decision_cycles (
    cycle_id TEXT PRIMARY KEY,
    account_key TEXT NOT NULL,
    venue TEXT NOT NULL,
    environment TEXT NOT NULL,
    strategy_version_id TEXT,
    strategy_schema TEXT,
    trigger_type TEXT NOT NULL,
    as_of_ms INTEGER NOT NULL,
    snapshot_hash TEXT NOT NULL,
    snapshot_blob BLOB,
    model_call_id INTEGER,
    prompt_fingerprint TEXT,
    plan_json TEXT,
    macro_assessment TEXT,
    status TEXT NOT NULL,
    error TEXT,
    latency_ms INTEGER,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    tokens_cached INTEGER NOT NULL DEFAULT 0,
    created_ms INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_decision_cycles_scope_ts
    ON decision_cycles(account_key, venue, environment, created_ms DESC);
CREATE INDEX IF NOT EXISTS idx_decision_cycles_version
    ON decision_cycles(strategy_version_id, created_ms DESC);

CREATE TABLE IF NOT EXISTS decision_items (
    intent_id TEXT PRIMARY KEY,
    cycle_id TEXT NOT NULL,
    item_kind TEXT NOT NULL,
    inst_id TEXT NOT NULL,
    action TEXT NOT NULL,
    rank INTEGER,
    setup_type TEXT,
    regime_label TEXT,
    confidence REAL,
    calibrated_confidence REAL,
    execution_style TEXT,
    risk_weight_r REAL,
    planned_entry_px REAL,
    planned_sl_px REAL,
    planned_tp_px REAL,
    net_rr_after_cost REAL,
    edge_cost_multiple REAL,
    thesis_card_json TEXT,
    evidence_refs_json TEXT,
    conflict_analysis_json TEXT,
    status TEXT NOT NULL,
    reject_stage TEXT,
    reject_code TEXT,
    reject_detail TEXT,
    created_ms INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_decision_items_cycle
    ON decision_items(cycle_id, rank);
CREATE INDEX IF NOT EXISTS idx_decision_items_inst
    ON decision_items(inst_id, created_ms DESC);

CREATE TABLE IF NOT EXISTS order_intents (
    client_order_id TEXT PRIMARY KEY,
    intent_id TEXT NOT NULL,
    cycle_id TEXT NOT NULL,
    account_key TEXT NOT NULL,
    venue TEXT NOT NULL,
    environment TEXT NOT NULL,
    strategy_version_id TEXT,
    inst_id TEXT NOT NULL,
    side TEXT NOT NULL,
    pos_side TEXT,
    order_type TEXT NOT NULL,
    venue_order_id TEXT,
    planned_px REAL,
    fill_px REAL,
    slippage_bps REAL,
    requested_sz REAL,
    filled_sz REAL NOT NULL DEFAULT 0,
    fee_usdt REAL NOT NULL DEFAULT 0,
    state TEXT NOT NULL,
    protection_state TEXT NOT NULL,
    protection_algo_ids_json TEXT,
    created_ms INTEGER NOT NULL,
    updated_ms INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_order_intents_scope_state
    ON order_intents(account_key, venue, environment, state, updated_ms DESC);
CREATE INDEX IF NOT EXISTS idx_order_intents_scope_venue_order
    ON order_intents(account_key, venue, environment, venue_order_id);
CREATE INDEX IF NOT EXISTS idx_order_intents_cycle
    ON order_intents(cycle_id, inst_id);

CREATE TABLE IF NOT EXISTS position_lifecycle (
    position_uid TEXT PRIMARY KEY,
    account_key TEXT NOT NULL,
    venue TEXT NOT NULL,
    environment TEXT NOT NULL,
    inst_id TEXT NOT NULL,
    pos_side TEXT NOT NULL,
    open_cycle_id TEXT,
    open_intent_id TEXT,
    open_client_order_id TEXT,
    strategy_version_id TEXT,
    strategy_mode TEXT,
    exit_policy TEXT,
    entry_setup_type TEXT,
    entry_regime TEXT,
    entry_snapshot_hash TEXT,
    thesis_card_json TEXT,
    open_ts_ms INTEGER NOT NULL,
    open_px REAL NOT NULL,
    initial_sz REAL NOT NULL,
    initial_sl_px REAL,
    current_sl_px REAL,
    tp1_px REAL,
    current_tp_px REAL,
    hwm REAL,
    lwm REAL,
    scale_in_count INTEGER NOT NULL DEFAULT 0,
    scale_out_phase INTEGER NOT NULL DEFAULT 0,
    close_ts_ms INTEGER,
    close_px REAL,
    close_cause TEXT,
    close_cycle_id TEXT,
    close_reason TEXT,
    gross_pnl REAL,
    open_fee REAL,
    close_fee REAL,
    funding_fee REAL,
    net_pnl REAL,
    mfe_r REAL,
    mae_r REAL,
    give_back_r REAL,
    exit_efficiency_pct REAL,
    entry_slippage_bps REAL,
    exit_slippage_bps REAL,
    state TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_position_lifecycle_open
    ON position_lifecycle(account_key, venue, environment, inst_id, pos_side, state);
CREATE INDEX IF NOT EXISTS idx_position_lifecycle_version
    ON position_lifecycle(strategy_version_id, state, close_ts_ms DESC);
"""


_ORDER_INTENT_UPDATABLE = frozenset({
    "venue_order_id", "planned_px", "fill_px", "slippage_bps",
    "requested_sz", "filled_sz", "fee_usdt", "state",
    "protection_state", "protection_algo_ids_json", "updated_ms",
})
_ORDER_TERMINAL_STATES = frozenset({"filled", "canceled", "rejected"})
ORDER_RECONCILE_STATES = (
    "reserving", "submitting", "ambiguous", "accepted", "live", "partially_filled", "unresolved",
)

_POSITION_UPDATABLE = frozenset({
    "open_cycle_id", "open_intent_id", "open_client_order_id",
    "strategy_version_id", "strategy_mode", "exit_policy",
    "entry_setup_type", "entry_regime", "entry_snapshot_hash", "thesis_card_json",
    "initial_sl_px", "current_sl_px", "tp1_px", "current_tp_px",
    "hwm", "lwm", "scale_in_count", "scale_out_phase",
    "close_ts_ms", "close_px", "close_cause", "close_cycle_id", "close_reason",
    "gross_pnl", "open_fee", "close_fee", "funding_fee", "net_pnl",
    "mfe_r", "mae_r", "give_back_r", "exit_efficiency_pct",
    "entry_slippage_bps", "exit_slippage_bps", "state",
})


class TraceStore:
    """Thread-safe SQLite WAL store for AstraQuant decision-to-PnL attribution."""

    def __init__(self, db_path: Optional[str | Path] = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else default_trace_db_path()
        self._lock = threading.Lock()
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _ensure_schema(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(_DDL)
                conn.commit()
            finally:
                conn.close()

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

    # ---- decision_cycles ----

    def record_cycle(
        self,
        *,
        cycle_id: Optional[str] = None,
        account_key: str,
        venue: str,
        environment: str,
        trigger_type: str,
        as_of_ms: int,
        snapshot: Any = None,
        snapshot_hash: Optional[str] = None,
        strategy_version_id: Optional[str] = None,
        strategy_schema: Optional[str] = None,
        model_call_id: Optional[int] = None,
        prompt_fingerprint: Optional[str] = None,
        plan: Any = None,
        macro_assessment: Optional[str] = None,
        status: str = "completed",
        error: Optional[str] = None,
        latency_ms: Optional[int] = None,
        tokens_in: int = 0,
        tokens_out: int = 0,
        tokens_cached: int = 0,
        created_ms: Optional[int] = None,
    ) -> str:
        cid = cycle_id or self.make_cycle_id(account_key, as_of_ms)
        computed_hash, blob = _compress_snapshot(snapshot)
        snap_hash = snapshot_hash or computed_hash
        plan_text = plan if isinstance(plan, str) else _json_dumps(plan)
        now_ms = int(created_ms or time.time() * 1000)

        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """INSERT OR REPLACE INTO decision_cycles (
                        cycle_id, account_key, venue, environment, strategy_version_id,
                        strategy_schema, trigger_type, as_of_ms, snapshot_hash, snapshot_blob,
                        model_call_id, prompt_fingerprint, plan_json, macro_assessment,
                        status, error, latency_ms, tokens_in, tokens_out, tokens_cached, created_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        cid, str(account_key), str(venue), str(environment),
                        strategy_version_id, strategy_schema, str(trigger_type), int(as_of_ms),
                        snap_hash, blob if snapshot is not None else None,
                        model_call_id, prompt_fingerprint, plan_text, macro_assessment,
                        str(status), error, latency_ms, int(tokens_in or 0),
                        int(tokens_out or 0), int(tokens_cached or 0), now_ms,
                    ),
                )
                conn.commit()
            finally:
                conn.close()
        return cid

    def get_cycle(
        self,
        cycle_id: str,
        *,
        include_snapshot: bool = True,
        include_news: bool = False,
    ) -> Optional[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM decision_cycles WHERE cycle_id = ?",
                    (cycle_id,),
                ).fetchone()
            finally:
                conn.close()
        if row is None:
            return None
        out = dict(row)
        blob = out.pop("snapshot_blob", None)
        if (include_snapshot or include_news) and blob:
            snap = _decompress_snapshot(blob)
            if include_snapshot:
                out["snapshot"] = snap
            if include_news:
                raw_news = ((snap or {}).get("context") or {}).get("news_events") or []
                out["news_events"] = [
                    {
                        "event_id": ev.get("event_id"),
                        "revision": ev.get("revision"),
                        "evidence_ref": ev.get("evidence_ref"),
                        "topic": ev.get("topic"),
                        "reason": ev.get("reason"),
                        "assets": ev.get("assets") or [],
                        "updated_at_ms": ev.get("updated_at_ms"),
                        "source_count_at_revision": ev.get("source_count_at_revision"),
                        "headline": ((ev.get("evidence") or [{}])[0] or {}).get("text", ""),
                    }
                    for ev in raw_news
                    if isinstance(ev, dict)
                ]
        out["plan"] = _json_loads(out.get("plan_json"))
        return out

    def list_cycles(
        self,
        *,
        account_key: Optional[str] = None,
        venue: Optional[str] = None,
        environment: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        clauses = []
        params: List[Any] = []
        if account_key is not None:
            clauses.append("account_key = ?")
            params.append(str(account_key))
        if venue is not None:
            clauses.append("venue = ?")
            params.append(str(venue))
        if environment is not None:
            clauses.append("environment = ?")
            params.append(str(environment))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(500, int(limit))))
        sql = (
            "SELECT cycle_id, account_key, venue, environment, strategy_version_id, "
            "strategy_schema, trigger_type, as_of_ms, snapshot_hash, model_call_id, "
            "prompt_fingerprint, macro_assessment, status, error, latency_ms, "
            "tokens_in, tokens_out, tokens_cached, created_ms "
            f"FROM decision_cycles {where} ORDER BY created_ms DESC LIMIT ?"
        )
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(sql, params).fetchall()
            finally:
                conn.close()
        return [dict(r) for r in rows]

    # ---- decision_items ----

    def upsert_decision_items(self, cycle_id: str, items: Sequence[Dict[str, Any]]) -> List[str]:
        now_ms = int(time.time() * 1000)
        ids: List[str] = []
        with self._lock:
            conn = self._connect()
            try:
                for item in items:
                    kind = str(item.get("item_kind") or "entry")
                    inst = str(item.get("inst_id") or item.get("instId") or "")
                    act = str(item.get("action") or "WAIT")
                    iid = str(item.get("intent_id") or self.make_intent_id(cycle_id, inst, kind, act))
                    ids.append(iid)
                    conn.execute(
                        """INSERT OR REPLACE INTO decision_items (
                            intent_id, cycle_id, item_kind, inst_id, action, rank,
                            setup_type, regime_label, confidence, calibrated_confidence,
                            execution_style, risk_weight_r, planned_entry_px, planned_sl_px,
                            planned_tp_px, net_rr_after_cost, edge_cost_multiple,
                            thesis_card_json, evidence_refs_json, conflict_analysis_json,
                            status, reject_stage, reject_code, reject_detail, created_ms
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            iid, cycle_id, kind, inst, act, item.get("rank"),
                            item.get("setup_type"), item.get("regime_label"),
                            item.get("confidence"), item.get("calibrated_confidence"),
                            item.get("execution_style"), item.get("risk_weight_r"),
                            item.get("planned_entry_px"), item.get("planned_sl_px"),
                            item.get("planned_tp_px"), item.get("net_rr_after_cost"),
                            item.get("edge_cost_multiple"),
                            _json_dumps(item.get("thesis_card")),
                            _json_dumps(item.get("evidence_refs")),
                            _json_dumps(item.get("conflict_analysis")),
                            str(item.get("status") or "selected"),
                            item.get("reject_stage"), item.get("reject_code"), item.get("reject_detail"),
                            int(item.get("created_ms") or now_ms),
                        ),
                    )
                conn.commit()
            finally:
                conn.close()
        return ids

    def update_decision_item_status(
        self,
        intent_id: str,
        status: str,
        *,
        reject_stage: Optional[str] = None,
        reject_code: Optional[str] = None,
        reject_detail: Optional[str] = None,
    ) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """UPDATE decision_items
                       SET status = ?,
                           reject_stage = COALESCE(?, reject_stage),
                           reject_code = COALESCE(?, reject_code),
                           reject_detail = COALESCE(?, reject_detail)
                       WHERE intent_id = ?""",
                    (str(status), reject_stage, reject_code, reject_detail, str(intent_id)),
                )
                conn.commit()
            finally:
                conn.close()

    # ---- order_intents ----

    def upsert_order_intent(
        self,
        *,
        client_order_id: str,
        intent_id: str,
        cycle_id: str,
        account_key: str,
        venue: str,
        environment: str,
        inst_id: str,
        side: str,
        order_type: str,
        state: str = "reserving",
        protection_state: str = "pending_fill",
        strategy_version_id: Optional[str] = None,
        pos_side: Optional[str] = None,
        venue_order_id: Optional[str] = None,
        planned_px: Optional[float] = None,
        fill_px: Optional[float] = None,
        slippage_bps: Optional[float] = None,
        requested_sz: Optional[float] = None,
        filled_sz: float = 0.0,
        fee_usdt: float = 0.0,
        protection_algo_ids: Any = None,
        created_ms: Optional[int] = None,
    ) -> str:
        now_ms = int(time.time() * 1000)
        algo_json = protection_algo_ids if isinstance(protection_algo_ids, str) else _json_dumps(protection_algo_ids)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """INSERT OR REPLACE INTO order_intents (
                        client_order_id, intent_id, cycle_id, account_key, venue, environment,
                        strategy_version_id, inst_id, side, pos_side, order_type, venue_order_id,
                        planned_px, fill_px, slippage_bps, requested_sz, filled_sz, fee_usdt,
                        state, protection_state, protection_algo_ids_json, created_ms, updated_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        str(client_order_id), str(intent_id), str(cycle_id),
                        str(account_key), str(venue), str(environment), strategy_version_id,
                        str(inst_id), str(side), pos_side, str(order_type), venue_order_id,
                        planned_px, fill_px, slippage_bps, requested_sz,
                        float(filled_sz or 0.0), float(fee_usdt or 0.0),
                        str(state), str(protection_state), algo_json,
                        int(created_ms or now_ms), now_ms,
                    ),
                )
                conn.commit()
            finally:
                conn.close()
        return str(client_order_id)

    def update_order_intent_state(self, client_order_id: str, **updates: Any) -> None:
        if "protection_algo_ids" in updates:
            updates["protection_algo_ids_json"] = _json_dumps(updates.pop("protection_algo_ids"))
        updates.setdefault("updated_ms", int(time.time() * 1000))
        filtered = {k: v for k, v in updates.items() if k in _ORDER_INTENT_UPDATABLE}
        if not filtered:
            return
        assign = ", ".join(f"{k} = ?" for k in filtered)
        params = list(filtered.values()) + [str(client_order_id)]
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(f"UPDATE order_intents SET {assign} WHERE client_order_id = ?", params)
                conn.commit()
            finally:
                conn.close()

    def apply_order_execution(self, client_order_id: str, *, state: str,
                              venue_order_id: Optional[str] = None, filled_sz: Optional[float] = None,
                              fill_px: Optional[float] = None, fee_usdt: Optional[float] = None,
                              protection_state: Optional[str] = None, checked_ms: Optional[int] = None) -> bool:
        """Merge an exchange snapshot without undoing a terminal state or prior fills."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM order_intents WHERE client_order_id=?", (client_order_id,),
                ).fetchone()
                if row is None or (row["venue_order_id"] and venue_order_id and row["venue_order_id"] != venue_order_id):
                    return False
                if row["state"] in _ORDER_TERMINAL_STATES and state != row["state"]:
                    return False
                previous_qty = row["filled_sz"]
                if state in ("live", "accepted") and previous_qty > 0:
                    state = "partially_filled"
                updates: Dict[str, Any] = {"state": state}
                if venue_order_id:
                    updates["venue_order_id"] = venue_order_id
                if protection_state is not None:
                    updates["protection_state"] = protection_state
                if filled_sz is not None and filled_sz >= previous_qty:
                    updates["filled_sz"] = filled_sz
                    if fill_px is not None:
                        updates["fill_px"] = fill_px
                        if row["planned_px"] and row["side"] in ("buy", "sell"):
                            direction = 1 if row["side"] == "buy" else -1
                            updates["slippage_bps"] = (fill_px / row["planned_px"] - 1) * 10_000 * direction
                    elif filled_sz > previous_qty:
                        updates.update(fill_px=None, slippage_bps=None)
                    if fee_usdt is not None:
                        updates["fee_usdt"] = fee_usdt
                changes = {key: value for key, value in updates.items() if row[key] != value}
                if changes or checked_ms is not None:
                    changes["updated_ms"] = max(row["updated_ms"], checked_ms or int(time.time() * 1000))
                    assignments = ", ".join(f"{key}=?" for key in changes)
                    conn.execute(
                        f"UPDATE order_intents SET {assignments} WHERE client_order_id=?",
                        [*changes.values(), client_order_id],
                    )
                conn.commit()
                return True
            finally:
                conn.close()

    def list_ambiguous_or_live_intents(
        self,
        *,
        account_key: Optional[str] = None,
        venue: Optional[str] = None,
        environment: Optional[str] = None,
        states: Sequence[str] = ORDER_RECONCILE_STATES,
    ) -> List[Dict[str, Any]]:
        if not states:
            return []
        placeholders = ", ".join("?" for _ in states)
        clauses = [f"state IN ({placeholders})"]
        params: List[Any] = [str(s) for s in states]
        if account_key is not None:
            clauses.append("account_key = ?")
            params.append(str(account_key))
        if venue is not None:
            clauses.append("venue = ?")
            params.append(str(venue))
        if environment is not None:
            clauses.append("environment = ?")
            params.append(str(environment))
        sql = f"SELECT * FROM order_intents WHERE {' AND '.join(clauses)} ORDER BY created_ms ASC"
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(sql, params).fetchall()
            finally:
                conn.close()
        out = []
        for r in rows:
            d = dict(r)
            d["protection_algo_ids"] = _json_loads(d.get("protection_algo_ids_json"))
            out.append(d)
        return out

    def find_order_executions(self, *, account_key, venue, environment, order_ids=(), client_order_ids=()):
        """Return order traces for the supplied venue or client IDs within one account."""
        result = {}
        with self._lock:
            conn = self._connect()
            try:
                for column, values in (("venue_order_id", order_ids), ("client_order_id", client_order_ids)):
                    ids = sorted(set(values))
                    for offset in range(0, len(ids), 300):
                        batch = ids[offset:offset + 300]
                        placeholders = ", ".join("?" for _ in batch)
                        rows = conn.execute(
                            "SELECT * FROM order_intents WHERE account_key=? AND venue=? AND environment=? "
                            f"AND {column} IN ({placeholders})",
                            (account_key, venue, environment, *batch),
                        )
                        for row in rows:
                            result[row["client_order_id"]] = dict(row)
            finally:
                conn.close()
        return sorted(result.values(), key=lambda row: row["updated_ms"], reverse=True)

    # ---- position_lifecycle ----

    def open_or_resolve_position(
        self,
        *,
        account_key: str,
        venue: str,
        environment: str,
        inst_id: str,
        pos_side: str,
        open_ts_ms: int,
        open_px: float,
        initial_sz: float,
        position_uid: Optional[str] = None,
        **meta: Any,
    ) -> str:
        side_norm = str(pos_side or "").strip().lower()
        thesis = meta.pop("thesis_card", None)
        if thesis is not None and "thesis_card_json" not in meta:
            meta["thesis_card_json"] = _json_dumps(thesis)
        with self._lock:
            conn = self._connect()
            try:
                existing = conn.execute(
                    """SELECT position_uid FROM position_lifecycle
                       WHERE account_key = ? AND venue = ? AND environment = ?
                         AND inst_id = ? AND pos_side = ? AND state = 'open'
                       ORDER BY open_ts_ms DESC LIMIT 1""",
                    (str(account_key), str(venue), str(environment), str(inst_id), side_norm),
                ).fetchone()
                if existing is not None:
                    uid = str(existing["position_uid"])
                    filtered = {k: v for k, v in meta.items() if k in _POSITION_UPDATABLE and v is not None}
                    if filtered:
                        assign = ", ".join(f"{k} = COALESCE(?, {k})" for k in filtered)
                        conn.execute(
                            f"UPDATE position_lifecycle SET {assign} WHERE position_uid = ?",
                            list(filtered.values()) + [uid],
                        )
                        conn.commit()
                    return uid

                uid = str(position_uid or self.make_position_uid())
                filtered = {k: v for k, v in meta.items() if k in _POSITION_UPDATABLE}
                cols = [
                    "position_uid", "account_key", "venue", "environment", "inst_id",
                    "pos_side", "open_ts_ms", "open_px", "initial_sz", "state",
                ] + list(filtered.keys())
                vals = [
                    uid, str(account_key), str(venue), str(environment), str(inst_id),
                    side_norm, int(open_ts_ms), float(open_px), float(initial_sz), "open",
                ] + list(filtered.values())
                marks = ", ".join("?" for _ in cols)
                conn.execute(
                    f"INSERT INTO position_lifecycle ({', '.join(cols)}) VALUES ({marks})",
                    vals,
                )
                conn.commit()
                return uid
            finally:
                conn.close()

    def update_position_lifecycle(self, position_uid: str, **fields: Any) -> None:
        if "thesis_card" in fields:
            fields["thesis_card_json"] = _json_dumps(fields.pop("thesis_card"))
        filtered = {k: v for k, v in fields.items() if k in _POSITION_UPDATABLE}
        if not filtered:
            return
        assign = ", ".join(f"{k} = ?" for k in filtered)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    f"UPDATE position_lifecycle SET {assign} WHERE position_uid = ?",
                    list(filtered.values()) + [str(position_uid)],
                )
                conn.commit()
            finally:
                conn.close()

    def close_position_lifecycle(self, position_uid: str, **fields: Any) -> None:
        fields["state"] = "closed"
        fields.setdefault("close_ts_ms", int(time.time() * 1000))
        self.update_position_lifecycle(position_uid, **fields)

    def get_open_position(
        self,
        *,
        account_key: str,
        venue: str,
        environment: str,
        inst_id: str,
        pos_side: str,
    ) -> Optional[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    """SELECT * FROM position_lifecycle
                       WHERE account_key = ? AND venue = ? AND environment = ?
                         AND inst_id = ? AND pos_side = ? AND state = 'open'
                       ORDER BY open_ts_ms DESC LIMIT 1""",
                    (str(account_key), str(venue), str(environment), str(inst_id), str(pos_side).lower()),
                ).fetchone()
            finally:
                conn.close()
        if row is None:
            return None
        out = dict(row)
        out["thesis_card"] = _json_loads(out.get("thesis_card_json"))
        return out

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
        clauses = ["state = 'closed'"]
        params: List[Any] = []
        for col, val in (
            ("account_key", account_key),
            ("venue", venue),
            ("environment", environment),
            ("inst_id", inst_id),
            ("strategy_version_id", strategy_version_id),
        ):
            if val is not None:
                clauses.append(f"{col} = ?")
                params.append(str(val))
        params.append(max(1, min(2000, int(limit))))
        sql = (
            f"SELECT * FROM position_lifecycle WHERE {' AND '.join(clauses)} "
            "ORDER BY close_ts_ms DESC LIMIT ?"
        )
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(sql, params).fetchall()
            finally:
                conn.close()
        out = []
        for r in rows:
            d = dict(r)
            d["thesis_card"] = _json_loads(d.get("thesis_card_json"))
            out.append(d)
        return out

    def trace_by_cycle(
        self,
        cycle_id: str,
        *,
        include_snapshot: bool = True,
        include_news: bool = False,
    ) -> Optional[Dict[str, Any]]:
        cycle = self.get_cycle(cycle_id, include_snapshot=include_snapshot, include_news=include_news)
        if cycle is None:
            return None
        with self._lock:
            conn = self._connect()
            try:
                items = [dict(r) for r in conn.execute(
                    "SELECT * FROM decision_items WHERE cycle_id = ? ORDER BY COALESCE(rank, 9999), created_ms",
                    (cycle_id,),
                ).fetchall()]
                orders = [dict(r) for r in conn.execute(
                    "SELECT * FROM order_intents WHERE cycle_id = ? ORDER BY created_ms",
                    (cycle_id,),
                ).fetchall()]
                positions = [dict(r) for r in conn.execute(
                    "SELECT * FROM position_lifecycle WHERE open_cycle_id = ? OR close_cycle_id = ?",
                    (cycle_id, cycle_id),
                ).fetchall()]
            finally:
                conn.close()
        for it in items:
            it["thesis_card"] = _json_loads(it.get("thesis_card_json"))
            it["evidence_refs"] = _json_loads(it.get("evidence_refs_json"))
            it["conflict_analysis"] = _json_loads(it.get("conflict_analysis_json"))
        for od in orders:
            od["protection_algo_ids"] = _json_loads(od.get("protection_algo_ids_json"))
        for ps in positions:
            ps["thesis_card"] = _json_loads(ps.get("thesis_card_json"))
        return {"cycle": cycle, "items": items, "orders": orders, "positions": positions}

    def trace_by_position(self, position_uid: str, *, include_snapshot: bool = True) -> Optional[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                pos_row = conn.execute(
                    "SELECT * FROM position_lifecycle WHERE position_uid = ?",
                    (position_uid,),
                ).fetchone()
                if pos_row is None:
                    return None
                pos = dict(pos_row)
                pos["thesis_card"] = _json_loads(pos.get("thesis_card_json"))
                orders: List[Dict[str, Any]] = []
                if pos.get("open_client_order_id"):
                    orders = [dict(r) for r in conn.execute(
                        "SELECT * FROM order_intents WHERE client_order_id = ? OR intent_id = ?",
                        (pos["open_client_order_id"], pos.get("open_intent_id") or ""),
                    ).fetchall()]
                elif pos.get("open_intent_id"):
                    orders = [dict(r) for r in conn.execute(
                        "SELECT * FROM order_intents WHERE intent_id = ?",
                        (pos["open_intent_id"],),
                    ).fetchall()]
                item_row = None
                if pos.get("open_intent_id"):
                    r = conn.execute(
                        "SELECT * FROM decision_items WHERE intent_id = ?",
                        (pos["open_intent_id"],),
                    ).fetchone()
                    if r is not None:
                        item_row = dict(r)
                        item_row["thesis_card"] = _json_loads(item_row.get("thesis_card_json"))
                        item_row["evidence_refs"] = _json_loads(item_row.get("evidence_refs_json"))
                        item_row["conflict_analysis"] = _json_loads(item_row.get("conflict_analysis_json"))
            finally:
                conn.close()
        for od in orders:
            od["protection_algo_ids"] = _json_loads(od.get("protection_algo_ids_json"))
        open_cycle = self.get_cycle(pos["open_cycle_id"], include_snapshot=include_snapshot) if pos.get("open_cycle_id") else None
        close_cycle = self.get_cycle(pos["close_cycle_id"], include_snapshot=include_snapshot) if pos.get("close_cycle_id") else None
        return {
            "position": pos,
            "open_item": item_row,
            "orders": orders,
            "open_cycle": open_cycle,
            "close_cycle": close_cycle,
        }


def get_trace_store(db_path: Optional[str | Path] = None) -> TraceStore:
    """Return a TraceStore bound to `db_path` or current environment's trace DB path."""
    return TraceStore(db_path=db_path)
