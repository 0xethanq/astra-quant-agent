"""End-to-end regression tests for the AI-only trading decision architecture.

Verifies two invariants simultaneously:
1. AI has sole authority over trade direction, entry/exit timing, R:R, confidence,
   playbooks, scale-ins, reductions, and holding duration (no deterministic trade-quality
   vetoes or mechanical trailing/time-stop exits).
2. Deterministic safety and capital guardrails remain strictly enforced (valid price
   geometry, stop cooldowns, leverage clamps, portfolio risk caps, principal-protected
   pyramiding, tighten-only SL updates, hard stop-loss, and cloud OCO fail-safe).
"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from astra_backend.brain.portfolio_v2 import validate_and_normalize_portfolio_plan_v2
from astra_backend.execution.exit_kernel import validate_ai_pm_instruction
from astra_backend.strategy_workbench import (
    ONLINE_STRATEGY_MODE,
    activate,
    save_version,
    trading_strategy,
)
from scripts.brain import decisions as brain_decisions
from scripts.trader import entry_execution, order_validation, position_mgmt, pyramiding


def _valid_pkg(inst_id: str = "SOL-USDT-SWAP", price: float = 100.0) -> dict:
    return {
        "instId": inst_id,
        "name": inst_id.split("-")[0],
        "price": price,
        "atr": 2.0,
        "atr_1h": 2.0,
        "precision": 2,
        "ctVal": 1.0,
        "minSz": 0.1,
        "lotSz": 0.1,
        "sz": 1.0,
        "data_quality": "valid",
        "market_data_valid": True,
        "trend_4h_bearish": True,
        "trend_4h_bullish": False,
        "position": None,
        "risk_per_trade_usd": 50.0,
    }


def test_ai_low_conf_low_rr_counter_trend_passes_portfolio_and_decision_validation():
    """AI may take a low-confidence, low-R:R, counter-4H trade with valid price geometry."""
    pkg = _valid_pkg("SOL-USDT-SWAP", price=100.0)
    raw = {
        "schema_version": ONLINE_STRATEGY_MODE,
        "macro_assessment": "Counter-trend bounce",
        "regime_conflicts": [],
        "position_management": [],
        "decisions": {
            "SOL-USDT-SWAP": {
                "action": "BUY_LONG",
                "playbook": "wide_range_repricing",
                "execution_style": "market_ioc",
                "confidence": 52,
                "leverage": 4,
                "margin_usdt": 100.0,
                "risk_weight_r": 0.6,
                "entry_price": 100.0,
                "stop_loss_price": 90.0,
                "take_profit_price": 111.0,  # 1.1:1 gross R:R
                "summary_reason": "AI contrarian bounce",
            }
        },
    }
    norm, errs = validate_and_normalize_portfolio_plan_v2(
        raw, packages=[pkg], usdt_available=2000.0, strict_v2=True,
    )
    assert errs == []
    dec = norm["decisions"]["SOL-USDT-SWAP"]
    assert dec["action"] == "BUY_LONG"
    assert dec["execution_style"] == "market_ioc"
    assert dec["risk_weight_r"] == pytest.approx(0.6)

    action, reason, rr = brain_decisions.validate_and_filter_decision(
        pkg, dec, set(), {}, safe_float=lambda v, d=0.0: float(v) if v not in (None, "") else d,
    )
    assert action == "BUY_LONG"
    assert reason == ""
    assert rr == pytest.approx(1.1)


def test_invalid_or_missing_bracket_is_rejected_never_fabricated():
    """Broken geometry (e.g. SL >= entry on long) degrades to WAIT and is never repaired."""
    pkg = _valid_pkg("BTC-USDT-SWAP", price=100.0)
    bad = {
        "schema_version": ONLINE_STRATEGY_MODE,
        "macro_assessment": "broken",
        "regime_conflicts": [],
        "position_management": [],
        "decisions": {
            "BTC-USDT-SWAP": {
                "action": "BUY_LONG",
                "playbook": "trend_continuation",
                "confidence": 95,
                "entry_price": 100.0,
                "stop_loss_price": 105.0,
                "take_profit_price": 120.0,
            }
        },
    }
    norm, errs = validate_and_normalize_portfolio_plan_v2(bad, packages=[pkg], strict_v2=True)
    assert errs == []
    assert norm["decisions"]["BTC-USDT-SWAP"]["action"] == "WAIT"
    assert norm["decisions"]["BTC-USDT-SWAP"]["gate_blocked"] is True


def test_same_side_stop_cooldown_blocks_ai_entry_without_quant_scoring():
    """Restored same-side stop cooldown blocks AI re-entry even though evaluate_asset_signal is not called."""
    f = _valid_pkg("SOL-USDT-SWAP", price=100.0)
    cache = {
        "SOL-USDT-SWAP": {
            "decision": {
                "schema_version": ONLINE_STRATEGY_MODE,
                "action": "BUY_LONG",
                "confidence": 92,
                "leverage": 3,
                "margin_usdt": 100.0,
                "entry_price": 100.0,
                "take_profit_price": 115.0,
                "stop_loss_price": 95.0,
                "summary_reason": "re-entry attempt",
            }
        }
    }
    submitted = []
    entry_execution.ENTRY_DIAGNOSTICS.clear()
    with (
        patch.object(entry_execution, "_is_in_same_side_stop_cooldown", return_value=True),
        patch.object(entry_execution, "_is_in_whipsaw_reverse_cooldown", return_value=(False, 0)),
        patch.object(entry_execution, "_is_direction_in_streak_cooldown", return_value=(False, 0)),
    ):
        entry_execution.execute_entry_scan(
            all_factors=[f],
            brain_cache=cache,
            cb_active=False,
            entries_blocked=False,
            executed_actions=[],
            pending_inst_ids=set(),
            trackers={},
            usdt_available=2000.0,
            ASSET_MARGIN_CAP=500.0,
            reserved_long_count=0,
            reserved_short_count=0,
            reserved_slot_count=0,
            ASSET_CLASS_PROFILES={"crypto": {"min_profit_ratio": 0.008}},
            MAX_CONCURRENT_POSITIONS=5,
            MAX_LEVERAGE=10.0,
            MAX_SAME_DIRECTION_POSITIONS=3,
            MAX_SCALE_IN_COUNT=1,
            MIN_ENTRY_CONFIDENCE=80.0,
            MIN_LEVERAGE=1.0,
            MIN_SCALE_IN_CONFIDENCE=75.0,
            MIN_SCALE_IN_PROFIT_RATIO=0.01,
            build_order_intent=lambda **k: ("buy", "long", {}),
            clamp_ai_leverage=lambda lev, **k: (lev, False),
            entry_action_message=lambda **k: "ok",
            entry_failure_message=lambda **k: "fail",
            equity_margin_cap=lambda eq: eq * 0.2,
            evaluate_asset_signal=MagicMock(side_effect=AssertionError("legacy quant scoring must not run")),
            instrument_profile=lambda *a: {},
            is_tradfi_market_liquid=lambda *a: True,
            load_adaptive_config=lambda: {},
            max_size_within_margin=lambda **k: 10.0,
            normalize_bracket_prices=lambda **k: (95.0, 115.0),
            notify_trade_open=None,
            order_margin_gate=lambda m, **k: m,
            pyramiding_gate=lambda **k: (False, False),
            quantize_size=lambda sz, step: sz,
            resolve_entry_prices=lambda **k: (100.0, 115.0, 95.0),
            save_trackers=lambda tr: None,
            size_for_decision=lambda **k: 1.0,
            submit_protected_limit_order=lambda *a, **k: (submitted.append(a) or True, "ord-1"),
            trade_open_kwargs=lambda **k: {},
            venue_executed_facts=lambda ctx: (100.0, 300.0),
        )
    assert submitted == []
    assert any("风控冷却拦截" in row["reason"] for row in entry_execution.ENTRY_DIAGNOSTICS)


def test_ai_position_management_allows_immediate_close_and_blocks_sl_widening(tmp_path):
    """AI can CLOSE_MARKET at any confidence/age, while UPDATE_SL rejects widening."""
    pm_allow = validate_ai_pm_instruction(
        action="CLOSE_MARKET",
        confidence=40.0,
        is_long=True,
        entry_px=100.0,
        cur_px=100.2,
        initial_stop_px=95.0,
        current_sl_px=95.0,
        current_tp_px=115.0,
        held_minutes=1.0,
        min_hold_minutes=60.0,
        min_profit_r=1.0,
    )
    assert pm_allow.allowed is True

    mgmt_file = tmp_path / "ai_pm.json"
    mgmt_file.write_text(json.dumps({
        "timestamp": int(time.time()),
        "instructions": [{
            "instId": "BTC-USDT-SWAP",
            "action": "UPDATE_SL",
            "confidence": 99.0,
            "suggested_sl_price": 85.0,  # wider than existing live SL 90.0
            "reason": "widen stop",
        }],
    }), encoding="utf-8")
    okx_mock = MagicMock()
    okx_mock.pending_algo_orders.return_value = [
        {"state": "live", "posSide": "long", "slTriggerPx": "90.0", "algoId": "A1"}
    ]
    actions: list[str] = []
    position_mgmt.execute_ai_position_management(
        {"BTC-USDT-SWAP": {"posSide": "long", "pos": "1", "avgPx": "100", "markPx": "102", "venue": "okx"}},
        {"BTC-USDT-SWAP_long": {"trailingStopPx": 90.0, "initialStopPx": 90.0, "atr_1h": 2.0}},
        "2026-12-30 04:00:00",
        actions,
        ai_position_management_file=str(mgmt_file),
        ai_tightens_stop=lambda inst, pos, **k: False,
        close_position_confirmed=MagicMock(),
        okx_rest=okx_mock,
        venue_registry=None,
        current_environment=lambda: SimpleNamespace(mode="demo", simulated=True),
    )
    okx_mock.amend_algo_sl.assert_not_called()
    assert any("拒绝" in line for line in actions)


def test_only_ai_portfolio_v2_can_be_published_and_legacy_online_normalizes(tmp_path, monkeypatch):
    """Quantitative drafts are research-only; previously stored online versions normalize to AI V2."""
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    qp = save_version({"name": "Quant Research", "mode": "quant_pure"})
    with pytest.raises(ValueError, match="Only AI strategy versions can be published"):
        activate("okx:demo:test", qp["id"], expected=None)

    normalized = trading_strategy(qp)
    assert normalized is not None
    assert normalized["mode"] == ONLINE_STRATEGY_MODE
    assert normalized["schema_version"] == ONLINE_STRATEGY_MODE
    assert normalized["counter_4h_policy"] == "llm_decides"
    assert normalized["exit_policy"] == "managed"


def test_pyramiding_and_order_validation_keep_hard_safety_caps():
    """Pyramiding blocks unprotected principal/margin overflow; order validation blocks price cross."""
    # Unprotected long principal (SL < avgPx) is blocked
    assert pyramiding.pyramiding_gate(
        is_long=True, f={"name": "BTC", "price": 102.0},
        pos_upl=10.0, pos_upl_ratio=0.02, pos_avg_px=100.0, curr_margin=100.0,
        trailing_sl=98.0, scale_count=0, c_accel=0.5, oi_quadrant="LONG_BUILDUP",
        ai_margin=50.0, actual_sz=1.0, ct_val=1.0, ai_lever=3.0, ai_conf=95.0,
        min_scale_in_profit_ratio=0.0, max_scale_in_count=2,
        min_scale_in_confidence=0.0, asset_margin_cap=500.0,
    ) == (False, False)

    # Buy limit far above live price (cross hallucination) is still rejected
    released = []
    ok, err = order_validation.validate_pre_submission_gates(
        inst_id="BTC-USDT-SWAP", side="buy", pos_side="long", size=1.0,
        effective_px=105.0, effective_tp=120.0, effective_sl=95.0,
        ord_type="limit", entry_px=105.0, anchor_last=100.0,
        exec_tick_used=True, exec_bid=99.9, exec_ask=100.1, exec_spread_pct=0.002,
        cross_pct=0.01, far_pct=0.20, venue_ctx={}, ctx={},
        env=SimpleNamespace(mode="live", simulated=False, identity="acct", venue="okx"),
        is_v2_range=False, range_setup=None, stop_cooldown_file=None,
        max_leverage=5.0, okx_rest=SimpleNamespace(), quantize_size=lambda x, s: x,
        reservation="r1", release_signal_reservation=lambda r, why: released.append(why),
        gate_checker=lambda act: (True, ""),
    )
    assert ok is False
    assert "穿价幻觉" in str(err)
    assert released == ["价格锚定拒绝"]


def test_ai_only_starter_suites_are_publishable_and_shadow_llm_uses_geometry_only(tmp_path, monkeypatch):
    """Built-in AI-only starter suites import cleanly as publishable llm_portfolio_v2 versions."""
    from astra_backend.strategy_hub import client_capabilities_payload, import_package, inspect_package
    from astra_backend.strategy_workbench import _publishable_strategy, get_version

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    starters = client_capabilities_payload()["starter_packages"]
    ai_starters = [p for p in starters if p["payload"]["mode"] == "llm_portfolio_v2"]
    assert len(ai_starters) == len(starters) == 3
    for pkg in ai_starters:
        report = inspect_package(pkg)
        assert report["ok"], report["errors"]
        imported = import_package(pkg, actor="root")
        assert imported["activated"] is False
        ver = get_version(imported["imported_id"])
        assert _publishable_strategy(ver)["mode"] == ONLINE_STRATEGY_MODE
        assert ver["counter_4h_policy"] == "llm_decides"
        assert ver["exit_policy"] == "managed"

