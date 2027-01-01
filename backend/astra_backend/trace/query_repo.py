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


def entry_outcomes(store: Any, account: str, start: int, end: int, version: str | None) -> list[dict]:
    """One outcome per entry intent, including retries and fills after the original decision."""
    with store._lock, store._open(readonly=True) as conn:
        rows = conn.execute(
            """SELECT c.venue, c.strategy_version_id, i.intent_id, i.inst_id, i.action, i.status,
                      i.reject_stage, i.reject_detail, i.execution_style,
                      MAX(c.as_of_ms, c.created_ms, i.created_ms) AS completed_ms,
                      CAST(i.planned_entry_px AS TEXT) AS entry,
                      CAST(i.planned_sl_px AS TEXT) AS sl, CAST(i.planned_tp_px AS TEXT) AS tp,
                      CASE WHEN json_valid(c.plan_json) THEN
                        json_type(c.plan_json, '$.shared_signal') = 'object' END AS shared,
                      CASE WHEN json_valid(c.plan_json) AND instr(i.inst_id, '"') = 0 THEN
                        json_extract(c.plan_json, '$.decisions."' || i.inst_id || '".original_action')
                      END AS original_action,
                      MAX(CASE WHEN o.state IN ('filled','partially_filled') OR o.filled_sz > 0 THEN 4
                               WHEN o.state IN ('live','submitted','submit_ambiguous','reserving') THEN 3
                               WHEN o.state = 'canceled' THEN 2
                               WHEN o.state IN ('failed','rejected') THEN 1 ELSE 0 END) AS order_result
               FROM decision_cycles c JOIN decision_items i ON i.cycle_id = c.cycle_id
               LEFT JOIN order_intents o ON o.cycle_id = c.cycle_id AND o.intent_id = i.intent_id
                    AND o.account_key = c.account_key AND o.venue = c.venue AND o.environment = c.environment
                    AND o.inst_id = i.inst_id AND o.intent_kind = 'entry'
               WHERE c.account_key = ? AND c.as_of_ms >= ? AND c.as_of_ms < ?
                 AND (? IS NULL OR c.strategy_version_id = ?) AND i.item_kind = 'entry'
               GROUP BY i.intent_id ORDER BY c.as_of_ms DESC, i.intent_id LIMIT 2001""",
            (account, start, end, version, version),
        ).fetchall()
    return [dict(row) for row in rows]


def minute_prices(path, venue: str, symbols: set[str], start: int, end: int) -> dict:
    """Batch read closed one-minute candles for the rejected entries only."""
    from decimal import Decimal
    import json
    import sqlite3
    from contextlib import closing

    prices = {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
        for symbol, ts, *ohlc in conn.execute(
            """SELECT symbol, ts_ms, CAST(open AS TEXT), CAST(high AS TEXT),
                      CAST(low AS TEXT), CAST(close AS TEXT)
               FROM candles WHERE venue=? AND symbol IN (SELECT value FROM json_each(?))
                 AND bar='1m' AND ts_ms>=? AND ts_ms<?""",
            (venue, json.dumps(sorted(symbols)), start, end),
        ):
            prices.setdefault(symbol, {})[ts] = tuple(Decimal(x) for x in ohlc)
    return prices


def shadow_receipts(store, account: str, cycle_ids: set[str]) -> dict:
    """Latest primary entry outcomes for the bounded comparison log, batched per account."""
    import json

    if not cycle_ids:
        return {}
    with store._lock, store._open(readonly=True) as conn:
        rows = conn.execute(
            """SELECT i.cycle_id, i.inst_id, i.status, i.reject_code,
                      CAST(i.planned_entry_px AS TEXT) AS price,
                      MAX(CASE WHEN o.filled_sz > 0 OR o.state IN ('filled','partially_filled') THEN 4
                               WHEN o.state IN ('live','submitted','submit_ambiguous','reserving') THEN 3
                               WHEN o.state = 'canceled' THEN 2
                               WHEN o.state IN ('failed','rejected') THEN 1 ELSE 0 END) AS result,
                      MAX(p.close_cause) AS exit_reason
               FROM decision_cycles c JOIN decision_items i ON i.cycle_id = c.cycle_id
               LEFT JOIN order_intents o ON o.intent_id = i.intent_id AND o.cycle_id = c.cycle_id
                   AND o.account_key = c.account_key AND o.intent_kind = 'entry' AND o.inst_id = i.inst_id
               LEFT JOIN position_lifecycle p ON p.open_intent_id = i.intent_id
                   AND p.open_cycle_id = c.cycle_id AND p.account_key = c.account_key
               WHERE c.account_key = ? AND c.cycle_id IN (SELECT value FROM json_each(?))
                   AND i.item_kind = 'entry'
               GROUP BY i.intent_id LIMIT 5000""",
            (account, json.dumps(sorted(cycle_ids)[:500])),
        ).fetchall()
    return {(r["cycle_id"], r["inst_id"]): {
        "primary_state": {4: "filled", 3: "pending", 2: "canceled", 1: "rejected"}.get(r["result"], r["status"]),
        "primary_price": r["price"], "primary_reject": r["reject_code"], "primary_exit": r["exit_reason"],
    } for r in rows}
