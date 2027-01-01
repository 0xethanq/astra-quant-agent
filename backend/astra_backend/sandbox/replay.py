"""Point-in-Time Backtest & Decision Replay Engine with strict look-ahead isolation."""
from __future__ import annotations

import bisect
import math
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, List, Optional

from astra_backend.exchanges.base import canonical_base
from astra_backend.sandbox.adapter import SandboxExchangeAdapter
import logging
_logger = logging.getLogger(__name__)


_BAR_DURATION_MS = {
    "1m": 60_000,
    "5m": 5 * 60_000,
    "15m": 15 * 60_000,
    "30m": 30 * 60_000,
    "1h": 60 * 60_000,
    "4h": 4 * 60 * 60_000,
    "1d": 24 * 60 * 60_000,
}


_BARS_PER_YEAR = {
    "1m": 365 * 24 * 60,
    "5m": 365 * 24 * 12,
    "15m": 365 * 24 * 4,
    "30m": 365 * 24 * 2,
    "1h": 365 * 24,
    "4h": 365 * 6,
    "1d": 365,
}


@dataclass
class ReplayMetrics:
    total_trades: int = 0
    winning_trades: int = 0
    losing_trades: int = 0
    win_rate_pct: float = 0.0
    profit_factor: float = 0.0
    initial_equity: float = 10000.0
    final_equity: float = 10000.0
    total_return_pct: float = 0.0
    max_drawdown_pct: float = 0.0
    sharpe_ratio: float = 0.0
    sortino_ratio: float = 0.0
    calmar_ratio: float = 0.0
    avg_r_multiple: float = 0.0
    equity_curve: List[Dict[str, Any]] = field(default_factory=list)
    trades: List[Dict[str, Any]] = field(default_factory=list)
    trigger_price_source: str = "last_trade"
    funding_events_used: int = 0
    funding_symbols_supplied: int = 0
    fees_usdt: float = 0.0
    funding_usdt: float = 0.0
    action_counts: Dict[str, int] = field(default_factory=dict)
    intrabar_conflicts: int = 0
    intrabar_1m_resolved: int = 0
    cost_model_source: str = "default"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def dispatch_sandbox_signals(
    adapter: SandboxExchangeAdapter,
    signals: Optional[List[Dict[str, Any]]],
    action_counts: Dict[str, int],
    *,
    entries_only: bool = False,
) -> List[Dict[str, Any]]:
    """Execute replay/shadow signals in stage order (cancel -> manage -> entry) and return reversal watches."""
    if not signals:
        return []
    cancels: List[Dict[str, Any]] = []
    manages: List[Dict[str, Any]] = []
    entries: List[Dict[str, Any]] = []
    for sig in signals:
        if not isinstance(sig, dict):
            continue
        act_u = str(sig.get("action") or "").strip().upper()
        if act_u in {"CANCEL", "CANCEL_ORDER"}:
            if not entries_only:
                cancels.append(sig)
        elif act_u in {"CLOSE_MARKET", "REDUCE_PARTIAL", "UPDATE_SL", "UPDATE_TP", "UPDATE_SL_TP", "AMEND_PROTECTION"}:
            if not entries_only:
                manages.append(sig)
        else:
            entries.append(sig)

    cancel_fn = getattr(adapter, "cancel_order", None)
    for sig in cancels:
        sym = sig.get("symbol") or sig.get("instId") or sig.get("asset")
        if not sym or not callable(cancel_fn):
            continue
        res = cancel_fn(
            sym,
            order_id=sig.get("order_id") or sig.get("ordId"),
            client_order_id=sig.get("client_order_id"),
        )
        if isinstance(res, dict) and res.get("cancelled"):
            action_counts["CANCEL_ORDER"] = action_counts.get("CANCEL_ORDER", 0) + 1

    closed_for_reeval: List[Dict[str, Any]] = []
    close_fn = getattr(adapter, "fast_close_position", None)
    reduce_fn = getattr(adapter, "reduce_position", None)
    amend_fn = getattr(adapter, "amend_protection", None)

    for sig in manages:
        sym = sig.get("symbol") or sig.get("instId") or sig.get("asset")
        if not sym or canonical_base(sym) not in adapter._bar_bases:
            continue
        act_u = str(sig.get("action") or "").strip().upper()
        pos_side = sig.get("pos_side")
        if act_u == "CLOSE_MARKET" and callable(close_fn):
            try:
                close_res = close_fn(
                    sym,
                    pos_side=pos_side,
                    exit_reason=str(sig.get("exit_reason") or "AI_CLOSE_MARKET"),
                )
                if close_res.get("result"):
                    action_counts["CLOSE_MARKET"] = action_counts.get("CLOSE_MARKET", 0) + 1
                    if sig.get("reversal_watch"):
                        closed_for_reeval.append({
                            "symbol": sym,
                            "instId": sym,
                            "base": canonical_base(sym),
                            "closed_side": pos_side or close_res["result"][0].get("pos_side"),
                            "reason": sig.get("reason", ""),
                            "invalidation_triggered": bool(sig.get("invalidation_triggered")),
                        })
            except ValueError as exc:
                _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
        elif act_u == "REDUCE_PARTIAL" and callable(reduce_fn):
            red_res = reduce_fn(
                sym,
                pos_side=pos_side,
                reduce_pct=sig.get("reduce_pct"),
                contracts=sig.get("contracts"),
                exit_reason=str(sig.get("exit_reason") or "AI_REDUCE_PARTIAL"),
            )
            if isinstance(red_res, dict) and red_res.get("reduced"):
                action_counts["REDUCE_PARTIAL"] = action_counts.get("REDUCE_PARTIAL", 0) + 1
        elif act_u in {"UPDATE_SL", "UPDATE_TP", "UPDATE_SL_TP", "AMEND_PROTECTION"} and callable(amend_fn):
            changed = amend_fn(
                sym,
                pos_side=pos_side,
                sl_px=sig.get("stop_loss_price") or sig.get("sl_px") or sig.get("suggested_sl_price"),
                tp_px=sig.get("take_profit_price") or sig.get("tp_px") or sig.get("suggested_tp2_price"),
                tp1_px=sig.get("tp1_px") or sig.get("suggested_tp1_price"),
                tighten_only=bool(sig.get("tighten_only", False)),
            )
            if changed:
                action_counts[act_u] = action_counts.get(act_u, 0) + 1

    for sig in entries:
        sym = sig.get("symbol") or sig.get("instId") or sig.get("asset")
        if not sym or canonical_base(sym) not in adapter._bar_bases:
            continue
        act_u = str(sig.get("action", "")).upper()
        side = sig.get("side") or ("buy" if ("BUY" in act_u or "LONG" in act_u) else "sell")
        contracts = float(sig.get("contracts") or sig.get("size") or 0.1)
        price = float(sig.get("price") or sig.get("entry_price") or 0.0)
        order_type = str(sig.get("order_type", "market") or "market").strip().lower()
        pos_side = sig.get("pos_side") or ("long" if side == "buy" else "short")
        tp_px = sig.get("take_profit_price") or sig.get("tp_px")
        sl_px = sig.get("stop_loss_price") or sig.get("sl_px")

        result = adapter.place_order(
            symbol=sym,
            side=side,
            contracts=contracts,
            price=price if order_type in ("limit", "post_only") else None,
            order_type=order_type,
            pos_side=pos_side,
            leverage=sig.get("leverage", 3.0),
            margin_mode=sig.get("margin_mode"),
            atr=sig.get("atr", 0.0),
            initial_sl_px=float(sl_px) if sl_px else 0.0,
            tp1_px=float(sig.get("tp1_px") or 0.0),
            scale_out_ratio=float(sig.get("scale_out_ratio") or 0.50),
            be_offset_pct=float(sig.get("be_offset_pct") or 0.0030),
            time_stop_hours=float(sig.get("time_stop_hours") or 0.0),
            time_stop_band=float(sig.get("time_stop_band") or 0.15),
            time_stop_mult=float(sig.get("time_stop_mult") or 1.0),
            time_decay_stop_r=float(sig.get("time_decay_stop_r") or 0.55),
            attached_tp_px=float(tp_px) if tp_px else None,
            attached_sl_px=float(sl_px) if sl_px else None,
            expires_at_ms=sig.get("expires_at_ms"),
            max_hold_ms=sig.get("max_hold_ms"),
            entry_regime=sig.get("entry_regime"),
            is_chop=sig.get("is_chop"),
            playbook=sig.get("playbook"),
            decision_id=sig.get("decision_id"),
            strict_limit_fill=bool(sig.get("strict_limit_fill")),
            exit_policy=sig.get("exit_policy"),
            auto_tp1=bool(sig.get("auto_tp1", False)),
        )
        if isinstance(result, dict) and result.get("rejected"):
            action_counts["ENTRY_REJECTED"] = action_counts.get("ENTRY_REJECTED", 0) + 1
            continue
        action_key = "STAGE5_REEVAL_ENTRY" if entries_only else "ENTRY_ORDER"
        action_counts[action_key] = action_counts.get(action_key, 0) + 1

    return closed_for_reeval


