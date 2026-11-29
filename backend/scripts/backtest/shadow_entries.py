"""Compare archived model entries against cost-aware structural pullbacks offline."""
from __future__ import annotations

import argparse
import json
import math
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from statistics import mean

from astra_backend.exchanges.base import canonical_base
from astra_backend.sandbox.data_warehouse import DEFAULT_DB_PATH, MarketReplayWarehouse
from astra_backend.sandbox.replay import PointInTimeReplayEngine


FEE = 0.0005
MARKET_SLIPPAGE = 0.0005
STOP_SLIPPAGE = 0.0036
MINUTE = 60_000
ENTRY_TTL = 90 * MINUTE
MAX_HOLD = 240 * MINUTE


def _price(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) and number > 0 else 0.0


def _payoff(entry, stop, target, direction):
    stop_fill = stop * (1 - direction * STOP_SLIPPAGE)
    target_fill = target * (1 - direction * MARKET_SLIPPAGE)
    risk = direction * (entry - stop_fill) + FEE * (entry + stop_fill)
    reward = direction * (target_fill - entry) - FEE * (entry + target_fill)
    return risk, reward


def build_entry_comparison(decision, anchors, *, price, min_rr, min_stop_atr, atr, atr_floor_ratio, precision):
    """Freeze both plans from the same decision and information available at that time."""
    action = decision.get("action")
    if action not in {"BUY_LONG", "SELL_SHORT"}:
        return None
    direction = 1 if action == "BUY_LONG" else -1
    entry = _price(decision.get("entry_price"))
    stop = _price(decision.get("stop_loss_price"))
    target = _price(decision.get("take_profit_price"))
    price = _price(price)
    if not (entry and stop and target and direction * stop < direction * entry < direction * target):
        return None

    def quote(entry_px, target_px):
        risk, reward = _payoff(entry_px, stop, target_px, direction)
        return {"side": "buy" if direction == 1 else "sell", "entry": entry_px, "stop": stop,
                "target": target_px, "unit_risk": risk, "net_rr": reward / risk}

    baseline = quote(entry, target)
    result = {"baseline": baseline, "structure": None, "min_net_rr": min_rr,
              "cost_model": {"fee": FEE, "target_slippage": MARKET_SLIPPAGE, "stop_slippage": STOP_SLIPPAGE}}
    side = "high" if direction == 1 else "low"
    levels = {_price(anchors.get(f"swing_{side}_{window}")) for window in ("1h_15", "1h_48", "4h")}
    levels = {x for x in levels if x and direction * x > direction * stop}
    if not levels or not price:
        return {**result, "reason": "missing_structure_or_price"}

    # A pullback can cross another known swing level. Use that nearer obstacle
    # as the target and solve again, without pushing the original target away.
    x = min(direction * entry, direction * price)
    signed_levels = sorted(direction * level for level in levels)
    tick_scale = 10 ** min(12, max(0, int(precision)))
    stop_fill = stop * (1 - direction * STOP_SLIPPAGE)
    while True:
        obstacle = next((level for level in signed_levels if level > x), None)
        if obstacle is None:
            return {**result, "reason": "no_target_ahead"}
        target_x = min(obstacle, direction * target)
        capped_target = direction * target_x
        target_fill = capped_target * (1 - direction * MARKET_SLIPPAGE)
        bound = ((direction - FEE) * (target_fill + min_rr * stop_fill)
                 / ((1 + min_rr) * (1 + direction * FEE)))
        updated = math.floor(min(x, bound) * tick_scale) / tick_scale
        if updated <= direction * stop:
            return {**result, "reason": "no_entry_after_costs"}
        if not any(updated < level <= x for level in signed_levels):
            candidate = direction * updated
            break
        x = updated

    distance = direction * (candidate - stop)
    minimum_stop = max(_price(atr), candidate * atr_floor_ratio) * min_stop_atr
    if distance + 1e-9 < minimum_stop:
        return {**result, "reason": "stop_below_minimum"}
    if updated >= target_x:
        return {**result, "reason": "no_entry_after_costs"}
    return {**result, "structure": quote(candidate, capped_target), "reason": "limit_candidate"}


