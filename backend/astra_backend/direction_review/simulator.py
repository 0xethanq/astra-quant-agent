"""Point-in-time archived-plan execution simulator for A vs G / E / G+E arms."""
from __future__ import annotations

import bisect
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
from typing import Any

from astra_backend.sandbox.cost_model import (
    DEFAULT_MAKER_FEE,
    DEFAULT_SLIPPAGE,
    DEFAULT_STOP_SLIPPAGE,
    DEFAULT_TAKER_FEE,
    ExecutionCostModel,
    calibrate_cost_model_from_records,
)

from .evidence import CORE, SIDES, Pause, advance, classify, clock_status, timing_issue
from .report import _index_instruments, _snapshot
from .repository import (
    LOCAL,
    archive,
    load_simulation_market_data,
    load_trace_cost_records,
    read_initial_equity,
)
from .sim_models import (
    DEFAULT_ARMS,
    ArmSpec,
    ArmState,
    SimOrder,
    SimPosition,
    SimTrade,
    _dec,
    portfolio_pause_reason,
    resolve_smart_mode_parity,
)

MINUTE_MS = 60_000
_ZERO = Decimal("0")
_ONE = Decimal("1")
_HALF = Decimal("0.5")

__all__ = [
    "ArmSpec",
    "DEFAULT_ARMS",
    "SimOrder",
    "SimPosition",
    "SimTrade",
    "ArchivedPlanSimulator",
    "run_site_simulation",
]


