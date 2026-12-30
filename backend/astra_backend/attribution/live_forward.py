"""Account-scoped live Pure-AI forward counterfactual ledger (read-only accounting, zero order capability)."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Mapping, Sequence

from astra_backend.attribution.forward_shadow import (
    empty_counterfactual_ledger,
    record_ai_interventions,
    step_counterfactual_ledger,
    summarize_forward_counterfactual_ledger,
)
from astra_backend.editions import canonical_usdt_base
from astra_backend.exchanges.base import canonical_base
from astra_backend.file_locks import file_lock
from astra_backend.llm.capabilities import estimate_spend_usd_decimal
from astra_backend.policy.io import _atomic_write_json
from astra_backend.strategy_workbench import ROOT
from astra_backend.trading_settings import config_path

_logger = logging.getLogger(__name__)
_ZERO = Decimal("0")


def _dir() -> Path:
    return config_path(ROOT).parent / "live_ai_attribution"


def _account_file(account_key: str) -> Path:
    slug = hashlib.sha256(str(account_key or "default").encode("utf-8")).hexdigest()[:24]
    return _dir() / f"{slug}.json"


def _empty_store(account_key: str) -> dict[str, Any]:
    return {
        "schema_version": 2,
        "account_key": str(account_key or ""),
        "strategy_version_id": None,
        "updated_at_ms": 0,
        "last_decision_ms": 0,
        "cycles_observed": 0,
        "token_usage": {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cached_tokens": 0,
            "total_tokens": 0,
            "estimated_cost_usd_str": "0.000000",
        },
        "ledger": empty_counterfactual_ledger(),
    }


def _read_store(path: Path, account_key: str) -> dict[str, Any]:
    root = {"schema_version": 2, "account_key": account_key, "scopes": {}}
    if not path.is_file():
        return root
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("account_key") != account_key:
        raise ValueError("Invalid forward ledger account")
    if raw.get("schema_version") == 1:
        root["legacy"] = raw
        return root
    if raw.get("schema_version") != 2 or not isinstance(raw.get("scopes"), dict):
        raise ValueError("Unsupported forward ledger format")
    return raw


def _finite_decimal(value: Any) -> Decimal:
    try:
        number = Decimal(str(value or 0))
    except InvalidOperation:
        return _ZERO
    return number if number.is_finite() else _ZERO


def _extract_ai_events(
    *,
    position_management: Sequence[Mapping[str, Any]] = (),
    blocked_entries: Sequence[Mapping[str, Any]] = (),
    cycle_failed: bool = False,
    budget_halted: bool = False,
    packages: Sequence[Mapping[str, Any]] = (),
    live_positions: Sequence[Mapping[str, Any]] | Mapping[str, Any] = (),
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    if cycle_failed:
        events.append({"kind": "fail_closed_error", "inst_id": "PORTFOLIO"})
        return events
    if budget_halted:
        events.append({"kind": "budget_halted", "inst_id": "PORTFOLIO"})

    markets = {
        str(row.get("instId") or row.get("symbol") or ""): row
        for row in packages or ()
        if isinstance(row, Mapping)
    }
    rows = live_positions.items() if isinstance(live_positions, Mapping) else (("", pos) for pos in live_positions or ())
    positions: dict[str, list[Mapping[str, Any]]] = {}
    for key, pos in rows:
        if isinstance(pos, Mapping):
            symbol = str(pos.get("instId") or pos.get("symbol") or key)
            positions.setdefault(canonical_usdt_base(symbol) or symbol, []).append(pos)

    for inst in position_management or ():
        if not isinstance(inst, Mapping):
            continue
        action = str(inst.get("action") or "").strip().upper()
        if action not in {"CLOSE_MARKET", "CLOSE_THESIS_INVALIDATED", "REDUCE_PARTIAL"}:
            continue
        iid = str(inst.get("inst_id") or inst.get("instId") or inst.get("symbol") or "").strip()
        if not iid:
            continue
        matches = positions.get(canonical_usdt_base(iid) or iid, [])
        if len(matches) != 1:
            _logger.warning("Skipping forward attribution without a unique position for %s", iid)
            continue
        pos = matches[0]
        raw_side = str(pos.get("posSide") or pos.get("side") or "").strip().lower()
        requested_side = str(inst.get("pos_side") or "").strip().lower()
        if raw_side == "net":
            signed = _finite_decimal(pos.get("pos"))
            side = "short" if signed < 0 else "long" if signed > 0 else ""
        else:
            side = raw_side or requested_side
        if side not in {"long", "short"} or (requested_side and requested_side != side):
            _logger.warning("Skipping forward attribution with uncertain direction for %s", iid)
            continue
        market = markets.get(iid, {})
        mark_px = _finite_decimal(market.get("price") or market.get("close") or pos.get("mark_price") or pos.get("markPx"))
        if mark_px <= _ZERO:
            continue
        is_reduce = action == "REDUCE_PARTIAL"
        fraction = Decimal("1")
        if is_reduce:
            try:
                ratio = Decimal(str(inst.get("reduce_pct") or "0.5"))
                fraction = max(Decimal("0.1"), min(Decimal("0.9"), ratio)) if ratio.is_finite() else Decimal("0.5")
            except InvalidOperation:
                fraction = Decimal("0.5")
        notional = abs(_finite_decimal(pos.get("notionalUsd") or pos.get("notional_usdt")))
        if not notional:
            qty = abs(_finite_decimal(pos.get("amount") or pos.get("pos") or pos.get("contracts")))
            notional = qty * _finite_decimal(pos.get("ct_val") or pos.get("ctVal") or market.get("ctVal")) * mark_px
        if notional <= _ZERO:
            _logger.warning("Skipping forward attribution without position size for %s", iid)
            continue
        events.append({
            "kind": "reduce" if is_reduce else "early_exit",
            "inst_id": iid,
            "side": side,
            "entry_price": mark_px,
            "notional_usdt": notional * fraction,
            "size_fraction": fraction,
            "sl_price": pos.get("trailingStopPx") or pos.get("stop_loss_price") or pos.get("slTriggerPx")
            or pos.get("initialStopPx") or pos.get("initial_sl_px"),
            "tp_price": pos.get("takeProfitPx") or pos.get("take_profit_price") or pos.get("tpTriggerPx"),
            "hold_horizon_hours": 24.0,
            "reason": str(inst.get("reason") or ""),
            "decision_source": "llm_live",
        })

    for blk in blocked_entries or ():
        if not isinstance(blk, Mapping):
            continue
        iid = str(blk.get("inst_id") or blk.get("instId") or blk.get("symbol") or "").strip()
        direction = str(blk.get("action") or blk.get("direction") or "").upper()
        if not iid or direction not in {"BUY_LONG", "SELL_SHORT"}:
            continue
        market = markets.get(iid, {})
        entry_raw = blk.get("entry_price") or market.get("price") or market.get("close") or 0
        entry_px = _finite_decimal(entry_raw)
        if entry_px <= _ZERO:
            continue
        events.append({
            "kind": "capital_guard_blocked",
            "inst_id": iid,
            "side": "short" if direction == "SELL_SHORT" else "long",
            "entry_price": entry_px,
            "sl_price": blk.get("stop_loss_price") or blk.get("sl_price"),
            "tp_price": blk.get("take_profit_price") or blk.get("tp_price"),
            "hold_horizon_hours": 24.0,
            "reason": str(blk.get("reason") or blk.get("reject_code") or "capital_guard"),
            "decision_source": "capital_guard",
        })
    return events


def record_live_ai_interventions(
    account_key: str,
    *,
    strategy_version_id: str | None,
    position_management: Sequence[Mapping[str, Any]] = (),
    blocked_entries: Sequence[Mapping[str, Any]] = (),
    cycle_failed: bool = False,
    budget_halted: bool = False,
    packages: Sequence[Mapping[str, Any]] = (),
    live_positions: Sequence[Mapping[str, Any]] | Mapping[str, Any] = (),
    model_name: str,
    tokens_in: int = 0,
    tokens_out: int = 0,
    tokens_cached: int = 0,
    equity_usdt: float = 0.0,
    risk_ratio: float = 0.015,
    now_ms: int,
) -> dict[str, Any]:
    """Record live Pure-AI interventions and token spend into the account's forward ledger (zero order I/O)."""
    if not account_key:
        return {}
    events = _extract_ai_events(
        position_management=position_management,
        blocked_entries=blocked_entries,
        cycle_failed=cycle_failed,
        budget_halted=budget_halted,
        packages=packages,
        live_positions=live_positions,
    )
    add_cost, _ = estimate_spend_usd_decimal(
        model_name, int(tokens_in or 0), int(tokens_out or 0), int(tokens_cached or 0),
    )
    if not events and add_cost <= _ZERO and not tokens_in and not tokens_out:
        return {}

    path = _account_file(account_key)
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(path.with_suffix(".lock")):
        root = _read_store(path, account_key)
        scope = json.dumps([strategy_version_id, model_name], separators=(",", ":"))
        store = root["scopes"].setdefault(scope, _empty_store(account_key))
        if int(store.get("last_decision_ms") or 0) >= now_ms:
            return {"recorded_events": 0, "updated_at_ms": store["updated_at_ms"]}
        store["last_decision_ms"] = now_ms
        store["model_name"] = model_name
        store["strategy_version_id"] = strategy_version_id
        store["updated_at_ms"] = now_ms
        store["cycles_observed"] = int(store.get("cycles_observed") or 0) + 1
        tu = dict(store.get("token_usage") or {})
        tu["prompt_tokens"] = int(tu.get("prompt_tokens") or 0) + int(tokens_in or 0)
        tu["completion_tokens"] = int(tu.get("completion_tokens") or 0) + int(tokens_out or 0)
        tu["cached_tokens"] = int(tu.get("cached_tokens") or 0) + int(tokens_cached or 0)
        tu["total_tokens"] = int(tu["prompt_tokens"]) + int(tu["completion_tokens"])
        prev_cost = Decimal(str(tu.get("estimated_cost_usd_str") or "0"))
        tu["estimated_cost_usd_str"] = format((prev_cost + add_cost).quantize(Decimal("0.000001")), "f")
        store["token_usage"] = tu
        if events:
            store["ledger"] = record_ai_interventions(
                store["ledger"],
                events,
                equity_usdt=equity_usdt,
                risk_ratio=risk_ratio,
                now_ms=now_ms,
            )
        _atomic_write_json(path, root)
    return {"recorded_events": len(events), "updated_at_ms": now_ms}


