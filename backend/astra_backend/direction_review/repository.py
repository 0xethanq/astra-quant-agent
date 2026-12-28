"""Read-only, single-site demo archive. Never initialize or migrate a source database."""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sqlite3

from .evidence import CORE, FOUR_HOURS

LOCAL = timezone(timedelta(hours=8))


def epoch_ms(value: datetime) -> int:
    return (value - datetime(1970, 1, 1, tzinfo=timezone.utc)) // timedelta(milliseconds=1)


@contextmanager
def _reader(path: Path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        conn.row_factory = sqlite3.Row
        yield conn


def closed_groups(root: Path, venue: str, start: int, end: int, account: str):
    """One closed-leg aggregate per opening decision. Unlinked legs stay out."""
    groups: defaultdict[tuple[str, str, str], Decimal] = defaultdict(Decimal)
    seen = set()
    unlinked = 0
    with (root / "trading_ledger.json").open(encoding="utf-8") as stream:
        ledger = json.load(stream, parse_float=Decimal)
    for row in ledger:
        if (row.get("venue") != venue or row.get("environment") != "demo"
                or row.get("status_code") != "closed" or row.get("inst") not in CORE):
            continue
        closed = datetime.fromisoformat(row["close_time"])
        if closed.tzinfo is None:
            closed = closed.replace(tzinfo=LOCAL)
        if not start <= epoch_ms(closed) < end:
            continue
        if row.get("account_key") and row["account_key"] != account:
            raise ValueError("ledger account mismatch")
        if not row.get("open_cycle_id"):
            unlinked += 1
            continue
        if not row.get("id") or row["id"] in seen:
            raise ValueError("missing or duplicate ledger leg ID")
        seen.add(row["id"])
        amount = Decimal(str(row["net_pnl"]))
        if not amount.is_finite():
            raise ValueError("invalid ledger amount")
        groups[row["open_cycle_id"], row["inst"], row["side_code"]] += amount
    return groups, unlinked


def four_hour_closes(root: Path, venue: str, start: int, end: int) -> dict:
    path = root / "candle_warehouse.db"
    if not path.is_file():
        return {}
    with _reader(path) as conn:
        rows = conn.execute(
            """SELECT symbol, ts_ms, CAST(close AS TEXT) FROM candles
               WHERE venue=? AND bar='4h' AND ts_ms>=? AND ts_ms<?""",
            (venue, start - 3 * FOUR_HOURS, end - FOUR_HOURS),
        )
        return {(s, t + FOUR_HOURS): Decimal(price) for s, t, price in rows}


def load_simulation_market_data(
    root: Path, venue: str, start: int, end: int, *, bar: str = "1m",
) -> dict:
    """Read-only loader for 1m/15m trade candles, mark candles, and funding settlements."""
    path = root / "candle_warehouse.db"
    if not path.is_file():
        raise FileNotFoundError(f"candle_warehouse.db not found under {root}")
    trades: dict[str, list[tuple[int, Decimal, Decimal, Decimal, Decimal]]] = defaultdict(list)
    marks: dict[str, dict[int, tuple[Decimal, Decimal, Decimal, Decimal]]] = defaultdict(dict)
    funding: dict[str, list[tuple[int, Decimal]]] = defaultdict(list)
    with _reader(path) as conn:
        for sym, ts, o, h, lo, c in conn.execute(
            """SELECT symbol, ts_ms, CAST(open AS TEXT), CAST(high AS TEXT),
                      CAST(low AS TEXT), CAST(close AS TEXT)
               FROM candles WHERE venue=? AND bar=? AND ts_ms>=? AND ts_ms<?
               ORDER BY symbol, ts_ms""",
            (venue, bar, start, end),
        ):
            trades[sym].append((int(ts), Decimal(o), Decimal(h), Decimal(lo), Decimal(c)))
        for sym, ts, o, h, lo, c in conn.execute(
            """SELECT symbol, ts_ms, CAST(open AS TEXT), CAST(high AS TEXT),
                      CAST(low AS TEXT), CAST(close AS TEXT)
               FROM candles WHERE venue=? AND bar=? AND ts_ms>=? AND ts_ms<?
               ORDER BY symbol, ts_ms""",
            (f"{venue}-mark", bar, start, end),
        ):
            marks[sym][int(ts)] = (Decimal(o), Decimal(h), Decimal(lo), Decimal(c))
        try:
            for sym, ts, rate in conn.execute(
                """SELECT symbol, ts_ms, CAST(COALESCE(realized_rate, funding_rate) AS TEXT)
                   FROM funding_history WHERE venue=? AND ts_ms>=? AND ts_ms<?
                   ORDER BY symbol, ts_ms""",
                (venue, start, end),
            ):
                if rate is not None:
                    funding[sym].append((int(ts), Decimal(rate)))
        except sqlite3.OperationalError:
            # Older archives without funding_history degrade explicitly to zero funding rows.
            funding = defaultdict(list)
    return {"trades": dict(trades), "marks": dict(marks), "funding": dict(funding)}


def load_trace_cost_records(root: Path, venue: str, start: int, end: int) -> tuple[list[dict], list[dict]]:
    """Read-only order and position execution records for site cost calibration."""
    path = root / "astra_trace.db"
    if not path.is_file():
        return [], []
    with _reader(path) as conn:
        ord_rows = [
            dict(r) for r in conn.execute(
                """SELECT inst_id, order_type, fill_px, filled_sz, fee_usdt, slippage_bps, state
                   FROM order_intents WHERE venue=? AND environment='demo'
                   AND created_ms>=? AND created_ms<? AND state IN ('filled', 'partially_filled')""",
                (venue, start, end),
            ).fetchall()
        ]
        pos_rows = [
            dict(r) for r in conn.execute(
                """SELECT inst_id, close_cause, close_reason, entry_slippage_bps, exit_slippage_bps
                   FROM position_lifecycle WHERE venue=? AND environment='demo'
                   AND close_ts_ms>=? AND close_ts_ms<? AND state='closed'""",
                (venue, start, end),
            ).fetchall()
        ]
    return ord_rows, pos_rows


def read_initial_equity(root: Path, *, default: Decimal = Decimal("10000")) -> Decimal:
    """Read site initial demo equity if present, else fall back to normalized default."""
    path = root / "account_initial_state.json"
    if not path.is_file():
        return default
    try:
        raw = json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal)
    except (OSError, ValueError, TypeError):
        return default
    if isinstance(raw, dict):
        for key in ("initial_capital", "initial_equity", "initial_balance", "equity", "balance"):
            val = raw.get(key)
            if val is not None:
                try:
                    dec = Decimal(str(val))
                except (ArithmeticError, ValueError):
                    dec = Decimal(0)
                if dec.is_finite() and dec > 0:
                    return dec
    return default


