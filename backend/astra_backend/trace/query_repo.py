"""Position queries and end-to-end cycle/position attribution joins."""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from astra_backend.trace.schema import (
    INTENT_COLS,
    ITEM_COLS,
    POSITION_COLS,
    json_loads,
)


def get_open_position(
    store: Any,
    *,
    account_key: str,
    venue: str,
    environment: str,
    inst_id: str,
    pos_side: str,
) -> Optional[Dict[str, Any]]:
    sql = (
        f"SELECT {POSITION_COLS} FROM position_lifecycle "
        "WHERE account_key = ? AND venue = ? AND environment = ? "
        "AND inst_id = ? AND pos_side = ? AND state = 'open' "
        "ORDER BY open_ts_ms DESC LIMIT 1"
    )
    with store._lock:
        with store._open() as conn:
            row = conn.execute(
                sql,
                (str(account_key), str(venue), str(environment), str(inst_id), str(pos_side).lower()),
            ).fetchone()
    if row is None:
        return None
    out = dict(row)
    out["thesis_card"] = json_loads(out.get("thesis_card_json"))
    return out


def query_closed_positions(
    store: Any,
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
        f"SELECT {POSITION_COLS} FROM position_lifecycle WHERE {' AND '.join(clauses)} "
        "ORDER BY close_ts_ms DESC LIMIT ?"
    )
    with store._lock:
        with store._open() as conn:
            rows = conn.execute(sql, params).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["thesis_card"] = json_loads(d.get("thesis_card_json"))
        out.append(d)
    return out


def trace_by_cycle(
    store: Any,
    cycle_id: str,
    *,
    include_snapshot: bool = True,
    account: str | None = None,
    include_news: bool = False,
) -> Optional[Dict[str, Any]]:
    cycle = store.get_cycle(cycle_id, include_snapshot=include_snapshot, include_news=include_news)
    if cycle is None or (account is not None and cycle["account_key"] != account):
        return None
    items_sql = f"SELECT {ITEM_COLS} FROM decision_items WHERE cycle_id = ? ORDER BY COALESCE(rank, 9999), created_ms"
    orders_sql = f"SELECT {INTENT_COLS} FROM order_intents WHERE cycle_id = ? ORDER BY created_ms"
    pos_sql = f"SELECT {POSITION_COLS} FROM position_lifecycle WHERE open_cycle_id = ? OR close_cycle_id = ?"
    with store._lock:
        with store._open() as conn:
            items = [dict(r) for r in conn.execute(items_sql, (cycle_id,)).fetchall()]
            orders = [dict(r) for r in conn.execute(orders_sql, (cycle_id,)).fetchall()]
            positions = [dict(r) for r in conn.execute(pos_sql, (cycle_id, cycle_id)).fetchall()]
    if account is not None and any(row["account_key"] != account for row in orders + positions):
        return None
    for it in items:
        it["thesis_card"] = json_loads(it.get("thesis_card_json"))
        it["evidence_refs"] = json_loads(it.get("evidence_refs_json"))
        it["conflict_analysis"] = json_loads(it.get("conflict_analysis_json"))
    for od in orders:
        od["protection_algo_ids"] = json_loads(od.get("protection_algo_ids_json"))
    for ps in positions:
        ps["thesis_card"] = json_loads(ps.get("thesis_card_json"))
    return {"cycle": cycle, "items": items, "orders": orders, "positions": positions}


def trace_by_position(
    store: Any,
    position_uid: str,
    *,
    include_snapshot: bool = True,
    account: str | None = None,
) -> Optional[Dict[str, Any]]:
    pos_sql = f"SELECT {POSITION_COLS} FROM position_lifecycle WHERE position_uid = ?"
    orders_both_sql = f"SELECT {INTENT_COLS} FROM order_intents WHERE client_order_id = ? OR intent_id = ?"
    orders_intent_sql = f"SELECT {INTENT_COLS} FROM order_intents WHERE intent_id = ?"
    item_sql = f"SELECT {ITEM_COLS} FROM decision_items WHERE intent_id = ?"
    with store._lock:
        with store._open() as conn:
            pos_row = conn.execute(pos_sql, (position_uid,)).fetchone()
            if pos_row is None:
                return None
            pos = dict(pos_row)
            if account is not None and pos["account_key"] != account:
                return None
            pos["thesis_card"] = json_loads(pos.get("thesis_card_json"))
            orders: List[Dict[str, Any]] = []
            if pos.get("open_client_order_id"):
                orders = [
                    dict(r)
                    for r in conn.execute(
                        orders_both_sql,
                        (pos["open_client_order_id"], pos.get("open_intent_id") or ""),
                    ).fetchall()
                ]
            elif pos.get("open_intent_id"):
                orders = [
                    dict(r)
                    for r in conn.execute(orders_intent_sql, (pos["open_intent_id"],)).fetchall()
                ]
            item_row = None
            if pos.get("open_intent_id"):
                r = conn.execute(item_sql, (pos["open_intent_id"],)).fetchone()
                if r is not None:
                    item_row = dict(r)
                    item_row["thesis_card"] = json_loads(item_row.get("thesis_card_json"))
                    item_row["evidence_refs"] = json_loads(item_row.get("evidence_refs_json"))
                    item_row["conflict_analysis"] = json_loads(item_row.get("conflict_analysis_json"))
    for od in orders:
        od["protection_algo_ids"] = json_loads(od.get("protection_algo_ids_json"))
    open_cycle = store.get_cycle(pos["open_cycle_id"], include_snapshot=include_snapshot) if pos.get("open_cycle_id") else None
    close_cycle = store.get_cycle(pos["close_cycle_id"], include_snapshot=include_snapshot) if pos.get("close_cycle_id") else None
    if account is not None:
        if any(row and row["account_key"] != account for row in [open_cycle, close_cycle, *orders]):
            return None
        if item_row and (not open_cycle or item_row["cycle_id"] != open_cycle["cycle_id"]):
            return None
    return {
        "position": pos,
        "open_item": item_row,
        "orders": orders,
        "open_cycle": open_cycle,
        "close_cycle": close_cycle,
    }


def blocked_entries(store: Any, account: str, start_ms: int, end_ms: int, version: str | None) -> list[tuple]:
    sql = """
        SELECT c.as_of_ms / 86400000 AS utc_day, i.reject_stage, i.reject_code, COUNT(*) AS total
        FROM decision_cycles c JOIN decision_items i ON i.cycle_id = c.cycle_id
        WHERE c.account_key = ? AND c.as_of_ms BETWEEN ? AND ?
          AND (? IS NULL OR c.strategy_version_id = ?)
          AND i.item_kind = 'entry' AND i.status IN ('blocked', 'rejected')
        GROUP BY utc_day, i.reject_stage, i.reject_code
        ORDER BY utc_day DESC, total DESC
    """
    with store._lock, store._open(readonly=True) as conn:
        return [tuple(row) for row in conn.execute(sql, (account, start_ms, end_ms, version, version))]
