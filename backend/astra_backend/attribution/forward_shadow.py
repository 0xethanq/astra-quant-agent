"""Zero-leakage forward shadow AI counterfactual ledger (read-only, zero live order capability)."""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Mapping, Sequence
from uuid import uuid4

from astra_backend.exchanges.base import canonical_base

_ZERO = Decimal("0")
_DEFAULT_FEE_BPS = Decimal("10")  # conservative round-trip taker+slippage bps
_DEFAULT_MAX_HOLD_MS = 72 * 3_600_000
_MAX_SETTLED_RETAINED = 200
_MAX_OPEN_TRACKS = 100


def _dec(val: Any) -> Decimal:
    if val is None or val == "":
        return _ZERO
    return Decimal(str(val))


def _q2(val: Decimal) -> str:
    return format(val.quantize(Decimal("0.01")), "f")


def _q6(val: Decimal) -> str:
    return format(val.quantize(Decimal("0.000001")), "f")


def empty_counterfactual_ledger() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "open_tracks": [],
        "settled_tracks": [],
        "totals": {
            "settled_count": 0,
            "veto_tp_count": 0,
            "veto_tp_usdt": "0.00",
            "veto_fp_count": 0,
            "veto_fp_usdt": "0.00",
            "reduce_count": 0,
            "reduce_net_impact_usdt": "0.00",
            "early_exit_count": 0,
            "early_exit_net_impact_usdt": "0.00",
            "gross_ai_impact_usdt": "0.00",
            "fail_closed_error_count": 0,
            "budget_halted_count": 0,
        },
    }


def ensure_counterfactual_ledger(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict) or not isinstance(raw.get("totals"), dict):
        return empty_counterfactual_ledger()
    base = empty_counterfactual_ledger()
    base["open_tracks"] = list(raw.get("open_tracks") or [])[:_MAX_OPEN_TRACKS]
    base["settled_tracks"] = list(raw.get("settled_tracks") or [])[-_MAX_SETTLED_RETAINED:]
    totals = dict(base["totals"])
    totals.update({k: v for k, v in raw["totals"].items() if k in totals})
    base["totals"] = totals
    return base


def _estimate_notional_usdt(
    *,
    entry_price: Decimal,
    sl_price: Decimal,
    equity_usdt: Decimal,
    risk_ratio: Decimal,
    scale: Decimal,
) -> Decimal:
    if entry_price <= _ZERO or equity_usdt <= _ZERO:
        return _ZERO
    risk_budget = equity_usdt * risk_ratio * scale
    if sl_price > _ZERO and sl_price != entry_price:
        sl_frac = (entry_price - sl_price).copy_abs() / entry_price
        if sl_frac > Decimal("0.0005"):
            # Cap counterfactual notional at 2x equity to stay conservative
            raw_notional = risk_budget / sl_frac
            return min(raw_notional, equity_usdt * Decimal("2") * scale)
    return equity_usdt * Decimal("0.10") * scale


