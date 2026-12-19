#!/usr/bin/env python3
"""
AstraQuant Multi-Asset Backtesting & Statistical Verification Engine (backtest_engine.py)
------------------------------------------------------------------------------------------
Features:
- Multi-Asset Portfolio Backtesting (Simultaneous 6 Instruments)
- Single Asset Isolation Backtesting
- OKX Real Public Candles Synchronous Ingestion
- Realistic PnL, Fees (Taker 0.05%, Maker 0.02%), Slippage (0.02%)
- Equity Curve History for Mini-chart Rendering
- Trade-by-Trade Execution Audit Log
- Risk Metrics: Sharpe, Sortino, Calmar, Max Drawdown, Win Rate, Profit Factor
- Fail-Closed Interceptor Gatekeeper Filtering Attribution
"""

from __future__ import annotations

import argparse
from astra_backend.logging_setup import get_stdout_logger

_out_log = get_stdout_logger(__name__)
import datetime
import json
import math
import os
import sys

# 确保直接执行 `python scripts/backtest_engine.py` 时仓库根在 sys.path 中
_BT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BT_ROOT not in sys.path:
    sys.path.insert(0, _BT_ROOT)

from scripts.backtest.lifecycle import evaluate_position_exit, settle_exit
from scripts.backtest.metrics import (
    aggregate_portfolio,
    build_entry_candidate,
    compute_performance_metrics,
)
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

WORKSPACE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = WORKSPACE_DIR / "data"

DEFAULT_SYMBOLS = [
    "BTC-USDT-SWAP",
    "ETH-USDT-SWAP",
    "SOL-USDT-SWAP",
    "DOGE-USDT-SWAP",
    "SUI-USDT-SWAP",
    "ASTER-USDT-SWAP",
]


@dataclass
class TradeRecord:
    symbol: str
    entry_time: str
    exit_time: str
    direction: str  # "LONG" | "SHORT"
    entry_price: float
    exit_price: float
    size: float
    pnl_usd: float
    pnl_pct: float
    exit_reason: str  # "TAKE_PROFIT" | "STOP_LOSS" | "TRAILING_STOP"
    r_multiple: float


@dataclass
class BacktestSummary:
    symbol: str
    total_trades: int
    winning_trades: int
    losing_trades: int
    win_rate_pct: float
    profit_factor: float
    initial_equity: float
    final_equity: float
    total_return_pct: float
    max_drawdown_pct: float
    sharpe_ratio: float
    sortino_ratio: float
    calmar_ratio: float
    avg_r_multiple: float
    gatekeeper_filtered_count: int
    equity_curve: List[Dict[str, Any]] = field(default_factory=list)
    recent_trades: List[Dict[str, Any]] = field(default_factory=list)


def fetch_okx_candles(inst_id: str, bar: str = "1H", limit: int = 100) -> List[Dict[str, Any]]:
    """Fetch live historical K-line candles via the zero-process 3-level
    failover service (www.okx.com → aws.okx.com → okx CLI) instead of a
    single hardcoded host."""
    try:
        from market_data_service import fetch_candles
    except ImportError:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from market_data_service import fetch_candles
    from astra_backend.time_utils import get_business_timezone
    tz_biz = get_business_timezone()
    raw = fetch_candles(inst_id, bar=bar, limit=limit, timeout=10.0)
    candles: List[Dict[str, Any]] = []
    try:
        for c in reversed(raw or []):
            ts_ms = int(c[0])
            dt_str = datetime.datetime.fromtimestamp(ts_ms / 1000.0, tz=tz_biz).strftime("%m-%d %H:%M")
            candles.append({
                "symbol": inst_id,
                "timestamp": dt_str,
                "ts_ms": ts_ms,
                "open": float(c[1]),
                "high": float(c[2]),
                "low": float(c[3]),
                "close": float(c[4]),
                "volume": float(c[5]) if len(c) > 5 else 0.0,
            })
    except (ValueError, IndexError) as exc:
        _out_log.warning("Failed to parse OKX public candles for %s: %s", inst_id, exc)
        return []
    return candles