class ArchivedPlanSimulator:
    """Deterministic minute-level archived-plan simulator across A/G/E arms."""

    def __init__(
        self,
        *,
        market_data: dict,
        cost_model: ExecutionCostModel,
        initial_equity: Decimal = Decimal("10000"),
        risk_ratio: Decimal = Decimal("0.015"),
        max_positions: int = 4,
        max_direction: int = 3,
        max_portfolio_open_r: Decimal = Decimal("3.0"),
        min_rr: Decimal = Decimal("1.4"),
        limit_ttl_ms: int = 60 * MINUTE_MS,
        time_stop_ms: int = 8 * 60 * MINUTE_MS,
        drift_atr_mult: Decimal = Decimal("0.8"),
        tick_sizes: dict[str, Decimal] | None = None,
    ) -> None:
        self.tick_sizes = tick_sizes or {}
        self.cost_model = cost_model
        self.initial_equity = initial_equity
        self.risk_ratio = risk_ratio
        self.max_positions = max_positions
        self.max_direction = max_direction
        self.max_portfolio_open_r = max_portfolio_open_r
        self.min_rr = min_rr
        self.limit_ttl_ms = limit_ttl_ms
        self.time_stop_ms = time_stop_ms
        self.drift_atr_mult = drift_atr_mult

        self.by_base_ts: dict[str, list[int]] = {}
        self.by_base_bars: dict[str, list[tuple[int, Decimal, Decimal, Decimal, Decimal]]] = {}
        self.marks_by_base: dict[str, dict[int, tuple[Decimal, Decimal, Decimal, Decimal]]] = {}
        self.funding_by_base: dict[str, list[tuple[int, Decimal]]] = {}
        self.last_price: dict[str, Decimal] = {}

        trade_map = market_data.get("trades") or {}
        mark_map = market_data.get("marks") or {}
        fund_map = market_data.get("funding") or {}
        idx = _index_instruments(trade_map.keys())
        for base, inst_id in idx.items():
            rows = trade_map.get(inst_id) or []
            self.by_base_bars[base] = rows
            self.by_base_ts[base] = [r[0] for r in rows]
            self.marks_by_base[base] = mark_map.get(inst_id) or {}
            self.funding_by_base[base] = fund_map.get(inst_id) or []

        all_ts_set: set[int] = set()
        for ts_list in self.by_base_ts.values():
            all_ts_set.update(ts_list)
        self.timeline: list[int] = sorted(all_ts_set)
        self.bar_lookup: dict[str, dict[int, tuple[Decimal, Decimal, Decimal, Decimal]]] = {
            base: {r[0]: (r[1], r[2], r[3], r[4]) for r in rows}
            for base, rows in self.by_base_bars.items()
        }
        self.has_marks = any(bool(m) for m in self.marks_by_base.values())
        self.has_funding = any(bool(f) for f in self.funding_by_base.values())

    def _fees_and_slip(self, base: str, spec: ArmSpec) -> tuple[Decimal, Decimal, Decimal, Decimal]:
        prof = self.cost_model.for_symbol(base)
        maker = _dec(prof.maker_fee, Decimal(str(DEFAULT_MAKER_FEE)))
        taker = _dec(prof.taker_fee, Decimal(str(DEFAULT_TAKER_FEE)))
        slip = _dec(prof.slippage, Decimal(str(DEFAULT_SLIPPAGE))) * spec.slippage_mult
        stop_slip = _dec(prof.stop_slippage, Decimal(str(DEFAULT_STOP_SLIPPAGE))) * spec.slippage_mult
        return maker, taker, slip, stop_slip

    def _equity(self, st: ArmState) -> Decimal:
        eq = st.cash
        for pos in st.positions.values():
            px = self.last_price.get(pos.symbol, pos.entry_px)
            upl = (px - pos.entry_px) if pos.side == "long" else (pos.entry_px - px)
            eq += upl * pos.remaining_qty
        return eq

    def _update_drawdown(self, st: ArmState) -> None:
        eq = self._equity(st)
        if eq > st.equity_peak:
            st.equity_peak = eq
        elif st.equity_peak > 0:
            dd = (st.equity_peak - eq) / st.equity_peak * Decimal("100")
            if dd > st.max_drawdown_pct:
                st.max_drawdown_pct = dd

    def _open_risk_r(self, st: ArmState, equity: Decimal) -> Decimal:
        one_r = equity * self.risk_ratio
        if one_r <= 0:
            return _ZERO
        total = _ZERO
        for pos in st.positions.values():
            down = max(_ZERO, pos.entry_px - pos.stop_px) if pos.side == "long" else max(_ZERO, pos.stop_px - pos.entry_px)
            total += (down * pos.remaining_qty) / one_r
        return total

    def _fill_order(self, st: ArmState, order: SimOrder, fill_px: Decimal, ts_ms: int, *, is_maker: bool) -> bool:
        if order.symbol in st.positions:
            st.counts["skip_already_open"] += 1
            return False
        if len(st.positions) >= self.max_positions:
            st.counts["skip_max_positions"] += 1
            return False
        if sum(1 for p in st.positions.values() if p.side == order.side) >= self.max_direction:
            st.counts["skip_max_direction"] += 1
            return False
        pause_why = portfolio_pause_reason(st.stops_by_side, order.side, ts_ms // 1000)
        if pause_why:
            st.counts[f"cooldown_{pause_why}"] += 1
            return False
        equity = self._equity(st)
        if equity <= 0:
            st.counts["skip_no_equity"] += 1
            return False
        rem_r = self.max_portfolio_open_r - self._open_risk_r(st, equity)
        if rem_r <= Decimal("0.15"):
            st.counts["skip_portfolio_open_r"] += 1
            return False

        is_long = order.side == "long"
        sl_px, tp_px = order.stop_px, order.tp_px
        if not is_maker and order.planned_px > 0 and fill_px != order.planned_px:
            scale = fill_px / order.planned_px
            sl_px, tp_px = sl_px * scale, tp_px * scale

        stop_dist = (fill_px - sl_px) if is_long else (sl_px - fill_px)
        reward_dist = (tp_px - fill_px) if is_long else (fill_px - tp_px)
        if stop_dist <= 0 or reward_dist <= 0 or (reward_dist / stop_dist) < self.min_rr:
            st.counts["skip_invalid_rr"] += 1
            return False

        cand_r = min(max(Decimal("0.25"), min(_ONE, order.risk_weight_r)), rem_r)
        risk_usdt = equity * self.risk_ratio * cand_r
        qty = risk_usdt / stop_dist
        notional = qty * fill_px
        free_margin = equity - sum(p.margin_locked for p in st.positions.values())
        max_margin = min(equity * Decimal("0.20"), max(_ZERO, free_margin))
        lev = max(Decimal("2"), min(Decimal("5"), order.leverage))
        if max_margin <= 0:
            st.counts["skip_no_margin"] += 1
            return False
        if notional > max_margin * lev:
            notional = max_margin * lev
            qty = notional / fill_px
            risk_usdt = qty * stop_dist
        if qty <= 0:
            return False

        maker_fee, taker_fee, _, _ = self._fees_and_slip(order.symbol, st.spec)
        entry_fee = notional * (maker_fee if is_maker else taker_fee)
        st.cash -= entry_fee
        tp1_px = (fill_px + stop_dist) if is_long else (fill_px - stop_dist)
        if (is_long and tp1_px >= tp_px) or ((not is_long) and tp1_px <= tp_px):
            tp1_px = _ZERO

        recent_stops = [t for t in st.stops_by_side[order.side] if 0 <= ts_ms // 1000 - t < 3600]
        st.seq += 1
        st.positions[order.symbol] = SimPosition(
            position_id=f"{st.spec.name}-{st.seq}",
            cycle_id=order.cycle_id,
            decision_ms=order.decision_ms,
            opened_ms=ts_ms,
            symbol=order.symbol,
            inst_id=order.inst_id,
            side=order.side,
            order_type=order.order_type,
            requested_style=order.requested_style,
            entry_px=fill_px,
            qty=qty,
            remaining_qty=qty,
            initial_stop_px=sl_px,
            stop_px=sl_px,
            tp1_px=tp1_px,
            tp2_px=tp_px,
            atr=order.atr,
            leverage=lev,
            margin_locked=notional / lev,
            risk_usdt=risk_usdt,
            entry_fee=entry_fee,
            group=order.group,
            e_demoted=order.e_demoted,
            post_stop_reentry=bool(recent_stops),
        )
        st.counts["fills_maker" if is_maker else "fills_taker"] += 1
        st.order_events.append({
            "event": "filled", "cycle_id": order.cycle_id, "decision_ms": order.decision_ms,
            "fill_ms": ts_ms, "symbol": order.symbol, "side": order.side,
            "requested_style": order.requested_style, "order_type": order.order_type,
            "planned_px": order.planned_px, "fill_px": fill_px, "group": order.group,
            "e_demoted": order.e_demoted,
        })
        return True

    def _close_position(
        self, st: ArmState, pos: SimPosition, exit_px: Decimal, ts_ms: int, *, reason: str,
        is_market_stop: bool = False,
    ) -> None:
        _, taker_fee, _, _ = self._fees_and_slip(pos.symbol, st.spec)
        diff = (exit_px - pos.entry_px) if pos.side == "long" else (pos.entry_px - exit_px)
        gross = diff * pos.remaining_qty
        fee = pos.remaining_qty * exit_px * taker_fee
        st.cash += gross - fee
        total_gross = pos.realized_gross + gross
        total_fees = pos.entry_fee + pos.realized_fees + fee
        net = total_gross - total_fees + pos.funding_pnl
        if is_market_stop and net < 0:
            st.stops_by_side[pos.side].append(ts_ms // 1000)
        bjt_day = datetime.fromtimestamp(pos.decision_ms // 1000, LOCAL).date().isoformat()
        utc_day = datetime.fromtimestamp(pos.decision_ms // 1000, timezone.utc).date().isoformat()
        st.trades.append(SimTrade(
            position_id=pos.position_id, cycle_id=pos.cycle_id, decision_ms=pos.decision_ms,
            opened_ms=pos.opened_ms, closed_ms=ts_ms, symbol=pos.symbol, side=pos.side,
            order_type=pos.order_type, requested_style=pos.requested_style,
            entry_px=pos.entry_px, exit_px=exit_px, gross_pnl=total_gross, fees=total_fees,
            funding_pnl=pos.funding_pnl, net_pnl=net, exit_reason=reason, group=pos.group,
            e_demoted=pos.e_demoted, post_stop_reentry=pos.post_stop_reentry,
            decision_day_bjt=bjt_day, decision_day_utc=utc_day,
            hold_ms=max(0, ts_ms - pos.opened_ms),
        ))
        st.positions.pop(pos.symbol, None)
        st.counts[f"exit_{reason}"] += 1

    def _step_minute(self, arms: list[ArmState], ts_ms: int) -> None:
        bars_now: dict[str, tuple[Decimal, Decimal, Decimal, Decimal]] = {}
        marks_now: dict[str, tuple[Decimal, Decimal, Decimal, Decimal]] = {}
        for base in CORE:
            bar = self.bar_lookup.get(base, {}).get(ts_ms)
            if bar is not None:
                bars_now[base] = bar
                self.last_price[base] = bar[3]
                marks_now[base] = self.marks_by_base.get(base, {}).get(ts_ms, bar)

        for st in arms:
            for base, pos in list(st.positions.items()):
                bar = bars_now.get(base)
                if bar is None:
                    continue
                for f_ts, rate in self.funding_by_base.get(base, ()):
                    if f_ts > ts_ms:
                        break
                    if (base, f_ts) in st.applied_funding:
                        continue
                    if pos.opened_ms < f_ts:
                        st.applied_funding.add((base, f_ts))
                        pnl = (-pos.remaining_qty * bar[0] if pos.side == "long" else pos.remaining_qty * bar[0]) * rate
                        st.cash += pnl
                        pos.funding_pnl += pnl

            for base, pos in list(st.positions.items()):
                bar = bars_now.get(base)
                if bar is None:
                    continue
                o_px, h_px, l_px, c_px = bar
                _, t_hi, t_lo, _ = marks_now[base]
                is_long = pos.side == "long"
                _, taker_fee, slip, stop_slip = self._fees_and_slip(base, st.spec)

                hit_sl = (t_lo <= pos.stop_px) if is_long else (t_hi >= pos.stop_px)
                hit_tp1 = (not pos.tp1_done and pos.tp1_px > 0 and ((h_px >= pos.tp1_px) if is_long else (l_px <= pos.tp1_px)))
                hit_tp2 = (h_px >= pos.tp2_px) if is_long else (l_px <= pos.tp2_px)

                if hit_sl and (hit_tp1 or hit_tp2):
                    st.counts["same_minute_sl_tp_conflicts"] += 1
                    if not st.spec.adverse_conflict_first:
                        hit_sl = False

                if hit_sl:
                    fill_px = pos.stop_px * (_ONE - stop_slip if is_long else _ONE + stop_slip)
                    self._close_position(st, pos, fill_px, ts_ms, reason="SL", is_market_stop=(not pos.tp1_done))
                    continue

                if hit_tp1:
                    close_qty = pos.remaining_qty * _HALF
                    diff = (pos.tp1_px - pos.entry_px) if is_long else (pos.entry_px - pos.tp1_px)
                    gross = diff * close_qty
                    fee = close_qty * pos.tp1_px * taker_fee
                    st.cash += gross - fee
                    pos.realized_gross += gross
                    pos.realized_fees += fee
                    pos.remaining_qty -= close_qty
                    pos.margin_locked = pos.margin_locked * _HALF
                    pos.tp1_done = True
                    new_sl = pos.entry_px * (Decimal("1.0030") if is_long else Decimal("0.9970"))
                    if (is_long and new_sl > pos.stop_px) or ((not is_long) and new_sl < pos.stop_px):
                        pos.stop_px = new_sl

                if hit_tp2 and base in st.positions:
                    fill_px = pos.tp2_px * (_ONE - slip if is_long else _ONE + slip)
                    self._close_position(st, pos, fill_px, ts_ms, reason="TP2")
                    continue

                if self.time_stop_ms > 0 and ts_ms >= pos.opened_ms + self.time_stop_ms:
                    fav = (c_px - pos.entry_px) if is_long else (pos.entry_px - c_px)
                    band = pos.atr * Decimal("0.15") if pos.atr > 0 else _ZERO
                    if not pos.tp1_done and fav <= band:
                        fill_px = c_px * (_ONE - slip if is_long else _ONE + slip)
                        self._close_position(st, pos, fill_px, ts_ms, reason="TIME_STOP", is_market_stop=True)
                        continue

            for oid, order in list(st.open_orders.items()):
                if ts_ms < order.active_from_ms:
                    continue
                if ts_ms >= order.expires_ms:
                    st.open_orders.pop(oid, None)
                    st.counts["order_expired"] += 1
                    st.order_events.append({
                        "event": "expired", "cycle_id": order.cycle_id, "decision_ms": order.decision_ms,
                        "ts_ms": ts_ms, "symbol": order.symbol, "side": order.side,
                        "order_type": order.order_type, "group": order.group, "e_demoted": order.e_demoted,
                    })
                    continue
                bar = bars_now.get(order.symbol)
                if bar is None:
                    continue
                o_px, h_px, l_px, _c_px = bar
                is_long = order.side == "long"
                _, _, slip, _ = self._fees_and_slip(order.symbol, st.spec)
                if order.order_type == "ioc":
                    fill_px = o_px * (_ONE + slip if is_long else _ONE - slip)
                    st.open_orders.pop(oid, None)
                    self._fill_order(st, order, fill_px, ts_ms, is_maker=False)
                    continue
                if (is_long and o_px <= order.stop_px) or ((not is_long) and o_px >= order.stop_px):
                    st.open_orders.pop(oid, None)
                    st.counts["order_cancelled_sl_breach"] += 1
                    continue
                if order.atr > 0 and abs(o_px - order.planned_px) > self.drift_atr_mult * order.atr:
                    st.open_orders.pop(oid, None)
                    st.counts["order_cancelled_drift"] += 1
                    continue
                filled = (
                    ((l_px < order.planned_px) if is_long else (h_px > order.planned_px))
                    if st.spec.strict_limit_fill
                    else ((l_px <= order.planned_px) if is_long else (h_px >= order.planned_px))
                )
                if filled:
                    st.open_orders.pop(oid, None)
                    self._fill_order(st, order, order.planned_px, ts_ms, is_maker=True)

            self._update_drawdown(st)

    def _apply_cycle(
        self, arms: list[ArmState], *, record: Any, plan: dict, pool: dict,
        decisions_idx: dict[str, str], cutoff: int, completed: int,
        cycle_issue: str | None, clock: dict, has_direction_clock: bool,
    ) -> None:
        cid = record["cycle_id"]
        strat_ver = str(record["strategy_version_id"] or "")
        pm_by_base: dict[str, dict] = {}
        for item in plan.get("position_management") or ():
            if isinstance(item, dict) and item.get("instId"):
                for b in _index_instruments([str(item["instId"])]):
                    pm_by_base[b] = item

        for st in arms:
            for base, pos in list(st.positions.items()):
                pm = pm_by_base.get(base)
                if not pm:
                    continue
                act = str(pm.get("action") or "HOLD").upper()
                cur_px = self.last_price.get(base, pos.entry_px)
                is_long = pos.side == "long"
                if act == "CLOSE_MARKET":
                    held_min = (completed - pos.opened_ms) / 60_000.0
                    if bool(pm.get("invalidation_triggered")) or (held_min >= 60.0 and _dec(pm.get("confidence"), Decimal("85")) >= Decimal("85")):
                        _, _, slip, _ = self._fees_and_slip(base, st.spec)
                        self._close_position(st, pos, cur_px * (_ONE - slip if is_long else _ONE + slip), completed, reason="AI_CLOSE")
                elif act in ("UPDATE_SL", "UPDATE_SL_TP"):
                    sug_sl = _dec(pm.get("suggested_sl_price"))
                    if sug_sl > 0 and ((is_long and pos.stop_px < sug_sl < cur_px) or ((not is_long) and cur_px < sug_sl < pos.stop_px)):
                        pos.stop_px = sug_sl

        for symbol in CORE:
            row = pool.get(symbol, {})
            inst = decisions_idx.get(symbol, row.get("instId") or symbol)
            source = clock.get("instruments", {}).get(inst, {})
            c_status = clock_status(source, cutoff)
            issue = cycle_issue
            if has_direction_clock and c_status != "aligned":
                issue = issue or (c_status if source else "missing_input_clock")
            decision = (plan.get("decisions") or {}).get(inst) or {}
            side = SIDES.get(decision.get("action"))

            for st in arms:
                g_reasons: dict[str, str] = {}
                ev_by_side: dict[str, Any] = {}
                for direction in SIDES.values():
                    ev = classify(pool, symbol, direction)
                    ev_by_side[direction] = ev
                    scope = (strat_ver, symbol, direction)
                    nxt_pause, reason = advance(
                        st.pauses.get(scope, Pause()), ev, completed_ms=completed,
                        issue=issue, proposed=(side == direction), release_bars=st.spec.release_bars,
                    )
                    st.pauses[scope] = nxt_pause
                    g_reasons[direction] = reason
                    if st.spec.direction_pause and nxt_pause.since_ms is not None:
                        for oid, ord_obj in list(st.open_orders.items()):
                            if ord_obj.symbol == symbol and ord_obj.side == direction:
                                st.open_orders.pop(oid, None)
                                st.counts["g_cancelled_resting"] += 1
                                st.order_events.append({
                                    "event": "g_cancelled_resting", "cycle_id": cid, "decision_ms": completed,
                                    "symbol": symbol, "side": direction, "group": ev.group,
                                })

                if side is None:
                    continue
                ev = ev_by_side[side]
                g_reason = g_reasons[side]
                if st.spec.direction_pause and g_reason in (
                    "wait_conflict", "wait_fresh_close", "wait_second_close", "released_next_decision", "unavailable",
                ):
                    st.counts[f"g_blocked_{g_reason}"] += 1
                    st.order_events.append({
                        "event": "g_blocked", "cycle_id": cid, "decision_ms": completed,
                        "symbol": symbol, "side": side, "group": ev.group, "reason": g_reason,
                    })
                    continue
                if symbol in st.positions:
                    st.counts["skip_has_position"] += 1
                    continue
                if any(o.symbol == symbol for o in st.open_orders.values()):
                    st.counts["skip_has_pending"] += 1
                    continue

                entry_px = _dec(decision.get("entry_price"))
                stop_px = _dec(decision.get("stop_loss_price"))
                tp_px = _dec(decision.get("take_profit_price"))
                if entry_px <= 0 or stop_px <= 0 or tp_px <= 0:
                    st.counts["skip_invalid_prices"] += 1
                    continue

                active_from_ms = ((completed // MINUTE_MS) + 1 + st.spec.delay_minutes) * MINUTE_MS
                ts_list = self.by_base_ts.get(symbol) or []
                idx_bar = bisect.bisect_left(ts_list, active_from_ms)
                if idx_bar >= len(ts_list) or ts_list[idx_bar] > active_from_ms + 5 * MINUTE_MS:
                    st.counts["skip_no_1m_market_data"] += 1
                    continue
                market_px = self.by_base_bars[symbol][idx_bar][1]

                style = str(decision.get("execution_style") or "market_ioc").strip().lower()
                conf = _dec(decision.get("calibrated_confidence") or decision.get("confidence"), Decimal("65"))
                atr = _dec(row.get("atr_1h") or row.get("atr") or (row.get("features_4h") or {}).get("atr_4h"))
                ord_type, e_demoted, route_reason = resolve_smart_mode_parity(
                    style, planned_px=entry_px, market_px=market_px, is_long=(side == "long"),
                    confidence=conf, atr=atr, forbid_pullback_ioc=st.spec.forbid_pullback_ioc,
                    breadth_opposed=(ev.group in ("both", "breadth")),
                )
                if (st.spec.passive_distance and style == "pullback_limit"
                        and decision.get("playbook") == "trend_continuation"):
                    from astra_backend.shadow_experiments import passive_quote

                    adjusted = passive_quote(
                        entry_px, row.get("price"), row.get("bidPx"), row.get("askPx"),
                        self.tick_sizes.get(symbol) or row.get("tickSz"), stop_px, tp_px,
                        long=side == "long", half=st.spec.passive_distance == "half",
                    )
                    if adjusted is None or (adjusted >= market_px if side == "long" else adjusted <= market_px):
                        st.counts["passive_quote_rejected"] += 1
                        continue
                    entry_px = adjusted
                    ord_type, e_demoted, route_reason = "limit", False, "passive"
                st.counts[f"route_{route_reason}"] += 1
                if ord_type == "reject":
                    st.order_events.append({
                        "event": "e_rejected_crossing", "cycle_id": cid, "decision_ms": completed,
                        "symbol": symbol, "side": side, "requested_style": style,
                        "planned_px": entry_px, "market_px": market_px, "group": ev.group,
                    })
                    continue
                st.seq += 1
                oid = f"{st.spec.name}-ord-{st.seq}"
                st.open_orders[oid] = SimOrder(
                    order_id=oid, cycle_id=cid, decision_ms=completed, active_from_ms=active_from_ms,
                    expires_ms=active_from_ms + self.limit_ttl_ms, symbol=symbol, inst_id=inst,
                    side=side, order_type=ord_type, requested_style=style, planned_px=entry_px,
                    stop_px=stop_px, tp_px=tp_px, atr=atr,
                    risk_weight_r=_dec(decision.get("risk_weight_r"), Decimal("0.75")),
                    leverage=_dec(decision.get("leverage"), Decimal("3")),
                    group=ev.group, confidence=conf, strategy_version_id=strat_ver, e_demoted=e_demoted,
                )

    def run(
        self, root: Path, venue: str, start: int, end: int, *, arms: tuple[ArmSpec, ...] = DEFAULT_ARMS,
    ) -> dict[str, Any]:
        arm_states = [ArmState(spec=spec, initial_equity=self.initial_equity, cash=self.initial_equity) for spec in arms]
        t_idx, t_len = 0, len(self.timeline)
        local_cycles = sub_cycles = 0

        with archive(root, venue, start, end) as (cycles, _fills, _account):
            for record in cycles:
                plan = json.loads(record["plan_json"], parse_float=Decimal)
                if "shared_signal" in plan:
                    sub_cycles += 1
                    continue
                local_cycles += 1
                completed = int(record["created_ms"])
                while t_idx < t_len and self.timeline[t_idx] <= completed:
                    self._step_minute(arm_states, self.timeline[t_idx])
                    t_idx += 1

                snapshot = _snapshot(record, venue)
                rows = snapshot["instruments"]
                instruments = _index_instruments(row["instId"] for row in rows)
                by_id = {row["instId"]: row for row in rows}
                pool = {base: by_id[inst] for base, inst in instruments.items()}
                decisions_idx = _index_instruments(plan.get("decisions") or {})
                context = snapshot.get("context") or {}
                clock = context.get("direction_clock") or {}
                as_of = int(record["as_of_ms"])
                cutoff = min(as_of, clock.get("dispatch_started_ms", as_of))
                cycle_issue = ("future_snapshot" if as_of > completed else timing_issue(pool, cutoff, completed))
                self._apply_cycle(
                    arm_states, record=record, plan=plan, pool=pool, decisions_idx=decisions_idx,
                    cutoff=cutoff, completed=completed, cycle_issue=cycle_issue,
                    clock=clock, has_direction_clock=("direction_clock" in context),
                )

        while t_idx < t_len and self.timeline[t_idx] < end:
            self._step_minute(arm_states, self.timeline[t_idx])
            t_idx += 1

        results: dict[str, Any] = {}
        for st in arm_states:
            eq_final = self._equity(st)
            realized_net = sum((t.net_pnl for t in st.trades), _ZERO)
            results[st.spec.name] = {
                "spec": {
                    "direction_pause": st.spec.direction_pause,
                    "release_bars": st.spec.release_bars,
                    "forbid_pullback_ioc": st.spec.forbid_pullback_ioc,
                    "strict_limit_fill": st.spec.strict_limit_fill,
                    "adverse_conflict_first": st.spec.adverse_conflict_first,
                    "slippage_mult": st.spec.slippage_mult,
                    "delay_minutes": st.spec.delay_minutes,
                    "passive_distance": st.spec.passive_distance,
                },
                "initial_equity": st.initial_equity,
                "final_equity": eq_final,
                "realized_net_pnl": realized_net,
                "unrealized_pnl": eq_final - (st.initial_equity + realized_net),
                "return_pct": (realized_net / st.initial_equity * Decimal("100")) if st.initial_equity > 0 else _ZERO,
                "max_drawdown_pct": st.max_drawdown_pct,
                "open_positions_at_end": len(st.positions),
                "counts": dict(st.counts),
                "trades": st.trades,
                "order_events": st.order_events,
            }

        return {
            "scope": {
                "venue": venue, "environment": "demo", "start_ms": start,
                "end_exclusive_ms": end, "initial_equity": self.initial_equity,
            },
            "local_cycles": local_cycles,
            "subscriber_cycles_skipped": sub_cycles,
            "market_coverage": {
                "minute_bars_loaded": len(self.timeline),
                "has_mark_1m": self.has_marks,
                "has_funding_history": self.has_funding,
                "cost_model_source": self.cost_model.source,
                "cost_model": self.cost_model.to_dict(),
            },
            "arms": results,
        }


def run_site_simulation(
    root: Path, venue: str, start: int, end: int, *,
    initial_equity: Decimal | None = None,
    arms: tuple[ArmSpec, ...] = DEFAULT_ARMS,
    include_stress: bool = False,
    tick_sizes: dict[str, Decimal] | None = None,
    limit_ttl_ms: int = 60 * MINUTE_MS,
) -> dict[str, Any]:
    """Load read-only archive data, calibrate site costs, and simulate arms."""
    market_data = load_simulation_market_data(root, venue, start, end, bar="1m")
    ord_rows, pos_rows = load_trace_cost_records(root, venue, start, end)
    cost_model = calibrate_cost_model_from_records(ord_rows, pos_rows)
    eq = initial_equity if initial_equity is not None else read_initial_equity(root, default=Decimal("10000"))

    run_arms = list(arms)
    if include_stress:
        for base_arm in arms:
            if base_arm.name in ("A", "G1", "E", "G1+E"):
                run_arms.extend((
                    ArmSpec(name=f"{base_arm.name}_slip2x", direction_pause=base_arm.direction_pause,
                            release_bars=base_arm.release_bars, forbid_pullback_ioc=base_arm.forbid_pullback_ioc,
                            slippage_mult=Decimal("2")),
                    ArmSpec(name=f"{base_arm.name}_delay1m", direction_pause=base_arm.direction_pause,
                            release_bars=base_arm.release_bars, forbid_pullback_ioc=base_arm.forbid_pullback_ioc,
                            delay_minutes=1),
                    ArmSpec(name=f"{base_arm.name}_touchfill", direction_pause=base_arm.direction_pause,
                            release_bars=base_arm.release_bars, forbid_pullback_ioc=base_arm.forbid_pullback_ioc,
                            strict_limit_fill=False),
                ))

    sim = ArchivedPlanSimulator(market_data=market_data, cost_model=cost_model, initial_equity=eq,
                                tick_sizes=tick_sizes, limit_ttl_ms=limit_ttl_ms)
    return sim.run(root, venue, start, end, arms=tuple(run_arms))


def run_passive_comparison(
    root: Path, venue: str, start: int, end: int, *,
    tick_sizes: dict[str, Decimal], limit_ttl_ms: int,
) -> dict[str, Any]:
    """Replay local plans twice with G2 and a shared, explicit passive order lifetime."""
    if start >= end or type(limit_ttl_ms) is not int or limit_ttl_ms <= 0:
        raise ValueError("Invalid replay window or order lifetime")
    if not tick_sizes or any(not isinstance(tick, Decimal) or not tick.is_finite() or tick <= 0
                             for tick in tick_sizes.values()):
        raise ValueError("Positive Decimal tick sizes required")
    return run_site_simulation(
        root, venue, start, end, tick_sizes=tick_sizes, limit_ttl_ms=limit_ttl_ms,
        arms=tuple(ArmSpec(name=mode, direction_pause=True, passive_distance=mode)
                   for mode in ("original", "half")),
    )