def record_ai_interventions(
    ledger: dict[str, Any],
    events: Sequence[Mapping[str, Any]],
    *,
    equity_usdt: float,
    risk_ratio: float,
    now_ms: int,
) -> dict[str, Any]:
    """Append newly observed V3 AI interventions to the forward counterfactual ledger."""
    state = ensure_counterfactual_ledger(ledger)
    totals = state["totals"]
    open_tracks = list(state["open_tracks"])
    existing_keys = {
        (t.get("kind"), t.get("inst_id"), t.get("side"), int(t.get("opened_ts_ms") or 0))
        for t in open_tracks
    }
    eq_dec = _dec(equity_usdt)
    rr_dec = _dec(risk_ratio)

    for ev in events or ():
        kind = str(ev.get("kind") or "").strip().lower()
        if kind == "fail_closed_error":
            totals["fail_closed_error_count"] = int(totals.get("fail_closed_error_count") or 0) + 1
            continue
        if kind == "budget_halted":
            totals["budget_halted_count"] = int(totals.get("budget_halted_count") or 0) + 1
            continue
        if kind not in {"veto", "reduce_half", "early_exit"}:
            continue

        inst_id = str(ev.get("inst_id") or "").strip()
        base = canonical_base(inst_id)
        side = str(ev.get("side") or "long").strip().lower()
        entry_px = _dec(ev.get("entry_price"))
        sl_px = _dec(ev.get("sl_price"))
        tp_px = _dec(ev.get("tp_price"))
        if not inst_id or entry_px <= _ZERO or side not in {"long", "short"}:
            continue

        dedup_key = (kind, inst_id, side, int(now_ms))
        if dedup_key in existing_keys:
            continue
        existing_keys.add(dedup_key)

        explicit_notional = _dec(ev.get("notional_usdt"))
        if explicit_notional > _ZERO:
            notional = explicit_notional
        else:
            scale = Decimal("0.5") if kind == "reduce_half" else _dec(ev.get("size_fraction") or 1)
            notional = _estimate_notional_usdt(
                entry_price=entry_px, sl_price=sl_px, equity_usdt=eq_dec, risk_ratio=rr_dec, scale=scale,
            )
        if notional <= _ZERO:
            continue

        hold_hours = float(ev.get("hold_horizon_hours") or 72.0)
        expires_at = int(now_ms) + max(3_600_000, int(hold_hours * 3_600_000))
        open_tracks.append({
            "track_id": uuid4().hex[:12],
            "kind": kind,
            "inst_id": inst_id,
            "base": base,
            "side": side,
            "playbook": str(ev.get("playbook") or "unspecified"),
            "opened_ts_ms": int(now_ms),
            "expires_at_ms": expires_at,
            "entry_price": format(entry_px, "f"),
            "sl_price": format(sl_px, "f") if sl_px > _ZERO else None,
            "tp_price": format(tp_px, "f") if tp_px > _ZERO else None,
            "notional_usdt": _q2(notional),
            "ai_reason": str(ev.get("reason") or "")[:120],
            "decision_source": str(ev.get("decision_source") or "llm_live"),
        })

    state["open_tracks"] = open_tracks[-_MAX_OPEN_TRACKS:]
    return state


def step_counterfactual_ledger(
    ledger: dict[str, Any],
    candle_snapshot: Mapping[str, Mapping[str, Any]],
    *,
    now_ms: int,
    fee_bps: Decimal = _DEFAULT_FEE_BPS,
) -> dict[str, Any]:
    """Settle open counterfactual tracks against real live market ticks (conservative SL-first on conflict)."""
    state = ensure_counterfactual_ledger(ledger)
    if not state["open_tracks"]:
        return state

    totals = state["totals"]
    still_open: list[dict[str, Any]] = []
    settled = list(state["settled_tracks"])

    for track in state["open_tracks"]:
        base = str(track.get("base") or canonical_base(track.get("inst_id") or ""))
        bar = candle_snapshot.get(base) or candle_snapshot.get(str(track.get("inst_id") or ""))
        opened = int(track.get("opened_ts_ms") or 0)
        if not isinstance(bar, Mapping) or now_ms <= opened or int(bar.get("ts_ms") or now_ms) <= opened:
            still_open.append(track)
            continue

        high = _dec(bar.get("high") or bar.get("close"))
        low = _dec(bar.get("low") or bar.get("close"))
        close = _dec(bar.get("close"))
        if close <= _ZERO:
            still_open.append(track)
            continue

        entry_px = _dec(track.get("entry_price"))
        sl_px = _dec(track.get("sl_price"))
        tp_px = _dec(track.get("tp_price"))
        side = str(track.get("side") or "long")
        expires_at = int(track.get("expires_at_ms") or (int(track.get("opened_ts_ms") or 0) + _DEFAULT_MAX_HOLD_MS))

        exit_px: Decimal | None = None
        exit_reason = ""
        if side == "long":
            hit_sl = sl_px > _ZERO and low <= sl_px
            hit_tp = tp_px > _ZERO and high >= tp_px
        else:
            hit_sl = sl_px > _ZERO and high >= sl_px
            hit_tp = tp_px > _ZERO and low <= tp_px

        # Conservative SL-first resolution when both hit inside the same tick window
        if hit_sl:
            exit_px = sl_px
            exit_reason = "COUNTERFACTUAL_SL"
        elif hit_tp:
            exit_px = tp_px
            exit_reason = "COUNTERFACTUAL_TP"
        elif int(now_ms) >= expires_at:
            exit_px = close
            exit_reason = "COUNTERFACTUAL_HORIZON"

        if exit_px is None:
            still_open.append(track)
            continue

        notional = _dec(track.get("notional_usdt"))
        ret_frac = ((exit_px - entry_px) / entry_px) if side == "long" else ((entry_px - exit_px) / entry_px)
        fee_usdt = notional * (fee_bps / Decimal("10000"))
        cf_pnl = notional * ret_frac - fee_usdt
        # Positive ai_impact means AI saved money (counterfactual lost); negative means AI missed profit
        ai_impact = -cf_pnl

        kind = str(track.get("kind") or "veto")
        totals["settled_count"] = int(totals.get("settled_count") or 0) + 1
        totals["gross_ai_impact_usdt"] = _q2(_dec(totals.get("gross_ai_impact_usdt")) + ai_impact)

        if kind == "veto":
            if cf_pnl < _ZERO:
                totals["veto_tp_count"] = int(totals.get("veto_tp_count") or 0) + 1
                totals["veto_tp_usdt"] = _q2(_dec(totals.get("veto_tp_usdt")) + (-cf_pnl))
            elif cf_pnl > _ZERO:
                totals["veto_fp_count"] = int(totals.get("veto_fp_count") or 0) + 1
                totals["veto_fp_usdt"] = _q2(_dec(totals.get("veto_fp_usdt")) + cf_pnl)
        elif kind == "reduce_half":
            totals["reduce_count"] = int(totals.get("reduce_count") or 0) + 1
            totals["reduce_net_impact_usdt"] = _q2(_dec(totals.get("reduce_net_impact_usdt")) + ai_impact)
        elif kind == "early_exit":
            totals["early_exit_count"] = int(totals.get("early_exit_count") or 0) + 1
            totals["early_exit_net_impact_usdt"] = _q2(_dec(totals.get("early_exit_net_impact_usdt")) + ai_impact)

        settled.append({
            **track,
            "settled_ts_ms": int(now_ms),
            "exit_price": format(exit_px, "f"),
            "exit_reason": exit_reason,
            "counterfactual_pnl_usdt": _q2(cf_pnl),
            "ai_impact_usdt": _q2(ai_impact),
        })

    state["open_tracks"] = still_open
    state["settled_tracks"] = settled[-_MAX_SETTLED_RETAINED:]
    return state


