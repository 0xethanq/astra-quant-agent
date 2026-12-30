"""Per-cycle health interlock for new exposure only. Never consume a prior cycle's verdict."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import logging
from pathlib import Path
import time
from typing import Any

from astra_backend.execution.risk_tiers import LEVELS, RiskLevel, SLOW_MARKET_MS
from astra_backend.metrics_collectors import collect_circuit_breaker
from scripts.trader.venue_protection import _is_full_close

_logger = logging.getLogger(__name__)
BAR_INTERVALS_MS = (900_000, 3_600_000, 14_400_000)
QUOTE_MAX_AGE_MS = 30_000
ACCOUNT_MAX_AGE_MS = 60_000
HEALTH_BLOCKS = frozenset(code for code, level in LEVELS.items() if level >= RiskLevel.MODERATE)


def _number(value: Any) -> Decimal:
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return Decimal(0)
    return number if number.is_finite() else Decimal(0)


def candle_expiry_ms(*windows: list) -> int:
    """Newest two bars must be consecutive. Allow a forming or the last completed bar."""
    expiry = []
    for rows, interval in zip(windows, BAR_INTERVALS_MS, strict=True):
        try:
            last, previous = int(rows[0][0]), int(rows[1][0])
        except (IndexError, KeyError, ValueError, TypeError, OverflowError):
            return 0
        if last - previous != interval or last > int(time.time() * 1000):
            return 0
        expiry.append(last + 2 * interval)
    return min(expiry)


def available_usdt(balances: Any) -> Decimal | None:
    """Distinguish a confirmed zero balance from unreadable account data."""
    if not isinstance(balances, list) or not balances or not isinstance(balances[0], dict):
        return None
    details = balances[0].get("details")
    if not isinstance(details, list) or any(not isinstance(row, dict) for row in details):
        return None
    try:
        value = next((row.get("availBal") for row in details if row.get("ccy") == "USDT"), None)
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    return amount if amount.is_finite() else None


def position_sizes(rows: Any) -> dict[str, tuple[str, Decimal]] | None:
    if not isinstance(rows, list):
        return None
    active = {}
    for row in rows:
        if not isinstance(row, dict):
            return None
        try:
            size = Decimal(str(row.get("pos")))
        except InvalidOperation:
            return None
        if not size.is_finite():
            return None
        if not size:
            continue
        symbol = row.get("instId")
        raw_side = str(row.get("posSide") or row.get("side") or "net").strip().lower()
        direction = ("long" if size > 0 else "short") if raw_side == "net" else raw_side
        if not isinstance(symbol, str) or not symbol or symbol in active or direction not in ("long", "short"):
            return None
        active[symbol] = direction, size.copy_abs()
    return active


def _covered(positions: dict[str, tuple[str, Decimal]], orders: Any) -> bool:
    if not isinstance(orders, list):
        return False
    stops: dict[str, dict[str, Decimal]] = {symbol: {} for symbol in positions}
    for row in orders:
        if not isinstance(row, dict):
            return False
        symbol = row.get("instId")
        if symbol not in positions:
            continue
        direction, size = positions[symbol]
        closing = "sell" if direction == "long" else "buy"
        leg = row.get("slAlgoId") or row.get("algoId")
        expiry = row.get("expireTime")
        if expiry not in (None, "", 0, "0") and _number(expiry) <= int(time.time() * 1000):
            continue
        if (not leg or str(row.get("state")).lower() not in {"live", "effective"}
                or str(row.get("posSide", "net")).lower() not in {direction, "net"}
                or str(row.get("side")).lower() != closing
                or str(row.get("reduceOnly", "true")).lower() not in {"true", "1", "yes"}
                or _number(row.get("slTriggerPx")) <= 0):
            continue
        quantity = size if _is_full_close(row) else _number(row.get("sz") or row.get("actualSz"))
        if quantity > 0:
            stops[symbol][str(leg)] = quantity
    return all(sum(stops[symbol].values(), Decimal(0)) >= size * Decimal("0.999")
               for symbol, (_, size) in positions.items())


class EntryHealthGate:
    """The most restrictive verdict wins until a new cycle starts."""

    def __init__(self, account: str, *, breaker_file: str | None = None):
        self.account = account
        self.breaker_file = Path(breaker_file) if breaker_file else None
        self.slow_market = False
        self.reason = ""
        self._expiry_ms = 0
        self._account_read_ms = 0
        self._symbol = ""
        self._expected: dict[str, tuple[str, Decimal] | None] = {}

    def block(self, reason: str) -> str:
        if not self.reason or LEVELS[reason] > LEVELS[self.reason]:
            self.reason = reason
            _logger.warning("New exposure blocked", extra={"reason_code": reason})
        return self.reason

    @property
    def risk_reason(self) -> str:
        return self.reason or ("market_slow" if self.slow_market else "cycle_clean")

    def observe_latency(self, stats: dict) -> None:
        if any(_number(row.get("p95_ms")) > SLOW_MARKET_MS for row in stats["latency"].values()):
            self.slow_market = True

    def after_scan(self, stats: dict, breaker_active: bool) -> None:
        self.observe_latency(stats)
        if breaker_active:
            self.block("breaker")
        self.check_breaker()

    def check_breaker(self) -> str:
        # An operator or the news worker can trip the breaker during AI inference.
        if self.breaker_file is not None:
            cb = collect_circuit_breaker(self.breaker_file)
            if cb is None and self.breaker_file.exists():
                return self.block("breaker_error")
            if cb and cb["active"] and (cb["expires_at_ts"] <= 0 or cb["expires_at_ts"] > time.time()):
                return self.block("breaker")
        return self.reason

    def allow_amend(self, breaker_check) -> bool:
        if self.check_breaker():
            return False
        try:
            tripped, _ = breaker_check()
        except Exception as exc:
            _logger.warning("Cannot verify breaker before reprice (%s)", type(exc).__name__)
            self.block("breaker_error")
            return False
        if tripped:
            self.block("breaker")
            return False
        return True

    def check_protection(self, client, env, rows) -> str:
        """Check after position maintenance, even with no new entry signals."""
        positions = position_sizes(rows)
        if positions is None or env.identity != self.account or not env.configured:
            return self.block("health_account")
        return self._check_stops(client, env, positions)

    def _check_stops(self, client, env, positions) -> str:
        if positions:
            try:
                orders = client.pending_algo_orders(ord_type="conditional,oco", env=env)
                if not _covered(positions, orders):
                    return self.block("health_protection")
            except Exception as exc:
                _logger.warning("Stop verification failed (%s)", type(exc).__name__)
                return self.block("health_protection")
        return self.reason

    def check_candidates(self, factors, decisions) -> str:
        for factor in factors:
            symbol = factor.get("instId")
            decision = ((decisions or {}).get(symbol) or {}).get("decision") or {}
            if not isinstance(decision, dict) or str(decision.get("action")).upper() not in {"BUY_LONG", "SELL_SHORT"}:
                continue
            expiry = factor.get("market_expiry_ms")
            if (factor.get("market_data_valid") is not True or type(expiry) is not int
                    or expiry <= int(time.time() * 1000)):
                return self.block("health_market")
            self._expiry_ms = min(self._expiry_ms or expiry, expiry)
            self._expected[symbol] = None
            if factor.get("position"):
                expected = position_sizes([factor["position"]])
                if not expected or symbol not in expected:
                    return self.block("health_account")
                self._expected.update(expected)
        return self.reason

    def check_account(self, client, env, symbol: str, margin: Any) -> str:
        if self.check_breaker():
            return self.reason
        try:
            if not self.account or env.identity != self.account or not env.configured or symbol not in self._expected:
                return self.block("health_account")
            self._symbol = symbol
            self._account_read_ms = int(time.time() * 1000)
            available = available_usdt(client.balances(env=env))
            if available is None or not 0 < _number(margin) <= available:
                return self.block("health_account")
            rows = client.positions(env=env)
            positions = position_sizes(rows)
            if positions is None or positions.get(symbol) != self._expected.get(symbol):
                return self.block("health_account")
        except Exception as exc:
            _logger.warning("Entry verification failed (%s)", type(exc).__name__, extra={"reason_code": "health_account"})
            return self.block("health_account")
        return self._check_stops(client, env, positions)

    def check_quote(self, tick, env, venue: str) -> str:
        now_ms = int(time.time() * 1000)
        if self.check_breaker():
            return self.reason
        if env.identity != self.account or venue != env.venue or not 0 <= now_ms - self._account_read_ms <= ACCOUNT_MAX_AGE_MS:
            return self.block("health_account")
        if now_ms >= self._expiry_ms:
            return self.block("health_market")
        if (not isinstance(tick, dict) or tick.get("instId", self._symbol) != self._symbol
                or tick.get("venue", venue) != venue or _number(tick.get("last")) <= 0
                or not 0 < _number(tick.get("bidPx")) <= _number(tick.get("askPx"))
                or not now_ms - QUOTE_MAX_AGE_MS <= _number(tick.get("ts")) <= now_ms):
            return self.block("health_quote")
        return ""
