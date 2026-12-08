"""Regression tests for strategy execution chain fixes (Packages 2–4)."""
from __future__ import annotations

import json
import math
import os
import sys
import time
import types
import urllib.error
from pathlib import Path
from unittest import mock

import pytest

from astra_backend import strategy_workbench as WB
from astra_backend.execution import circuit_breaker as CB
from astra_backend.execution import risk_gates as RG
from astra_backend.execution import sizing as SZ
from astra_backend.risk_reservation import RiskReservationManager, STATE_PENDING
from scripts import prompt_library as PL
from scripts import risk_constants as RC
from scripts.brain import account_text, dispatch
from scripts.trader import (
    entry_execution,
    legs,
    order_lifecycle,
    order_submit,
    position_mgmt,
    scale_out,
)


def test_applied_strategy_risk_applies_and_restores_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sv_path = tmp_path / "strategy_versions.json"
    monkeypatch.setattr(WB, "_path", lambda: sv_path)

    orig_max_lev = RC.MAX_LEVERAGE
    orig_min_conf = RC.MIN_ENTRY_CONFIDENCE
    orig_env_lev = os.environ.get("ASTRA_MAX_LEVERAGE")

    # Persist an account-level override that overrides version-level ASTRA_MAX_LEVERAGE
    WB.set_account_risk_overrides("okx:demo:acc1", {"ASTRA_MAX_LEVERAGE": 3.0})

    version = {
        "id": "v-test-risk",
        "risk_overrides": {
            "ASTRA_MAX_LEVERAGE": 4.0,
            "ASTRA_MIN_ENTRY_CONFIDENCE": 64.0,
        },
    }

    with WB.applied_strategy_risk("okx:demo:acc1", version) as applied:
        assert float(applied["ASTRA_MAX_LEVERAGE"]) == pytest.approx(3.0)
        assert float(applied["ASTRA_MIN_ENTRY_CONFIDENCE"]) == pytest.approx(64.0)
        assert float(RC.MAX_LEVERAGE) == pytest.approx(3.0)
        assert float(RC.MIN_ENTRY_CONFIDENCE) == pytest.approx(64.0)

    # Must restore cleanly after context exit
    assert float(RC.MAX_LEVERAGE) == pytest.approx(float(orig_max_lev))
    assert float(RC.MIN_ENTRY_CONFIDENCE) == pytest.approx(float(orig_min_conf))
    assert os.environ.get("ASTRA_MAX_LEVERAGE") == orig_env_lev


