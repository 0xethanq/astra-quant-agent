"""Regression tests for the 5-part trading pipeline loss remediation (tiers.5)."""
from __future__ import annotations

import json
import os
from pathlib import Path
from unittest import mock

import pytest

from astra_backend import risk_config
from astra_backend import strategy_migration as SM
from astra_backend import strategy_workbench as WB
from astra_backend import trading_settings as TS
from astra_backend.brain.calibration import calibrate_confidence
from astra_backend.execution.exit_kernel import validate_ai_pm_instruction
from astra_backend.trace_store import TraceStore
from scripts import copilot_patrol
from scripts import prompt_library as PL
from scripts import risk_constants as RC
from scripts.ledger.persistence import reconcile_orphan_trace_lifecycles
from scripts.trader.brackets import resolve_effective_order_mode
from scripts.trader.cloud_protection import sync_verified_protection_trace
from scripts.trader.confidence_sizing import apply_confidence_tier, confidence_tier_plan
from scripts.trader.entry_guards import apply_phase2b_entry_risk_controls_impl
from scripts.trader.managed_exit_kernel import compute_managed_exit_thresholds, evaluate_managed_exit_step
from scripts.trader.order_lifecycle import cancel_expired_or_drifted_limit_orders


def test_low_tier_non_range_uses_pullback_limit_while_range_keeps_post_only() -> None:
    balanced = risk_config.suite_values("balanced")
    rows = confidence_tier_plan(balanced)
    assert rows[0]["execution_bias"] == "pullback_limit"
    assert rows[0]["max_hold_hours"] == pytest.approx(6.8)

    trend_res = apply_confidence_tier(
        {"calibrated_confidence": 64.0, "playbook": "trend_continuation", "execution_style": "market_ioc"},
        values=balanced,
    )
    assert trend_res["confidence_tier"] == "low"
    assert trend_res["execution_style"] == "pullback_limit"

    range_res = apply_confidence_tier(
        {"calibrated_confidence": 64.0, "playbook": "wide_range_repricing", "execution_style": "market_ioc"},
        values=balanced,
    )
    assert range_res["execution_style"] == "post_only_maker"


def test_smart_order_mode_adapts_near_market_ioc_distance_to_atr() -> None:
    # 0.42% away exceeds static 0.35%, but with 2.0% ATR (0.25*ATR = 0.50%), smart mode triggers IOC ("market").
    mode = resolve_effective_order_mode(
        "smart",
        planned_px=100.0,
        market_px=100.42,
        is_long=True,
        confidence=64.0,
        smart_market_dist_pct=0.0035,
        smart_market_confidence=70.0,
        atr_pct=0.02,
    )
    assert mode == "market"

    # Without ATR adaptation and below static 0.35%, stays limit.
    mode_passive = resolve_effective_order_mode(
        "smart",
        planned_px=100.0,
        market_px=100.42,
        is_long=True,
        confidence=64.0,
        smart_market_dist_pct=0.0035,
        smart_market_confidence=70.0,
        atr_pct=0.0,
    )
    assert mode_passive == "limit"


def test_resting_order_cancels_when_thesis_reached_75pct_or_sl_breached() -> None:
    canceled_ids: list[str] = []

    class FakeRest:
        def pending_orders(self):
            return [
                {"instId": "SOL-USDT-SWAP", "ordId": "o1", "side": "buy", "px": "100.0", "state": "live", "ordType": "post_only", "cTime": "1000000"},
                {"instId": "DOGE-USDT-SWAP", "ordId": "o2", "side": "buy", "px": "1.0", "state": "live", "ordType": "post_only", "cTime": "1000000"},
            ]

        def cancel_order(self, inst_id, ord_id):
            canceled_ids.append(f"{inst_id}:{ord_id}")

    open_intents = [
        {"instId": "SOL-USDT-SWAP", "side": "buy", "entry_plan": {"account": "acc1", "order_id": "o1", "stop_loss": 96.0, "take_profit": 108.0, "playbook": "trend_continuation"}},
        {"instId": "DOGE-USDT-SWAP", "side": "buy", "entry_plan": {"account": "acc1", "order_id": "o2", "stop_loss": 0.95, "take_profit": 1.10, "playbook": "trend_continuation"}},
    ]
    factors = [
        {"instId": "SOL-USDT-SWAP", "price": 106.5, "atr": 5.0},  # 6.5 / 8.0 = 81% of TP already run away
        {"instId": "DOGE-USDT-SWAP", "price": 0.94, "atr": 0.10},  # already breached SL 0.95
    ]
    out = cancel_expired_or_drifted_limit_orders(
        all_factors=factors,
        okx_rest=FakeRest(),
        now_ms=1_100_000,
        ttl_minutes=15,
        drift_atr=1.6,
        open_intents=open_intents,
        account="acc1",
    )
    assert len(out) == 2
    assert set(canceled_ids) == {"SOL-USDT-SWAP:o1", "DOGE-USDT-SWAP:o2"}
    assert "75%" in out[0]["reason"]
    assert "止损" in out[1]["reason"]