def summarize_forward_counterfactual_ledger(
    ledger: Any,
    token_usage: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a zero-leakage forward AI attribution report from the shadow counterfactual ledger."""
    state = ensure_counterfactual_ledger(ledger)
    totals = state["totals"]
    usage = token_usage if isinstance(token_usage, Mapping) else {}
    llm_cost = _dec(usage.get("estimated_cost_usd_str") or usage.get("estimated_cost_usd") or "0")
    gross_impact = _dec(totals.get("gross_ai_impact_usdt"))
    net_ai_value = gross_impact - llm_cost

    tp_cnt = int(totals.get("veto_tp_count") or 0)
    fp_cnt = int(totals.get("veto_fp_count") or 0)
    veto_settled = tp_cnt + fp_cnt
    veto_precision = round((tp_cnt / veto_settled) * 100.0, 2) if veto_settled > 0 else None
    settled_cnt = int(totals.get("settled_count") or 0)
    negative_warning = bool(settled_cnt >= 5 and net_ai_value < _ZERO)

    return {
        "evidence_type": "forward_shadow_zero_leakage",
        "open_tracks_count": len(state["open_tracks"]),
        "settled_tracks_count": settled_cnt,
        "veto_tp_avoided_loss_count": tp_cnt,
        "veto_tp_avoided_loss_usdt": str(totals.get("veto_tp_usdt") or "0.00"),
        "veto_fp_missed_profit_count": fp_cnt,
        "veto_fp_missed_profit_usdt": str(totals.get("veto_fp_usdt") or "0.00"),
        "veto_precision_pct": veto_precision,
        "reduce_count": int(totals.get("reduce_count") or 0),
        "reduce_net_impact_usdt": str(totals.get("reduce_net_impact_usdt") or "0.00"),
        "early_exit_count": int(totals.get("early_exit_count") or 0),
        "early_exit_net_impact_usdt": str(totals.get("early_exit_net_impact_usdt") or "0.00"),
        "gross_ai_impact_usdt": _q2(gross_impact),
        "actual_llm_cost_usd": _q6(llm_cost),
        "net_ai_value_usdt": _q2(net_ai_value),
        "fail_closed_error_count": int(totals.get("fail_closed_error_count") or 0),
        "budget_halted_count": int(totals.get("budget_halted_count") or 0),
        "negative_ai_warning": negative_warning,
        "recommendation": (
            "前向实测 AI 净贡献为负，建议核查归因明细并考虑切换为确定性模式或更换模型"
            if negative_warning
            else ("样本仍在积累中（已结算不足 5 笔）" if settled_cnt < 5 else "前向实测 AI 净贡献为正")
        ),
        "recent_settled": list(state["settled_tracks"][-20:]),
    }
