"""Read-only market context for one instrument recorded in an account's decision."""
from __future__ import annotations

from pathlib import Path

from astra_backend.sandbox.data_warehouse import DEFAULT_DB_PATH, MarketReplayWarehouse
from astra_backend.trading_settings import config_path

BAR_MS = 900_000
_FIELDS = ("price", "rsi_15m", "rsi_1h", "adx_1h", "atr_4h", "composite_alpha_score")


def cycle_market_context(store, account: str, cycle_id: str, symbol: str) -> dict | None:
    cycle = store.get_cycle(cycle_id, include_snapshot=True)
    if not cycle or cycle["account_key"] != account:
        return None
    snapshot = cycle.get("snapshot") or {}
    if not isinstance(snapshot, dict):
        return None
    instruments = snapshot.get("instruments") or snapshot.get("packages") or []
    if not isinstance(instruments, list):
        return None
    item = next((row for row in instruments if isinstance(row, dict) and row.get("instId") == symbol), None)
    if not item:
        return None
    factors = {key: str(item[key]) for key in _FIELDS if type(item.get(key)) in (int, float)}
    center = int(cycle["as_of_ms"]) // BAR_MS * BAR_MS
    start = center - 32 * BAR_MS
    end = center + 15 * BAR_MS
    path = config_path(Path(__file__).resolve().parents[2]).with_name(DEFAULT_DB_PATH.name)
    candles = []
    if path.is_file():
        warehouse = MarketReplayWarehouse(path, readonly=True)
        candles = warehouse.query_candles(cycle["venue"], symbol, "15m", start, end, limit=48)
    return {
        "symbol": symbol, "start_ms": start, "as_of_ms": cycle["as_of_ms"], "factors": factors,
        "candles": [[row[0], *(str(price) for price in row[1:5])] for row in candles],
    }
