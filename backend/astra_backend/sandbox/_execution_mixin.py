"""In-memory order fill, funding settlement, protective trigger, and position close mixin."""
from __future__ import annotations

from decimal import Decimal
import logging
from typing import Any, Dict, Optional

from astra_backend.exchanges.base import canonical_base
from scripts.trader.managed_exit_kernel import evaluate_managed_exit_step
from astra_backend.execution.profit_guard import sample_guard

_logger = logging.getLogger(__name__)


class _SandboxExecutionMixin:
    """Simulation matching, funding, trigger evaluation, and close settlement methods."""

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

            # A minute straddling expiry cannot prove which side of the deadline traded.
            if o.get("expires_at_ms") and candle.get("end_ms", 0) > o["expires_at_ms"]:
                continue
            low = float(candle.get("low") or candle.get("close", 0))
            high = float(candle.get("high") or candle.get("close", 0))
            limit_px = float(o["price"])
            side = o["side"].lower()

            otype = str(o.get("order_type") or "limit").strip().lower()
            fill = False
            fill_px = limit_px
            strict = o.get("strict_limit_fill")
            if side == "buy" and (low < limit_px if strict else low <= limit_px):
                fill = True
                fill_px = limit_px if otype == "post_only" else min(limit_px, float(candle.get("open", limit_px)))
            elif side == "sell" and (high > limit_px if strict else high >= limit_px):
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
            from astra_backend.execution.exit_kernel import DEFAULT_SCALE_OUT_RATIO, is_chop_regime

            init_sl_val = float(order.get("initial_sl_px") or order.get("attached_sl_px") or 0.0)
            atr_val = float(order.get("atr") or 0.0)
            tp1_val = float(order.get("tp1_px") or 0.0)
            exit_pol = str(order.get("exit_policy") or "").strip().lower()
            if tp1_val <= 0 and order.get("auto_tp1") and atr_val > 0 and exit_pol not in {"chandelier", "range_target"}:
                try:
                    from scripts.trader.tp1 import compute_tp1

                    tp1_auto = compute_tp1(
                        fill_px,
                        atr_val,
                        pos_side == "long",
                        prec=8,
                        initial_stop_px=init_sl_val or None,
                        tp2_px=order.get("attached_tp_px"),
                    )
                    if tp1_auto and tp1_auto > 0:
                        tp1_val = float(tp1_auto)
                except Exception as exc:
                    _logger.debug("Sandbox auto TP1 computation skipped for %s: %s", base, exc)
            entry_reg = str(order.get("entry_regime") or "UNKNOWN")
            raw_is_chop = order.get("is_chop")
            is_chop_flag = bool(raw_is_chop) if raw_is_chop is not None else is_chop_regime(entry_reg)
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
                "reduced_count": 0,
                "atr_entry": atr_val,
                "initial_sl_px": init_sl_val,
                "tp1_px": tp1_val,
                "scale_out_ratio": float(order.get("scale_out_ratio") or DEFAULT_SCALE_OUT_RATIO),
                "be_offset_pct": float(order.get("be_offset_pct") or 0.0030),
                "time_stop_hours": float(order.get("time_stop_hours") or 0.0),
                "time_stop_band": float(order.get("time_stop_band") or 0.15),
                "time_stop_mult": float(order.get("time_stop_mult") or 1.0),
                "time_decay_stop_r": float(order.get("time_decay_stop_r") or 0.55),
                "max_hold_ms": int(order.get("max_hold_ms") or 0),
                "entry_regime": entry_reg,
                "is_chop": is_chop_flag,
                "decision_id": order.get("decision_id"),
                "playbook": str(order.get("playbook") or "UNKNOWN"),
                "exit_policy": exit_pol,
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
            self.attach_protective_orders(
                base,
                pos_side,
                tp_px=order.get("attached_tp_px"),
                sl_px=order.get("attached_sl_px"),
                contracts=contracts,
            )

        self._trades.append({
            "order_id": order["order_id"],
            "decision_id": order.get("decision_id"),
            "base": base,
            "side": side,
            "pos_side": pos_side,
            "contracts": contracts,
            "price": fill_px,
            "fee": fee,
            "is_maker": is_maker,
            "ts_ms": self.sim_time_ms,
        })

    def _protective_fill(self, base: str, level: float, pos_side: str, *, stop: bool = False) -> float:
        is_long = pos_side == "long"
        mark = self._mark_candles.get(base)
        if mark:
            trade = self._current_candles[base]
            # Shadow warehouse OHLC is serialized as strings. Compare exact prices
            # before passing the execution reference to the legacy sandbox.
            price = Decimal(str(trade["close"]))
            if stop:
                opening, trigger = Decimal(str(mark["open"])), Decimal(str(level))
                adverse = min if is_long else max
                if adverse(opening, trigger) == opening:
                    price = adverse(price, Decimal(str(trade["open"])))
                price = adverse(price, trigger)
            reference = float(price)
        else:
            reference = level
        slip = self._stop_slippage_for(base) if stop else self._slippage_for(base)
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
        sub_bars = self._sub_bars.get(base)
        if not sub_bars:
            return None
        is_long = pos_side == "long"
        for idx, sb in enumerate(sub_bars):
            s_lo = float(sb.get("low") if sb.get("low") is not None else sb.get("close", 0.0))
            s_hi = float(sb.get("high") if sb.get("high") is not None else sb.get("close", 0.0))
            hit_sl = (s_lo <= sl_px) if is_long else (s_hi >= sl_px)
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

            if sl_hit_bar and not skip_sl_initial:
                active_algo["state"] = "filled"
                to_close.append((pos_key, self._protective_fill(base, float(sl_px), pos_side, stop=True), "STOP_LOSS", float(sl_px)))
                continue

            if tp1_hit_bar and amt > 0:
                from astra_backend.execution.exit_kernel import DEFAULT_SCALE_OUT_RATIO, compute_tp1_breakeven_sl

                ratio = max(0.1, min(0.8, float(pos.get("scale_out_ratio") or DEFAULT_SCALE_OUT_RATIO)))
                close_amt = amt * ratio
                rem_amt = amt - close_amt
                if rem_amt > 0:
                    fill_px = self._protective_fill(base, tp1_px, pos_side) if base in self._mark_candles else tp1_px
                    self._settle_partial_close(pos, close_amt, fill_px, exit_reason="SCALE_OUT_TP1", trigger_px=tp1_px)
                    pos["scale_out_done"] = True
                    be_off = float(pos.get("be_offset_pct") or 0.0030)
                    spec_d = self._instrument_specs.get(base) if isinstance(getattr(self, "_instrument_specs", None), dict) else None
                    tick_sz = float((spec_d or {}).get("tickSz") or (spec_d or {}).get("tick_size") or 0.0) if isinstance(spec_d, dict) else 0.0
                    be_px = compute_tp1_breakeven_sl(
                        entry_px,
                        initial_sl,
                        pos_side == "long",
                        min_be_pct=be_off,
                        tick_size=tick_sz,
                        prec=8,
                    )
                    if pos_side == "long":
                        active_algo["sl_trigger_px"] = max(float(sl_px or 0.0), be_px)
                    else:
                        active_algo["sl_trigger_px"] = min(float(sl_px or 1e18), be_px)
                    sl_px = active_algo["sl_trigger_px"]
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

            if tp2_hit_bar:
                active_algo["state"] = "filled"
                to_close.append((pos_key, self._protective_fill(base, float(tp_px), pos_side, stop=False), "TAKE_PROFIT", float(tp_px)))
                continue

            atr_e = float(pos.get("atr_entry") or 0.0)
            spec_d = self._instrument_specs.get(base) if isinstance(getattr(self, "_instrument_specs", None), dict) else None
            tick_sz = float((spec_d or {}).get("tickSz") or (spec_d or {}).get("tick_size") or 0.0) if isinstance(spec_d, dict) else 0.0
            from astra_backend.execution.exit_kernel import align_stop_price, evaluate_time_stop_and_decay, is_chop_regime

            is_chop_pos = bool(pos.get("is_chop")) or is_chop_regime(pos.get("entry_regime"))
            is_long = pos_side == "long"
            # B uses closed five-minute marks, never the ordinary intrabar ATR ratchet.
            if atr_e > 0 and pos.get("exit_policy") != "shadow_lock":
                be_off = float(pos.get("be_offset_pct") or 0.0030)
                if is_long:
                    peak_px = max(float(pos.get("peak_favorable_px") or entry_px), high)
                    peak_profit_px = peak_px - entry_px
                else:
                    peak_px = min(float(pos.get("peak_favorable_px") or entry_px), low)
                    peak_profit_px = entry_px - peak_px
                pos["peak_favorable_px"] = peak_px
                r_unit = abs(entry_px - initial_sl) if initial_sl > 0 else 0.0
                guard = None
                if pos.get("exit_policy") == "managed":
                    guard = sample_guard(
                        pos.setdefault("profit_guard", {}), long=is_long, entry=entry_px,
                        initial_stop=initial_sl, current_stop=sl_px, mark=cur_px,
                        tick=tick_sz or "0.00000001", now_s=self.sim_time_ms // 1000,
                        opened_s=pos["opened_ts_ms"] // 1000, atr=atr_e, chop=is_chop_pos,
                        cost_fraction=be_off,
                    )
                decision = evaluate_managed_exit_step(
                    guard=guard,
                    is_long=is_long,
                    entry_px=entry_px,
                    cur_px=cur_px,
                    atr=atr_e,
                    prec=8,
                    old_sl=float(sl_px or 0.0),
                    peak_price=peak_px,
                    peak_profit_px=peak_profit_px,
                    r_unit=r_unit,
                    is_chop=is_chop_pos,
                    chandelier_atr_mult=1.8,
                    tier2_lock_atr_mult=1.0,
                    be_offset_pct=be_off,
                )
                if decision.sl_tightened:
                    aligned_sl = align_stop_price(decision.dynamic_floor_sl, tick_sz, is_long=is_long, prec=8)
                    active_algo["sl_trigger_px"] = aligned_sl
                    sl_px = aligned_sl
                if decision.exit_action == "FLOOR_EXIT":
                    active_algo["state"] = "filled"
                    exit_p = self._protective_fill(base, cur_px, pos_side, stop=True)
                    to_close.append((pos_key, exit_p, "FLOOR_EXIT", decision.dynamic_floor_sl or cur_px))
                    continue
                if decision.exit_action == "MOMENTUM_PULLBACK":
                    active_algo["state"] = "filled"
                    exit_p = self._protective_fill(base, cur_px, pos_side)
                    to_close.append((pos_key, exit_p, "MOMENTUM_PULLBACK", cur_px))
                    continue

            ts_hours = float(pos.get("time_stop_hours") or 0.0)
            opened_ms = int(pos.get("opened_ts_ms") or self.sim_time_ms)
            if ts_hours > 0 and atr_e > 0:
                held_h = max(0.0, (self.sim_time_ms - opened_ms) / 3_600_000.0)
                ts_eval = evaluate_time_stop_and_decay(
                    entry_px=entry_px,
                    cur_px=cur_px,
                    initial_stop_px=initial_sl,
                    old_sl_px=float(sl_px or 0.0),
                    is_long=is_long,
                    held_hours=held_h,
                    max_hold_hours=ts_hours,
                    atr_ref=atr_e,
                    time_stop_band=float(pos.get("time_stop_band") or 0.15),
                    is_chop=is_chop_pos,
                    time_stop_mult=float(pos.get("time_stop_mult") or 1.0),
                    time_decay_stop_r=float(pos.get("time_decay_stop_r") or 0.55),
                    tick_size=tick_sz,
                    prec=8,
                )
                if ts_eval.time_stop_due:
                    active_algo["state"] = "filled"
                    exit_p = self._protective_fill(base, cur_px, pos_side)
                    to_close.append((pos_key, exit_p, "TIME_STOP", None))
                elif ts_eval.tightened_sl is not None:
                    active_algo["sl_trigger_px"] = ts_eval.tightened_sl
                    sl_px = ts_eval.tightened_sl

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
            "decision_id": pos.get("decision_id"),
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
            "decision_id": pos.get("decision_id"),
            "playbook": str(pos.get("playbook") or "UNKNOWN"),
            "opened_ts_ms": int(pos.get("opened_ts_ms") or self.sim_time_ms),
            "ts_ms": self.sim_time_ms,
        }
        self._trades.append(record)
        return record