def _candle_snapshot_from_factors(all_factors: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    snap: dict[str, dict[str, Any]] = {}
    for row in all_factors or ():
        if not isinstance(row, Mapping):
            continue
        inst = str(row.get("instId") or row.get("symbol") or "").strip()
        base = canonical_base(inst or str(row.get("name") or ""))
        if not base:
            continue
        px = row.get("price") or row.get("close") or row.get("mark_price") or row.get("last")
        if px is None:
            continue
        high = row.get("high_15m") or row.get("high") or px
        low = row.get("low_15m") or row.get("low") or px
        snap[base] = {"high": high, "low": low, "close": px, "ts_ms": row.get("ts_ms") or row.get("as_of_ms")}
    return snap


def step_live_forward_ledger(
    account_key: str,
    *,
    all_factors: Sequence[Mapping[str, Any]],
    now_ms: int,
) -> dict[str, Any] | None:
    """Settle open live Pure-AI counterfactual tracks against live market ticks (read-only accounting)."""
    if not account_key:
        return None
    path = _account_file(account_key)
    if not path.is_file():
        return None
    snap = _candle_snapshot_from_factors(all_factors)
    if not snap:
        return None
    with file_lock(path.with_suffix(".lock")):
        root = _read_store(path, account_key)
        opened = settled = newly = 0
        changed = False
        for store in root["scopes"].values():
            ledger = store["ledger"]
            before = len(ledger["open_tracks"])
            if before and now_ms > store["updated_at_ms"]:
                ledger = store["ledger"] = step_counterfactual_ledger(ledger, snap, now_ms=now_ms)
                store["updated_at_ms"] = now_ms
                changed = True
            opened += len(ledger["open_tracks"])
            settled += int(ledger["totals"]["settled_count"])
            newly += before - len(ledger["open_tracks"])
        if changed:
            _atomic_write_json(path, root)
    return {"open_tracks": opened, "settled_tracks": settled, "newly_settled": newly}


def get_live_forward_ai_attribution(account_key: str, *, strategy_version_id: str | None = None) -> dict[str, Any]:
    """Return only the latest model scope for the selected account and strategy."""
    try:
        root = _read_store(_account_file(account_key), account_key)
    except (OSError, ValueError):
        _logger.warning("Forward attribution ledger unavailable")
        return {"evidence_type": "unavailable"}
    scopes = (
        s for s in root["scopes"].values()
        if strategy_version_id is None or s["strategy_version_id"] == strategy_version_id
    )
    store = max(scopes, key=lambda s: int(s.get("last_decision_ms") or 0), default=_empty_store(account_key))
    summary = summarize_forward_counterfactual_ledger(store.get("ledger"), store.get("token_usage"))
    summary["evidence_type"] = "forward_live_zero_leakage"
    summary["model_name"] = store.get("model_name")
    summary["account_key"] = str(account_key)
    summary["strategy_version_id"] = store.get("strategy_version_id")
    summary["cycles_observed"] = int(store.get("cycles_observed") or 0)
    summary["updated_at_ms"] = int(store.get("updated_at_ms") or 0)
    return summary