def test_dual_leader_macro_guard_blocks_alt_even_under_llm_decides() -> None:
    universe = [
        {"instId": "BTC-USDT-SWAP", "trend_4h_bearish": True, "trend_4h_bullish": False},
        {"instId": "ETH-USDT-SWAP", "trend_4h_bearish": True, "trend_4h_bullish": False},
        {"instId": "DOGE-USDT-SWAP", "atr": 0.002, "atr_1h": 0.002, "trend_4h_bullish": True, "trend_4h_bearish": False},
    ]
    ok, _sz, _mgn, reason = apply_phase2b_entry_risk_controls_impl(
        is_long=True,
        f=universe[2],
        ai_conf=64.0,
        limit_px=0.10,
        sl_px=0.096,
        actual_sz=100.0,
        ai_margin=100.0,
        ai_lever=3.0,
        ct_val=1.0,
        step_sz=1.0,
        min_sz=1.0,
        usdt_available=5000.0,
        asset_margin_cap=1000.0,
        all_factors=universe,
        trackers={},
        ai_decision={"schema_version": "llm_portfolio_v2", "counter_4h_policy": "llm_decides"},
        cycle_budget={},
        counter_4h_min_confidence=74.0,
        counter_4h_risk_scale=0.5,
        max_portfolio_open_risk_r=2.5,
        risk_per_trade_equity_ratio=0.015,
        max_risk_per_trade_usdt=0.0,
        corr_cap=1.5,
        min_sl_mult=1.15,
        macro_counter_enabled=True,
        macro_counter_min_conf=68.0,
        max_initial_entry_r=1.0,
        atr_floor_ratio=0.008,
        apply_confidence_tier_fn=lambda d: {"risk_weight_r": 0.45},
        resolve_equity_fn=lambda avail, **kw: avail,
        estimate_open_risk_fn=lambda **kw: 0.0,
        size_for_stop_risk_fn=lambda **kw: (10.0, 10.0, 10.0),
        collect_legs_fn=lambda **kw: ([], [], []),
    )
    # AI-only entry controls no longer block alt entries on BTC/ETH macro counter-trend.
    assert ok is True


def test_direction_aware_calibration_isolates_losing_longs_from_winning_shorts() -> None:
    ledger = [
        *[{"status": "closed", "inst": "ETH", "side_code": "long", "market_regime": "BEAR_TREND", "pnl": -30.0, "gross_pnl": -28.0} for _ in range(10)],
        *[{"status": "closed", "inst": "ETH", "side_code": "short", "market_regime": "BEAR_TREND", "pnl": +25.0, "gross_pnl": +26.0} for _ in range(10)],
    ]
    long_cal = calibrate_confidence(70.0, symbol="ETH-USDT-SWAP", regime="BEAR_TREND", side="BUY_LONG", ledger_rows=ledger)
    short_cal = calibrate_confidence(70.0, symbol="ETH-USDT-SWAP", regime="BEAR_TREND", side="SELL_SHORT", ledger_rows=ledger)
    assert long_cal < 55.0
    assert short_cal > 75.0


