"""Health queries never initialize a database, migrate a schema, or return individual orders."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import logging
from pathlib import Path
import sqlite3
from typing import Any

from astra_backend.sqlite_kit import open_sqlite, sql_placeholders
from astra_backend.trace.schema import UNCERTAIN_ORDER_STATES

_logger = logging.getLogger(__name__)
_Q2 = Decimal("0.01")
_Q4 = Decimal("0.0001")


def _dec(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = Decimal(str(raw))
        return val if val.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def order_counts(path: Path, account: str, venue: str, mode: str, now: int) -> dict[str, Any] | None:
    if not account or not path.is_file():
        return None
    marks = sql_placeholders(len(UNCERTAIN_ORDER_STATES))
    sql = f"""SELECT COUNT(*) FILTER (WHERE state IN ({marks})) AS uncertain,
                     COUNT(*) FILTER (WHERE created_ms >= ?) AS orders,
                     COUNT(*) FILTER (WHERE created_ms >= ? AND state='filled') AS filled,
                     COUNT(*) FILTER (WHERE created_ms >= ? AND state='rejected') AS rejected
                FROM order_intents WHERE account_key=? AND venue=? AND environment=?"""
    cutoff = (now - 86400) * 1000
    try:
        with open_sqlite(path, timeout=1, readonly=True) as conn:
            conn.execute("BEGIN")
            row = conn.execute(sql, (*UNCERTAIN_ORDER_STATES, cutoff, cutoff, cutoff, account, venue, mode)).fetchone()
            out: dict[str, Any] = {key: int(row[key]) for key in ("uncertain", "orders", "filled", "rejected")}
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(order_intents)").fetchall()}
            filled_expr = "filled_ms" if "filled_ms" in cols else "NULL AS filled_ms"
            quality_sql = (
                f"SELECT slippage_bps, created_ms, {filled_expr} FROM order_intents "
                "WHERE account_key=? AND venue=? AND environment=? AND created_ms >= ? "
                "AND state IN ('filled', 'partially_filled')"
            )
            slips: list[Decimal] = []
            waits: list[int] = []
            for qrow in conn.execute(quality_sql, (account, venue, mode, cutoff)).fetchall():
                slip = _dec(qrow["slippage_bps"])
                if slip is not None:
                    slips.append(slip)
                fms, cms = qrow["filled_ms"], qrow["created_ms"]
                if isinstance(fms, int) and isinstance(cms, int) and cms > 0 and fms >= cms:
                    waits.append(fms - cms)
            if slips:
                avg_slip = (sum(slips, Decimal(0)) / Decimal(len(slips))).quantize(_Q2, rounding=ROUND_HALF_UP)
                out["avg_slippage_bps"] = str(avg_slip)
            if waits:
                avg_wait_ms = int(sum(waits) / len(waits))
                out["avg_fill_wait_ms"] = avg_wait_ms
            return out
    except (sqlite3.Error, OSError) as exc:
        _logger.warning("Health order query unavailable (%s)", type(exc).__name__)
        return None


def trading_costs(path: Path, account: str, venue: str, mode: str, now: int) -> dict[str, str] | None:
    """Aggregate 24h realized trading fees and funding for the active account using Decimal."""
    if not account or not path.is_file():
        return None
    cutoff = (now - 86400) * 1000
    try:
        with open_sqlite(path, timeout=1, readonly=True) as conn:
            conn.execute("BEGIN")
            tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            fees = Decimal(0)
            funding = Decimal(0)
            fee_n = funding_n = 0
            if "position_lifecycle" in tables:
                rows = conn.execute(
                    "SELECT open_fee, close_fee, funding_fee FROM position_lifecycle "
                    "WHERE account_key=? AND venue=? AND environment=? "
                    "AND state='closed' AND COALESCE(close_ts_ms, open_ts_ms) >= ?",
                    (account, venue, mode, cutoff),
                ).fetchall()
                for row in rows:
                    ofee = _dec(row["open_fee"])
                    cfee = _dec(row["close_fee"])
                    ff = _dec(row["funding_fee"])
                    if ofee is not None or cfee is not None:
                        fees += (abs(ofee) if ofee is not None else Decimal(0)) + (abs(cfee) if cfee is not None else Decimal(0))
                        fee_n += 1
                    if ff is not None:
                        funding += ff
                        funding_n += 1
            if fee_n == 0 and "order_intents" in tables:
                rows = conn.execute(
                    "SELECT fee_usdt FROM order_intents "
                    "WHERE account_key=? AND venue=? AND environment=? AND created_ms >= ? AND fee_usdt != 0",
                    (account, venue, mode, cutoff),
                ).fetchall()
                for row in rows:
                    ofee = _dec(row["fee_usdt"])
                    if ofee is not None and ofee != 0:
                        fees += abs(ofee)
                        fee_n += 1
            out: dict[str, str] = {}
            if fee_n:
                out["trade_fee_usd"] = str(fees.quantize(_Q4, rounding=ROUND_HALF_UP))
            if funding_n:
                out["funding_usd"] = str(funding.quantize(_Q4, rounding=ROUND_HALF_UP))
            return out or None
    except (sqlite3.Error, OSError) as exc:
        _logger.warning("Health trading cost query unavailable (%s)", type(exc).__name__)
        return None


def model_totals(path: Path, now: int) -> list[sqlite3.Row] | None:
    if not path.is_file():
        return None
    bounds = tuple(datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
                   for t in (now - 86400, now))
    try:
        with open_sqlite(path, timeout=1, readonly=True) as conn:
            return conn.execute(
                """SELECT model, COUNT(*) AS calls, COUNT(*) FILTER (WHERE status='success') AS successes,
                          SUM(duration_ms) AS duration, SUM(input_tokens) AS inputs,
                          SUM(output_tokens) AS outputs, SUM(cached_tokens) AS cached,
                          COUNT(*) FILTER (WHERE status='success' AND
                              (input_tokens IS NULL OR output_tokens IS NULL OR
                               input_tokens+output_tokens=0)) AS missing_usage
                     FROM model_calls WHERE started_at BETWEEN ? AND ? GROUP BY model""", bounds,
            ).fetchall()
    except (sqlite3.Error, OSError) as exc:
        _logger.warning("Health model query unavailable (%s)", type(exc).__name__)
        return None


def delivery_backlog(path: Path) -> int | None:
    if not path.is_file():
        return None
    try:
        with open_sqlite(path, timeout=1, readonly=True) as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM deliveries WHERE status IN ('pending', 'retry', 'failed')"
            ).fetchone()[0]
    except (sqlite3.Error, OSError) as exc:
        _logger.warning("Health delivery query unavailable (%s)", type(exc).__name__)
        return None
