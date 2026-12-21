"""Sandbox Exchange Adapter: In-memory deterministic simulation matching BaseExchangeAdapter.

Enables zero-code switching between Live, Demo, and Backtesting/Sandbox environments
with zero look-ahead bias and realistic order execution models.
"""
from __future__ import annotations

import copy
import math
from typing import Any, Dict, List, Optional

from astra_backend.exchanges.base import (
    BaseExchangeAdapter,
    ExchangeCapabilities,
    InstrumentSpec,
    canonical_base,
)
from astra_backend.sandbox._execution_mixin import _SandboxExecutionMixin
import logging
_logger = logging.getLogger(__name__)


class SandboxExchangeAdapter(_SandboxExecutionMixin, BaseExchangeAdapter):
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
            except (TypeError, ValueError) as exc:
                _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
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
            "scale_out_ratio": kwargs.get("scale_out_ratio", 0.50),
            "be_offset_pct": kwargs.get("be_offset_pct", 0.0030),
            "time_stop_hours": kwargs.get("time_stop_hours", 0.0),
            "time_stop_band": kwargs.get("time_stop_band", 0.15),
            "time_stop_mult": kwargs.get("time_stop_mult", 1.0),
            "time_decay_stop_r": kwargs.get("time_decay_stop_r", 0.55),
            "attached_tp_px": kwargs.get("attached_tp_px"),
            "attached_sl_px": kwargs.get("attached_sl_px"),
            "expires_at_ms": kwargs.get("expires_at_ms"),
            "max_hold_ms": kwargs.get("max_hold_ms"),
            "entry_regime": kwargs.get("entry_regime"),
            "is_chop": kwargs.get("is_chop"),
            "playbook": kwargs.get("playbook"),
            "exit_policy": kwargs.get("exit_policy"),
            "auto_tp1": kwargs.get("auto_tp1", False),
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
        pos["reduced_count"] = int(pos.get("reduced_count") or 0) + 1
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
