"""Sandbox Exchange Adapter: In-memory deterministic simulation matching BaseExchangeAdapter.

Enables zero-code switching between Live, Demo, and Backtesting/Sandbox environments
with zero look-ahead bias and realistic order execution models.
"""
from __future__ import annotations

import copy
import math
import time
from typing import Any, Dict, List, Optional

from astra_backend.exchanges.base import (
    BaseExchangeAdapter,
    ExchangeCapabilities,
    InstrumentSpec,
    canonical_base,
)
from scripts.trader.managed_exit_kernel import evaluate_managed_exit_step


class SandboxExchangeAdapter(BaseExchangeAdapter):
    """Deterministic in-memory exchange simulation adhering strictly to BaseExchangeAdapter."""

    capabilities = ExchangeCapabilities(
        venue="sandbox",
        display_name="ASTRA 离线高保真仿真沙箱",
        symbol_template="{base}-USDT-SWAP",
        quantity_unit="contracts",
        signed_size=False,
        supports_attached_tp_sl=True,
        trigger_price_default="last",
        max_candle_limit=1000,
        bar_case="lower",
        has_top_trader_ratio=True,
        has_taker_ratio=True,
        supports_account=True,
        supports_orders=True,
        mainland_ip_restricted=False,
        rate_limit_note="内存零延迟，无网络与限频瓶颈",
        order_id_type="string",
        native_amend=True,
        decimal_amount=True,
        position_modes=("net", "long_short"),
        conditional_family="attached",
        protection_semantics="沙箱内存原子挂单；按真实步进的高低价驱动 TP/SL 触发",
        adapter_execution_flag="ASTRA_SANDBOX_EXECUTION",
    )

    def __init__(
        self,
        initial_balance: float = 10000.0,
        maker_fee: float = 0.0002,
        taker_fee: float = 0.0005,
        slippage: float = 0.0002,
        stop_slippage: Optional[float] = None,
        environment: str = "sandbox",
        instrument_specs: Optional[Dict[str, Dict[str, Any]]] = None,
        maintenance_margin_rate: float = 0.005,
        margin_mode: str = "isolated",
        cost_model: Any = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.environment = environment
        self.initial_balance = float(initial_balance)
        self.maker_fee = float(maker_fee)
        self.taker_fee = float(taker_fee)
        self.slippage = float(slippage)
        self.stop_slippage = float(stop_slippage) if stop_slippage is not None else None
        self.cost_model = cost_model
        self.maintenance_margin_rate = max(0.001, float(maintenance_margin_rate))
        mode_norm = str(margin_mode or "isolated").strip().lower()
        self.margin_mode = mode_norm if mode_norm in {"isolated", "cross"} else "isolated"
        self._instrument_specs: Dict[str, Dict[str, Any]] = {}
        if isinstance(instrument_specs, dict):
            for k, v in instrument_specs.items():
                if isinstance(v, dict):
                    self._instrument_specs[canonical_base(k)] = dict(v)
        self.reset(self.initial_balance)

    def _maker_fee_for(self, base: str) -> float:
        if self.cost_model is not None:
            return float(self.cost_model.for_symbol(base).maker_fee)
        return self.maker_fee

    def _taker_fee_for(self, base: str) -> float:
        if self.cost_model is not None:
            return float(self.cost_model.for_symbol(base).taker_fee)
        return self.taker_fee

    def _slippage_for(self, base: str) -> float:
        if self.cost_model is not None:
            return float(self.cost_model.for_symbol(base).slippage)
        return self.slippage

    def _stop_slippage_for(self, base: str) -> float:
        if self.cost_model is not None:
            return float(self.cost_model.for_symbol(base).stop_slippage)
        return self.stop_slippage if self.stop_slippage is not None else self.slippage

    def _ct_val_for(self, base: str) -> float:
        spec = self._instrument_specs.get(canonical_base(base))
        if spec:
            try:
                ct = float(spec.get("ctVal") or spec.get("ct_val") or 1.0)
                if ct > 0:
                    return ct
            except (TypeError, ValueError):
                pass
        return 1.0

    def reset(self, initial_balance: Optional[float] = None) -> None:
        """Reset simulation state to fresh initial conditions."""
        if initial_balance is not None:
            self.initial_balance = float(initial_balance)
        self.cash = self.initial_balance
        self.sim_time_ms: int = 0
        self._has_sim_ts: bool = False
        self._positions: Dict[str, Dict[str, Any]] = {}
        self._open_orders: Dict[str, Dict[str, Any]] = {}
        self._algo_orders: Dict[str, Dict[str, Any]] = {}
        self._current_candles: Dict[str, Dict[str, Any]] = {}
        self._mark_candles: Dict[str, Dict[str, Any]] = {}
        self._sub_bars: Dict[str, List[Dict[str, Any]]] = {}
        self._bar_bases: set[str] = set()
        self._applied_funding: set[tuple[str, int]] = set()
        self._candle_history: Dict[str, List[List[Any]]] = {}
        self._funding_rates: Dict[str, float] = {}
        self._trades: List[Dict[str, Any]] = []
        self._order_counter: int = 1000
        self._algo_counter: int = 5000
        self._last_funding_slot: Optional[int] = None
        self._intrabar_conflicts: int = 0
        self._intrabar_1m_resolved: int = 0

    def set_funding_rate(self, symbol: str, rate: float) -> None:
        self._funding_rates[canonical_base(symbol)] = float(rate)

    # -------------------------------------------------------------------------
    # Simulation Feeding & Time Stepping
    # -------------------------------------------------------------------------
    def set_historical_candles(self, symbol: str, bar: str, candles: List[List[Any]]) -> None:
        """Pre-load historical candles for point-in-time querying [[ts, o, h, l, c, v], ...]."""
        base = canonical_base(symbol)
        key = f"{base}:{bar.lower()}"
        sorted_candles = sorted(candles, key=lambda x: int(x[0]))
        self._candle_history[key] = sorted_candles

    def step(
        self, candle_snapshot: Dict[str, Dict[str, Any]], *,
        mark_snapshot: Optional[Dict[str, Dict[str, Any]]] = None,
        funding_events: Optional[List[tuple[int, str, float]]] = None,
        sub_bars_snapshot: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    ) -> None:
        """Advance one bar. Scheduled funding at the open precedes intrabar orders.

        Separate market data uses mark OHLC to trigger protection and last-trade
        close as a market-fill proxy. A matching stop never receives a favorable
        recovery fill merely because price recovered later in its trigger bar.
        """
        now_marks = {canonical_base(s): c for s, c in (mark_snapshot or {}).items()}
        now_trades = {canonical_base(s): c for s, c in candle_snapshot.items()}
        self._sub_bars = {canonical_base(s): list(bars) for s, bars in (sub_bars_snapshot or {}).items() if bars}
        self._bar_bases = set(now_trades)
        for base, c in now_trades.items():
            ts_val = c.get("ts_ms", c.get("ts"))
            if ts_val is not None:
                ts_i = int(ts_val)
                self.sim_time_ms = ts_i if not self._has_sim_ts else max(self.sim_time_ms, ts_i)
                self._has_sim_ts = True
            if c.get("funding_rate") is not None:
                self._funding_rates[base] = float(c["funding_rate"])

        if funding_events is not None:
            self._apply_scheduled_funding(funding_events, now_marks or now_trades)

        self._current_candles.update(now_trades)
        for base in self._bar_bases:
            if base in now_marks:
                self._mark_candles[base] = now_marks[base]
            else:
                self._mark_candles.pop(base, None)
        self._check_protective_triggers()
        if funding_events is None:
            self._apply_funding_settlement()
        self._match_open_orders()

    def _apply_scheduled_funding(self, events, open_candles) -> None:
        for ts_ms, symbol, rate in events:
            base = canonical_base(symbol)
            key = (base, ts_ms)
            if ts_ms > self.sim_time_ms or key in self._applied_funding:
                continue
            self._applied_funding.add(key)
            self._funding_rates[base] = rate
            observed = self._mark_candles.get(base) or self._current_candles.get(base, {})
            bar = open_candles.get(base, observed) if ts_ms == self.sim_time_ms else observed
            at_open = float(bar.get("open") or 0.0)
            for pos in self._positions.values():
                if pos["base"] == base and pos["opened_ts_ms"] < ts_ms:
                    self._book_funding(pos, rate, at_open)

    def _book_funding(self, pos, rate: float, mark: float = 0.0) -> None:
        if rate == 0.0:
            return
        mark = mark or float(pos.get("mark_price") or pos["entry_price"])
        notional = float(pos["amount"]) * float(pos["ct_val"]) * mark
        funding_side = str(pos.get("posSide") or "net").lower()
        if funding_side == "net":
            signed_size = float(pos.get("size_signed") or 0.0)
            if not signed_size:
                return
            is_long = signed_size > 0.0
        else:
            is_long = {"long": True, "short": False}.get(funding_side)
            if is_long is None:
                return
        pnl = (-notional if is_long else notional) * rate
        self.cash += pnl
        pos["funding_paid_usd"] = float(pos.get("funding_paid_usd", 0.0)) + pnl

    def _apply_funding_settlement(self) -> None:
        # Compatibility for manual steps with a supplied rate and no event history.
        if self.sim_time_ms <= 0:
            return
        slot = self.sim_time_ms // (8 * 3600 * 1000)
        previous = self._last_funding_slot
        self._last_funding_slot = slot
        if previous is not None and slot > previous:
            for pos in self._positions.values():
                self._book_funding(pos, self._funding_rates.get(pos["base"], 0.0))

    def _match_open_orders(self) -> None:
        to_remove = []
        for ord_id, o in list(self._open_orders.items()):
            if o.get("expires_at_ms") and self.sim_time_ms >= o["expires_at_ms"]:
                to_remove.append(ord_id)
                continue
            base = o["base"]
            candle = self._current_candles.get(base)
            if not candle or base not in self._bar_bases:
                continue

            low = float(candle.get("low") or candle.get("close", 0))
            high = float(candle.get("high") or candle.get("close", 0))
            limit_px = float(o["price"])
            side = o["side"].lower()

            otype = str(o.get("order_type") or "limit").strip().lower()
            fill = False
            fill_px = limit_px
            if side == "buy" and low <= limit_px:
                fill = True
                fill_px = limit_px if otype == "post_only" else min(limit_px, float(candle.get("open", limit_px)))
            elif side == "sell" and high >= limit_px:
                fill = True
                fill_px = limit_px if otype == "post_only" else max(limit_px, float(candle.get("open", limit_px)))

            if fill:
                self._execute_fill(o, fill_px, is_maker=True)
                to_remove.append(ord_id)

        for ord_id in to_remove:
            self._open_orders.pop(ord_id, None)

    def _execute_fill(self, order: Dict[str, Any], fill_px: float, is_maker: bool = True) -> None:
        base = order["base"]
        contracts = float(order["contracts"])
        side = order["side"].lower()
        pos_side = order.get("pos_side") or ("long" if side == "buy" else "short")
        ct_val = self._ct_val_for(base)
        fee_rate = self._maker_fee_for(base) if is_maker else self._taker_fee_for(base)
        notional = contracts * ct_val * fill_px
        fee = notional * fee_rate
        lev = max(1.0, float(order.get("leverage", 3.0) or 3.0))
        margin_req = notional / lev

        self.cash -= fee
        pos_key = f"{base}:{pos_side}"
        curr_pos = self._positions.get(pos_key)

        if not curr_pos:
            self._positions[pos_key] = {
                "venue": "sandbox",
                "exchange": "sandbox",
                "symbol": f"{base}-USDT-SWAP",
                "instId": f"{base}-USDT-SWAP",
                "base": base,
                "side": pos_side,
                "posSide": pos_side,
                "amount": contracts,
                "ct_val": ct_val,
                "size_signed": contracts if pos_side == "long" else -contracts,
                "entry_price": fill_px,
                "mark_price": fill_px,
                "unrealized_pnl": 0.0,
                "upl": 0.0,
                "leverage": lev,
                "margin_locked": margin_req,
                "margin_mode": str(order.get("margin_mode") or self.margin_mode).lower(),
                "opened_ts_ms": self.sim_time_ms,
                "entry_fee": fee,
                "funding_paid_usd": 0.0,
                "peak_favorable_px": fill_px,
                "scale_out_done": False,
                "atr_entry": float(order.get("atr") or 0.0),
                "initial_sl_px": float(order.get("initial_sl_px") or 0.0),
                "tp1_px": float(order.get("tp1_px") or 0.0),
                "scale_out_ratio": float(order.get("scale_out_ratio") or 0.35),
                "be_offset_pct": float(order.get("be_offset_pct") or 0.0030),
                "time_stop_hours": float(order.get("time_stop_hours") or 0.0),
                "max_hold_ms": int(order.get("max_hold_ms") or 0),
                "entry_regime": str(order.get("entry_regime") or "UNKNOWN"),
                "playbook": str(order.get("playbook") or "UNKNOWN"),
            }
        else:
            old_amt = curr_pos["amount"]
            old_entry = curr_pos["entry_price"]
            new_amt = old_amt + contracts
            curr_pos["entry_price"] = ((old_amt * old_entry) + (contracts * fill_px)) / new_amt if new_amt > 0 else fill_px
            curr_pos["amount"] = new_amt
            curr_pos["size_signed"] = new_amt if pos_side == "long" else -new_amt
            curr_pos["margin_locked"] = float(curr_pos.get("margin_locked", 0.0)) + margin_req
            curr_pos["entry_fee"] = float(curr_pos.get("entry_fee", 0.0)) + fee

        if order.get("attached_tp_px") or order.get("attached_sl_px"):
            for algo in self.list_protective_orders(base):
                if algo["pos_side"] == pos_side:
                    algo["state"] = "cancelled"
            self.attach_protective_orders(base, pos_side, tp_px=order.get("attached_tp_px"),
                                          sl_px=order.get("attached_sl_px"), contracts=contracts)

        self._trades.append({
            "order_id": order["order_id"],
            "base": base,
            "side": side,
            "pos_side": pos_side,
            "contracts": contracts,
            "price": fill_px,
            "fee": fee,
            "is_maker": is_maker,
            "ts_ms": self.sim_time_ms,
        })

    def _protective_fill(self, base: str, level: float, pos_side: str, *, stop=False) -> float:
        is_long = pos_side == "long"
        mark = self._mark_candles.get(base)
        if mark:
            trade = self._current_candles[base]
            reference = float(trade["close"])
            if stop:
                if (is_long and mark["open"] <= level) or (not is_long and mark["open"] >= level):
                    reference = min(reference, trade["open"]) if is_long else max(reference, trade["open"])
                reference = min(reference, level) if is_long else max(reference, level)
        else:
            reference = level
        if stop:
            slip = self._stop_slippage_for(base)
        else:
            slip = self._slippage_for(base)
        return reference * (1.0 - slip if is_long else 1.0 + slip)

    def _resolve_intrabar_conflict(
        self,
        base: str,
        pos_side: str,
        sl_px: float,
        tp1_px: float,
        tp_px: Optional[float],
        scale_out_done: bool,
    ) -> Optional[tuple[str, int]]:
        """Resolve same-bar SL vs TP/TP1 trigger order using chronological 1m sub-bars.

        Returns `(winner, idx)` where winner is `"SL"`, `"TP1"`, or `"TP2"`, and `idx` is
        the sub-bar index. Returns `None` if 1m sub-bars are unavailable or cannot resolve
        (caller MUST fail-closed to SL first).
        """
        sub_bars = self._sub_bars.get(base)
        if not sub_bars:
            return None
        is_long = pos_side == "long"
        for idx, sb in enumerate(sub_bars):
            s_lo = float(sb.get("low") if sb.get("low") is not None else sb.get("close", 0.0))
            s_hi = float(sb.get("high") if sb.get("high") is not None else sb.get("close", 0.0))
            hit_sl = (s_lo <= sl_px) if is_long else (s_hi >= sl_px)
            # Fail-closed within the same 1m bar: SL always takes precedence
            if hit_sl:
                return ("SL", idx)
            if tp1_px > 0 and not scale_out_done:
                hit_tp1 = (s_hi >= tp1_px) if is_long else (s_lo <= tp1_px)
                if hit_tp1:
                    return ("TP1", idx)
            if tp_px:
                hit_tp2 = (s_hi >= float(tp_px)) if is_long else (s_lo <= float(tp_px))
                if hit_tp2:
                    return ("TP2", idx)
        return None

    def _check_protective_triggers(self) -> None:
        # Pre-update mark-to-market unrealized PnL across all bar symbols so cross-margin liquidation uses current equity.
        for p in self._positions.values():
            p_base = p["base"]
            p_candle = self._current_candles.get(p_base)
            if not p_candle or p_base not in self._bar_bases:
                continue
            p_trig = self._mark_candles.get(p_base, p_candle)
            p_cur = float(p_trig.get("close", 0))
            p_side = p["posSide"].lower()
            p_entry = float(p["entry_price"])
            p_amt = float(p["amount"])
            p_ct = float(p.get("ct_val") or self._ct_val_for(p_base))
            p_upl = ((p_cur - p_entry) if p_side == "long" else (p_entry - p_cur)) * p_amt * p_ct
            p["unrealized_pnl"] = round(p_upl, 4)
            p["upl"] = round(p_upl, 4)
            p["mark_price"] = p_cur

        to_close = []
        for pos_key, pos in list(self._positions.items()):
            base = pos["base"]
            candle = self._current_candles.get(base)
            if not candle or base not in self._bar_bases:
                continue

            trigger = self._mark_candles.get(base, candle)
            low = float(trigger.get("low") or trigger.get("close", 0))
            high = float(trigger.get("high") or trigger.get("close", 0))
            cur_px = float(trigger.get("close", 0))
            pos_side = pos["posSide"].lower()
            entry_px = float(pos["entry_price"])
            amt = float(pos["amount"])
            ct_val = float(pos.get("ct_val") or self._ct_val_for(base))

            max_hold_ms = pos.get("max_hold_ms", 0)
            if max_hold_ms and self.sim_time_ms >= pos["opened_ts_ms"] + max_hold_ms:
                bar_slip = self._slippage_for(base)
                factor = 1.0 - bar_slip if pos_side == "long" else 1.0 + bar_slip
                to_close.append((pos_key, float(candle["open"]) * factor, "MAX_HOLD", None))
                continue

            # 0. Check Liquidation BEFORE anything else (isolated vs cross margin)
            lev = max(1.0, float(pos.get("leverage", 3.0) or 3.0))
            margin_locked = max(1e-9, float(pos.get("margin_locked") or (amt * ct_val * entry_px / lev)))
            mm_usd = amt * ct_val * entry_px * self.maintenance_margin_rate
            worst_px = low if pos_side == "long" else high
            worst_upl = ((worst_px - entry_px) if pos_side == "long" else (entry_px - worst_px)) * amt * ct_val
            pos_margin_mode = str(pos.get("margin_mode") or self.margin_mode).lower()
            if pos_margin_mode == "cross":
                total_mm = sum(
                    float(p["amount"]) * float(p.get("ct_val") or self._ct_val_for(p["base"])) * float(p["entry_price"]) * self.maintenance_margin_rate
                    for p in self._positions.values()
                )
                other_upl = sum(
                    float(p.get("unrealized_pnl") or 0.0)
                    for pk, p in self._positions.items()
                    if pk != pos_key
                )
                liquidated = (self.cash + other_upl + worst_upl) <= total_mm
                liq_px = max(1e-8, worst_px)
            else:
                liquidated = (margin_locked + worst_upl) <= mm_usd
                liq_px = (
                    entry_px * (1.0 - max(0.0, 1.0 / lev - self.maintenance_margin_rate))
                    if pos_side == "long"
                    else entry_px * (1.0 + max(0.0, 1.0 / lev - self.maintenance_margin_rate))
                )
            if liquidated:
                for a in self._algo_orders.values():
                    if a["base"] == base and a.get("pos_side") == pos_side and a.get("state") == "live":
                        a["state"] = "cancelled"
                to_close.append((pos_key, liq_px, "LIQUIDATION", liq_px))
                continue

            # Find live algo order for this position
            active_algo = next(
                (a for a in self._algo_orders.values() if a["base"] == base and a.get("pos_side") == pos_side and a.get("state") == "live"),
                None,
            )
            if active_algo is None:
                continue

            tp_px = active_algo.get("tp_trigger_px")
            sl_px = active_algo.get("sl_trigger_px")
            initial_sl = float(pos.get("initial_sl_px") or sl_px or 0.0)
            if not pos.get("initial_sl_px") and sl_px:
                pos["initial_sl_px"] = float(sl_px)

            # CONSERVATIVE ORDER (with optional chronological 1m sub-bar disambiguation):
            # 1) Detect whether SL and TP/TP1 both fall inside this bar.
            tp1_px = float(pos.get("tp1_px") or 0.0)
            sl_hit_bar = bool(sl_px) and ((low <= sl_px) if pos_side == "long" else (high >= sl_px))
            tp1_hit_bar = (
                tp1_px > 0 and not pos.get("scale_out_done")
                and ((high >= tp1_px) if pos_side == "long" else (low <= tp1_px))
            )
            tp2_hit_bar = bool(tp_px) and ((high >= float(tp_px)) if pos_side == "long" else (low <= float(tp_px)))

            skip_sl_initial = False
            sub_resolved_after_tp1_idx: Optional[int] = None
            if sl_hit_bar and (tp1_hit_bar or tp2_hit_bar):
                self._intrabar_conflicts += 1
                resolved = self._resolve_intrabar_conflict(
                    base, pos_side, float(sl_px), tp1_px, float(tp_px) if tp_px else None,
                    bool(pos.get("scale_out_done")),
                )
                if resolved is not None:
                    self._intrabar_1m_resolved += 1
                    winner, win_idx = resolved
                    if winner == "TP2":
                        active_algo["state"] = "filled"
                        to_close.append((pos_key, self._protective_fill(base, float(tp_px), pos_side, stop=False), "TAKE_PROFIT", float(tp_px)))
                        continue
                    if winner == "TP1":
                        skip_sl_initial = True
                        sub_resolved_after_tp1_idx = win_idx
                    # winner == "SL" falls through to conservative SL trigger below

            if sl_hit_bar and not skip_sl_initial:
                active_algo["state"] = "filled"
                to_close.append((pos_key, self._protective_fill(base, float(sl_px), pos_side, stop=True), "STOP_LOSS", float(sl_px)))
                continue

            # 2) Partial TP1 (scale out 35% + move SL to fee-covering BE) if configured
            if tp1_hit_bar and amt > 0:
                ratio = max(0.1, min(0.8, float(pos.get("scale_out_ratio") or 0.35)))
                close_amt = amt * ratio
                rem_amt = amt - close_amt
                if rem_amt > 0:
                    fill_px = self._protective_fill(base, tp1_px, pos_side) if base in self._mark_candles else tp1_px
                    self._settle_partial_close(pos, close_amt, fill_px, exit_reason="SCALE_OUT_TP1", trigger_px=tp1_px)
                    pos["scale_out_done"] = True
                    be_off = float(pos.get("be_offset_pct") or 0.0030)
                    be_px = entry_px * (1.0 + be_off) if pos_side == "long" else entry_px * (1.0 - be_off)
                    if pos_side == "long":
                        active_algo["sl_trigger_px"] = max(float(sl_px or 0.0), be_px)
                    else:
                        active_algo["sl_trigger_px"] = min(float(sl_px or 1e18), be_px)
                    sl_px = active_algo["sl_trigger_px"]
                    # If TP1 won via 1m sub-bars, replay remaining 1m bars for post-TP1 BE SL vs TP2
                    if sub_resolved_after_tp1_idx is not None:
                        rem_sub = (self._sub_bars.get(base) or [])[sub_resolved_after_tp1_idx + 1 :]
                        post_closed = False
                        for sb in rem_sub:
                            s_lo = float(sb.get("low") if sb.get("low") is not None else sb.get("close", 0.0))
                            s_hi = float(sb.get("high") if sb.get("high") is not None else sb.get("close", 0.0))
                            if sl_px and ((s_lo <= sl_px) if pos_side == "long" else (s_hi >= sl_px)):
                                active_algo["state"] = "filled"
                                to_close.append((pos_key, self._protective_fill(base, float(sl_px), pos_side, stop=True), "STOP_LOSS", float(sl_px)))
                                post_closed = True
                                break
                            if tp_px and ((s_hi >= float(tp_px)) if pos_side == "long" else (s_lo <= float(tp_px))):
                                active_algo["state"] = "filled"
                                to_close.append((pos_key, self._protective_fill(base, float(tp_px), pos_side, stop=False), "TAKE_PROFIT", float(tp_px)))
                                post_closed = True
                                break
                        if post_closed:
                            continue

            # 3) Check TAKE PROFIT 2
            if tp2_hit_bar:
                active_algo["state"] = "filled"
                to_close.append((pos_key, self._protective_fill(base, float(tp_px), pos_side, stop=False), "TAKE_PROFIT", float(tp_px)))
                continue

            # 4) Shared managed-exit ratchet & kinetic momentum pullback (isomorphic with live)
            atr_e = float(pos.get("atr_entry") or 0.0)
            if atr_e > 0:
                be_off = float(pos.get("be_offset_pct") or 0.0030)
                is_long = pos_side == "long"
                if is_long:
                    peak_px = max(float(pos.get("peak_favorable_px") or entry_px), high)
                    peak_profit_px = peak_px - entry_px
                else:
                    peak_px = min(float(pos.get("peak_favorable_px") or entry_px), low)
                    peak_profit_px = entry_px - peak_px
                pos["peak_favorable_px"] = peak_px
                r_unit = abs(entry_px - initial_sl) if initial_sl > 0 else 0.0
                decision = evaluate_managed_exit_step(
                    is_long=is_long,
                    entry_px=entry_px,
                    cur_px=cur_px,
                    atr=atr_e,
                    prec=8,
                    old_sl=float(sl_px or 0.0),
                    peak_price=peak_px,
                    peak_profit_px=peak_profit_px,
                    r_unit=r_unit,
                    is_chop=bool(pos.get("is_chop", False)),
                    chandelier_atr_mult=1.8,
                    tier2_lock_atr_mult=1.0,
                    be_offset_pct=be_off,
                )
                if decision.sl_tightened:
                    active_algo["sl_trigger_px"] = decision.dynamic_floor_sl
                    sl_px = decision.dynamic_floor_sl
                if decision.exit_action == "MOMENTUM_PULLBACK":
                    active_algo["state"] = "filled"
                    exit_p = self._protective_fill(base, cur_px, pos_side)
                    to_close.append((pos_key, exit_p, "MOMENTUM_PULLBACK", cur_px))
                    continue

            # 5) Time stop check
            ts_hours = float(pos.get("time_stop_hours") or 0.0)
            opened_ms = int(pos.get("opened_ts_ms") or self.sim_time_ms)
            if ts_hours > 0 and atr_e > 0 and (self.sim_time_ms - opened_ms) >= ts_hours * 3600 * 1000:
                cur_move = abs(cur_px - entry_px)
                if cur_move < atr_e * 0.15:
                    active_algo["state"] = "filled"
                    exit_p = self._protective_fill(base, cur_px, pos_side)
                    to_close.append((pos_key, exit_p, "TIME_STOP", None))

        for pos_key, exit_px, reason, trigger_px in to_close:
            self._close_virtual_position(pos_key, exit_px, exit_reason=reason, trigger_px=trigger_px)

    def _settle_partial_close(self, pos: Dict[str, Any], close_amt: float, exit_px: float, exit_reason: str = "SCALE_OUT_TP1", *, trigger_px=None) -> None:
        base = pos["base"]
        pos_side = pos["posSide"].lower()
        entry_px = float(pos["entry_price"])
        ct_val = float(pos.get("ct_val") or self._ct_val_for(base))
        gross_pnl = ((exit_px - entry_px) if pos_side == "long" else (entry_px - exit_px)) * close_amt * ct_val
        fee = close_amt * ct_val * exit_px * self._taker_fee_for(base)
        frac = min(1.0, close_amt / max(1e-9, float(pos["amount"])))
        entry_fee = float(pos.get("entry_fee", 0.0)) * frac
        funding_pnl = float(pos.get("funding_paid_usd", 0.0)) * frac
        pos["entry_fee"] = float(pos.get("entry_fee", 0.0)) - entry_fee
        pos["funding_paid_usd"] = float(pos.get("funding_paid_usd", 0.0)) - funding_pnl
        net_pnl = gross_pnl - fee - entry_fee + funding_pnl
        self.cash += gross_pnl - fee
        init_sl = float(pos.get("initial_sl_px") or 0.0)
        init_risk = abs(entry_px - init_sl) * close_amt * ct_val if init_sl > 0 else 0.0
        r_mult = (net_pnl / init_risk) if init_risk > 0 else 0.0
        pos["margin_locked"] = float(pos.get("margin_locked", 0.0)) * (1.0 - frac)
        pos["amount"] = float(pos["amount"]) - close_amt
        pos["size_signed"] = pos["amount"] if pos_side == "long" else -pos["amount"]
        self._trades.append({
            "base": base,
            "pos_side": pos_side,
            "contracts": close_amt,
            "entry_price": entry_px,
            "exit_price": exit_px,
            "trigger_price": trigger_px,
            "entry_fee": entry_fee,
            "funding_paid_usd": funding_pnl,
            "gross_pnl": gross_pnl,
            "fee": fee,
            "net_pnl": net_pnl,
            "initial_risk_usd": init_risk,
            "r_multiple": r_mult,
            "exit_reason": exit_reason,
            "entry_regime": str(pos.get("entry_regime") or "UNKNOWN"),
            "playbook": str(pos.get("playbook") or "UNKNOWN"),
            "opened_ts_ms": int(pos.get("opened_ts_ms") or self.sim_time_ms),
            "ts_ms": self.sim_time_ms,
        })

    def _close_virtual_position(self, pos_key: str, exit_px: float, exit_reason: str = "CLOSE", *, trigger_px=None) -> Dict[str, Any]:
        pos = self._positions.pop(pos_key, None)
        if not pos:
            return {}
        base = pos["base"]
        amt = float(pos["amount"])
        entry_px = float(pos["entry_price"])
        pos_side = pos["posSide"].lower()
        ct_val = float(pos.get("ct_val") or self._ct_val_for(base))

        pnl = ((exit_px - entry_px) if pos_side == "long" else (entry_px - exit_px)) * amt * ct_val
        fee = amt * ct_val * exit_px * self._taker_fee_for(base)
        entry_fee = float(pos.get("entry_fee", 0.0))
        funding_pnl = float(pos.get("funding_paid_usd", 0.0))
        net_pnl = pnl - fee - entry_fee + funding_pnl
        self.cash += pnl - fee
        init_sl = float(pos.get("initial_sl_px") or 0.0)
        init_risk = abs(entry_px - init_sl) * amt * ct_val if init_sl > 0 else 0.0
        r_mult = (net_pnl / init_risk) if init_risk > 0 else 0.0

        for algo in self.list_protective_orders(base):
            if algo["pos_side"] == pos_side:
                algo["state"] = "cancelled"
        record = {
            "base": base,
            "pos_side": pos_side,
            "contracts": amt,
            "entry_price": entry_px,
            "exit_price": exit_px,
            "trigger_price": trigger_px,
            "entry_fee": entry_fee,
            "funding_paid_usd": funding_pnl,
            "gross_pnl": pnl,
            "fee": fee,
            "net_pnl": net_pnl,
            "initial_risk_usd": init_risk,
            "r_multiple": r_mult,
            "exit_reason": exit_reason,
            "entry_regime": str(pos.get("entry_regime") or "UNKNOWN"),
            "playbook": str(pos.get("playbook") or "UNKNOWN"),
            "opened_ts_ms": int(pos.get("opened_ts_ms") or self.sim_time_ms),
            "ts_ms": self.sim_time_ms,
        }
        self._trades.append(record)
        return record

    # -------------------------------------------------------------------------
    # BaseExchangeAdapter Protocol Implementation
    # -------------------------------------------------------------------------
    def fetch_ticker(self, symbol: str) -> Optional[Dict[str, Any]]:
        base = canonical_base(symbol)
        c = self._current_candles.get(base)
        if not c:
            return None
        cur_px = float(c.get("close", 0))
        return {
            "venue": "sandbox",
            "inst_id": f"{base}-USDT-SWAP",
            "last": cur_px,
            "mark_price": float(self._mark_candles.get(base, c).get("close") or cur_px),
            "bid": cur_px * 0.9998,
            "ask": cur_px * 1.0002,
            "open_24h": float(c.get("open", cur_px)),
            "high_24h": float(c.get("high", cur_px)),
            "low_24h": float(c.get("low", cur_px)),
            "chg_24h_pct": 0.0,
            "vol_24h_base": float(c.get("volume", 0)),
            "quote_vol_24h": float(c.get("volume", 0)) * cur_px,
            "ts_ms": self.sim_time_ms,
        }

    def fetch_candles(self, symbol: str, bar: str = "15m", limit: int = 100) -> Optional[List[List[Any]]]:
        """Strictly point-in-time: returns only candles where timestamp <= current simulation time."""
        base = canonical_base(symbol)
        key = f"{base}:{bar.lower()}"
        candles = self._candle_history.get(key)
        if not candles:
            c = self._current_candles.get(base)
            if c:
                return [[c.get("ts_ms", c.get("ts", self.sim_time_ms)), c.get("open"), c.get("high"), c.get("low"), c.get("close"), c.get("volume")]]
            return None

        # Filter strictly up to sim_time_ms to guarantee ZERO future data leak (Look-Ahead Barrier)
        slice_candles = [row for row in candles if int(row[0]) <= self.sim_time_ms]
        if not slice_candles:
            return None
        return slice_candles[-min(limit, len(slice_candles)) :]

    def fetch_orderbook(self, symbol: str, depth: int = 20) -> Optional[Dict[str, Any]]:
        t = self.fetch_ticker(symbol)
        if not t or not t.get("last"):
            return None
        mid = float(t["last"])
        step = mid * 0.0002
        bids = [[round(mid - (i + 1) * step, 4), round(10.0 + i * 2, 2)] for i in range(min(depth, 50))]
        asks = [[round(mid + (i + 1) * step, 4), round(10.0 + i * 2, 2)] for i in range(min(depth, 50))]
        return {"venue": "sandbox", "bids": bids, "asks": asks}

    def fetch_funding_rate(self, symbol: str) -> Optional[float]:
        return self._funding_rates.get(canonical_base(symbol), 0.0001)

    def fetch_top_trader_ratio(self, symbol: str) -> Optional[float]:
        return 1.85

    def _load_spec(self, inst_id: str) -> Optional[InstrumentSpec]:
        base = canonical_base(inst_id)
        spec = self._instrument_specs.get(base) or {}
        tick_sz = float(spec.get("tickSz") or spec.get("tick_size") or 0.1)
        step_sz = float(spec.get("lotSz") or spec.get("stepSz") or spec.get("step_size") or 0.01)
        ct_val = float(spec.get("ctVal") or spec.get("ct_val") or 1.0)
        min_sz = float(spec.get("minSz") or spec.get("min_size") or 0.01)
        max_lev = float(spec.get("maxLever") or spec.get("max_leverage") or 20.0)
        return InstrumentSpec(
            venue="sandbox",
            inst_id=f"{base}-USDT-SWAP",
            base=base,
            tick_size=max(1e-12, tick_sz),
            step_size=max(1e-12, step_sz),
            ct_val=max(1e-12, ct_val),
            min_size=max(1e-12, min_sz),
            max_leverage=max(1.0, max_lev),
            status="trading",
            raw=dict(spec) if spec else {"simulated": True},
        )

    def quantize_contracts(self, symbol: str, contracts: float) -> float:
        """Quantize contract quantity down to spec step_size and enforce min_size."""
        val = float(contracts or 0.0)
        if val <= 0:
            return 0.0
        spec = self._load_spec(symbol)
        if spec is None:
            return val
        step = float(spec.step_size or 0.0)
        if step > 0:
            val = round(math.floor(val / step + 1e-9) * step, 8)
        if val < float(spec.min_size or 0.0):
            return 0.0
        return val

    def positions(self) -> List[Dict[str, Any]]:
        return list(self._positions.values())

    def open_orders(self, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        if not symbol:
            return list(self._open_orders.values())
        base = canonical_base(symbol)
        return [o for o in self._open_orders.values() if o.get("base") == base]

    def place_order(
        self,
        symbol: str,
        side: str,
        contracts: float,
        price: Optional[float] = None,
        order_type: str = "limit",
        pos_side: Optional[str] = None,
        client_order_id: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        base = canonical_base(symbol)
        direction = str(pos_side or "net").lower()
        if direction == "net":
            direction = "long" if side.lower() == "buy" else "short"
        otype = str(order_type or "limit").strip().lower()
        qty = float(contracts)
        spec_dict = self._instrument_specs.get(base)
        if isinstance(spec_dict, dict) and any(k in spec_dict for k in ("lotSz", "stepSz", "step_size", "minSz", "min_size")):
            qty = self.quantize_contracts(symbol, qty)
            if qty <= 0:
                self._order_counter += 1
                ord_id = f"sb_ord_{self._order_counter}"
                rejected_obj = {
                    "venue": "sandbox",
                    "order_id": ord_id,
                    "id": ord_id,
                    "client_order_id": client_order_id or f"cl_{ord_id}",
                    "symbol": f"{base}-USDT-SWAP",
                    "instId": f"{base}-USDT-SWAP",
                    "base": base,
                    "side": side.lower(),
                    "pos_side": direction,
                    "price": float(price or 0.0),
                    "contracts": 0.0,
                    "order_type": otype,
                    "state": "rejected",
                    "reject_reason": "below_min_size",
                    "created_time_ms": self.sim_time_ms,
                }
                return {"venue": "sandbox", "symbol": f"{base}-USDT-SWAP", "result": rejected_obj, "order_id": ord_id, "id": ord_id, "rejected": True}

        self._order_counter += 1
        ord_id = f"sb_ord_{self._order_counter}"
        c = self._current_candles.get(base)
        cur_px = float(c.get("close", 0) if c else (price or 1.0))
        exec_price = float(price or cur_px)

        order_obj = {
            "venue": "sandbox",
            "order_id": ord_id,
            "id": ord_id,
            "client_order_id": client_order_id or f"cl_{ord_id}",
            "symbol": f"{base}-USDT-SWAP",
            "instId": f"{base}-USDT-SWAP",
            "base": base,
            "side": side.lower(),
            "pos_side": direction,
            "price": exec_price,
            "contracts": qty,
            "order_type": otype,
            "state": "live",
            "created_time_ms": self.sim_time_ms,
            "leverage": kwargs.get("leverage", 3.0),
            "margin_mode": kwargs.get("margin_mode") or self.margin_mode,
            "atr": kwargs.get("atr", 0.0),
            "initial_sl_px": kwargs.get("initial_sl_px", 0.0),
            "tp1_px": kwargs.get("tp1_px", 0.0),
            "scale_out_ratio": kwargs.get("scale_out_ratio", 0.35),
            "be_offset_pct": kwargs.get("be_offset_pct", 0.0030),
            "time_stop_hours": kwargs.get("time_stop_hours", 0.0),
            "attached_tp_px": kwargs.get("attached_tp_px"),
            "attached_sl_px": kwargs.get("attached_sl_px"),
            "expires_at_ms": kwargs.get("expires_at_ms"),
            "max_hold_ms": kwargs.get("max_hold_ms"),
            "entry_regime": kwargs.get("entry_regime"),
            "playbook": kwargs.get("playbook"),
        }

        if otype in ("market", "market_ioc", "ioc"):
            # Immediate taker execution with slippage
            bar_slip = self._slippage_for(base)
            slippage_factor = (1.0 + bar_slip) if side.lower() == "buy" else (1.0 - bar_slip)
            fill_px = cur_px * slippage_factor
            self._execute_fill(order_obj, fill_px, is_maker=False)
            order_obj["state"] = "filled"
        elif otype == "post_only":
            would_cross = (side.lower() == "buy" and exec_price >= cur_px) or (side.lower() == "sell" and exec_price <= cur_px)
            if would_cross:
                order_obj["state"] = "rejected"
                order_obj["reject_reason"] = "post_only_would_cross"
                return {"venue": "sandbox", "symbol": f"{base}-USDT-SWAP", "result": order_obj, "order_id": ord_id, "id": ord_id, "rejected": True}
            self._open_orders[ord_id] = order_obj
        else:
            self._open_orders[ord_id] = order_obj

        return {"venue": "sandbox", "symbol": f"{base}-USDT-SWAP", "result": order_obj, "order_id": ord_id, "id": ord_id}

    def cancel_order(self, symbol: str, order_id: Optional[str] = None, client_order_id: Optional[str] = None) -> Dict[str, Any]:
        target_id = None
        for oid, o in list(self._open_orders.items()):
            if order_id and oid == str(order_id):
                target_id = oid
                break
            if client_order_id and o.get("client_order_id") == str(client_order_id):
                target_id = oid
                break
        if target_id:
            self._open_orders.pop(target_id, None)
            return {"venue": "sandbox", "order_id": target_id, "cancelled": True}
        return {"venue": "sandbox", "order_id": order_id, "cancelled": False, "reason": "not found"}

    def attach_protective_orders(
        self,
        symbol: str,
        side: str,
        tp_px: Optional[float] = None,
        sl_px: Optional[float] = None,
        expiration: int = 604800,
        contracts: Optional[float] = None,
    ) -> Dict[str, Any]:
        base = canonical_base(symbol)
        pos_s = ("long" if str(side).lower() in ("buy", "long") else "short").lower()
        self._algo_counter += 1
        algo_id = f"sb_algo_{self._algo_counter}"

        algo_obj = {
            "venue": "sandbox",
            "id": algo_id,
            "algo_id": algo_id,
            "base": base,
            "symbol": f"{base}-USDT-SWAP",
            "pos_side": pos_s,
            "tp_trigger_px": float(tp_px) if tp_px else None,
            "sl_trigger_px": float(sl_px) if sl_px else None,
            "contracts": float(contracts) if contracts else None,
            "state": "live",
            "created_time_ms": self.sim_time_ms,
        }
        self._algo_orders[algo_id] = algo_obj
        if sl_px and float(sl_px) > 0:
            pos_key = f"{base}:{pos_s}"
            pos = self._positions.get(pos_key)
            if pos is not None and not pos.get("initial_sl_px"):
                pos["initial_sl_px"] = float(sl_px)
        return {"venue": "sandbox", "tp": f"tp_{algo_id}", "sl": f"sl_{algo_id}", "algo_id": algo_id, "id": algo_id}

    def list_protective_orders(self, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        if not symbol:
            return list(self._algo_orders.values())
        base = canonical_base(symbol)
        return [a for a in self._algo_orders.values() if a.get("base") == base and a.get("state") == "live"]

    def tighten_stop(self, symbol: str, side: str, new_stop: float) -> None:
        """Tighten live replay stops for this position while keeping their take-profits."""
        position = self._positions.get(f"{canonical_base(symbol)}:{side}")
        if position is None:
            return
        price = position["mark_price"]
        for leg in self.list_protective_orders(symbol):
            old_stop = leg.get("sl_trigger_px")
            if leg["pos_side"] != side or old_stop is None:
                continue
            if (side == "long" and old_stop < new_stop < price) or (side == "short" and price < new_stop < old_stop):
                leg["sl_trigger_px"] = new_stop

    def reduce_position(
        self,
        symbol: str,
        pos_side: Optional[str] = None,
        *,
        reduce_pct: Optional[float] = None,
        contracts: Optional[float] = None,
        exit_reason: str = "AI_REDUCE_PARTIAL",
    ) -> Dict[str, Any]:
        """Partially close an active position with adverse taker slippage and algo resizing."""
        base = canonical_base(symbol)
        if pos_side:
            matching_keys = [f"{base}:{str(pos_side).lower()}"]
        else:
            matching_keys = [k for k in self._positions if k.startswith(f"{base}:")]
        pos_key = next((k for k in matching_keys if k in self._positions), None)
        if pos_key is None:
            return {"venue": "sandbox", "symbol": f"{base}-USDT-SWAP", "reduced": False, "reason": "not found"}

        pos = self._positions[pos_key]
        amt = float(pos["amount"])
        if amt <= 0:
            return {"venue": "sandbox", "symbol": f"{base}-USDT-SWAP", "reduced": False, "reason": "empty"}

        if contracts is not None:
            close_amt = min(amt, max(0.0, float(contracts)))
        else:
            pct = max(0.25, min(0.75, float(reduce_pct if reduce_pct is not None else 0.50)))
            close_amt = amt * pct

        spec_dict = self._instrument_specs.get(base)
        if isinstance(spec_dict, dict) and any(k in spec_dict for k in ("lotSz", "stepSz", "step_size", "minSz", "min_size")):
            spec_obj = self._load_spec(symbol)
            step = float(spec_obj.step_size if spec_obj else 0.0)
            min_sz = float(spec_obj.min_size if spec_obj else 0.0)
            if step > 0:
                close_amt = round(math.floor(close_amt / step + 1e-9) * step, 8)
            rem = amt - close_amt
            if rem < min_sz:
                closed = self.fast_close_position(symbol, pos_side=pos["posSide"], exit_reason=exit_reason)
                rec = (closed.get("result") or [{}])[0]
                return {
                    "venue": "sandbox",
                    "symbol": f"{base}-USDT-SWAP",
                    "reduced": True,
                    "closed_contracts": float(rec.get("contracts") or amt),
                    "remaining_contracts": 0.0,
                    "exit_price": float(rec.get("exit_price") or 0.0),
                }

        if close_amt <= 0 or close_amt >= amt:
            if close_amt >= amt:
                closed = self.fast_close_position(symbol, pos_side=pos["posSide"], exit_reason=exit_reason)
                rec = (closed.get("result") or [{}])[0]
                return {
                    "venue": "sandbox",
                    "symbol": f"{base}-USDT-SWAP",
                    "reduced": True,
                    "closed_contracts": float(rec.get("contracts") or amt),
                    "remaining_contracts": 0.0,
                    "exit_price": float(rec.get("exit_price") or 0.0),
                }
            return {"venue": "sandbox", "symbol": f"{base}-USDT-SWAP", "reduced": False, "reason": "below_step"}

        c = self._current_candles.get(base)
        cur_px = float(c.get("close", 0) if c else pos.get("mark_price") or pos["entry_price"])
        side_l = pos["posSide"].lower()
        fill_px = self._market_exit_price(cur_px, side_l, base=base)
        self._settle_partial_close(pos, close_amt, fill_px, exit_reason=exit_reason, trigger_px=cur_px)
        for algo in self.list_protective_orders(base):
            if algo.get("pos_side") == side_l:
                algo["contracts"] = float(pos["amount"])
        return {
            "venue": "sandbox",
            "symbol": f"{base}-USDT-SWAP",
            "reduced": True,
            "closed_contracts": close_amt,
            "remaining_contracts": float(pos["amount"]),
            "exit_price": fill_px,
        }

    def amend_protection(
        self,
        symbol: str,
        pos_side: Optional[str] = None,
        *,
        sl_px: Optional[float] = None,
        tp_px: Optional[float] = None,
        tp1_px: Optional[float] = None,
        tighten_only: bool = False,
    ) -> bool:
        """Update SL/TP/TP1 levels on live protective orders for an active position."""
        base = canonical_base(symbol)
        if pos_side:
            pos_key = f"{base}:{str(pos_side).lower()}"
        else:
            pos_key = next((k for k in self._positions if k.startswith(f"{base}:")), "")
        pos = self._positions.get(pos_key)
        if pos is None:
            return False
        side_l = pos["posSide"].lower()
        c = self._current_candles.get(base)
        cur_px = float(pos.get("mark_price") or (c.get("close") if c else 0.0) or pos["entry_price"])

        valid_sl: Optional[float] = None
        if sl_px is not None and float(sl_px) > 0:
            sl_f = float(sl_px)
            if (side_l == "long" and sl_f < cur_px) or (side_l == "short" and sl_f > cur_px):
                valid_sl = sl_f

        valid_tp: Optional[float] = None
        if tp_px is not None and float(tp_px) > 0:
            tp_f = float(tp_px)
            if (side_l == "long" and tp_f > cur_px) or (side_l == "short" and tp_f < cur_px):
                valid_tp = tp_f

        changed = False
        if tp1_px is not None and float(tp1_px) > 0:
            tp1_f = float(tp1_px)
            if (side_l == "long" and tp1_f > cur_px) or (side_l == "short" and tp1_f < cur_px):
                if float(pos.get("tp1_px") or 0.0) != tp1_f:
                    pos["tp1_px"] = tp1_f
                    changed = True

        live_legs = [a for a in self.list_protective_orders(base) if a.get("pos_side") == side_l]
        if not live_legs and (valid_sl is not None or valid_tp is not None):
            self.attach_protective_orders(base, side_l, tp_px=valid_tp, sl_px=valid_sl, contracts=float(pos["amount"]))
            return True

        for leg in live_legs:
            if valid_sl is not None:
                old_sl = leg.get("sl_trigger_px")
                can_set = True
                if tighten_only and old_sl is not None:
                    old_f = float(old_sl)
                    can_set = (valid_sl > old_f) if side_l == "long" else (valid_sl < old_f)
                if can_set and old_sl != valid_sl:
                    leg["sl_trigger_px"] = valid_sl
                    changed = True
            if valid_tp is not None and leg.get("tp_trigger_px") != valid_tp:
                leg["tp_trigger_px"] = valid_tp
                changed = True
        return changed

    def _market_exit_price(self, price: float, pos_side: str, *, base: Optional[str] = None) -> float:
        slip = self._slippage_for(base) if base else self.slippage
        return price * (1.0 - slip if pos_side == "long" else 1.0 + slip)

    def fast_close_position(
        self,
        symbol: str,
        *,
        pos_side: Optional[str] = None,
        exit_reason: str = "CLOSE_MARKET",
    ) -> Dict[str, Any]:
        base = canonical_base(symbol)
        if pos_side:
            target_key = f"{base}:{str(pos_side).lower()}"
            matching_keys = [target_key] if target_key in self._positions else []
        else:
            matching_keys = [k for k in self._positions if k.startswith(f"{base}:")]
        if not matching_keys:
            raise ValueError(f"未找到 {symbol} 的活动沙箱持仓")
        c = self._current_candles.get(base)
        cur_px = float(c.get("close", 0) if c else 1.0)
        results = []
        for k in matching_keys:
            fill_px = self._market_exit_price(cur_px, self._positions[k]["posSide"].lower(), base=base)
            res = self._close_virtual_position(k, fill_px, exit_reason=exit_reason, trigger_px=cur_px)
            results.append(res)
        return {"venue": "sandbox", "symbol": f"{base}-USDT-SWAP", "result": results}

    def export_state(self) -> Dict[str, Any]:
        """Serialize complete virtual sandbox account state for persistence across shadow cycles."""
        return copy.deepcopy({
            "initial_balance": self.initial_balance,
            "cash": self.cash,
            "sim_time_ms": self.sim_time_ms,
            "has_sim_ts": self._has_sim_ts,
            "margin_mode": self.margin_mode,
            "maker_fee": self.maker_fee,
            "taker_fee": self.taker_fee,
            "slippage": self.slippage,
            "stop_slippage": self.stop_slippage,
            "maintenance_margin_rate": self.maintenance_margin_rate,
            "positions": self._positions,
            "open_orders": self._open_orders,
            "algo_orders": self._algo_orders,
            "current_candles": self._current_candles,
            "mark_candles": self._mark_candles,
            "funding_rates": self._funding_rates,
            "trades": self._trades,
            "order_counter": self._order_counter,
            "algo_counter": self._algo_counter,
            "last_funding_slot": self._last_funding_slot,
            "applied_funding": [list(item) for item in sorted(self._applied_funding)],
        })

    def load_state(self, state: Dict[str, Any]) -> None:
        """Restore virtual sandbox account state previously produced by `export_state`."""
        data = copy.deepcopy(state or {})
        self.initial_balance = float(data.get("initial_balance", self.initial_balance))
        self.cash = float(data.get("cash", self.initial_balance))
        self.sim_time_ms = int(data.get("sim_time_ms", 0))
        self._has_sim_ts = bool(data.get("has_sim_ts", False))
        mode_norm = str(data.get("margin_mode") or self.margin_mode).strip().lower()
        if mode_norm in {"isolated", "cross"}:
            self.margin_mode = mode_norm
        self._positions = dict(data.get("positions") or {})
        self._open_orders = dict(data.get("open_orders") or {})
        self._algo_orders = dict(data.get("algo_orders") or {})
        self._current_candles = dict(data.get("current_candles") or {})
        self._mark_candles = dict(data.get("mark_candles") or {})
        self._bar_bases = set(self._current_candles.keys())
        self._funding_rates = {str(k): float(v) for k, v in (data.get("funding_rates") or {}).items()}
        self._trades = list(data.get("trades") or [])
        self._order_counter = int(data.get("order_counter", 1000))
        self._algo_counter = int(data.get("algo_counter", 5000))
        lfs = data.get("last_funding_slot")
        self._last_funding_slot = int(lfs) if lfs is not None else None
        self._applied_funding = {
            (str(item[0]), int(item[1]))
            for item in (data.get("applied_funding") or [])
            if isinstance(item, (list, tuple)) and len(item) >= 2
        }

    @property
    def equity(self) -> float:
        unrealized = sum(float(p.get("unrealized_pnl", 0) or 0) for p in self._positions.values())
        return round(self.cash + unrealized, 2)
