"""Schema definitions, JSON/compression helpers, and SQLite initialization for `astra_backend.trace`."""
from __future__ import annotations

import gzip
import hashlib
import json
from pathlib import Path
from typing import Any

from astra_backend.config import env_str

ROOT = Path(__file__).resolve().parents[2]


def default_trace_db_path() -> Path:
    explicit = env_str("ASTRA_TRACE_DB", "").strip()
    if explicit:
        return Path(explicit)
    data_dir = env_str("ASTRA_DATA_DIR", "").strip()
    if data_dir:
        return Path(data_dir) / "astra_trace.db"
    from astra_backend.trading_settings import config_path

    return config_path(ROOT).with_name("astra_trace.db")


def json_dumps(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def json_loads(raw: Any) -> Any:
    if raw in (None, ""):
        return None
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def compress_snapshot(snapshot: Any) -> tuple[str, bytes]:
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


def decompress_snapshot(blob: Any) -> Any:
    if not blob:
        return None
    raw = gzip.decompress(bytes(blob)).decode("utf-8")
    try:
        return json.loads(raw)
    except ValueError:
        return raw


DDL = """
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
    injected_lesson_ids_json TEXT,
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
    intent_kind TEXT NOT NULL DEFAULT 'entry',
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
    updated_ms INTEGER NOT NULL,
    filled_ms INTEGER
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

ORDER_INTENT_UPDATABLE = frozenset({
    "intent_kind", "venue_order_id", "planned_px", "fill_px", "slippage_bps",
    "requested_sz", "filled_sz", "fee_usdt", "state",
    "protection_state", "protection_algo_ids_json", "updated_ms", "filled_ms",
})
UNCERTAIN_ORDER_STATES = ("ambiguous", "unresolved", "submit_ambiguous", "submit_unverified", "order_unresolved")
ORDER_TERMINAL_STATES = frozenset({"filled", "canceled", "rejected"})
ORDER_RECONCILE_STATES = (
    "reserving", "submitting", "submitted", "ambiguous", "accepted", "live", "partially_filled", "unresolved",
)

POSITION_UPDATABLE = frozenset({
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

CYCLE_COLS = (
    "cycle_id, account_key, venue, environment, strategy_version_id, strategy_schema, "
    "trigger_type, as_of_ms, snapshot_hash, snapshot_blob, model_call_id, "
    "prompt_fingerprint, plan_json, macro_assessment, status, error, latency_ms, "
    "tokens_in, tokens_out, tokens_cached, injected_lesson_ids_json, created_ms"
)
ITEM_COLS = (
    "intent_id, cycle_id, item_kind, inst_id, action, rank, setup_type, regime_label, "
    "confidence, calibrated_confidence, execution_style, risk_weight_r, "
    "planned_entry_px, planned_sl_px, planned_tp_px, net_rr_after_cost, "
    "edge_cost_multiple, thesis_card_json, evidence_refs_json, conflict_analysis_json, "
    "status, reject_stage, reject_code, reject_detail, created_ms"
)
INTENT_COLS = (
    "client_order_id, intent_id, cycle_id, account_key, venue, environment, "
    "strategy_version_id, inst_id, side, pos_side, order_type, intent_kind, venue_order_id, "
    "planned_px, fill_px, slippage_bps, requested_sz, filled_sz, fee_usdt, "
    "state, protection_state, protection_algo_ids_json, created_ms, updated_ms, filled_ms"
)
POSITION_COLS = (
    "position_uid, account_key, venue, environment, inst_id, pos_side, "
    "open_cycle_id, open_intent_id, open_client_order_id, strategy_version_id, "
    "strategy_mode, exit_policy, entry_setup_type, entry_regime, "
    "entry_snapshot_hash, thesis_card_json, open_ts_ms, open_px, initial_sz, "
    "initial_sl_px, current_sl_px, tp1_px, current_tp_px, hwm, lwm, "
    "scale_in_count, scale_out_phase, close_ts_ms, close_px, close_cause, "
    "close_cycle_id, close_reason, gross_pnl, open_fee, close_fee, "
    "funding_fee, net_pnl, mfe_r, mae_r, give_back_r, exit_efficiency_pct, "
    "entry_slippage_bps, exit_slippage_bps, state"
)

_STATIC_MIGRATIONS = (
    # Trace v3: NULL on all pre-trial and ordinary orders. Preserve exact risk units.
    ("order_intents", "trial_unit_usdt", "ALTER TABLE order_intents ADD COLUMN trial_unit_usdt TEXT"),
    (
        "decision_cycles",
        "injected_lesson_ids_json",
        "ALTER TABLE decision_cycles ADD COLUMN injected_lesson_ids_json TEXT",
    ),
    (
        "order_intents",
        "intent_kind",
        "ALTER TABLE order_intents ADD COLUMN intent_kind TEXT NOT NULL DEFAULT 'entry'",
    ),
    (
        "order_intents",
        "filled_ms",
        "ALTER TABLE order_intents ADD COLUMN filled_ms INTEGER",
    ),
)

_PRAGMA_TABLE_INFO = {
    "decision_cycles": "PRAGMA table_info(decision_cycles)",
    "order_intents": "PRAGMA table_info(order_intents)",
}


def apply_schema_migrations(conn: Any) -> None:
    """Idempotently add backward-compatible TraceStore 2.0 columns to legacy SQLite DBs."""
    cols_cache: dict[str, set[str]] = {}
    for table, col_name, alter_sql in _STATIC_MIGRATIONS:
        if table not in cols_cache:
            pragma_sql = _PRAGMA_TABLE_INFO[table]
            cols_cache[table] = {str(r[1]) for r in conn.execute(pragma_sql).fetchall()}
        if col_name not in cols_cache[table]:
            conn.execute(alter_sql)
            cols_cache[table].add(col_name)
