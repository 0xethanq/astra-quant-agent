"""Regression tests for live entry-blocking root causes (model binding, stop streak, calibration, V3 risk)."""
from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from astra_backend import strategy_workbench as wb
from astra_backend.brain.calibration import calibrate_confidence
from astra_backend.execution.cooldowns import is_direction_in_streak_cooldown
from astra_backend.strategy_workbench_risk import build_portfolio_risk_dict, resolve_version_risk_dict
from scripts.brain.decisions import assemble_decision_cache
from scripts.trader.entry_guards import is_direction_stop_streak_active


def test_resolve_strategy_model_follow_active_and_legacy_fallback(monkeypatch):
    from astra_backend import llm_manager

    active_rt = {
        "model": "vercel/deepseek/deepseek-v4.1-flash",
        "provider_id": "relay-provider",
        "api_key": "live-key",
        "base_url": "https://relay.example.invalid/v1",
        "api_format": "openai_chat",
        "reasoning_effort": "medium",
        "thinking_timeout": 180.0,
    }
    monkeypatch.setattr(llm_manager, "get_active_llm_runtime", lambda: dict(active_rt))
    monkeypatch.setattr(llm_manager, "resolve_model_runtime", lambda _m: None)

    # 1. Legacy active version whose bound model was retired falls back safely to active runtime.
    legacy_ver = {
        "id": "legacy-v2",
        "mode": "llm_portfolio_v2",
        "model_binding": {
            "model": "opencode-go/deepseek-v4.1-flash",
            "provider_id": "relay-provider",
            "api_format": "openai_chat",
        },
    }
    resolved = wb.resolve_strategy_model(legacy_ver)
    assert resolved["model"] == "vercel/deepseek/deepseek-v4.1-flash"
    status = wb.describe_strategy_model_status(legacy_ver)
    assert status["status"] == "fallback_active"
    assert status["bound_model"] == "opencode-go/deepseek-v4.1-flash"
    assert status["effective_model"] == "vercel/deepseek/deepseek-v4.1-flash"

    # 2. Explicit follow_active always tracks active runtime even if old model still exists.
    follow_ver = {
        "id": "follow-v2",
        "mode": "llm_portfolio_v2",
        "model_mode": "follow_active",
        "model_binding": {"model": "old-model", "provider_id": "other", "thinking_timeout": 240.0},
    }
    resolved_follow = wb.resolve_strategy_model(follow_ver)
    assert resolved_follow["model"] == "vercel/deepseek/deepseek-v4.1-flash"
    assert wb.describe_strategy_model_status(follow_ver)["status"] == "follow_active"

    # 3. Explicit pinned mode remains strict fail-closed when bound model is unavailable.
    pinned_ver = {
        "id": "pinned-v2",
        "mode": "llm_portfolio_v2",
        "model_mode": "pinned",
        "model_binding": {"model": "retired-model", "provider_id": "relay-provider"},
    }
    with pytest.raises(ValueError, match="unavailable"):
        wb.resolve_strategy_model(pinned_ver)
    assert wb.describe_strategy_model_status(pinned_ver)["status"] == "unavailable"

    # 4. If global active runtime is also unavailable, even legacy version fails closed.
    monkeypatch.setattr(llm_manager, "get_active_llm_runtime", lambda: {})
    with pytest.raises(ValueError, match="unavailable"):
        wb.resolve_strategy_model(legacy_ver)


def test_freeze_draft_defaults_online_strategy_to_follow_active(monkeypatch):
    from astra_backend import llm_manager
    from scripts import ai_brain_trader, prompt_library

    monkeypatch.setattr(prompt_library, "active_profile", lambda: {"id": "base", "trading_system": "sys"})
    monkeypatch.setattr(ai_brain_trader, "read_prompt_override", lambda: "")
    monkeypatch.setattr(llm_manager, "get_active_llm_runtime", lambda: {
        "model": "m-active", "api_key": "k", "provider_id": "p",
        "api_format": "openai_chat", "reasoning_effort": "high", "thinking_timeout": 120.0,
    })
    spec = wb.freeze_draft(wb.OnlineStrategyDraft(name="Online V2", mode="llm_portfolio_v2"))
    assert spec["model_mode"] == "follow_active"
    assert spec["model_binding"]["model"] == "m-active"