class PointInTimeReplayEngine:
    """Orchestrates deterministic historical replay with SandboxExchangeAdapter."""

    def __init__(
        self,
        initial_balance: float = 10000.0,
        maker_fee: float = 0.0002,
        taker_fee: float = 0.0005,
        slippage: float = 0.0002,
        stop_slippage: Optional[float] = None,
        instrument_specs: Optional[Dict[str, Dict[str, Any]]] = None,
        margin_mode: str = "isolated",
        cost_model: Any = None,
    ) -> None:
        self.adapter = SandboxExchangeAdapter(
            initial_balance=initial_balance,
            maker_fee=maker_fee,
            taker_fee=taker_fee,
            slippage=slippage,
            stop_slippage=stop_slippage,
            instrument_specs=instrument_specs,
            margin_mode=margin_mode,
            cost_model=cost_model,
        )

    def _dispatch_signal_list(
        self,
        signals: Optional[List[Dict[str, Any]]],
        action_counts: Dict[str, int],
        *,
        entries_only: bool = False,
    ) -> List[Dict[str, Any]]:
        """Execute replay signals in stage order (cancel -> manage -> entry) and return reversal watches."""
        return dispatch_sandbox_signals(
            self.adapter, signals, action_counts, entries_only=entries_only,
        )

    def run_replay(
        self,
        symbols_candles: Dict[str, List[List[Any]]],
        strategy_step_fn: Callable[[SandboxExchangeAdapter, int], Optional[List[Dict[str, Any]]]],
        bar: str = "15m",
        *,
        mark_candles: Optional[Dict[str, List[List[Any]]]] = None,
        funding_by_symbol: Optional[Dict[str, List[Dict[str, Any]]]] = None,
        sub_bars_1m: Optional[Dict[str, List[List[Any]]]] = None,
        post_close_reeval_fn: Optional[Callable[[SandboxExchangeAdapter, int, List[Dict[str, Any]]], Optional[List[Dict[str, Any]]]]] = None,
    ) -> ReplayMetrics:
        """Run step-by-step point-in-time replay.

        symbols_candles: {
            "BTC": [[ts_0, o, h, l, c, v], [ts_1, o, h, l, c, v], ...],
            "ETH": [[ts_0, o, h, l, c, v], [ts_1, o, h, l, c, v], ...],
        }
        strategy_step_fn: (adapter, current_ts_ms) -> optional order signals
        """
        self.adapter.reset()
        mark_lookup = None if mark_candles is None else {
            canonical_base(sym): {int(row[0]): row for row in rows}
            for sym, rows in mark_candles.items()
        }
        settlements = {}
        for symbol, rows in (funding_by_symbol or {}).items():
            for row in rows:
                ts = int(row["ts_ms"])
                rate = row.get("realized_rate")
                if rate is None:
                    rate = row["funding_rate"]
                rate = float(rate)
                if ts <= 0 or not math.isfinite(rate):
                    raise ValueError(f"Invalid funding settlement for {symbol}")
                settlements[(ts, canonical_base(symbol))] = rate
        events = [(ts, symbol, settlements[ts, symbol]) for ts, symbol in sorted(settlements)]
        next_event = 0

        # Load full historical buffers into adapter
        for sym, candles in symbols_candles.items():
            self.adapter.set_historical_candles(sym, bar, candles)

        # Collect and sort all distinct simulation timestamps
        all_timestamps = set()
        candle_lookup: Dict[str, Dict[int, List[Any]]] = {}
        for sym, candles in symbols_candles.items():
            candle_lookup[sym] = {int(c[0]): c for c in candles}
            all_timestamps.update(candle_lookup[sym].keys())
            if mark_lookup is not None:
                missing = candle_lookup[sym].keys() - mark_lookup.get(canonical_base(sym), {}).keys()
                if missing:
                    raise ValueError(f"Missing {len(missing)} aligned mark candles for {sym}")

        sorted_ts = sorted(all_timestamps)
        if not sorted_ts:
            return ReplayMetrics(initial_equity=self.adapter.initial_balance, final_equity=self.adapter.initial_balance)

        equity_curve: List[Dict[str, Any]] = [{"ts_ms": sorted_ts[0], "equity": self.adapter.initial_balance}]
        peak_equity = self.adapter.initial_balance
        max_drawdown = 0.0
        equity_snapshots: List[float] = [self.adapter.initial_balance]
        action_counts: Dict[str, int] = {}

        # Pre-index chronological 1m sub-bars per symbol for intrabar conflict disambiguation
        bar_ms = _BAR_DURATION_MS.get(str(bar).strip().lower(), 15 * 60_000)
        sub_index: Dict[str, tuple[List[int], List[Dict[str, Any]]]] = {}
        if sub_bars_1m:
            for sym, rows in sub_bars_1m.items():
                if not rows:
                    continue
                ordered = sorted(rows, key=lambda r: int(r[0]))
                ts_arr = [int(r[0]) for r in ordered]
                bar_dicts = [
                    {
                        "ts_ms": int(r[0]),
                        "open": float(r[1]),
                        "high": float(r[2]),
                        "low": float(r[3]),
                        "close": float(r[4]),
                    }
                    for r in ordered
                ]
                sub_index[canonical_base(sym)] = (ts_arr, bar_dicts)

        for ts in sorted_ts:
            # Build current snapshot across active instruments
            snapshot = {}
            marks = {} if mark_lookup is not None else None
            sub_snap: Optional[Dict[str, List[Dict[str, Any]]]] = {} if sub_index else None
            for sym, lookup in candle_lookup.items():
                if ts in lookup:
                    c = lookup[ts]
                    snapshot[sym] = {
                        "ts_ms": ts,
                        "open": float(c[1]),
                        "high": float(c[2]),
                        "low": float(c[3]),
                        "close": float(c[4]),
                        "volume": float(c[5]) if len(c) > 5 else 0.0,
                    }
                    if marks is not None and mark_lookup is not None:
                        mark = mark_lookup[canonical_base(sym)][ts]
                        marks[sym] = {key: float(value) for key, value in
                                      zip(("open", "high", "low", "close"), mark[1:5])}
                    if sub_snap is not None:
                        b_key = canonical_base(sym)
                        pair = sub_index.get(b_key)
                        if pair is not None:
                            ts_arr, bar_dicts = pair
                            lo_i = bisect.bisect_left(ts_arr, ts)
                            hi_i = bisect.bisect_left(ts_arr, ts + bar_ms)
                            if hi_i > lo_i:
                                sub_snap[sym] = bar_dicts[lo_i:hi_i]

            start = next_event
            while next_event < len(events) and events[next_event][0] <= ts:
                next_event += 1
            self.adapter.step(
                snapshot,
                mark_snapshot=marks,
                funding_events=events[start:next_event],
                sub_bars_snapshot=sub_snap,
            )

            # 2. Invoke strategy (isolated from future data: adapter only returns data <= ts)
            signals = strategy_step_fn(self.adapter, ts)
            closed_for_reeval = self._dispatch_signal_list(signals, action_counts, entries_only=False)
            if closed_for_reeval and post_close_reeval_fn is not None:
                reeval_signals = post_close_reeval_fn(self.adapter, ts, closed_for_reeval)
                if reeval_signals:
                    self._dispatch_signal_list(reeval_signals, action_counts, entries_only=True)

            # 3. Track Equity Curve & Drawdown
            current_eq = self.adapter.equity
            equity_snapshots.append(current_eq)
            peak_equity = max(peak_equity, current_eq)
            if peak_equity > 0:
                dd = (peak_equity - current_eq) / peak_equity * 100.0
                max_drawdown = max(max_drawdown, dd)
            equity_curve.append({"ts_ms": ts, "equity": current_eq})

        # Calculate institutional statistics
        final_equity = self.adapter.equity
        total_return_pct = round(((final_equity - self.adapter.initial_balance) / self.adapter.initial_balance) * 100.0, 2)

        trades = [t for t in self.adapter._trades if "net_pnl" in t]
        total_trades = len(trades)
        winning = [t for t in trades if t["net_pnl"] > 0]
        losing = [t for t in trades if t["net_pnl"] < 0]
        win_rate = round((len(winning) / total_trades) * 100.0, 2) if total_trades > 0 else 0.0

        gross_profit = sum(t["net_pnl"] for t in winning)
        gross_loss = abs(sum(t["net_pnl"] for t in losing))
        profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_profit > 0 else 0.0)

        # Sharpe, Sortino, Calmar (多周期年化 + 正确全样本 Sortino 分母 + 逐笔实现 avg_r)
        periods_per_year = float(_BARS_PER_YEAR.get(str(bar).strip().lower(), 365 * 24 * 4))
        returns = []
        for i in range(1, len(equity_snapshots)):
            prev = equity_snapshots[i - 1]
            returns.append((equity_snapshots[i] - prev) / prev if prev > 0 else 0.0)

        sharpe = 0.0
        sortino = 0.0
        if len(returns) >= 2:
            mean_ret = sum(returns) / len(returns)
            var = sum((r - mean_ret) ** 2 for r in returns) / len(returns)
            std_dev = math.sqrt(var)
            if std_dev > 1e-9:
                sharpe = round((mean_ret / std_dev) * math.sqrt(periods_per_year), 2)

            # Standard Sortino downside deviation: sum(min(0, r)^2) / N_total
            downside_var = sum(min(0.0, r) ** 2 for r in returns) / len(returns)
            downside_std = math.sqrt(downside_var)
            if downside_std > 1e-9:
                sortino = round((mean_ret / downside_std) * math.sqrt(periods_per_year), 2)

        calmar = round(total_return_pct / max_drawdown, 2) if max_drawdown > 0 else (99.0 if total_return_pct > 0 else 0.0)

        r_vals = [float(t["r_multiple"]) for t in trades if float(t.get("initial_risk_usd") or 0.0) > 0]
        if r_vals:
            avg_r = round(sum(r_vals) / len(r_vals), 2)
        elif losing:
            avg_r = round((gross_profit / (len(winning) or 1)) / (gross_loss / (len(losing) or 1)), 2)
        else:
            avg_r = 1.0 if winning else 0.0

        fees_usdt = round(sum(float(t.get("fee", 0.0)) + float(t.get("entry_fee", 0.0)) for t in trades), 6)
        funding_usdt = round(sum(float(t.get("funding_paid_usd", 0.0)) for t in trades), 6)

        return ReplayMetrics(
            total_trades=total_trades,
            winning_trades=len(winning),
            losing_trades=len(losing),
            win_rate_pct=win_rate,
            profit_factor=profit_factor,
            initial_equity=self.adapter.initial_balance,
            final_equity=final_equity,
            total_return_pct=total_return_pct,
            max_drawdown_pct=round(max_drawdown, 2),
            sharpe_ratio=sharpe,
            sortino_ratio=sortino,
            calmar_ratio=calmar,
            avg_r_multiple=avg_r,
            equity_curve=equity_curve,
            trades=trades,
            trigger_price_source="mark" if mark_candles is not None else "last_trade",
            funding_events_used=next_event,
            funding_symbols_supplied=sum(bool(rows) for rows in (funding_by_symbol or {}).values()),
            fees_usdt=fees_usdt,
            funding_usdt=funding_usdt,
            action_counts=action_counts,
            intrabar_conflicts=int(getattr(self.adapter, "_intrabar_conflicts", 0)),
            intrabar_1m_resolved=int(getattr(self.adapter, "_intrabar_1m_resolved", 0)),
            cost_model_source=str(getattr(self.adapter.cost_model, "source", "default") if self.adapter.cost_model is not None else "default"),
        )
