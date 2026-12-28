"""Account-scoped BTC demo trials. Never substitute admission for calibrated confidence."""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from astra_backend.brain.calibration import calibrate_confidence
from astra_backend.config import resolve_data_dir
from astra_backend.editions import canonical_usdt_base
from astra_backend.trace_store import get_trace_store

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DemoTrial:
    account: str
    score: Decimal
    scope: str
    samples: int


def candidate(info: dict, inst_id: str, floor: float) -> bool:
    dec = info.get("decision") or {}
    return (
        canonical_usdt_base(inst_id) == "BTC"
        and dec.get("action") == "BUY_LONG"
        and dec.get("schema_version") == "llm_portfolio_v2"
        and dec.get("strategy_mode") == "llm_portfolio_v2"
        and dec.get("decision_source") == "model"
        and not dec.get("gate_blocked")
        and not dec.get("dual_engine_setup")
        and bool(dec.get("playbook") and dec.get("cycle_id"))
        and isinstance(dec.get("confidence"), (int, float))
        and isinstance(dec.get("calibrated_confidence"), (int, float))
        and 0 < dec["calibrated_confidence"] < floor
        and max(62, floor) + 4 <= dec["confidence"] <= 100
    )


def qualify(info: dict, inst_id: str, env: Any, floor: float) -> DemoTrial | None:
    if not (
        candidate(info, inst_id, floor)
        and getattr(env, "mode", "") == "demo"
        and env.simulated
        and env.configured
    ):
        return None
    dec = info["decision"]
    regime = (info.get("market_context") or {}).get("market_regime")
    if not regime:
        return None
    # Prove the fallback from local evidence. No model/shared-signal field can opt in.
    try:
        closed = get_trace_store().query_closed_positions(
            account_key=env.identity,
            venue=env.venue,
            environment="demo",
            limit=2000,
        )
        owned = {p["position_uid"] for p in closed if p.get("position_uid")}
        ledger = json.loads(
            (resolve_data_dir() / "trading_ledger.json").read_text(encoding="utf-8")
        )
        if not isinstance(ledger, list):
            return None
        rows = [
            r
            for r in ledger
            if isinstance(r, dict)
            and r.get("position_uid") in owned
            and r.get("venue") == env.venue
            and r.get("environment") == "demo"
        ]
        # Equality of the scores alone cannot establish identical fallback scope.
        original: dict = {}
        evidence: dict = {}
        common = dict(
            setup_type=dec["playbook"],
            symbol=inst_id,
            regime=regime,
            side="BUY_LONG",
            min_entry_floor=floor,
        )
        original_score = calibrate_confidence(
            dec["confidence"], ledger_rows=ledger, evidence=original, **common
        )
        score = calibrate_confidence(
            dec["confidence"], ledger_rows=rows, evidence=evidence, **common
        )
        if (
            original_score == score == dec["calibrated_confidence"]
            and original.get("scope") == evidence.get("scope")
            and evidence.get("scope") in ("regime_side", "side")
            and evidence["exact"] < 3
            and evidence["samples"] >= 8
        ):
            return DemoTrial(
                env.identity,
                Decimal(str(dec["confidence"])) - 4,
                evidence["scope"],
                evidence["samples"],
            )
    except (sqlite3.Error, OSError, TypeError, ValueError, ArithmeticError) as exc:
        _logger.warning("Demo trial unavailable: %s", type(exc).__name__)
    return None


def capped_size(ctx: dict, size: Any, entry: Any, stop: Any) -> Decimal:
    """Cap again after venue lot conversion and IOC repricing, at the worst permitted entry."""
    try:
        plan = ctx["entry_plan"]
        unit = Decimal(plan["trial_unit_usdt"])
        scale = Decimal(plan["trial_scale"])
        step = Decimal(str(ctx.get("lot_sz") or ctx["min_sz"]))
        contract = Decimal(str(ctx["ct_val"]))
        price = Decimal(str(entry))
        distance = price - Decimal(str(stop))
        minimum = Decimal(str(ctx["min_sz"]))
        if min(distance, step, contract, minimum, unit, scale) <= 0 or scale > Decimal(
            "0.25"
        ):
            return Decimal(0)
        lots = min(Decimal(str(size)), unit * scale / (distance * contract)) // step
        qty = lots * step
        if qty >= minimum and qty * price * contract >= Decimal(
            str(ctx.get("min_notional") or 0)
        ):
            return qty
    except (InvalidOperation, TypeError, ValueError, KeyError, OverflowError) as exc:
        _logger.warning("Invalid trial sizing inputs: %s", type(exc).__name__)
    return Decimal(0)