def test_direction_streak_deduplicates_legacy_keys_filters_ops_and_clusters_waves(tmp_path: Path):
    now = int(time.time())
    cd_file = tmp_path / "stop_cooldown.json"

    # Legacy + scoped keys for ETH_long + operational 云端保护失效 + 2 symbols swept within 5 minutes
    cd_file.write_text(json.dumps({
        "ETH-USDT-SWAP_long": {"instId": "ETH-USDT-SWAP", "side": "long", "ts": now - 600, "reason": "云端止损冷却", "environment": "demo"},
        "demo:ETH-USDT-SWAP_long": {"instId": "ETH-USDT-SWAP", "side": "long", "ts": now - 590, "reason": "云端止损冷却", "environment": "demo"},
        "demo:SOL-USDT-SWAP_long": {"instId": "SOL-USDT-SWAP", "side": "long", "ts": now - 580, "reason": "云端止损冷却", "environment": "demo"},
        "demo:XRP-USDT-SWAP_long": {"instId": "XRP-USDT-SWAP", "side": "long", "ts": now - 570, "reason": "云端止损冷却", "environment": "demo"},
        "demo:DOGE-USDT-SWAP_long": {"instId": "DOGE-USDT-SWAP", "side": "long", "ts": now - 400, "reason": "云端保护失效", "environment": "demo"},
    }), encoding="utf-8")

    # Without wave clustering: 3 distinct market-stop symbols (ETH deduped, DOGE ops reason skipped)
    blocked_raw, count_raw = is_direction_in_streak_cooldown("long", cd_file, environment="demo", now_s=now)
    assert blocked_raw is True
    assert count_raw == 3

    # With 15m wave clustering (live entry guard default): all 3 simultaneous stops count as 1 wave
    blocked_wave, count_wave = is_direction_stop_streak_active(True, cooldown_file=str(cd_file), environment="demo")
    assert blocked_wave is False
    assert count_wave == 1

    # Three separate stop waves spaced >15m apart DO trigger the 2h directional guard
    cd_file.write_text(json.dumps({
        "demo:ETH-USDT-SWAP_long": {"instId": "ETH-USDT-SWAP", "side": "long", "ts": now - 7200, "reason": "硬止损", "environment": "demo"},
        "demo:SOL-USDT-SWAP_long": {"instId": "SOL-USDT-SWAP", "side": "long", "ts": now - 4800, "reason": "云端止损冷却", "environment": "demo"},
        "demo:XRP-USDT-SWAP_long": {"instId": "XRP-USDT-SWAP", "side": "long", "ts": now - 1200, "reason": "硬止损", "environment": "demo"},
    }), encoding="utf-8")
    blocked_3waves, count_3waves = is_direction_stop_streak_active(True, cooldown_file=str(cd_file), environment="demo")
    assert blocked_3waves is True
    assert count_3waves == 3

    # Guard clears after 2h cooldown
    blocked_after_2h, _ = is_direction_in_streak_cooldown(
        "long", cd_file, environment="demo", cooldown_seconds=2 * 3600, cluster_window_seconds=900, now_s=now + 6100,
    )
    assert blocked_after_2h is False


