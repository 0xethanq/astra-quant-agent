"""Read-only, account-scoped queries for the trade lifecycle archive and execution quality."""
from __future__ import annotations

from pathlib import Path
import sqlite3
from typing import Any

from astra_backend.sqlite_kit import open_sqlite
from astra_backend.trace.schema import ITEM_COLS, POSITION_COLS

Scope = tuple[str, str, str]

_CYCLE_META_COLS = (
    "cycle_id, strategy_version_id, strategy_schema, trigger_type, as_of_ms, "
    "prompt_fingerprint, macro_assessment, status, error, latency_ms, "
    "tokens_in, tokens_out, tokens_cached, injected_lesson_ids_json, created_ms"
)


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }


def _has_filled_ms(conn: sqlite3.Connection) -> bool:
    return any(str(row[1]) == "filled_ms" for row in conn.execute("PRAGMA table_info(order_intents)").fetchall())


def archive_snapshot(
    path: Path,
    scope: Scope,
    *,
    since_ms: int,
    status: str,
    symbol: str | None,
    version: str | None,
    before: int | None,
    limit: int,
    non_filled_limit: int = 20,
) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    with open_sqlite(path, timeout=1, readonly=True) as conn:
        conn.execute("BEGIN")
        tables = _tables(conn)
        if not {"position_lifecycle", "order_intents"} <= tables:
            return None
        has_filled = _has_filled_ms(conn)
        filled_expr = "o.filled_ms" if has_filled else "NULL"
        filled_self = "filled_ms" if has_filled else "NULL AS filled_ms"

        pos_sql = (
            f"SELECT p.{POSITION_COLS.replace(', ', ', p.')}, "
            f"o.created_ms AS entry_order_created_ms, {filled_expr} AS entry_order_filled_ms, "
            "o.slippage_bps AS entry_order_slippage_bps, o.protection_state AS entry_protection_state, "
            "o.fee_usdt AS entry_order_fee_usdt "
            "FROM position_lifecycle p "
            "LEFT JOIN order_intents o ON o.client_order_id = p.open_client_order_id "
            "AND o.account_key = p.account_key AND o.venue = p.venue AND o.environment = p.environment "
            "WHERE p.account_key = ? AND p.venue = ? AND p.environment = ? "
            "AND p.open_ts_ms < ? "
            "AND (? = 'all' OR p.state = ?) "
            "AND (? IS NULL OR p.inst_id = ?) "
            "AND (? IS NULL OR p.strategy_version_id = ?) "
            "ORDER BY p.open_ts_ms DESC, p.position_uid DESC LIMIT ?"
        )
        positions = [
            dict(row)
            for row in conn.execute(
                pos_sql,
                (*scope, before or 2**63 - 1, status, status, symbol, symbol, version, version, limit + 1),
            ).fetchall()
        ]

        order_sql = (
            "SELECT client_order_id, inst_id, side, pos_side, order_type, intent_kind, "
            "planned_px, fill_px, slippage_bps, requested_sz, filled_sz, fee_usdt, "
            f"state, protection_state, created_ms, updated_ms, {filled_self} "
            "FROM order_intents "
            "WHERE account_key = ? AND venue = ? AND environment = ? "
            "AND created_ms >= ? "
            "AND (? IS NULL OR inst_id = ?) "
            "AND (? IS NULL OR strategy_version_id = ?) "
            "ORDER BY created_ms DESC LIMIT 5000"
        )
        window_orders = [
            dict(row)
            for row in conn.execute(
                order_sql, (*scope, since_ms, symbol, symbol, version, version)
            ).fetchall()
        ]

        win_pos_sql = (
            f"SELECT {POSITION_COLS} FROM position_lifecycle "
            "WHERE account_key = ? AND venue = ? AND environment = ? "
            "AND ((state = 'closed' AND COALESCE(close_ts_ms, open_ts_ms) >= ?) "
            "OR (state = 'open' AND open_ts_ms >= ?)) "
            "AND (? IS NULL OR inst_id = ?) "
            "AND (? IS NULL OR strategy_version_id = ?) "
            "ORDER BY COALESCE(close_ts_ms, open_ts_ms) DESC LIMIT 2000"
        )
        window_positions = [
            dict(row)
            for row in conn.execute(
                win_pos_sql, (*scope, since_ms, since_ms, symbol, symbol, version, version)
            ).fetchall()
        ]

        non_filled: list[dict[str, Any]] = []
        if {"decision_cycles", "decision_items"} <= tables:
            nf_sql = (
                "SELECT c.cycle_id, c.as_of_ms, c.strategy_version_id, "
                "i.intent_id, i.inst_id, i.action, i.setup_type, i.confidence, "
                "i.execution_style, i.planned_entry_px, i.status, "
                "i.reject_stage, i.reject_code, i.reject_detail, "
                "MAX(CASE WHEN o.state IN ('filled', 'partially_filled') OR o.filled_sz > 0 THEN 1 ELSE 0 END) AS has_fill, "
                "MAX(CASE WHEN o.state IN ('canceled', 'rejected') THEN o.state END) AS terminal_order_state "
                "FROM decision_cycles c JOIN decision_items i ON i.cycle_id = c.cycle_id "
                "LEFT JOIN order_intents o ON o.cycle_id = c.cycle_id AND o.intent_id = i.intent_id "
                "AND o.account_key = c.account_key AND o.venue = c.venue AND o.environment = c.environment "
                "WHERE c.account_key = ? AND c.venue = ? AND c.environment = ? "
                "AND c.as_of_ms >= ? AND i.item_kind = 'entry' "
                "AND (? IS NULL OR i.inst_id = ?) "
                "AND (? IS NULL OR c.strategy_version_id = ?) "
                "GROUP BY i.intent_id "
                "HAVING has_fill = 0 AND (i.status IN ('blocked', 'rejected', 'wait') OR terminal_order_state IS NOT NULL) "
                "ORDER BY c.as_of_ms DESC, i.intent_id DESC LIMIT ?"
            )
            non_filled = [
                dict(row)
                for row in conn.execute(
                    nf_sql, (*scope, since_ms, symbol, symbol, version, version, non_filled_limit)
                ).fetchall()
            ]

        sym_rows = conn.execute(
            "SELECT inst_id FROM position_lifecycle WHERE account_key = ? AND venue = ? AND environment = ? "
            "UNION SELECT inst_id FROM order_intents WHERE account_key = ? AND venue = ? AND environment = ? "
            "ORDER BY inst_id ASC LIMIT 100",
            (*scope, *scope),
        ).fetchall()
        symbols = [str(row[0]) for row in sym_rows if row[0]]

        return {
            "positions": positions,
            "window_orders": window_orders,
            "window_positions": window_positions,
            "non_filled": non_filled,
            "symbols": symbols,
        }