@contextmanager
def archive(root: Path, venue: str, start: int, end: int):
    """Keep order evidence and plans on the same SQLite read snapshot."""
    with _reader(root / "astra_trace.db") as conn:
        accounts = conn.execute(
            """SELECT DISTINCT account_key FROM decision_cycles
               WHERE venue=? AND environment='demo' LIMIT 2""", (venue,),
        ).fetchall()
        if len(accounts) != 1 or not accounts[0][0]:
            raise ValueError("requires exactly one demo account per venue archive")
        scope = (accounts[0][0], venue, start, end)
        orders = conn.execute(
            """SELECT cycle_id, inst_id, pos_side, order_type, state
               FROM order_intents WHERE account_key=? AND venue=? AND environment='demo'
               AND created_ms>=? AND created_ms<? AND intent_kind='entry'""", scope,
        )
        fills = {(cid, inst, side) for cid, inst, side, kind, state in orders
                 if kind == "ioc" and state == "filled"}
        cycles = conn.execute(
            """SELECT cycle_id, account_key, strategy_version_id, as_of_ms,
                      created_ms, snapshot_blob, plan_json
               FROM decision_cycles WHERE account_key=? AND venue=? AND environment='demo'
               AND created_ms>=? AND created_ms<? AND strategy_schema='llm_portfolio_v2'
               AND status='completed' ORDER BY created_ms, cycle_id""", scope,
        )
        yield cycles, fills, accounts[0][0]
