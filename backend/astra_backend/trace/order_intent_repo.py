"""Order-intent state machine and position-lifecycle write operations."""
from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional, Sequence

from astra_backend.sqlite_kit import sql_placeholders, write_transaction
from astra_backend.trace.schema import (
    INTENT_COLS,
    ORDER_INTENT_UPDATABLE,
    ORDER_RECONCILE_STATES,
    ORDER_TERMINAL_STATES,
    POSITION_UPDATABLE,
    json_dumps,
    json_loads,
)


def upsert_order_intent(
    store: Any,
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
    algo_json = protection_algo_ids if isinstance(protection_algo_ids, str) else json_dumps(protection_algo_ids)
    with store._lock:
        with store._open() as conn:
            with write_transaction(conn):
                conn.execute(
                    """INSERT INTO order_intents (
                        client_order_id, intent_id, cycle_id, account_key, venue, environment,
                        strategy_version_id, inst_id, side, pos_side, order_type, venue_order_id,
                        planned_px, fill_px, slippage_bps, requested_sz, filled_sz, fee_usdt,
                        state, protection_state, protection_algo_ids_json, created_ms, updated_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(client_order_id) DO UPDATE SET
                        intent_id = COALESCE(NULLIF(excluded.intent_id, ''), order_intents.intent_id),
                        cycle_id = COALESCE(NULLIF(excluded.cycle_id, ''), order_intents.cycle_id),
                        strategy_version_id = COALESCE(excluded.strategy_version_id, order_intents.strategy_version_id),
                        pos_side = COALESCE(excluded.pos_side, order_intents.pos_side),
                        venue_order_id = COALESCE(order_intents.venue_order_id, excluded.venue_order_id),
                        planned_px = COALESCE(excluded.planned_px, order_intents.planned_px),
                        fill_px = COALESCE(order_intents.fill_px, excluded.fill_px),
                        slippage_bps = COALESCE(order_intents.slippage_bps, excluded.slippage_bps),
                        requested_sz = COALESCE(excluded.requested_sz, order_intents.requested_sz),
                        filled_sz = MAX(order_intents.filled_sz, excluded.filled_sz),
                        fee_usdt = MAX(order_intents.fee_usdt, excluded.fee_usdt),
                        state = CASE
                            WHEN order_intents.state IN ('filled', 'partially_filled', 'canceled', 'rejected')
                                 AND excluded.state IN ('reserving', 'submitting')
                            THEN order_intents.state
                            ELSE excluded.state
                        END,
                        protection_state = CASE
                            WHEN order_intents.protection_state IN ('verified', 'safety_closed')
                                 AND excluded.protection_state = 'pending_fill'
                            THEN order_intents.protection_state
                            ELSE excluded.protection_state
                        END,
                        protection_algo_ids_json = COALESCE(excluded.protection_algo_ids_json, order_intents.protection_algo_ids_json),
                        updated_ms = MAX(order_intents.updated_ms, excluded.updated_ms)""",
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
    return str(client_order_id)


def update_order_intent_state(store: Any, client_order_id: str, **updates: Any) -> None:
    if "protection_algo_ids" in updates:
        updates["protection_algo_ids_json"] = json_dumps(updates.pop("protection_algo_ids"))
    updates.setdefault("updated_ms", int(time.time() * 1000))
    filtered = {k: v for k, v in updates.items() if k in ORDER_INTENT_UPDATABLE}
    if not filtered:
        return
    assign = ", ".join(f"{k} = ?" for k in filtered)
    params = list(filtered.values()) + [str(client_order_id)]
    sql = f"UPDATE order_intents SET {assign} WHERE client_order_id = ?"
    with store._lock:
        with store._open() as conn:
            conn.execute(sql, params)
            conn.commit()


def apply_order_execution(
    store: Any,
    client_order_id: str,
    *,
    state: str,
    venue_order_id: Optional[str] = None,
    filled_sz: Optional[float] = None,
    fill_px: Optional[float] = None,
    fee_usdt: Optional[float] = None,
    protection_state: Optional[str] = None,
    checked_ms: Optional[int] = None,
) -> bool:
    """Merge an exchange snapshot without undoing a terminal state or prior fills."""
    select_sql = f"SELECT {INTENT_COLS} FROM order_intents WHERE client_order_id=?"
    with store._lock:
        with store._open() as conn:
            with write_transaction(conn):
                row = conn.execute(select_sql, (client_order_id,)).fetchone()
                if row is None or (row["venue_order_id"] and venue_order_id and row["venue_order_id"] != venue_order_id):
                    return False
                if row["state"] in ORDER_TERMINAL_STATES and state != row["state"]:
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
                        row_side = str(row["side"] or "").strip().lower()
                        if row["planned_px"] and row_side in ("buy", "sell"):
                            direction = 1 if row_side == "buy" else -1
                            updates["slippage_bps"] = (fill_px / row["planned_px"] - 1) * 10_000 * direction
                    elif filled_sz > previous_qty:
                        updates.update(fill_px=None, slippage_bps=None)
                    if fee_usdt is not None:
                        updates["fee_usdt"] = fee_usdt
                changes = {key: value for key, value in updates.items() if row[key] != value}
                heartbeat_due = (
                    checked_ms is not None
                    and int(checked_ms) > int(row["updated_ms"] or 0) + 60_000
                )
                if changes or heartbeat_due:
                    changes["updated_ms"] = max(row["updated_ms"], checked_ms or int(time.time() * 1000))
                    assignments = ", ".join(f"{key}=?" for key in changes)
                    update_sql = f"UPDATE order_intents SET {assignments} WHERE client_order_id=?"
                    conn.execute(update_sql, [*changes.values(), client_order_id])
                return True


def list_ambiguous_or_live_intents(
    store: Any,
    *,
    account_key: Optional[str] = None,
    venue: Optional[str] = None,
    environment: Optional[str] = None,
    states: Sequence[str] = ORDER_RECONCILE_STATES,
) -> List[Dict[str, Any]]:
    if not states:
        return []
    placeholders = sql_placeholders(len(states))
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
    sql = f"SELECT {INTENT_COLS} FROM order_intents WHERE {' AND '.join(clauses)} ORDER BY created_ms ASC"
    with store._lock:
        with store._open(readonly=True) as conn:
            rows = conn.execute(sql, params).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["protection_algo_ids"] = json_loads(d.get("protection_algo_ids_json"))
        out.append(d)
    return out


def find_order_executions(
    store: Any,
    *,
    account_key: Any,
    venue: Any,
    environment: Any,
    order_ids: Sequence[Any] = (),
    client_order_ids: Sequence[Any] = (),
) -> List[Dict[str, Any]]:
    """Return order traces for the supplied venue or client IDs within one account."""
    result = {}
    with store._lock:
        with store._open(readonly=True) as conn:
            for column, values in (("venue_order_id", order_ids), ("client_order_id", client_order_ids)):
                ids = sorted(set(values))
                for offset in range(0, len(ids), 300):
                    batch = ids[offset:offset + 300]
                    placeholders = sql_placeholders(len(batch))
                    if column == "venue_order_id":
                        sql = (
                            f"SELECT {INTENT_COLS} FROM order_intents "
                            "WHERE account_key=? AND venue=? AND environment=? "
                            f"AND venue_order_id IN ({placeholders})"
                        )
                    else:
                        sql = (
                            f"SELECT {INTENT_COLS} FROM order_intents "
                            "WHERE account_key=? AND venue=? AND environment=? "
                            f"AND client_order_id IN ({placeholders})"
                        )
                    rows = conn.execute(sql, (account_key, venue, environment, *batch))
                    for row in rows:
                        result[row["client_order_id"]] = dict(row)
    return sorted(result.values(), key=lambda row: row["updated_ms"], reverse=True)


def open_or_resolve_position(
    store: Any,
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
    make_position_uid: Callable[[], str],
    **meta: Any,
) -> str:
    side_norm = str(pos_side or "").strip().lower()
    thesis = meta.pop("thesis_card", None)
    if thesis is not None and "thesis_card_json" not in meta:
        meta["thesis_card_json"] = json_dumps(thesis)
    with store._lock:
        with store._open() as conn:
            with write_transaction(conn):
                existing = conn.execute(
                    """SELECT position_uid FROM position_lifecycle
                       WHERE account_key = ? AND venue = ? AND environment = ?
                         AND inst_id = ? AND pos_side = ? AND state = 'open'
                       ORDER BY open_ts_ms DESC LIMIT 1""",
                    (str(account_key), str(venue), str(environment), str(inst_id), side_norm),
                ).fetchone()
                if existing is not None:
                    uid = str(existing["position_uid"])
                    filtered = {k: v for k, v in meta.items() if k in POSITION_UPDATABLE and v is not None}
                    if filtered:
                        assign = ", ".join(f"{k} = COALESCE(?, {k})" for k in filtered)
                        update_sql = f"UPDATE position_lifecycle SET {assign} WHERE position_uid = ?"
                        conn.execute(update_sql, list(filtered.values()) + [uid])
                    return uid

                uid = str(position_uid or make_position_uid())
                filtered = {k: v for k, v in meta.items() if k in POSITION_UPDATABLE}
                cols = [
                    "position_uid", "account_key", "venue", "environment", "inst_id",
                    "pos_side", "open_ts_ms", "open_px", "initial_sz", "state",
                ] + list(filtered.keys())
                vals = [
                    uid, str(account_key), str(venue), str(environment), str(inst_id),
                    side_norm, int(open_ts_ms), float(open_px), float(initial_sz), "open",
                ] + list(filtered.values())
                marks = sql_placeholders(len(cols))
                insert_sql = f"INSERT INTO position_lifecycle ({', '.join(cols)}) VALUES ({marks})"
                conn.execute(insert_sql, vals)
                return uid


def update_position_lifecycle(store: Any, position_uid: str, **fields: Any) -> None:
    if "thesis_card" in fields:
        fields["thesis_card_json"] = json_dumps(fields.pop("thesis_card"))
    filtered = {k: v for k, v in fields.items() if k in POSITION_UPDATABLE}
    if not filtered:
        return
    assign = ", ".join(f"{k} = ?" for k in filtered)
    sql = f"UPDATE position_lifecycle SET {assign} WHERE position_uid = ?"
    with store._lock:
        with store._open() as conn:
            conn.execute(sql, list(filtered.values()) + [str(position_uid)])
            conn.commit()


def close_position_lifecycle(store: Any, position_uid: str, **fields: Any) -> None:
    fields["state"] = "closed"
    fields.setdefault("close_ts_ms", int(time.time() * 1000))
    update_position_lifecycle(store, position_uid, **fields)