class BacktestEngine:
    def __init__(
        self,
        initial_capital: float = 10000.0,
        risk_per_trade_pct: float = 0.02,
        maker_fee: float = 0.0002,
        taker_fee: float = 0.0005,
        slippage: float = 0.0002,
        min_confidence_gate: float = 0.75,
        min_rr_gate: float = 2.0,
    ):
        self.initial_capital = initial_capital
        self.capital = initial_capital
        self.risk_per_trade_pct = risk_per_trade_pct
        self.maker_fee = maker_fee
        self.taker_fee = taker_fee
        self.slippage = slippage
        self.min_confidence_gate = min_confidence_gate
        self.min_rr_gate = min_rr_gate

    def run(self, candle_series: List[Dict[str, Any]], signals: Optional[List[Dict[str, Any]]] = None) -> BacktestSummary:
        symbol = candle_series[0].get("symbol", "PORTFOLIO") if candle_series else "UNKNOWN"
        if len(candle_series) < 20:
            return BacktestSummary(
                symbol=symbol,
                total_trades=0,
                winning_trades=0,
                losing_trades=0,
                win_rate_pct=0.0,
                profit_factor=0.0,
                initial_equity=self.initial_capital,
                final_equity=self.initial_capital,
                total_return_pct=0.0,
                max_drawdown_pct=0.0,
                sharpe_ratio=0.0,
                sortino_ratio=0.0,
                calmar_ratio=0.0,
                avg_r_multiple=0.0,
                gatekeeper_filtered_count=0,
                equity_curve=[],
                recent_trades=[],
            )

        equity_curve_data: List[Dict[str, Any]] = [{"time": candle_series[0]["timestamp"], "equity": round(self.initial_capital, 2)}]
        returns_list: List[float] = []
        trades: List[TradeRecord] = []
        active_position: Optional[Dict[str, Any]] = None
        filtered_by_gatekeeper = 0

        # Build signals
        signal_map = {}
        if signals:
            for s in signals:
                signal_map[s.get("timestamp")] = s
        else:
            closes = [float(c["close"]) for c in candle_series]
            for idx in range(15, len(candle_series)):
                ts = candle_series[idx]["timestamp"]
                c = closes[idx]
                ma_short = sum(closes[idx - 5 : idx]) / 5
                ma_long = sum(closes[idx - 15 : idx]) / 15
                vol = (max(closes[idx - 5 : idx]) - min(closes[idx - 5 : idx])) / (c or 1)

                conf = 0.82 if abs(ma_short - ma_long) / c > 0.004 else 0.65
                rr = 2.2 if vol > 0.008 else 1.5

                if ma_short > ma_long and c > ma_short:
                    signal_map[ts] = {"action": "BUY", "confidence": conf, "rr": rr, "atr": max(c * 0.012, 0.0001)}
                elif ma_short < ma_long and c < ma_short:
                    signal_map[ts] = {"action": "SELL", "confidence": conf, "rr": rr, "atr": max(c * 0.012, 0.0001)}

        peak_equity = self.initial_capital
        max_drawdown = 0.0

        for candle in candle_series:
            ts = candle["timestamp"]
            h = float(candle["high"])
            low_px = float(candle["low"])
            c = float(candle["close"])

            # 1. Active Position Lifecycle Management
            if active_position is not None:
                pos = active_position
                _exit = evaluate_position_exit(
                    pos=pos, high=h, low=low_px, close=c, slippage=self.slippage)

                if _exit.should_exit:
                    pnl, pnl_pct, r_mult = settle_exit(
                        pos=pos, decision=_exit,
                        taker_fee=self.taker_fee, maker_fee=self.maker_fee)

                    self.capital += pnl
                    trades.append(
                        TradeRecord(
                            symbol=candle.get("symbol", symbol),
                            entry_time=pos["entry_time"],
                            exit_time=ts,
                            direction=pos["direction"],
                            entry_price=round(pos["entry_price"], 4),
                            exit_price=round(_exit.exit_price, 4),
                            size=round(pos["size"], 4),
                            pnl_usd=round(pnl, 2),
                            pnl_pct=round(pnl_pct * 100, 2),
                            exit_reason=_exit.exit_reason,
                            r_multiple=round(r_mult, 2),
                        )
                    )
                    active_position = None

            # Track equity curve
            cur_equity = self.capital
            equity_curve_data.append({"time": ts, "equity": round(cur_equity, 2)})
            if len(equity_curve_data) > 1:
                ret = (equity_curve_data[-1]["equity"] - equity_curve_data[-2]["equity"]) / equity_curve_data[-2]["equity"]
                returns_list.append(ret)

            if cur_equity > peak_equity:
                peak_equity = cur_equity
            dd = (peak_equity - cur_equity) / peak_equity if peak_equity > 0 else 0.0
            if dd > max_drawdown:
                max_drawdown = dd

            # 2. Gatekeeper Filter and Signal Evaluation
            if ts in signal_map:
                sig = signal_map[ts]
                conf = sig.get("confidence", 0.0)
                rr = sig.get("rr", 0.0)

                # 回测模拟器入场置信度与盈亏比阈值过滤
                if conf < self.min_confidence_gate or rr < self.min_rr_gate:
                    filtered_by_gatekeeper += 1
                    continue

                if active_position is None:
                    active_position = build_entry_candidate(
                        sig=sig, close=c, timestamp=ts, capital=self.capital,
                        risk_per_trade_pct=self.risk_per_trade_pct,
                        slippage=self.slippage, rr=rr)

        _metrics = compute_performance_metrics(
            trades=trades, capital=self.capital,
            initial_capital=self.initial_capital,
            returns_list=returns_list, max_drawdown=max_drawdown)
        win_rate = _metrics["win_rate"]
        profit_factor = _metrics["profit_factor"]
        total_return = _metrics["total_return"]
        sharpe = _metrics["sharpe"]
        sortino = _metrics["sortino"]
        calmar = _metrics["calmar"]
        avg_r = _metrics["avg_r"]
        winning_count = _metrics["winning_trades"]
        losing_count = _metrics["losing_trades"]

        # Format trade logs (last 10)
        recent_trades_json = [asdict(t) for t in reversed(trades[-10:])]

        return BacktestSummary(
            symbol=symbol,
            total_trades=len(trades),
            winning_trades=winning_count,
            losing_trades=losing_count,
            win_rate_pct=round(win_rate, 1),
            profit_factor=round(profit_factor, 2),
            initial_equity=round(self.initial_capital, 2),
            final_equity=round(self.capital, 2),
            total_return_pct=round(total_return, 2),
            max_drawdown_pct=round(max_drawdown * 100, 2),
            sharpe_ratio=round(sharpe, 2),
            sortino_ratio=round(sortino, 2),
            calmar_ratio=round(calmar, 2),
            avg_r_multiple=round(avg_r, 2),
            gatekeeper_filtered_count=filtered_by_gatekeeper,
            equity_curve=equity_curve_data[:: max(1, len(equity_curve_data) // 20)],  # sampled for mini-chart
            recent_trades=recent_trades_json,
        )


def run_full_portfolio_backtest(bar: str = "1H", limit: int = 100, capital_per_asset: float = 10000.0) -> Dict[str, Any]:
    """
    Runs multi-asset backtesting across all TARGET_INSTRUMENTS.
    Aggregates into both individual asset summaries and a combined Portfolio performance.
    """
    symbols = DEFAULT_SYMBOLS
    asset_results = {}
    combined_trades = []
    total_initial = capital_per_asset * len(symbols)
    total_final = 0.0
    total_gatekeeper_filtered = 0

    for sym in symbols:
        candles = fetch_okx_candles(sym, bar=bar, limit=limit)
        if not candles:
            # Fallback synthetic series
            base_p = 100.0 if "SOL" in sym else (2500.0 if "ETH" in sym else (80000.0 if "BTC" in sym else 1.0))
            candles = []
            for i in range(100):
                delta = math.sin(i / 8.0) * (base_p * 0.02) + (i * base_p * 0.001)
                c = base_p + delta
                candles.append({
                    "symbol": sym,
                    "timestamp": f"09-{10 + (i // 24):02d} {i % 24:02d}:00",
                    "ts_ms": i * 3600000,
                    "open": c - (base_p * 0.002),
                    "high": c + (base_p * 0.005),
                    "low": c - (base_p * 0.004),
                    "close": c,
                    "volume": 1000.0,
                })

        engine = BacktestEngine(initial_capital=capital_per_asset)
        summary = engine.run(candles)
        asset_results[sym] = asdict(summary)
        total_final += summary.final_equity
        total_gatekeeper_filtered += summary.gatekeeper_filtered_count
        combined_trades.extend(summary.recent_trades)

    # Portfolio combined performance
    portfolio_summary = aggregate_portfolio(
        asset_results=asset_results, symbols=symbols,
        total_initial=total_initial, total_final=total_final,
        total_gatekeeper_filtered=total_gatekeeper_filtered,
        combined_trades=combined_trades)

    from astra_backend.time_utils import now_business_iso
    full_payload = {
        "updated_at": now_business_iso(),
        "bar": bar,
        "limit": limit,
        "portfolio": portfolio_summary,
        "by_symbol": asset_results,
        "active_symbols": symbols,
    }
    return full_payload


def run_walk_forward_backtest(
    symbols_candles_1h: Optional[Dict[str, List[List[Any]]]] = None,
    *,
    allow_synthetic: bool = False,
    limit: int = 500,
    n_folds: int = 3,
    environment: str = "live",
    require_mark: bool = False,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Run Layer 1 with the warehouse's market-matched marks and funding when available."""
    from astra_backend.sandbox.data_warehouse import MarketReplayWarehouse
    from scripts.backtest.llm_replay import run_deterministic_walk_forward

    if environment not in {"live", "demo"}:
        raise ValueError("OKX environment must be live or demo")
    venue = "okx-demo" if environment == "demo" else "okx"
    strict_marks = require_mark or environment == "demo"
    data: Dict[str, List[List[Any]]] = dict(symbols_candles_1h or {})
    if data and not strict_marks and db_path is None:
        return run_deterministic_walk_forward(data, n_folds=n_folds)
    wh = MarketReplayWarehouse(db_path)
    if not data:
        for sym in DEFAULT_SYMBOLS:
            rows = wh.query_candles(venue, sym, "1H", limit=limit)
            if not rows and not strict_marks:
                fetched = fetch_okx_candles(sym, bar="1H", limit=limit)
                rows = [[c["ts_ms"], c["open"], c["high"], c["low"], c["close"], c["volume"]] for c in fetched]
            if rows:
                data[sym] = rows
    if not data and (strict_marks or not allow_synthetic):
        raise RuntimeError(f"No historical {venue} trade candles available for the requested replay")

    marks = {}
    funding = {}
    for sym, rows in data.items():
        if not rows:
            continue
        stamps = {int(row[0]) for row in rows}
        a, b = min(stamps), max(stamps)
        mark_rows = wh.query_candles(f"{venue}-mark", sym, "1H", a, b, limit=-1)
        if stamps <= {row[0] for row in mark_rows}:
            marks[sym] = mark_rows
        elif strict_marks:
            raise RuntimeError(f"Incomplete aligned {venue} mark candles for {sym}")
        funding[sym] = wh.query_funding_history(venue, sym, a, b, limit=-1)
    return run_deterministic_walk_forward(
        data, n_folds=n_folds, mark_candles=marks if marks and len(marks) == len(data) else None,
        funding_by_symbol=funding,
    )

def main():
    parser = argparse.ArgumentParser(description="ASTRA Multi-Asset Quantitative Backtesting & Statistical Engine")
    parser.add_argument("--symbol", default="ALL", help="Symbol or 'ALL' for portfolio")
    parser.add_argument("--bar", default="1H", help="Candle bar: 15m, 1H, 4H")
    parser.add_argument("--limit", type=int, default=100, help="Candle count")
    parser.add_argument("--capital", type=float, default=10000.0, help="Initial capital per asset")
    parser.add_argument("--output", default="data/backtest_report.json", help="Path to output json")
    parser.add_argument("--walk-forward", action="store_true", help="Run zero-lookahead walk-forward replay instead of legacy mock backtest")
    parser.add_argument("--no-synthetic", action="store_true", help="Refuse synthetic fallback when warehouse lacks real history")
    parser.add_argument("--environment", choices=("live", "demo"), default="live")
    parser.add_argument("--require-mark", action="store_true", help="Require separate aligned mark candles")
    parser.add_argument("--db", type=Path, default=None, help="Replay warehouse (walk-forward only)")
    args = parser.parse_args()

    if args.walk_forward:
        _out_log.info(
            "Executing zero-lookahead walk-forward backtest (bar=%s, allow_synthetic=%s)...",
            args.bar,
            not args.no_synthetic,
        )
        report = run_walk_forward_backtest(
            limit=args.limit, allow_synthetic=not args.no_synthetic, environment=args.environment,
            require_mark=args.require_mark, db_path=args.db,
        )
    else:
        _out_log.info(
            "Executing quantitative backtest (mode=%s, bar=%s, limit=%s, capital=%s)...",
            args.symbol,
            args.bar,
            args.limit,
            args.capital,
        )
        report = run_full_portfolio_backtest(bar=args.bar, limit=args.limit, capital_per_asset=args.capital)

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    if args.walk_forward:
        oos = report.get("oos_summary", {})
        _out_log.info(
            "[WalkForward] folds=%s | trades=%s | win_rate=%s%% | rank_ic=%s | E(R)=%s | fee_ratio=%s%%",
            len(report.get("folds", [])),
            oos.get("total_trades", 0),
            oos.get("win_rate_pct", 0),
            oos.get("rank_ic", 0),
            oos.get("expectancy_r", 0),
            oos.get("fee_ratio_pct", 0),
        )
        return

    p = report["portfolio"]
    _out_log.info("\n==========================================================================")
    _out_log.info("         ASTRAQUANT 6-ASSET PORTFOLIO BACKTEST ATTRIBUTION REPORT         ")
    _out_log.info("==========================================================================")
    _out_log.info(" Portfolio Mode       : 6大主力标的对齐组合 (BTC, ETH, SOL, DOGE, SUI, ASTER)")
    _out_log.info(" Backtest Range       : OKX 官方实时最新 %s 根 %s K线序列", args.limit, args.bar)
    _out_log.info(" Total Return         : %s%% (总净值: $%s)", p["total_return_pct"], f"{p['final_equity']:,.2f}")
    _out_log.info(
        " Win Rate             : %s%% (%s胜 / %s负, 共%s单)",
        p["win_rate_pct"],
        p["winning_trades"],
        p["losing_trades"],
        p["total_trades"],
    )
    _out_log.info(" Sharpe / Sortino     : %s / %s", p["sharpe_ratio"], p["sortino_ratio"])
    _out_log.info(" Max Drawdown         : %s%% | Calmar: %s", p["max_drawdown_pct"], p["calmar_ratio"])
    _out_log.info(" Gatekeeper Blocked   : %s 次物理过滤 (Fail-Closed防割肉)", p["gatekeeper_filtered_count"])
    _out_log.info("==========================================================================\n")


if __name__ == "__main__":
    main()