def test_calibration_regime_window_profit_protection_and_entry_floor(tmp_path: Path):
    # 1. Profitable regime fallback (recent 60 trades PF >= 1.0) must NOT punish confidence even if older trades lost.
    old_losses = [
        {"status": "closed", "market_regime": "BULL_TREND", "pnl": -25.0, "close_time": f"2026-11-01 00:{i:02d}:00"}
        for i in range(40)
    ]
    recent_profitable = [
        {
            "status": "closed",
            "market_regime": "BULL_TREND",
            "pnl": 18.0 if i % 2 == 0 else -10.0,
            "close_time": f"2026-12-20 {i // 60:02d}:{i % 60:02d}:00",
        }
        for i in range(60)
    ]
    cal_prof_regime = calibrate_confidence(
        63.0,
        setup_type="trend_continuation",
        symbol="DOGE-USDT-SWAP",
        regime="TREND_EXPANSION",
        ledger_rows=old_losses + recent_profitable,
    )
    assert cal_prof_regime >= 63.0

    # 2. Losing regime fallback with min_entry_floor=55.0 downgrades 72->62 (smaller tier)
    #    but never pushes qualifying 62% probe signal below 55% entry deadlock floor.
    losing_regime = [
        {"status": "closed", "market_regime": "BEAR_TREND", "pnl": -15.0, "close_time": f"2026-12-20 10:{i:02d}:00"}
        for i in range(20)
    ]
    assert calibrate_confidence(
        72.0, setup_type="trend_continuation", symbol="SOL-USDT-SWAP",
        regime="TREND_EXPANSION", ledger_rows=losing_regime, min_entry_floor=55.0,
    ) == 62.0
    assert calibrate_confidence(
        62.0, setup_type="trend_continuation", symbol="SOL-USDT-SWAP",
        regime="TREND_EXPANSION", ledger_rows=losing_regime, min_entry_floor=55.0,
    ) == 55.0

    # 3. Exact match with >=8 confirmed losses CAN still breach min_entry_floor to circuit-break a proven losing setup.
    exact_losses = [
        {
            "status": "closed",
            "inst": "SOL",
            "playbook": "trend_continuation",
            "market_regime": "TREND_EXPANSION",
            "pnl": -20.0,
        }
        for _ in range(10)
    ]
    cal_exact = calibrate_confidence(
        64.0,
        setup_type="trend_continuation",
        symbol="SOL-USDT-SWAP",
        regime="TREND_EXPANSION",
        ledger_rows=exact_losses,
        min_entry_floor=55.0,
    )
    assert cal_exact < 55.0

    # 4. assemble_decision_cache passes ASTRA_MIN_ENTRY_CONFIDENCE as floor to calibration.
    ledger_file = tmp_path / "trading_ledger.json"
    ledger_file.write_text(json.dumps(losing_regime), encoding="utf-8")
    with patch("scripts.risk_constants.trading_parameter", side_effect=lambda k, *_a, **_kw: 55.0 if k == "ASTRA_MIN_ENTRY_CONFIDENCE" else 0):
        cache = assemble_decision_cache(
            packages=[{"instId": "SOL-USDT-SWAP", "name": "SOL", "price": 100.0, "market_regime": "TREND_EXPANSION", "data_quality": "valid"}],
            decisions_dict={
                "SOL-USDT-SWAP": {
                    "action": "BUY_LONG",
                    "confidence": 62.0,
                    "leverage": 3,
                    "margin_usdt": 100.0,
                    "entry_price": 100.0,
                    "stop_loss_price": 95.0,
                    "take_profit_price": 110.0,
                    "playbook": "trend_continuation",
                }
            },
            active_inst_ids=set(),
            active_position_sides={},
            time_str="2026-12-22T18:00:00+08:00",
            macro_summary="test",
            data_dir=str(tmp_path),
            max_leverage=8,
            min_leverage=2,
            safe_float=lambda v, d=0.0: float(v) if v not in (None, "") else d,
            get_system_version_tag=lambda: "v1.0.4",
            validate=lambda p, d, a, s: ("BUY_LONG", "", 2.0),
        )
    assert cache["SOL-USDT-SWAP"]["decision"]["calibrated_confidence"] >= 55.0


def test_build_portfolio_risk_dict_maps_astra_keys_for_v3():
    raw = {
        "ASTRA_MIN_RISK_REWARD": 1.4,
        "ASTRA_MAX_RISK_REWARD": 3.5,
        "ASTRA_MAX_CONCURRENT_POSITIONS": 6,
        "ASTRA_MAX_SAME_DIRECTION_POSITIONS": 4,
        "ASTRA_RISK_PER_TRADE_RATIO": 0.03,
        "ASTRA_MAX_RISK_PER_TRADE_USDT": 200.0,
        "ASTRA_MAX_MARGIN_EQUITY_RATIO": 0.30,
        "ASTRA_MAX_LEVERAGE": 8.0,
        "ASTRA_MAX_PORTFOLIO_OPEN_RISK_R": 4.0,
        "ASTRA_MAX_INITIAL_ENTRY_RISK_R": 0.8,
        "ASTRA_MAX_CORRELATED_RISK_R": 2.4,
    }
    base = build_portfolio_risk_dict(raw, universe_size=8)
    assert base["min_rr"] == 1.4
    assert base["max_rr"] == 3.5
    assert base["max_positions"] == 6
    assert base["max_direction"] == 4
    assert base["risk_ratio"] == 0.03
    assert base["leverage"] == 8.0
    assert base["max_correlated_r"] == 2.4

    merged, ratio_ovr = resolve_version_risk_dict(
        base,
        {"risk_overrides": {"ASTRA_MIN_RISK_REWARD": 1.5, "ASTRA_RISK_PER_TRADE_RATIO": 0.025}},
        universe_size=8,
    )
    assert merged["min_rr"] == 1.5
    assert ratio_ovr == 0.025