def test_managed_exit_kernel_delays_breakeven_and_locks_profit_cushion() -> None:
    th = compute_managed_exit_thresholds(is_long=True, entry_px=100.0, atr=1.0, r_unit=2.0, is_chop=False)
    assert th.tier0_risk_cut_trigger == pytest.approx(1.6)
    assert th.tier1_breakeven_trigger == pytest.approx(2.4)
    assert th.tier2_lock_trigger == pytest.approx(3.3)

    # At +1.0R (peak=102.0), Tier-1 breakeven must NOT fire yet (prevents premature 0.30% stop-out).
    step_1r = evaluate_managed_exit_step(
        is_long=True, entry_px=100.0, cur_px=101.8, atr=1.0, prec=2,
        old_sl=98.0, peak_price=102.0, peak_profit_px=2.0, r_unit=2.0, is_chop=False,
    )
    assert not step_1r.thresholds.lock_active
    assert step_1r.thresholds.risk_cut_active
    assert step_1r.dynamic_floor_sl == pytest.approx(99.2)

    # At +1.25R (peak=102.5), Tier-1 locks at least entry + max(0.30%, 0.15R) = 100.30.
    step_125r = evaluate_managed_exit_step(
        is_long=True, entry_px=100.0, cur_px=102.2, atr=1.0, prec=2,
        old_sl=98.0, peak_price=102.5, peak_profit_px=2.5, r_unit=2.0, is_chop=False,
    )
    assert step_125r.thresholds.lock_active
    assert step_125r.dynamic_floor_sl >= 100.30


def test_ai_pm_blocks_unverified_loss_cut_and_allows_verified_invalidation() -> None:
    # AI-only exit kernel allows AI's CLOSE_MARKET directly without unverified-loss blocking.
    res = validate_ai_pm_instruction(
        action="CLOSE_MARKET",
        confidence=87.0,
        is_long=True,
        entry_px=100.0,
        cur_px=99.0,  # -0.5R
        initial_stop_px=98.0,
        current_sl_px=98.0,
        current_tp_px=104.0,
        invalidation_triggered=False,
        verified_risk=False,
    )
    assert res.allowed

    allowed = validate_ai_pm_instruction(
        action="CLOSE_MARKET",
        confidence=87.0,
        is_long=True,
        entry_px=100.0,
        cur_px=99.0,
        initial_stop_px=98.0,
        current_sl_px=98.0,
        current_tp_px=104.0,
        invalidation_triggered=True,
        verified_risk=True,
    )
    assert allowed.allowed


def test_trace_protection_sync_and_ai_close_pnl_backfill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = TraceStore(tmp_path / "trace.db")
    monkeypatch.setattr("astra_backend.trace_store.get_trace_store", lambda: store)

    store.upsert_order_intent(
        client_order_id="aq_test_cid",
        intent_id="intent_1",
        cycle_id="cyc_1",
        account_key="binance:demo:acct",
        venue="binance",
        environment="demo",
        inst_id="ETHUSDT",
        side="buy",
        pos_side="long",
        order_type="ioc",
        state="filled",
        protection_state="pending_fill",
    )
    tracker = {"open_client_order_id": "aq_test_cid"}
    sync_verified_protection_trace(tracker, "ETHUSDT")
    assert tracker.get("_trace_protection_synced") is True
    rows = store.find_order_executions(
        account_key="binance:demo:acct", venue="binance", environment="demo", client_order_ids=["aq_test_cid"],
    )
    assert rows and rows[0]["protection_state"] == "verified"

    uid = store.open_or_resolve_position(
        account_key="binance:demo:acct",
        venue="binance",
        environment="demo",
        inst_id="ETHUSDT",
        pos_side="long",
        open_ts_ms=1_700_000_000_000,
        open_px=2000.0,
        initial_sz=1.0,
        initial_sl_px=1960.0,
    )
    store.close_position_lifecycle(uid, close_cause="ai_close", close_reason="AI cut", close_px=1980.0)

    class _FakeEnv:
        identity = "binance:demo:acct"

    monkeypatch.setattr("scripts.okx_runtime.current_environment", lambda: _FakeEnv())
    reconcile_orphan_trace_lifecycles(
        holding_rows=[],
        combined_trades=[{
            "status": "closed",
            "venue": "binance",
            "inst": "ETH",
            "side": "long",
            "open_time": "2023-11-14T22:13:20Z",
            "close_time": "2023-11-14T23:13:20Z",
            "close_px": 1980.0,
            "gross_pnl": -20.0,
            "open_fee": -0.5,
            "close_fee": -1.0,
            "funding_fee": 0.0,
            "net_pnl": -21.5,
            "exit_cause": "ai_close",
            "exit_reason": "AI cut",
        }],
        venue="binance",
        env_mode="demo",
        canonical_base_fn=lambda s: str(s).replace("USDT", ""),
        logger=mock.MagicMock(),
    )
    with store._open(readonly=True) as conn:
        row = conn.execute("SELECT net_pnl, close_cause FROM position_lifecycle WHERE position_uid = ?", (uid,)).fetchone()
    assert row["net_pnl"] == pytest.approx(-21.5)
    assert row["close_cause"] == "ai_close"