def position_dossier(path: Path, scope: Scope, position_uid: str, *, now_ms: int) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    with open_sqlite(path, timeout=1, readonly=True) as conn:
        conn.execute("BEGIN")
        tables = _tables(conn)
        if "position_lifecycle" not in tables:
            return None
        pos_row = conn.execute(
            f"SELECT {POSITION_COLS} FROM position_lifecycle "
            "WHERE position_uid = ? AND account_key = ? AND venue = ? AND environment = ?",
            (position_uid, *scope),
        ).fetchone()
        if pos_row is None:
            return None
        pos = dict(pos_row)

        open_cycle = None
        close_cycle = None
        open_item = None
        if "decision_cycles" in tables:
            cycle_sql = (
                f"SELECT {_CYCLE_META_COLS} FROM decision_cycles "
                "WHERE cycle_id = ? AND account_key = ? AND venue = ? AND environment = ?"
            )
            if pos.get("open_cycle_id"):
                row = conn.execute(cycle_sql, (pos["open_cycle_id"], *scope)).fetchone()
                open_cycle = dict(row) if row is not None else None
            if pos.get("close_cycle_id"):
                row = conn.execute(cycle_sql, (pos["close_cycle_id"], *scope)).fetchone()
                close_cycle = dict(row) if row is not None else None

        if "decision_items" in tables and pos.get("open_intent_id"):
            item_row = conn.execute(
                f"SELECT {ITEM_COLS} FROM decision_items WHERE intent_id = ?",
                (pos["open_intent_id"],),
            ).fetchone()
            if item_row is not None:
                cand = dict(item_row)
                if not pos.get("open_cycle_id") or (open_cycle and cand["cycle_id"] == open_cycle["cycle_id"]):
                    open_item = cand

        orders: list[dict[str, Any]] = []
        if "order_intents" in tables:
            filled_self = "filled_ms" if _has_filled_ms(conn) else "NULL AS filled_ms"
            order_cols = (
                "client_order_id, intent_id, cycle_id, strategy_version_id, inst_id, side, pos_side, "
                "order_type, intent_kind, venue_order_id, planned_px, fill_px, slippage_bps, "
                "requested_sz, filled_sz, fee_usdt, state, protection_state, protection_algo_ids_json, "
                f"created_ms, updated_ms, {filled_self}"
            )
            cycle_ids = [cid for cid in (pos.get("open_cycle_id"), pos.get("close_cycle_id")) if cid]
            clauses = ["account_key = ? AND venue = ? AND environment = ?"]
            params: list[Any] = [*scope]
            match_parts: list[str] = []
            if pos.get("open_client_order_id"):
                match_parts.append("client_order_id = ?")
                params.append(pos["open_client_order_id"])
            if pos.get("open_intent_id"):
                match_parts.append("intent_id = ?")
                params.append(pos["open_intent_id"])
            for cid in cycle_ids:
                match_parts.append("(cycle_id = ? AND inst_id = ?)")
                params.extend([cid, pos["inst_id"]])
            if match_parts:
                clauses.append(f"({' OR '.join(match_parts)})")
                sql = (
                    f"SELECT {order_cols} FROM order_intents "
                    f"WHERE {' AND '.join(clauses)} ORDER BY created_ms ASC, client_order_id ASC LIMIT 100"
                )
                orders = [dict(row) for row in conn.execute(sql, params).fetchall()]

        risk_events: list[dict[str, Any]] = []
        if "risk_observations" in tables:
            start_ms = max(0, int(pos["open_ts_ms"] or 0) - 300_000)
            end_ms = int(pos["close_ts_ms"] or now_ms) + 300_000
            rows = conn.execute(
                "SELECT at_ms, reason, budget_pct, transition, prior_reason "
                "FROM risk_observations "
                "WHERE account_key = ? AND venue = ? AND environment = ? "
                "AND at_ms BETWEEN ? AND ? AND transition != 'normal' "
                "ORDER BY at_ms ASC LIMIT 50",
                (*scope, start_ms, end_ms),
            ).fetchall()
            risk_events = [dict(row) for row in rows]

        return {
            "position": pos,
            "open_item": open_item,
            "open_cycle": open_cycle,
            "close_cycle": close_cycle,
            "orders": orders,
            "risk_events": risk_events,
        }