def test_resolve_strategy_prompt_profile_follows_baseline_unless_pinned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    baseline = tmp_path / "prompt_library.json"
    local = tmp_path / "prompt_library.local.json"
    baseline.write_text(
        json.dumps(
            {
                "version": 2,
                "active_profile_id": "allpattern_swing",
                "profiles": {
                    "allpattern_swing": {
                        "id": "allpattern_swing",
                        "name": "Fresh Baseline",
                        "trading_system": "FRESH_SYS",
                        "trading_user": "FRESH_USR",
                    }
                },
                "revisions": [],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(PL, "BASELINE_FILE", baseline)
    monkeypatch.setattr(PL, "LOCAL_FILE", local)

    follow_v = {
        "prompt_mode": "follow_baseline",
        "prompt_profile_id": "allpattern_swing",
        "prompt_snapshot": {"id": "allpattern_swing", "trading_system": "STALE_SYS", "trading_user": "STALE_USR"},
    }
    pinned_v = {
        "prompt_mode": "pinned",
        "prompt_profile_id": "allpattern_swing",
        "prompt_snapshot": {"id": "allpattern_swing", "trading_system": "PINNED_SYS", "trading_user": "PINNED_USR"},
    }

    prof_follow, _ = WB.resolve_strategy_prompt_profile(follow_v)
    prof_pinned, _ = WB.resolve_strategy_prompt_profile(pinned_v)
    assert prof_follow is not None and prof_follow["trading_system"] == "FRESH_SYS"
    assert prof_pinned is not None and prof_pinned["trading_system"] == "PINNED_SYS"


def test_account_text_renders_legacy_isolated_hint() -> None:
    pos = {
        "instId": "SUI-USDT-SWAP",
        "side": "long",
        "pos": 100.0,
        "avgPx": 1.0,
        "markPx": 1.02,
        "upl": 2.0,
        "uplRatio": 0.06,
        "margin": 33.0,
        "lever": 3.0,
        "legacy_isolated": True,
    }
    text = account_text.build_position_lines([pos], safe_float=lambda v, d=0.0: float(v or d))
    assert "策略隔离" in text
    assert "HOLD" in text

    pos_normal = {**pos, "legacy_isolated": False}
    text_normal = account_text.build_position_lines([pos_normal], safe_float=lambda v, d=0.0: float(v or d))
    assert "策略隔离" not in text_normal


def test_position_mgmt_records_blocked_status_and_persists_partial_sl_amend(tmp_path: Path) -> None:
    now_ts = int(time.time())
    pm_file = tmp_path / "ai_position_management.json"
    hist_file = tmp_path / "ai_brain_history.json"
    pm_file.write_text(
        json.dumps(
            {
                "timestamp": now_ts,
                "time_str": "2026-12-08 00:00:00",
                "cycle_id": "cyc-block-1",
                "strategy_version": "new-ver-2",
                "position_handoff": "isolate_legacy",
                "instructions": [
                    {
                        "instId": "SUI-USDT-SWAP",
                        "action": "CLOSE_MARKET",
                        "confidence": 86,
                        "reason": "Structure broken",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    hist_file.write_text(
        json.dumps(
            [
                {
                    "time": "2026-12-08 00:00:00",
                    "cycle_id": "cyc-block-1",
                    "position_management": [
                        {
                            "instId": "SUI-USDT-SWAP",
                            "action": "CLOSE_MARKET",
                            "confidence": 86,
                            "reason": "Structure broken",
                        }
                    ],
                }
            ]
        ),
        encoding="utf-8",
    )

    trackers = {
        "SUI-USDT-SWAP_long": {
            "side": "long",
            "entryPx": 1.0,
            "trailingStopPx": 0.95,
            "strategy_version": "old-ver-1",
            "openedAt": now_ts - 7200,
        }
    }
    real_pos = {
        "SUI-USDT-SWAP": {"posSide": "long", "pos": "100", "avgPx": "1.0", "markPx": "0.98", "upl": "-2.0"}
    }
    executed_actions: list[str] = []

    position_mgmt.execute_ai_position_management(
        real_pos,
        trackers,
        "2026-12-08 00:00:05",
        executed_actions,
        ai_position_management_file=pm_file,
        ai_tightens_stop=lambda *a, **kw: True,
        close_position_confirmed=lambda *a, **kw: (True, {}),
        okx_rest=types.SimpleNamespace(),
        venue_registry=None,
        current_environment=lambda: types.SimpleNamespace(identity="okx:demo:acc1", name="demo"),
    )

    pm_after = json.loads(pm_file.read_text(encoding="utf-8"))
    assert pm_after["instructions"][0]["execution_status"] == "blocked"
    assert "持仓沿用原策略" in pm_after["instructions"][0]["execution_reason"]

    hist_after = json.loads(hist_file.read_text(encoding="utf-8"))
    assert hist_after[0]["position_management"][0]["execution_status"] == "blocked"
    assert "持仓沿用原策略" in hist_after[0]["position_management"][0]["execution_reason"]

    # Partial multi-leg SL amend: leg 1 succeeds, leg 2 fails -> replaced_ids MUST still be persisted
    pm_file2 = tmp_path / "ai_position_management_sl.json"
    pm_file2.write_text(
        json.dumps(
            {
                "timestamp": now_ts,
                "strategy_version": "new-ver-2",
                "position_handoff": "adopt_existing",
                "instructions": [
                    {
                        "instId": "BTC-USDT-SWAP",
                        "action": "UPDATE_SL",
                        "suggested_sl_price": 62000.0,
                        "confidence": 85,
                        "reason": "Trail stop up",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    trackers2 = {
        "BTC-USDT-SWAP_long": {
            "side": "long",
            "entryPx": 60000.0,
            "trailingStopPx": 59000.0,
            "strategy_version": "new-ver-2",
            "leg_algo_ids": {"tp1": "old-leg-1", "tp2": "old-leg-2"},
            "openedAt": now_ts - 7200,
        }
    }
    real_pos2 = {
        "BTC-USDT-SWAP": {"posSide": "long", "pos": "10", "avgPx": "60000", "markPx": "64000", "upl": "400"}
    }
    calls = {"n": 0}

    def fake_amend(algo_id, new_sl, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return [{"algoId": "new-leg-1", "sCode": "0"}]
        raise RuntimeError("leg2 network timeout")

    fake_rest = types.SimpleNamespace(
        pending_algo_orders=lambda inst: [
            {"algoId": "old-leg-1", "state": "live", "posSide": "long", "reduceOnly": "true", "slTriggerPx": "59000", "tpTriggerPx": "68000", "sz": "5"},
            {"algoId": "old-leg-2", "state": "live", "posSide": "long", "reduceOnly": "true", "slTriggerPx": "59000", "tpTriggerPx": "72000", "sz": "5"},
        ],
        amend_algo_sl=fake_amend,
    )
    executed_actions2: list[str] = []
    position_mgmt.execute_ai_position_management(
        real_pos2,
        trackers2,
        "2026-12-08 00:01:05",
        executed_actions2,
        ai_position_management_file=pm_file2,
        ai_tightens_stop=lambda *a, **kw: True,
        close_position_confirmed=lambda *a, **kw: (True, {}),
        okx_rest=fake_rest,
        venue_registry=None,
        current_environment=lambda: types.SimpleNamespace(identity="okx:demo:acc1", name="demo"),
    )
    assert trackers2["BTC-USDT-SWAP_long"]["leg_algo_ids"]["tp1"] == "new-leg-1"
    pm_after2 = json.loads(pm_file2.read_text(encoding="utf-8"))
    assert pm_after2["instructions"][0]["execution_status"] == "failed"


def test_dispatch_accepts_1x_leverage_and_reports_timeout_phase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(RC, "MIN_LEVERAGE", 1.0)
    monkeypatch.setattr(RC, "MAX_LEVERAGE", 5.0)

    # 1. TimeoutError reports phase and elapsed seconds when thinking_timeout is already exhausted
    fake_time = types.SimpleNamespace(
        time=lambda: 1000.0,
        strftime=time.strftime,
        localtime=time.localtime,
    )
    telemetry_errors = []
    fake_telemetry = types.SimpleNamespace(
        stage=lambda *a, **k: None,
        finish=lambda status, error=None, **k: telemetry_errors.append((status, str(error))),
    )
    dispatch.dispatch_llm_and_persist_decisions(
        AI_DECISION_CACHE_FILE=tmp_path / "cache.json",
        AI_DECISION_HISTORY_FILE=tmp_path / "hist.json",
        AI_POSITION_MANAGEMENT_FILE=tmp_path / "pm.json",
        Any=object,
        Dict=dict,
        _build_effective_prompt_text=lambda *a, **k: "",
        _build_history_record=lambda *a, **k: {},
        _normalize_position_management=lambda x: x or [],
        _record_cycle_health=lambda *a, **k: None,
        active_inst_ids={"BTC-USDT-SWAP"},
        active_position_sides={},
        api_format="openai",
        api_key="k",
        assemble_decision_cache=lambda *a, **k: {},
        atomic_write_json=lambda *a, **k: None,
        base_url="http://localhost",
        effective_system_prompt="sys",
        effort="low",
        execute_brain_pending_cancels=lambda *a, **k: None,
        execute_llm_request=lambda **k: ("{}", "", {}, 1),
        json=json,
        model_name="m",
        os=os,
        packages={"BTC-USDT-SWAP": {"current_price": 70000.0}},
        policy_hash="h",
        policy_snapshot={},
        policy_summary="",
        policy_version="v",
        prompt="p",
        repair_json_object=lambda s: json.loads(s),
        runtime_context={"min_leverage": 1.0, "max_leverage": 5.0},
        safe_float=lambda v, d=0.0: float(v or d),
        telemetry=fake_telemetry,
        thinking_timeout=0.0,  # immediately exhausted
        time=fake_time,
        time_str="2026-12-08 00:00:00",
        urllib=urllib,
        strategy={
            "id": "s1",
            "mode": WB.ONLINE_STRATEGY_MODE,
            "schema_version": WB.ONLINE_STRATEGY_MODE,
            "prompt_snapshot": {"trading_system": "sys", "trading_user": "usr"},
        },
    )
    assert telemetry_errors
    assert "phase=" in telemetry_errors[0][1]
    assert "elapsed=" in telemetry_errors[0][1]

    # 2. PortfolioPlanV2 validator accepts 1x leverage when min_leverage=1.0
    from scripts.brain.portfolio_v2 import validate_and_normalize_portfolio_plan_v2

    plan = {
        "schema_version": "portfolio_v2",
        "regime": "trend",
        "macro_assessment": "ok",
        "decisions": {
            "BTC-USDT-SWAP": {
                "action": "BUY_LONG",
                "confidence": 60,
                "entry_price": 70000.0,
                "stop_loss": 68000.0,
                "take_profit": 74000.0,
                "leverage": 1.0,
                "margin_usdt": 100.0,
                "reasoning": "low tier 1x",
            }
        },
        "position_management": [],
        "pending_orders_management": [],
    }
    valid, errors = validate_and_normalize_portfolio_plan_v2(
        plan,
        packages={"BTC-USDT-SWAP": {"price": 70000.0, "atr": 1000.0}},
        min_leverage=1.0,
        max_leverage=5.0,
    )
    assert errors == []
    assert valid["decisions"]["BTC-USDT-SWAP"]["leverage"] == pytest.approx(1.0)


def test_order_submit_ambiguous_transport_chain_and_gate_fail_closed() -> None:
    http_502 = urllib.error.HTTPError("https://api.okx.com", 502, "Bad Gateway", {}, None)
    wrapped = RuntimeError("upstream request failed")
    wrapped.__cause__ = http_502
    assert order_submit._is_ambiguous_transport_error(wrapped) is True
    assert order_submit._is_ambiguous_transport_error(RuntimeError("RemoteDisconnected: closed")) is True
    assert order_submit._is_ambiguous_transport_error(ValueError("insufficient balance")) is False

    # _shared_venue_entry_gate must fail closed if get_adapter raises or returns None
    env_fn = lambda: types.SimpleNamespace(mode="demo", name="demo", identity="okx:demo:acc1")
    with mock.patch("astra_backend.exchanges.registry.get_adapter", side_effect=RuntimeError("boom")):
        ok, msg = order_submit._shared_venue_entry_gate(
            venue="okx",
            asset="BTC",
            action="BUY_LONG",
            margin_unclamped=100.0,
            leverage=2.0,
            confidence=75.0,
            current_environment=env_fn,
        )
        assert ok is False
        assert "fail-closed" in msg

    with mock.patch("astra_backend.exchanges.registry.get_adapter", return_value=None):
        ok2, msg2 = order_submit._shared_venue_entry_gate(
            venue="okx",
            asset="BTC",
            action="BUY_LONG",
            margin_unclamped=100.0,
            leverage=2.0,
            confidence=75.0,
            current_environment=env_fn,
        )
        assert ok2 is False
        assert "fail-closed" in msg2


def test_entry_execution_zero_equity_and_sizing_zero_margin() -> None:
    # Sizing: None -> inf (legacy contract), 0 or negative -> 0.0 (fail-closed)
    assert SZ.max_size_within_margin(None, 3.0, 100.0, 1.0, 0.01) == float("inf")
    assert SZ.max_size_within_margin(0.0, 3.0, 100.0, 1.0, 0.01) == 0.0
    assert SZ.max_size_within_margin(-10.0, 3.0, 100.0, 1.0, 0.01) == 0.0

    # Entry execution risk controls: usdt_available <= 0 must unconditionally reject
    ok, _, _, reason = entry_execution._apply_phase2b_entry_risk_controls(
        is_long=True,
        f={"instId": "BTC-USDT-SWAP", "name": "BTC", "price": 70000.0, "atr": 1000.0},
        ai_conf=75.0,
        limit_px=70000.0,
        sl_px=68000.0,
        actual_sz=1.0,
        ai_margin=50.0,
        ai_lever=2.0,
        ct_val=0.01,
        step_sz=0.01,
        min_sz=0.01,
        usdt_available=0.0,
        asset_margin_cap=200.0,
        all_factors=[],
        trackers={},
    )
    assert ok is False
    assert reason == "entry_risk_budget_unavailable"

    # Correlated risk calculation error must fail closed
    with mock.patch(
        "astra_backend.execution.portfolio_risk.portfolio_correlated_risk_r",
        side_effect=RuntimeError("corrupt"),
    ):
        ok2, _, _, reason2 = entry_execution._apply_phase2b_entry_risk_controls(
            is_long=True,
            f={"instId": "BTC-USDT-SWAP", "name": "BTC", "price": 70000.0, "atr": 1000.0},
            ai_conf=75.0,
            limit_px=70000.0,
            sl_px=68000.0,
            actual_sz=0.1,
            ai_margin=50.0,
            ai_lever=2.0,
            ct_val=0.01,
            step_sz=0.01,
            min_sz=0.01,
            usdt_available=1000.0,
            asset_margin_cap=200.0,
            all_factors=[
                {
                    "instId": "ETH-USDT-SWAP",
                    "price": 3000.0,
                    "ctVal": 0.1,
                    "position": {"pos": "1", "side": "long", "avgPx": "3000"},
                }
            ],
            trackers={"ETH-USDT-SWAP_long": {"trailingStopPx": 2900.0}},
        )
        assert ok2 is False
        assert "相关性" in reason2


def test_circuit_breaker_and_guard_fail_closed_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Zero open candle (OKX list format [ts, o, h, l, c]) must fail-closed without ZeroDivisionError
    tripped, msg_zero = CB.check_black_swan_sentinel(
        fetch_candles_fn=lambda inst, bar, limit: [
            ["1700000000000", "0", "100", "90", "95"],
            ["1700000900000", "100", "101", "99", "100"],
        ]
    )
    assert tripped is True
    assert "非正" in msg_zero

    # 2. Missing ledger file must STILL check open_positions MTM drawdown
    missing_ledger = tmp_path / "does_not_exist_ledger.json"
    monkeypatch.setattr(CB, "LEDGER_JSON_FILE", missing_ledger)
    monkeypatch.setattr(CB, "CIRCUIT_BREAKER_FILE", tmp_path / "cb_state.json")
    monkeypatch.setattr(CB, "NEWS_SENTIMENT_FILE", tmp_path / "missing_news.json")
    monkeypatch.setattr(RC, "DAILY_LOSS_EQUITY_RATIO", 0.05)
    monkeypatch.setattr(RC, "MAX_DAILY_LOSS_USDT", 50.0)
    tripped_dd, msg_dd = CB.is_mtm_circuit_breaker_active(
        usdt_available=1000.0,
        fetch_candles_fn=lambda inst, bar, limit: [],
        open_positions=[{"upl": -120.0}],
    )
    assert tripped_dd is True
    assert msg_dd != ""

    # 3. Missing ws health file -> ok; corrupt ws health JSON -> fail-closed
    monkeypatch.setattr(CB, "DATA_DIR", tmp_path)
    ok_ws, _ = CB.check_ws_stream_alerts()
    assert ok_ws is False

    corrupt_ws = tmp_path / "market_stream_health.json"
    corrupt_ws.write_text("{bad json", encoding="utf-8")
    tripped_ws, msg_ws = CB.check_ws_stream_alerts()
    assert tripped_ws is True
    assert "损坏" in msg_ws


def test_order_lifecycle_cancel_skips_partially_filled_and_confirmed_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr = RiskReservationManager(tmp_path / "res.db")
    mgr.reserve(("okx", "demo", "fp1"), "BTC-USDT-SWAP:BUY_LONG:ord-confirmed", 100.0, STATE_PENDING)
    mgr.confirm(("okx", "demo", "fp1"), "BTC-USDT-SWAP:BUY_LONG:ord-confirmed")
    mgr.reserve(("okx", "demo", "fp1"), "ETH-USDT-SWAP:BUY_LONG:ord-partial", 100.0, STATE_PENDING)

    cancelled = []
    old_c_time = "1000"  # very old -> expired
    pending = [
        {
            "instId": "BTC-USDT-SWAP",
            "ordId": "ord-confirmed",
            "clOrdId": "ord-confirmed",
            "side": "buy",
            "px": "70000",
            "cTime": old_c_time,
            "state": "live",
        },
        {
            "instId": "ETH-USDT-SWAP",
            "ordId": "ord-partial",
            "clOrdId": "ord-partial",
            "side": "buy",
            "px": "3000",
            "cTime": old_c_time,
            "state": "partially_filled",
        },
    ]
    rest = types.SimpleNamespace(
        pending_orders=lambda: list(pending),
        cancel_order=lambda inst, oid: cancelled.append((inst, oid)) or {"code": "0"},
    )
    fake_aft = types.SimpleNamespace(
        reservation_manager=lambda: mgr,
        current_environment=lambda: types.SimpleNamespace(mode="demo", name="demo"),
    )
    monkeypatch.setitem(sys.modules, "scripts.ai_factor_trader", fake_aft)
    order_lifecycle.cancel_expired_or_drifted_limit_orders(
        all_factors=[],
        okx_rest=rest,
        now_ms=int(time.time() * 1000),
        ttl_minutes=1.0,
        drift_atr=1.5,
        executed_actions=[],
    )

    # Both reservations must remain unreleased!
    unrel = {r["intent_id"]: r for r in mgr.list_unreleased("demo")}
    assert "BTC-USDT-SWAP:BUY_LONG:ord-confirmed" in unrel
    assert "ETH-USDT-SWAP:BUY_LONG:ord-partial" in unrel


def test_risk_reservation_recovery_is_environment_scoped(tmp_path: Path) -> None:
    mgr = RiskReservationManager(tmp_path / "res.db")
    mgr.reserve(("okx", "demo", "fp1"), "demo-orphan", 50.0, STATE_PENDING)
    mgr.reserve(("okx", "live", "fp1"), "live-active", 200.0, STATE_PENDING)

    mgr.recovery(set(), environment="demo")

    demo_rows = {r["intent_id"]: r for r in mgr.list_unreleased("demo")}
    live_rows = {r["intent_id"]: r for r in mgr.list_unreleased("live")}
    assert demo_rows["demo-orphan"]["state"] == "pending_cleanup"
    assert live_rows["live-active"]["state"] == STATE_PENDING


def test_legs_sync_rolls_back_partial_placement_and_rejects_oversized_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(legs, "legs_enabled", lambda simulated=False: True)

    # 1. Oversized live leg (130% of needed size) must NOT match
    matched = legs._match_live_legs(
        rows=[
            {"algoId": "a1", "posSide": "long", "reduceOnly": "true", "slTriggerPx": "90", "tpTriggerPx": "110", "sz": "6.5"},
            {"algoId": "a2", "posSide": "long", "reduceOnly": "true", "slTriggerPx": "90", "tpTriggerPx": "120", "sz": "6.5"},
        ],
        plan=[{"sz": 5.0, "tp": 110.0, "sl": 90.0}, {"sz": 5.0, "tp": 120.0, "sl": 90.0}],
        pos_side="long",
        size=10.0,
        min_sz=1.0,
    )
    assert matched is None

    # 2. Leg 1 succeeds, leg 2 fails -> leg 1 must be rolled back (cancelled)
    placed = []
    canceled = []

    def fake_place(inst, side, sz, **kw):
        placed.append((inst, sz, kw))
        if len(placed) == 1:
            return [{"algoId": "leg1-id"}]
        raise RuntimeError("leg2 failed")

    fake_rest = types.SimpleNamespace(
        pending_algo_orders=lambda inst: [],
        cancel_algo_orders=lambda ids, inst_id=None: canceled.extend(ids) or {"code": "0"},
        place_algo_oco=fake_place,
    )
    state = {"side": "long", "entryPx": 100.0, "trailingStopPx": 90.0, "tp1Price": 110.0, "takeProfitPx": 120.0}
    ok, _ = legs.sync_position_legs(
        "SOL-USDT-SWAP",
        "long",
        10.0,
        tp1_px=110.0,
        tp2_px=120.0,
        sl_px=90.0,
        ratio=0.5,
        min_sz=1.0,
        prec=2,
        okx_rest=fake_rest,
        state=state,
    )
    assert ok is False
    assert "leg1-id" in canceled


def test_scale_out_guards_losing_partial_close_and_wrong_side_sl() -> None:
    # 1. Manual partial reduction at a loss (cur_px < entry_px, high_watermark < tp1)
    # must NOT mark scaled_out=True or book phantom TP1 profit
    ledger_calls = []
    trackers = {
        "SOL-USDT-SWAP_long": {
            "side": "long",
            "entryPx": 100.0,
            "entry_sz": 10.0,
            "scale_out_tp": 110.0,
            "trailingStopPx": 95.0,
            "highWaterMark": 101.0,
            "scaled_out": False,
            "leg_algo_ids": {"tp1": "leg1", "tp2": "leg2"},
            "ctVal": 1.0,
        }
    }
    ok, _ = scale_out.execute_scale_out_if_eligible(
        {"instId": "SOL-USDT-SWAP", "name": "SOL", "price": 98.0, "atr": 2.0, "ctVal": 1.0, "minSz": 0.1, "market_data_valid": True},
        {"side": "long", "posSide": "long", "pos": "5.0", "avgPx": "100.0", "markPx": "98.0", "lever": "3"},
        trackers,
        "2026-12-08 00:00:00",
        [],
        okx_rest=types.SimpleNamespace(pending_algo_orders=lambda inst: [{"algoId": "leg2"}]),
        record_trade=lambda *a, **kw: ledger_calls.append(a),
        notify_trade_close=lambda *a, **kw: None,
        close_fee=lambda *a, **kw: 0.0,
        close_trade_payload=lambda *a, **kw: {},
        ensure_cloud_position_protection=lambda *a, **kw: True,
    )
    assert ok is False
    assert trackers["SOL-USDT-SWAP_long"]["scaled_out"] is False
    assert trackers["SOL-USDT-SWAP_long"]["entry_sz"] == pytest.approx(5.0)
    assert ledger_calls == []

    # 2. _finalize_scale_out_after_leg_fill must NOT move breakeven SL to wrong side of cur_px
    amend_calls = []
    tracker2 = {
        "side": "long",
        "entryPx": 100.0,
        "entry_sz": 10.0,
        "tp1Price": 110.0,
        "trailingStopPx": 95.0,
        "scaled_out": False,
    }
    rest2 = types.SimpleNamespace(
        pending_algo_orders=lambda inst: [{"algoId": "leg2", "posSide": "long", "slTriggerPx": "95", "tpTriggerPx": "120", "sz": "5"}],
        amend_algo_order=lambda *a, **kw: amend_calls.append((a, kw)) or {"code": "0"},
    )
    scale_out._finalize_scale_out_after_leg_fill(
        tracker2,
        curr_pos={"posSide": "long", "pos": "5.0", "avgPx": "100.0", "markPx": "99.0", "lever": "3"},
        inst_id="SOL-USDT-SWAP",
        name="SOL",
        is_long=True,
        pos_side="long",
        entry_px=100.0,
        cur_px=99.0,  # below entry_px -> breakeven_sl (~100.2) would be ABOVE cur_px for a long!
        pos_sz=5.0,
        entry_sz=10.0,
        ratio=0.5,
        px_prec=2,
        timestamp_full="2026-12-08 00:00:00",
        executed_actions=[],
        record_trade=lambda *a, **kw: None,
        notify_trade_close=lambda *a, **kw: None,
        close_fee=lambda *a, **kw: 0.0,
        close_trade_payload=lambda *a, **kw: {},
        TAKER_FEE_RATE=0.0005,
        ensure_cloud_position_protection=lambda *a, **kw: amend_calls.append(("protect", a, kw)) or True,
        okx_rest=rest2,
        ct_val=1.0,
    )
    assert amend_calls == []


def test_risk_gates_nan_leverage_and_lowercase_asset_exposure() -> None:
    lev, _ = RG.clamp_leverage(
        venue="okx",
        asset="BTC",
        decision={},
        leverage=float("nan"),
        min_leverage=1.0,
        max_leverage=5.0,
    )
    assert math.isfinite(lev) and lev == pytest.approx(1.0)

    rejected = RG.check_total_exposure(
        venue="okx",
        asset="btc",  # lowercase must still match uppercase base="BTC"
        action="BUY_LONG",
        margin=200.0,
        leverage=3.0,
        total_exposure_cap=500.0,
        all_positions=[{"base": "BTC", "side": "long", "notional": 100.0, "venue": "okx"}],
        positions_reader=lambda: [],
        fail_factory=lambda kind, msg, **kw: {"ok": False, "kind": kind, "msg": msg},
    )
    assert rejected is not None and rejected["ok"] is False


def test_adopt_existing_migrates_legacy_chandelier_tracker_and_classifies_failed_close(
    tmp_path: Path,
) -> None:
    """Upgrading from retired chandelier to managed must migrate adopted trackers and mark unconfirmed closes failed."""
    from scripts.trader import position_mgmt

    now_ts = int(time.time())
    pm_file = tmp_path / "ai_position_management.json"
    hist_file = tmp_path / "ai_brain_history.json"
    pm_file.write_text(
        json.dumps(
            {
                "timestamp": now_ts,
                "time_str": "2026-12-08 21:45:01",
                "cycle_id": "cyc-xrp-1",
                "strategy_version": "new-managed-v2",
                "strategy_exit_policy": "managed",
                "position_handoff": "adopt_existing",
                "instructions": [
                    {
                        "instId": "XRP-USDT-SWAP",
                        "action": "CLOSE_MARKET",
                        "confidence": 86,
                        "reason": "1H breakout invalidates short",
                    },
                    {
                        "instId": "BNB-USDT-SWAP",
                        "action": "HOLD",
                        "confidence": 70,
                        "reason": "Trend intact",
                    },
                    {
                        "instId": "ETH-USDT-SWAP",
                        "action": "CLOSE_MARKET",
                        "confidence": 90,
                        "reason": "Exchange timeout test",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    hist_file.write_text(
        json.dumps(
            [
                {
                    "time": "2026-12-08 21:45:01",
                    "cycle_id": "cyc-xrp-1",
                    "position_management": [
                        {"instId": "XRP-USDT-SWAP", "action": "CLOSE_MARKET", "confidence": 86},
                        {"instId": "BNB-USDT-SWAP", "action": "HOLD", "confidence": 70},
                        {"instId": "ETH-USDT-SWAP", "action": "CLOSE_MARKET", "confidence": 90},
                    ],
                }
            ]
        ),
        encoding="utf-8",
    )

    trackers = {
        "XRP-USDT-SWAP_short": {
            "side": "short",
            "entryPx": 0.7949,
            "initialStopPx": 0.8077,
            "trailingStopPx": 0.8077,
            "strategy_version": "old-chandelier-v1",
            "strategy_exit_policy": "chandelier",
            "dual_engine_setup": "S5_TREND_PULLBACK",
            "entryTs": now_ts - 7200,
        },
        "BNB-USDT-SWAP_short": {
            "side": "short",
            "entryPx": 450.0,
            "initialStopPx": 458.0,
            "trailingStopPx": 458.0,
            "strategy_version": "old-chandelier-v1",
            "strategy_exit_policy": "chandelier",
            "dual_engine_setup": "S5_TREND_PULLBACK",
            "entryTs": now_ts - 7200,
        },
        "ETH-USDT-SWAP_short": {
            "side": "short",
            "entryPx": 1447.9,
            "initialStopPx": 1479.6,
            "trailingStopPx": 1479.6,
            "strategy_version": "new-managed-v2",
            "strategy_exit_policy": "managed",
            "entryTs": now_ts - 7200,
        },
    }
    real_pos = {
        "XRP-USDT-SWAP": {"posSide": "short", "pos": "34", "avgPx": "0.7949", "markPx": "0.7960", "upl": "-0.37"},
        "BNB-USDT-SWAP": {"posSide": "short", "pos": "10", "avgPx": "450.0", "markPx": "445.0", "upl": "5.0"},
        "ETH-USDT-SWAP": {"posSide": "short", "pos": "11", "avgPx": "1447.9", "markPx": "1450.0", "upl": "-2.0"},
    }
    closed_symbols: list[str] = []

    def _fake_close(inst_id, pos_side, before_size, venue=None):
        closed_symbols.append(inst_id)
        if inst_id == "ETH-USDT-SWAP":
            return False, "close command failed: timeout"
        return True, "exchange position closed"

    executed_actions: list[str] = []
    position_mgmt.execute_ai_position_management(
        real_pos,
        trackers,
        "2026-12-08 21:45:05",
        executed_actions,
        ai_position_management_file=str(pm_file),
        ai_tightens_stop=lambda *a, **kw: True,
        close_position_confirmed=_fake_close,
        okx_rest=types.SimpleNamespace(),
        venue_registry=None,
        current_environment=lambda: types.SimpleNamespace(identity="okx:demo:acc1", mode="demo"),
    )

    # XRP was adopted out of retired chandelier mode and closed even at confidence=86 (<88)
    assert "XRP-USDT-SWAP" in closed_symbols
    assert "XRP-USDT-SWAP_short" not in trackers
    assert not any("4H吊灯追踪模式已启用" in msg for msg in executed_actions)

    # BNB (HOLD) was silently migrated out of chandelier without polluting executed_actions
    assert trackers["BNB-USDT-SWAP_short"]["strategy_version"] == "new-managed-v2"
    assert trackers["BNB-USDT-SWAP_short"]["strategy_exit_policy"] == "managed"
    assert trackers["BNB-USDT-SWAP_short"]["adopted_from_exit_policy"] == "chandelier"
    assert "dual_engine_setup" not in trackers["BNB-USDT-SWAP_short"]
    assert not any("BNB" in msg for msg in executed_actions)

    # ETH close failure MUST be recorded as failed (not misclassified as executed)
    pm_after = json.loads(pm_file.read_text(encoding="utf-8"))
    by_inst = {row["instId"]: row for row in pm_after["instructions"]}
    assert by_inst["XRP-USDT-SWAP"]["execution_status"] == "executed"
    assert by_inst["ETH-USDT-SWAP"]["execution_status"] == "failed"
    assert "未获交易所确认" in by_inst["ETH-USDT-SWAP"]["execution_reason"]

    hist_after = json.loads(hist_file.read_text(encoding="utf-8"))
    hist_by_inst = {row["instId"]: row for row in hist_after[0]["position_management"]}
    assert hist_by_inst["XRP-USDT-SWAP"]["execution_status"] == "executed"
    assert hist_by_inst["ETH-USDT-SWAP"]["execution_status"] == "failed"
    assert "timeout" in hist_by_inst["ETH-USDT-SWAP"]["execution_reason"]


def test_same_version_adopt_existing_heals_stale_chandelier_exit_policy_on_update_sl_and_hold(
    tmp_path: Path,
) -> None:
    """Even when tracker strategy_version already equals payload_sv, adopt_existing + managed must heal chandelier."""
    from scripts.trader import position_mgmt

    now_ts = int(time.time())
    pm_file = tmp_path / "ai_position_management.json"
    pm_file.write_text(
        json.dumps(
            {
                "timestamp": now_ts,
                "time_str": "2026-12-09 00:30:00",
                "cycle_id": "cyc-same-sv-1",
                "strategy_version": "same-managed-v2",
                "strategy_exit_policy": "managed",
                "position_handoff": "adopt_existing",
                "instructions": [
                    {
                        "instId": "DOGE-USDT-SWAP",
                        "action": "UPDATE_SL",
                        "suggested_sl_price": 0.0885,
                        "confidence": 82,
                        "reason": "MFE 1.74R lock profit above EMA21",
                    },
                    {
                        "instId": "BNB-USDT-SWAP",
                        "action": "HOLD",
                        "confidence": 70,
                        "reason": "Hold intact",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    trackers = {
        "DOGE-USDT-SWAP_short": {
            "side": "short",
            "entryPx": 0.0910,
            "initialStopPx": 0.0930,
            "trailingStopPx": 0.0930,
            "strategy_version": "same-managed-v2",
            "strategy_exit_policy": "chandelier",
            "dual_engine_setup": "S5_TREND_PULLBACK",
            "stage_desc": "4H吊灯追踪(3×ATR4H)",
            "entryTs": now_ts - 7200,
        },
        "BNB-USDT-SWAP_short": {
            "side": "short",
            "entryPx": 450.0,
            "initialStopPx": 458.0,
            "trailingStopPx": 458.0,
            "strategy_version": "same-managed-v2",
            "strategy_exit_policy": "chandelier",
            "dual_engine_setup": "S5_TREND_PULLBACK",
            "stage_desc": "4H吊灯追踪(3×ATR4H)",
            "entryTs": now_ts - 7200,
        },
    }
    real_pos = {
        "DOGE-USDT-SWAP": {"posSide": "short", "pos": "100", "avgPx": "0.0910", "markPx": "0.0875", "upl": "35.0"},
        "BNB-USDT-SWAP": {"posSide": "short", "pos": "10", "avgPx": "450.0", "markPx": "445.0", "upl": "5.0"},
    }
    amended: list[tuple[str, float]] = []
    fake_rest = types.SimpleNamespace(
        pending_algo_orders=lambda inst: [
            {"algoId": "doge-sl-1", "state": "live", "posSide": "short", "slTriggerPx": "0.0930", "sz": "100"}
        ],
        amend_algo_sl=lambda aid, new_sl, **kw: (amended.append((aid, float(new_sl))) or [{"algoId": aid}]),
    )
    executed_actions: list[str] = []
    position_mgmt.execute_ai_position_management(
        real_pos,
        trackers,
        "2026-12-09 00:30:05",
        executed_actions,
        ai_position_management_file=str(pm_file),
        ai_tightens_stop=lambda *a, **kw: True,
        close_position_confirmed=lambda *a, **kw: (True, "ok"),
        okx_rest=fake_rest,
        venue_registry=None,
        current_environment=lambda: types.SimpleNamespace(identity="okx:demo:acc1", mode="demo"),
    )

    assert amended == [("doge-sl-1", 0.0885)]
    assert not any("4H吊灯追踪模式已启用" in msg for msg in executed_actions)
    assert trackers["DOGE-USDT-SWAP_short"]["strategy_exit_policy"] == "managed"
    assert trackers["DOGE-USDT-SWAP_short"]["adopted_from_exit_policy"] == "chandelier"
    assert "dual_engine_setup" not in trackers["DOGE-USDT-SWAP_short"]
    assert trackers["DOGE-USDT-SWAP_short"]["trailingStopPx"] == pytest.approx(0.0885)
    assert trackers["BNB-USDT-SWAP_short"]["strategy_exit_policy"] == "managed"
    assert "dual_engine_setup" not in trackers["BNB-USDT-SWAP_short"]
    assert trackers["BNB-USDT-SWAP_short"]["stage_desc"] == "持有监控中"

    pm_after = json.loads(pm_file.read_text(encoding="utf-8"))
    assert pm_after["instructions"][0]["execution_status"] == "executed"