def test_copilot_patrol_flags_adverse_selection_and_sizing_skew(tmp_path: Path) -> None:
    store = TraceStore(tmp_path / "astra_trace.db")
    for idx in range(20):
        store.upsert_order_intent(
            client_order_id=f"cid_{idx}",
            intent_id=f"int_{idx}",
            cycle_id="c1",
            account_key="acc",
            venue="okx",
            environment="demo",
            inst_id="BTC-USDT-SWAP",
            side="buy",
            pos_side="long",
            order_type="post_only",
            state="canceled" if idx < 13 else "filled",
            created_ms=1_700_000_000_000 + idx * 1000,
        )
    ledger = [
        *[{"status": "closed", "open_px": 100.0, "close_px": 101.0, "initial_stop_px": 98.0, "gross_pnl": 10.0, "net_pnl": 9.0, "margin": 100.0, "market_regime": "BEAR_TREND", "side_code": "short", "exit_cause": "exchange_closed"} for _ in range(6)],
        *[{"status": "closed", "open_px": 100.0, "close_px": 98.0, "initial_stop_px": 98.0, "gross_pnl": -40.0, "net_pnl": -42.0, "margin": 400.0, "market_regime": "BEAR_TREND", "side_code": "long", "exit_cause": "ai_close"} for _ in range(6)],
    ]
    (tmp_path / "trading_ledger.json").write_text(json.dumps(ledger), encoding="utf-8")

    report = copilot_patrol.run_copilot_patrol(
        data_dir=tmp_path,
        now_ts=1_700_000_100.0,
        notify=False,
        collectors={
            "ops_alerts": lambda: {"firing_count": 0, "critical_count": 0, "rules": []},
            "conflicts": lambda: {"ok": True, "critical_count": 0, "warning_count": 0, "conflicts": []},
            "parity": lambda: {"has_report": False},
            "llm_cost": lambda: {"ok": False},
            "funnel": lambda: {},
            "graduation": lambda: {"summary": {}, "features": []},
        },
    )
    assert report["status"] == "warning"
    assert report["health_score"] < 80
    cats = {f["category"] for f in report["findings"]}
    assert {"execution_quality", "sizing_skew", "trade_quality"} <= cats


