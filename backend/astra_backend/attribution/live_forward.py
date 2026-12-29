"""Account-scoped live V3 forward AI counterfactual ledger (read-only accounting, zero order capability)."""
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
        "schema_version": 1,
        "account_key": str(account_key or ""),
        "strategy_version_id": None,
        "updated_at_ms": 0,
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
        # Historical totals may span several versions. Never label them as current.
        root["legacy"] = raw
        return root
    if raw.get("schema_version") != 2 or not isinstance(raw.get("scopes"), dict):
        raise ValueError("Unsupported forward ledger format")
    return raw


def _extract_v3_events(
    *,
    bundle: Any,
    veto_reviews: Mapping[str, Any] | None,
    position_reviews: Mapping[str, Any] | None,
    review_failed: bool,
    packages: Sequence[Mapping[str, Any]] = (),
    live_positions: Sequence[Mapping[str, Any]] | Mapping[str, Any] = (),
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    if review_failed:
        for cand in getattr(bundle, "candidates", None) or ():
            events.append({
                "kind": "fail_closed_error",
                "inst_id": str(getattr(cand, "inst_id", "") or ""),
            })
        return events

    if isinstance(veto_reviews, Mapping):
        for cand in getattr(bundle, "candidates", None) or ():
            iid = str(getattr(cand, "inst_id", "") or "")
            cid = str(getattr(cand, "candidate_id", "") or "")
            rev = veto_reviews.get(cid) or veto_reviews.get(iid)
            if not isinstance(rev, Mapping):
                continue
            if rev.get("decision_source") == "fail_closed_error":
                events.append({"kind": "fail_closed_error", "inst_id": iid})
                continue
            verdict = str(rev.get("verdict") or "").strip().upper()
            if verdict not in {"VETO", "REDUCE"}:
                continue
            direction = str(getattr(cand, "direction", "") or "").upper()
            side = "short" if "SHORT" in direction or "SELL" in direction else "long"
            events.append({
                "kind": "veto" if verdict == "VETO" else "reduce_half",
                "inst_id": iid,
                "side": side,
                "playbook": str(getattr(cand, "playbook", "") or "unspecified"),
                "entry_price": getattr(cand, "entry_price", None),
                "sl_price": getattr(cand, "invalidation_price", None),
                "tp_price": getattr(cand, "target_price", None),
                "hold_horizon_hours": getattr(cand, "hold_horizon_hours", 72.0),
                "reason": str(rev.get("summary_reason") or rev.get("reason") or ""),
                "decision_source": "llm_live",
            })

    if isinstance(position_reviews, Mapping):
        prices = {row.get("instId"): row.get("price") for row in packages or () if isinstance(row, Mapping)}
        rows = live_positions.items() if isinstance(live_positions, Mapping) else (("", pos) for pos in live_positions or ())
        positions = {
            canonical_base(str(pos.get("instId") or pos.get("symbol") or key)): pos
            for key, pos in rows if isinstance(pos, Mapping)
        }
        for reeval in getattr(bundle, "reevals", None) or ():
            if reeval.recommended_action in {"CLOSE_THESIS_INVALIDATED", "REVERSE_AFTER_CLOSE"}:
                continue  # Quant would already close this position without AI.
            iid = str(getattr(reeval, "inst_id", "") or "")
            prev = position_reviews.get(iid)
            if not isinstance(prev, Mapping):
                continue
            verdict = str(prev.get("verdict") or "").strip().upper()
            if verdict not in {"CLOSE_THESIS_INVALIDATED", "REDUCE_PARTIAL"}:
                continue
            pos = positions.get(canonical_base(iid), {})
            mark_px = Decimal(str(prices.get(iid) or pos.get("mark_price") or pos.get("markPx") or 0))
            if mark_px <= 0:
                _logger.warning("Cannot track position intervention without a current mark")
                continue
            fraction = Decimal(1)
            if verdict == "REDUCE_PARTIAL":
                try:
                    ratio = Decimal(str(prev.get("reduce_pct") or "0.5"))
                except InvalidOperation:
                    ratio = Decimal("0.5")
                fraction = max(Decimal("0.25"), min(Decimal("0.75"), ratio)) if ratio.is_finite() else Decimal("0.5")
            notional = abs(Decimal(str(pos.get("notionalUsd") or pos.get("notional_usdt") or 0)))
            if not notional:
                qty = abs(Decimal(str(pos.get("amount") or pos.get("pos") or pos.get("contracts") or 0)))
                notional = qty * Decimal(str(pos.get("ct_val") or pos.get("ctVal") or 0)) * mark_px
            events.append({
                "kind": "early_exit",
                "inst_id": iid,
                "side": str(getattr(reeval, "pos_side", "long") or "long").lower(),
                "playbook": "position_reeval",
                "entry_price": mark_px,
                "notional_usdt": notional * fraction,
                "size_fraction": fraction,
                "sl_price": pos.get("stop_loss_price") or pos.get("initial_sl_px") or pos.get("slTriggerPx"),
                "tp_price": pos.get("take_profit_price") or pos.get("tpTriggerPx"),
                "hold_horizon_hours": 24.0,
                "reason": str(prev.get("reason") or ""),
                "decision_source": "llm_live",
            })
    return events


def record_live_v3_interventions(
    account_key: str,
    *,
    strategy_version_id: str | None,
    bundle: Any,
    veto_reviews: Mapping[str, Any] | None,
    position_reviews: Mapping[str, Any] | None,
    review_failed: bool,
    packages: Sequence[Mapping[str, Any]] = (),
    live_positions: Sequence[Mapping[str, Any]] | Mapping[str, Any] = (),
    model_name: str,
    tokens_in: int,
    tokens_out: int,
    tokens_cached: int,
    equity_usdt: float,
    risk_ratio: float,
    now_ms: int,
) -> dict[str, Any]:
    """Record live V3 AI interventions and actual token spend into the account's forward ledger."""
    if not account_key:
        return {}
    events = _extract_v3_events(
        bundle=bundle,
        veto_reviews=veto_reviews,
        position_reviews=position_reviews,
        review_failed=review_failed,
        packages=packages, live_positions=live_positions,
    )
    add_cost, _ = estimate_spend_usd_decimal(model_name, int(tokens_in or 0), int(tokens_out or 0), int(tokens_cached or 0))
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
    """Settle open live V3 counterfactual tracks against live market ticks (read-only accounting)."""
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
    scopes = (s for s in root["scopes"].values()
              if strategy_version_id is None or s["strategy_version_id"] == strategy_version_id)
    store = max(scopes, key=lambda s: s["last_decision_ms"], default=_empty_store(account_key))
    summary = summarize_forward_counterfactual_ledger(store.get("ledger"), store.get("token_usage"))
    summary["evidence_type"] = "forward_live_zero_leakage"
    summary["model_name"] = store.get("model_name")
    summary["account_key"] = str(account_key)
    summary["strategy_version_id"] = store.get("strategy_version_id")
    summary["cycles_observed"] = int(store.get("cycles_observed") or 0)
    summary["updated_at_ms"] = int(store.get("updated_at_ms") or 0)
    return summary