def run_shadow_comparison(warehouse, *, start_ts_ms, end_ts_ms, environment="demo", risk_usdt=100.0):
    """Replay two fixed entry policies over the same complete minute windows."""
    if environment not in {"live", "demo"} or not math.isfinite(risk_usdt) or risk_usdt <= 0:
        raise ValueError("Select live/demo and a positive USDT risk budget")
    venue = "okx-demo" if environment == "demo" else "okx"
    snapshots = warehouse.query_market_snapshots(start_ts_ms=start_ts_ms, end_ts_ms=end_ts_ms, limit=-1)
    rows = [r for r in snapshots if isinstance(r["payload"], dict) and r["payload"].get("environment") == environment
            and r["payload"].get("entry_comparison")]
    if not rows:
        raise ValueError("No archived shadow entry comparisons for this environment and interval")

    markets = {}
    marks = {}
    funding = {}
    plans = defaultdict(dict)
    excluded = Counter()
    for symbol in sorted({r["symbol"] for r in rows}):
        trades = warehouse.query_candles(venue, symbol, "1m", start_ts_ms - MINUTE, end_ts_ms, limit=-1)
        mark = warehouse.query_candles(f"{venue}-mark", symbol, "1m", start_ts_ms - MINUTE, end_ts_ms, limit=-1)
        available = {c[0] for c in trades} & {c[0] for c in mark}
        for row in (r for r in rows if r["symbol"] == symbol):
            # Candle timestamps are opens. The first callback at or after the
            # archived instant submits after that candle, before its successor.
            at = ((row["ts_ms"] + MINUTE - 1) // MINUTE) * MINUTE - MINUTE
            expires_at = at + MINUTE + ENTRY_TTL
            if any(t not in available for t in range(at, expires_at + MAX_HOLD, MINUTE)):
                excluded["incomplete_price_window"] += 1
                continue
            if symbol in plans[at]:
                excluded["multiple_decisions_in_minute"] += 1
            plans[at][symbol] = (row["payload"]["entry_comparison"], expires_at)
        markets[symbol] = [c for c in trades if c[0] in available]
        marks[symbol] = [c for c in mark if c[0] in available]
        funding[symbol] = warehouse.query_funding_history(venue, symbol, start_ts_ms, end_ts_ms, limit=-1)

    if not plans:
        raise ValueError("No complete, aligned last-trade and mark-price windows for the archived decisions")

    def run_arm(name, stop_slippage):
        submitted = 0
        def strategy(adapter, ts):
            nonlocal submitted
            signals = []
            positions = {p["base"] for p in adapter.positions()}
            open_orders = getattr(adapter, "open_orders", None)
            if open_orders is None:
                raise TypeError("Shadow replay requires an adapter that reports pending orders")
            for symbol, (comparison, expiry) in plans.get(ts, {}).items():
                quote = comparison[name]
                if not quote or canonical_base(symbol) in positions or open_orders(symbol):
                    continue
                submitted += 1
                signals.append({
                    "symbol": symbol, "side": quote["side"], "order_type": "limit",
                    "price": quote["entry"], "sl_px": quote["stop"], "tp_px": quote["target"],
                    "contracts": risk_usdt / quote["unit_risk"], "expires_at_ms": expiry,
                    "max_hold_ms": MAX_HOLD,
                })
            return signals

        engine = PointInTimeReplayEngine(maker_fee=FEE, taker_fee=FEE, slippage=MARKET_SLIPPAGE,
                                        stop_slippage=stop_slippage)
        metrics = engine.run_replay(markets, strategy, bar="1m", mark_candles=marks, funding_by_symbol=funding)
        returns = sorted(t["net_pnl"] / risk_usdt for t in metrics.trades)
        return {"submitted": submitted, "fills": metrics.total_trades,
                "net_usdt": sum(t["net_pnl"] for t in metrics.trades),
                "mean_net_r": mean(returns) if returns else None,
                "p05_net_r": returns[math.floor((len(returns) - 1) * .05)] if returns else None,
                "max_drawdown_pct": metrics.max_drawdown_pct,
                "funding_events": metrics.funding_events_used}

    reasons = Counter(comparison["reason"] for group in plans.values() for comparison, _ in group.values())
    return {
        "environment": environment, "decisions": sum(map(len, plans.values())), "excluded": dict(excluded),
        "entry_reasons": dict(reasons),
        "symbols_with_funding_events": sorted(s for s, events in funding.items() if events),
        "execution_model": "mark_trigger_last_trade_close_proxy",
        "scenarios": {str(bps): {name: run_arm(name, bps / 10000) for name in ("baseline", "structure")}
                      for bps in (36, 50, 100)},
    }


def _epoch(value):
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise argparse.ArgumentTypeError("Include a timezone offset, for example +08:00")
    return int(dt.timestamp() * 1000)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--environment", choices=("live", "demo"), default="demo")
    parser.add_argument("--since", type=_epoch, required=True, help="Interval start, ISO-8601 with offset")
    parser.add_argument("--until", type=_epoch, required=True, help="End of available minute data, ISO-8601 with offset")
    parser.add_argument("--risk-usdt", type=float, default=100.0)
    args = parser.parse_args()
    try:
        result = run_shadow_comparison(MarketReplayWarehouse(args.db), start_ts_ms=args.since,
                                       end_ts_ms=args.until, environment=args.environment, risk_usdt=args.risk_usdt)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