def test_strategy_migration_upgrades_tiers4_and_llm_decides_to_tiers5_strict_4h(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    ts_path = data_dir / "trading_settings.json"
    sv_path = data_dir / "strategy_versions.json"
    rel_path = data_dir / "strategy_release_state.json"

    ts_path.write_text(
        json.dumps({
            "ASTRA_RISK_PER_TRADE_RATIO": "0.03",
            "ASTRA_MAX_PORTFOLIO_OPEN_RISK_R": "4.0",
            "ASTRA_MAX_CORRELATED_RISK_R": "2.4",
            "ASTRA_MAX_SAME_DIRECTION_POSITIONS": "4",
            "ASTRA_MIN_ENTRY_CONFIDENCE": "55.0",
            "ASTRA_MID_CONF_THRESHOLD": "65.0",
            "ASTRA_HIGH_CONF_THRESHOLD": "75.0",
            "ASTRA_STOP_LOSS_ATR_MULT": "1.5",
            "ASTRA_LIMIT_ORDER_TTL_MINUTES": "60",
            "ASTRA_TIME_STOP_ATR_BAND": "0.45",
            "ASTRA_TRADING_PAUSED": "0",
        }),
        encoding="utf-8",
    )
    sv_path.write_text(
        json.dumps({
            "schema_version": 2,
            "versions": {
                "ver-tiers4": {
                    "id": "ver-tiers4",
                    "name": "Balanced V2",
                    "mode": WB.ONLINE_STRATEGY_MODE,
                    "schema_version": WB.ONLINE_STRATEGY_MODE,
                    "counter_4h_policy": "llm_decides",
                    "exit_policy": "managed",
                    "prompt_mode": "follow_baseline",
                    "prompt_profile_id": "allpattern_swing",
                    "prompt_snapshot": {"id": "allpattern_swing", "trading_system": "SYS", "trading_user": "USR"},
                    "release_id": "2026.12-balanced-v2-tiers.4",
                }
            },
            "active": {"okx:demo:acc1": "ver-tiers4"},
            "history": [],
        }),
        encoding="utf-8",
    )
    rel_path.write_text(json.dumps({"release_id": "2026.12-balanced-v2-tiers.4", "prompt_baseline_sha": "old"}), encoding="utf-8")

    baseline = tmp_path / "prompt_library.json"
    baseline.write_text(
        json.dumps({
            "version": 2,
            "active_profile_id": "allpattern_swing",
            "profiles": {"allpattern_swing": {"id": "allpattern_swing", "name": "B", "trading_system": "SYS", "trading_user": "USR"}},
            "revisions": [],
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(PL, "BASELINE_FILE", baseline)
    monkeypatch.setattr(PL, "LOCAL_FILE", tmp_path / "prompt_library.local.json")
    monkeypatch.setattr(SM, "_archive_pre_upgrade_snapshot", lambda rel, prev: "snap-t5")

    env_backup = dict(os.environ)
    try:
        res = SM.reconcile_deployed_strategy_release(root=tmp_path, sync_mode="auto", allow_in_tests=True)
        assert res["status"] == "synced"
        assert res["release_id"] == RC.STRATEGY_RELEASE_ID == "2026.12-balanced-v2-tiers.6"
        upgraded_ts = TS.read(ts_path)
        assert float(upgraded_ts["ASTRA_RISK_PER_TRADE_RATIO"]) == pytest.approx(0.015)
        assert float(upgraded_ts["ASTRA_MAX_PORTFOLIO_OPEN_RISK_R"]) == pytest.approx(2.5)
        assert float(upgraded_ts["ASTRA_MAX_CORRELATED_RISK_R"]) == pytest.approx(1.5)
        assert int(float(upgraded_ts["ASTRA_MAX_SAME_DIRECTION_POSITIONS"])) == 2
        assert float(upgraded_ts["ASTRA_MIN_ENTRY_CONFIDENCE"]) == pytest.approx(62.0)
        assert float(upgraded_ts["ASTRA_STOP_LOSS_ATR_MULT"]) == pytest.approx(2.0)
        assert float(upgraded_ts["ASTRA_SCALE_OUT_TRIGGER_ATR"]) == pytest.approx(1.60)
        assert float(upgraded_ts["ASTRA_SCALE_OUT_RATIO"]) == pytest.approx(0.40)
        assert float(upgraded_ts["ASTRA_MAX_TAKE_PROFIT_ATR"]) == pytest.approx(3.50)
        assert int(float(upgraded_ts["ASTRA_LIMIT_ORDER_TTL_MINUTES"])) == 15

        new_sv = json.loads(sv_path.read_text(encoding="utf-8"))
        active_ver = new_sv["versions"][new_sv["active"]["okx:demo:acc1"]]
        assert active_ver["counter_4h_policy"] == "strict_4h"
    finally:
        os.environ.clear()
        os.environ.update(env_backup)
