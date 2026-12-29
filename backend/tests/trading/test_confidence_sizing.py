import pytest

from astra_backend import risk_config
from astra_backend.agent.tools_write import _propose_risk_update
from scripts.brain.portfolio_v2 import validate_and_normalize_portfolio_plan_v2
from scripts.trader.confidence_sizing import apply_confidence_tier, confidence_tier_plan
from scripts.trader.holding_health import holding_health
from scripts.trader.sizing import size_for_stop_risk
from scripts.trader.trigger_scanner import scan_factor_triggers


@pytest.fixture
def balanced():
    return risk_config.suite_values("balanced")


def test_balanced_is_editable_and_audits_clean(balanced, monkeypatch):
    monkeypatch.setattr(risk_config, "current_values", lambda: dict(risk_config.DEFAULTS))
    assert risk_config.normalize(balanced)
    assert risk_config.audit_risk_consistency(balanced, order_mode="smart")["status"] == "healthy"
    assert not risk_config.high_risk_changes(balanced)
    with pytest.raises(ValueError, match="入场门槛 < 常规档门槛 < 主攻档门槛"):
        risk_config.normalize({**balanced, "ASTRA_MID_CONF_THRESHOLD": 79})
    assert risk_config.audit_risk_consistency({**balanced, "ASTRA_MID_CONF_THRESHOLD": 79})["status"] == "critical"


def test_preview_and_candidate_use_same_thresholds_and_caps(balanced):
    rows = confidence_tier_plan(balanced)
    assert [r["leverage_range"] for r in rows] == [[2, 4], [5, 5], [7, 8]]
    assert [r["max_hold_hours"] for r in rows] == [6.8, 8.0, 12.0]
    assert not apply_confidence_tier({"confidence": 61.99}, values=balanced)
    for score, tier, lev, weight, style in (
        (62, "low", 4, 0.45, "pullback_limit"),
        (70, "mid", 5, 0.725, "pullback_limit"),
        (78, "high", 7, 1.0, "market_ioc"),
    ):
        result = apply_confidence_tier(
            {"confidence": 95, "calibrated_confidence": score, "leverage": 10, "execution_style": "market_ioc"},
            values=balanced, instrument_cap=7,
        )
        assert (result["confidence_tier"], result["leverage"], result["risk_weight_r"], result["execution_style"]) == (
            tier, lev, weight, style,
        )
    custom = {**balanced, "ASTRA_MIN_LEVERAGE": 1, "ASTRA_MAX_LEVERAGE": 5}
    assert confidence_tier_plan(custom)[0]["leverage_range"] == [1, 2]
    assert not confidence_tier_plan({**custom, "ASTRA_CONFIDENCE_TIER_SIZING_ENABLED": 0})


def test_portfolio_applies_maker_style_before_cost_checks(balanced):
    # AI-only portfolio normalization preserves the AI's explicit execution style, leverage, and risk_weight_r.
    decision = {
        "action": "BUY_LONG", "confidence": 64, "playbook": "trend_continuation",
        "execution_style": "market_ioc", "leverage": 5, "entry_price": 100,
        "stop_loss_price": 99, "take_profit_price": 102,
    }
    out, errors = validate_and_normalize_portfolio_plan_v2(
        {"decisions": {"BTC-USDT-SWAP": decision}}, packages=[], risk_values=balanced,
    )
    assert not errors
    resolved = out["decisions"]["BTC-USDT-SWAP"]
    assert resolved["action"] == "BUY_LONG"
    assert resolved["execution_style"] == "market_ioc"
    assert resolved["leverage"] == 5
    assert resolved["risk_weight_r"] == 0.75


def test_agent_proposal_shows_order_mode_and_shared_preview(monkeypatch):
    monkeypatch.setattr(risk_config, "current_values", lambda: dict(risk_config.DEFAULTS))
    monkeypatch.setattr("astra_backend.config.settings.order_mode", "limit")
    proposal = _propose_risk_update({"suite_id": "balanced"})
    assert any(row["field"] == "ASTRA_ORDER_MODE" and row["after"] == "smart" for row in proposal["diff"])
    assert any("0.45R" in warning and "6.8h" in warning for warning in proposal["warnings"])
    assert not proposal["high_risk"]


def test_stall_gate_is_one_sided_and_respects_tier_duration():
    tracker = {"entryPx": 100, "initialStopPx": 96, "real_entry_atr": 1, "entryTs": 10_000, "time_stop_mult": 0.60}
    now = 10_000 + 4 * 3600
    adverse = holding_health(tracker, mark=98, is_long=True, now=now, time_stop_hours=6, time_stop_band=0.45)
    advancing = holding_health(tracker, mark=101, is_long=True, now=now, time_stop_hours=6, time_stop_band=0.45)
    assert adverse["time_stop_due"]
    assert not advancing["position_stagnation"]
    tracker["time_stop_mult"] = 1.50
    assert not holding_health(tracker, mark=98, is_long=True, now=now, time_stop_hours=6)["time_stop_due"]


def test_giveback_into_loss_and_deterioration_wake_sentinel(monkeypatch):
    monkeypatch.setenv("ASTRA_TIME_STOP_HOURS", "6")
    inst = "BTC-USDT-SWAP"
    now = 100_000
    tracker = {
        "entryPx": 100, "initialStopPx": 96, "trailingStopPx": 96,
        "highWaterMark": 103.5, "entryTs": now - 4 * 3600, "real_entry_atr": 1,
    }
    snapshot = {"instruments": [{"instId": inst, "price": 97.7, "atr_1h": 1}]}
    results = scan_factor_triggers(snapshot, [{"instId": inst, "posSide": "long"}],
                                   trackers={f"{inst}_long": tracker}, now_ts=now)
    assert results["should_wake"]
    assert {row["type"] for row in results["triggers"]} >= {
        "profit_giveback_warning", "position_stagnation", "adverse_reversal_warning",
    }


def test_sizing_uses_remaining_risk_even_below_five_percent_of_one_r():
    size, risk, _ = size_for_stop_risk(
        equity_usdt=10_000, entry_px=100, stop_px=96, ct_val=1,
        leverage=2, step_sz=0.01, min_sz=0.01, max_margin_usdt=1000,
        risk_per_trade_ratio=0.02, max_risk_per_trade_usdt=0, risk_scale=0.03,
    )
    assert size == 1.5
    assert risk == 6.0
