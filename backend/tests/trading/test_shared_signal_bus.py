"""Tests for cross-venue Shared Signal Bus (publisher/subscriber), sentinel follow, and guards."""
from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path
from unittest import mock

import pytest

from astra_backend.brain.shared_signal import (
    SHARED_SIGNAL_SCHEMA_VERSION,
    adapt_shared_signal_for_subscriber,
    clear_publisher_inflight,
    current_slot_15m,
    get_shared_signal_config,
    inflight_marker_path,
    mark_publisher_inflight,
    publish_shared_signal,
    read_publisher_inflight,
    read_shared_signal,
    wait_and_load_shared_signal,
)


def _sample_publisher_cache() -> dict:
    return {
        "BTC-USDT-SWAP": {
            "instId": "BTC-USDT-SWAP",
            "name": "BTC",
            "macro_assessment": "多头结构占优，精选顺势回踩",
            "market_context": {"price": 70000.0},
            "thought_process": {
                "market_structure": "4H多头延续，1H回踩EMA20企稳",
                "factor_evidence": "CVD转正，OBI偏多",
                "volume_and_oi": "OI温和扩张",
            },
            "decision": {
                "action": "BUY_LONG",
                "confidence": 78.0,
                "playbook": "trend_continuation",
                "portfolio_rank": 1,
                "risk_weight_r": 0.8,
                "execution_style": "pullback_limit",
                "entry_price": 69800.0,
                "stop_loss_price": 68600.0,
                "take_profit_price": 72600.0,
                "breakout_level": 70100.0,
                "leverage": 4,
                "margin_usdt": 650.0,
                "cycle_id": "cyc_pub_001",
                "decision_intent_id": "intent_pub_001",
                "schema_version": "llm_portfolio_v2",
                "summary_reason": "4H顺势回踩有效支撑",
            },
        },
        "ETH-USDT-SWAP": {
            "instId": "ETH-USDT-SWAP",
            "name": "ETH",
            "macro_assessment": "多头结构占优，精选顺势回踩",
            "market_context": {"price": 2500.0},
            "decision": {
                "action": "WAIT",
                "confidence": 42.0,
                "entry_price": 0.0,
                "stop_loss_price": 0.0,
                "take_profit_price": 0.0,
                "margin_usdt": 0.0,
                "schema_version": "llm_portfolio_v2",
                "summary_reason": "区间震荡等待突破",
            },
        },
    }


def _sample_packages(venue_symbols: list[tuple[str, str, float, int]]) -> list[dict]:
    out = []
    for inst_id, name, price, prec in venue_symbols:
        out.append({
            "instId": inst_id,
            "name": name,
            "price": price,
            "precision": prec,
            "data_quality": "valid",
            "atr_1h": round(price * 0.015, prec),
            "market_regime": "TREND_UP",
            "max_leverage": 10,
        })
    return out


def test_publish_shared_signal_strips_account_fields_and_filters_closes(tmp_path: Path):
    signal_file = tmp_path / "latest_signal.json"
    pub_pkgs = _sample_packages([("BTC-USDT-SWAP", "BTC", 70000.0, 1), ("ETH-USDT-SWAP", "ETH", 2500.0, 2)])
    pos_mgmt = [
        {
            "instId": "SOL-USDT-SWAP",
            "action": "CLOSE_MARKET",
            "invalidation_triggered": True,
            "confidence": 82.0,
            "reason": "1H关键支撑跌破，多头逻辑失效",
        },
        {
            "instId": "XRP-USDT-SWAP",
            "action": "CLOSE_MARKET",
            "invalidation_triggered": False,
            "confidence": 65.0,
            "reason": "获利了结（非逻辑失效）",
        },
        {
            "instId": "ETH-USDT-SWAP",
            "action": "HOLD",
            "reason": "继续持有",
        },
    ]

    payload = publish_shared_signal(
        signal_file,
        standard_cache=_sample_publisher_cache(),
        packages=pub_pkgs,
        pos_mgmt_list=pos_mgmt,
        active_position_sides={"SOL-USDT-SWAP": "long", "XRP-USDT-SWAP": "short"},
        macro_summary="多头结构占优",
        policy_version="v10.0",
        policy_hash="abc123",
        time_str="2026-12-22T20:00:00+08:00",
        publisher_venue="okx",
        cycle_id="cyc_pub_001",
        now_s=1_700_000_000.0,
    )

    assert signal_file.exists()
    assert stat.S_IMODE(signal_file.stat().st_mode) == 0o644
    loaded = read_shared_signal(signal_file)
    assert loaded == payload
    assert loaded["schema_version"] == SHARED_SIGNAL_SCHEMA_VERSION
    assert set(loaded["decisions_by_base"].keys()) == {"BTC", "ETH"}

    btc = loaded["decisions_by_base"]["BTC"]
    assert btc["action"] == "BUY_LONG"
    assert btc["publisher_ref_price"] == 70000.0
    assert "margin_usdt" not in btc
    assert "cycle_id" not in btc
    assert "decision_intent_id" not in btc

    assert set(loaded["close_signals_by_base"].keys()) == {"SOL"}
    assert loaded["close_signals_by_base"]["SOL"]["pos_side"] == "long"
    assert loaded["close_signals_by_base"]["SOL"]["invalidation_triggered"] is True


def test_adapt_shared_signal_maps_symbols_rescales_prices_and_sizes_independently(tmp_path: Path):
    signal_file = tmp_path / "latest_signal.json"
    pub_pkgs = _sample_packages([("BTC-USDT-SWAP", "BTC", 70000.0, 1), ("ETH-USDT-SWAP", "ETH", 2500.0, 2)])
    payload = publish_shared_signal(
        signal_file,
        standard_cache=_sample_publisher_cache(),
        packages=pub_pkgs,
        pos_mgmt_list=[{
            "instId": "SOL-USDT-SWAP",
            "action": "CLOSE_MARKET",
            "invalidation_triggered": True,
            "confidence": 85.0,
            "reason": "结构破坏",
        }],
        active_position_sides={"SOL-USDT-SWAP": "long"},
        publisher_venue="okx",
        now_s=1_700_000_000.0,
    )

    # Gate subscriber: +0.3% price offset, $1200 available, holding SOL long + ETH short
    gate_pkgs = _sample_packages([
        ("BTC_USDT", "BTC", 70210.0, 1),
        ("ETH_USDT", "ETH", 2505.0, 2),
        ("SOL_USDT", "SOL", 140.0, 2),
    ])
    gate_dec, gate_pm, macro = adapt_shared_signal_for_subscriber(
        payload,
        packages=gate_pkgs,
        active_inst_ids={"SOL_USDT", "ETH_USDT"},
        active_position_sides={"SOL_USDT": "long", "ETH_USDT": "short"},
        usdt_available=1200.0,
        min_leverage=2,
        max_leverage=5,
        max_price_drift_pct=0.02,
        sync_closes=True,
    )
    assert macro == "宏观中性震荡" or isinstance(macro, str)
    btc_gate = gate_dec["BTC_USDT"]
    assert btc_gate["action"] == "BUY_LONG"
    scale = 70210.0 / 70000.0
    assert btc_gate["entry_price"] == round(69800.0 * scale, 1)
    assert btc_gate["stop_loss_price"] == round(68600.0 * scale, 1)
    assert btc_gate["take_profit_price"] == round(72600.0 * scale, 1)
    assert btc_gate["take_profit_price"] > btc_gate["entry_price"] > btc_gate["stop_loss_price"]
    assert 0 < btc_gate["margin_usdt"] <= 240.0  # capped at 20% of $1200

    # Binance subscriber: $4100 available -> proportionally larger independent margin
    bn_pkgs = _sample_packages([("BTCUSDT", "BTC", 69930.0, 1)])
    bn_dec, _, _ = adapt_shared_signal_for_subscriber(
        payload,
        packages=bn_pkgs,
        active_inst_ids=set(),
        active_position_sides={},
        usdt_available=4100.0,
        min_leverage=2,
        max_leverage=5,
    )
    assert bn_dec["BTCUSDT"]["action"] == "BUY_LONG"
    assert bn_dec["BTCUSDT"]["margin_usdt"] > btc_gate["margin_usdt"]

    # Position management sync: SOL long closed, ETH short held
    pm_by_inst = {item["instId"]: item for item in gate_pm}
    assert pm_by_inst["SOL_USDT"]["action"] == "CLOSE_MARKET"
    assert pm_by_inst["SOL_USDT"]["invalidation_triggered"] is True
    assert pm_by_inst["ETH_USDT"]["action"] == "HOLD"

    # Opposite side on SOL short must NOT be closed by a long invalidation signal
    _, opp_pm, _ = adapt_shared_signal_for_subscriber(
        payload,
        packages=gate_pkgs,
        active_inst_ids={"SOL_USDT"},
        active_position_sides={"SOL_USDT": "short"},
        usdt_available=1200.0,
        sync_closes=True,
    )
    assert opp_pm[0]["action"] == "HOLD"

    # sync_closes=False keeps even same-side SOL long as HOLD
    _, no_sync_pm, _ = adapt_shared_signal_for_subscriber(
        payload,
        packages=gate_pkgs,
        active_inst_ids={"SOL_USDT"},
        active_position_sides={"SOL_USDT": "long"},
        usdt_available=1200.0,
        sync_closes=False,
    )
    assert no_sync_pm[0]["action"] == "HOLD"


def test_adapt_shared_signal_blocks_excessive_price_drift(tmp_path: Path):
    signal_file = tmp_path / "latest_signal.json"
    pub_pkgs = _sample_packages([("BTC-USDT-SWAP", "BTC", 70000.0, 1)])
    payload = publish_shared_signal(
        signal_file,
        standard_cache=_sample_publisher_cache(),
        packages=pub_pkgs,
        publisher_venue="okx",
        now_s=1_700_000_000.0,
    )

    # 3.5% drift > 2% limit -> fail-closed WAIT
    drift_pkgs = _sample_packages([("BTC_USDT", "BTC", 72450.0, 1)])
    dec, _, _ = adapt_shared_signal_for_subscriber(
        payload,
        packages=drift_pkgs,
        active_inst_ids=set(),
        active_position_sides={},
        usdt_available=2000.0,
        max_price_drift_pct=0.02,
    )
    assert dec["BTC_USDT"]["action"] == "WAIT"
    assert dec["BTC_USDT"]["gate_blocked"] is True
    assert "跨所价差超限" in dec["BTC_USDT"]["gate_reason"]


def test_inflight_marker_and_bounded_wait(tmp_path: Path):
    signal_file = tmp_path / "latest_signal.json"
    now = 1_700_001_000.0
    slot = current_slot_15m(now)

    marker = mark_publisher_inflight(signal_file, slot_15m=slot, publisher_venue="okx", now_s=now)
    assert marker == inflight_marker_path(signal_file)
    assert read_publisher_inflight(signal_file)["slot_15m"] == slot
    clear_publisher_inflight(signal_file)
    assert read_publisher_inflight(signal_file) is None

    # Simulate publisher finishing on the 3rd poll tick
    clock = [now]

    def fake_time():
        return clock[0]

    def fake_sleep(dt: float):
        clock[0] += dt
        if clock[0] >= now + 2.0 and not signal_file.exists():
            publish_shared_signal(
                signal_file,
                standard_cache=_sample_publisher_cache(),
                packages=_sample_packages([("BTC-USDT-SWAP", "BTC", 70000.0, 1)]),
                publisher_venue="okx",
                now_s=clock[0],
            )

    loaded = wait_and_load_shared_signal(
        signal_file,
        current_slot=slot,
        wait_seconds=10,
        max_age_seconds=600,
        poll_interval=1.0,
        sleep_fn=fake_sleep,
        time_fn=fake_time,
    )
    assert loaded is not None
    assert loaded["slot_15m"] == slot

    # Stale signal + timeout -> None
    stale_file = tmp_path / "stale_signal.json"
    publish_shared_signal(
        stale_file,
        standard_cache=_sample_publisher_cache(),
        packages=_sample_packages([("BTC-USDT-SWAP", "BTC", 70000.0, 1)]),
        publisher_venue="okx",
        now_s=now - 1200.0,
    )
    clock2 = [now]
    res = wait_and_load_shared_signal(
        stale_file,
        current_slot=slot,
        wait_seconds=2,
        max_age_seconds=600,
        poll_interval=1.0,
        sleep_fn=lambda dt: clock2.__setitem__(0, clock2[0] + dt),
        time_fn=lambda: clock2[0],
    )
    assert res is None


def test_execute_batch_subscriber_zero_llm_and_persists_all_artifacts(tmp_path: Path, monkeypatch):
    import scripts.ai_brain_trader as abt

    signal_file = tmp_path / "shared" / "latest_signal.json"
    now = time.time()
    publish_shared_signal(
        signal_file,
        standard_cache=_sample_publisher_cache(),
        packages=_sample_packages([("BTC-USDT-SWAP", "BTC", 70000.0, 1), ("ETH-USDT-SWAP", "ETH", 2500.0, 2)]),
        publisher_venue="okx",
        now_s=now,
    )

    data_dir = tmp_path / "sub_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ASTRA_SHARED_SIGNAL_ROLE", "subscriber")
    monkeypatch.setenv("ASTRA_SHARED_SIGNAL_FILE", str(signal_file))
    monkeypatch.setenv("ASTRA_SHARED_SIGNAL_WAIT_SECONDS", "1")
    monkeypatch.setenv("ASTRA_SHARED_SIGNAL_FALLBACK", "skip")
    monkeypatch.setenv("ASTRA_TRACE_DB", str(data_dir / "astra_trace.db"))

    monkeypatch.setattr(abt, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(abt, "AI_DECISION_CACHE_FILE", str(data_dir / "ai_brain_decisions.json"))
    monkeypatch.setattr(abt, "AI_DECISION_HISTORY_FILE", str(data_dir / "ai_brain_history.json"))
    monkeypatch.setattr(abt, "AI_POSITION_MANAGEMENT_FILE", str(data_dir / "ai_position_management.json"))
    monkeypatch.setattr(abt, "AI_BRAIN_LOCK_FILE", str(data_dir / ".ai_brain_cycle.lock"))
    monkeypatch.setattr(abt, "TARGET_INSTRUMENTS", [
        {"instId": "BTC_USDT", "name": "BTC", "precision": 1},
        {"instId": "ETH_USDT", "name": "ETH", "precision": 2},
    ])

    sub_pkgs = _sample_packages([("BTC_USDT", "BTC", 70100.0, 1), ("ETH_USDT", "ETH", 2502.0, 2)])
    monkeypatch.setattr(abt, "update_factor_library_snapshot", lambda **kw: None)
    monkeypatch.setattr(abt, "_runner_collect_cycle_packages", lambda **kw: (sub_pkgs, ()))
    monkeypatch.setattr(abt, "_runner_populate_runtime_context", lambda ctx, **kw: ctx.update(venue="gate", environment="demo", account_key="demo:test"))

    # Prove zero LLM dispatch AND zero credential lookup in subscriber mode
    dispatch_spy = mock.MagicMock(side_effect=AssertionError("LLM dispatch must not run in subscriber mode"))
    creds_spy = mock.MagicMock(side_effect=AssertionError("Creds resolver must not run in subscriber skip mode"))
    monkeypatch.setattr(abt, "dispatch_llm_and_persist_decisions", dispatch_spy)
    monkeypatch.setattr(abt, "_runner_resolve_creds", creds_spy)

    result = abt.execute_batch_ai_brain_cycle("无持仓", active_positions_detail=[], usdt_available=1500.0)
    assert isinstance(result, dict)
    assert "BTC_USDT" in result
    assert result["BTC_USDT"]["decision"]["action"] == "BUY_LONG"
    assert result["BTC_USDT"]["decision"]["shared_signal"]["publisher_venue"] == "okx"
    assert result["BTC_USDT"]["decision"]["margin_usdt"] > 0
    assert dispatch_spy.call_count == 0
    assert creds_spy.call_count == 0

    assert (data_dir / "ai_brain_decisions.json").exists()
    assert (data_dir / "ai_brain_history.json").exists()
    assert (data_dir / "ai_position_management.json").exists()
    health = json.loads((data_dir / "ai_health.json").read_text(encoding="utf-8"))
    assert health["last_status"] == "ok"


def test_execute_batch_subscriber_timeout_skips_without_llm(tmp_path: Path, monkeypatch):
    import scripts.ai_brain_trader as abt

    data_dir = tmp_path / "sub_skip"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ASTRA_SHARED_SIGNAL_ROLE", "subscriber")
    monkeypatch.setenv("ASTRA_SHARED_SIGNAL_FILE", str(tmp_path / "missing_signal.json"))
    monkeypatch.setenv("ASTRA_SHARED_SIGNAL_WAIT_SECONDS", "0")
    monkeypatch.setenv("ASTRA_SHARED_SIGNAL_FALLBACK", "skip")

    monkeypatch.setattr(abt, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(abt, "AI_BRAIN_LOCK_FILE", str(data_dir / ".ai_brain_cycle.lock"))
    monkeypatch.setattr(abt, "update_factor_library_snapshot", lambda **kw: None)
    monkeypatch.setattr(abt, "_runner_collect_cycle_packages", lambda **kw: (_sample_packages([("BTC_USDT", "BTC", 70000.0, 1)]), ()))
    monkeypatch.setattr(abt, "_runner_populate_runtime_context", lambda ctx, **kw: None)

    dispatch_spy = mock.MagicMock(side_effect=AssertionError("LLM must not be called on skip fallback"))
    monkeypatch.setattr(abt, "dispatch_llm_and_persist_decisions", dispatch_spy)

    res = abt.execute_batch_ai_brain_cycle("无持仓", usdt_available=1000.0)
    assert res is None
    assert dispatch_spy.call_count == 0
    health = json.loads((data_dir / "ai_health.json").read_text(encoding="utf-8"))
    assert health["last_status"] == "failed"
    assert "共享信号超时" in str(health["last_error"])


def test_event_sentinel_subscriber_follows_new_signal_without_duplicates(tmp_path: Path, monkeypatch):
    import astra_backend.trading_settings as trading_settings
    import scripts.event_sentinel as es

    signal_file = tmp_path / "bus" / "latest_signal.json"
    state_file = tmp_path / "state" / "event_sentinel_state.json"
    lock_file = tmp_path / "state" / ".ai_factor_trader.lock"
    now = 1_700_005_000.0

    monkeypatch.setenv("ASTRA_SHARED_SIGNAL_ROLE", "subscriber")
    monkeypatch.setenv("ASTRA_SHARED_SIGNAL_FILE", str(signal_file))
    monkeypatch.setattr(trading_settings, "read", lambda _p: {})

    payload = publish_shared_signal(
        signal_file,
        standard_cache=_sample_publisher_cache(),
        packages=_sample_packages([("BTC-USDT-SWAP", "BTC", 70000.0, 1)]),
        publisher_venue="okx",
        now_s=now - 5.0,
    )
    sig_id = payload["signal_id"]

    woken_calls = []
    res1 = es.run_event_sentinel(
        state_path=state_file,
        trader_lock_path=lock_file,
        now_s=now,
        session_state_fn=lambda: {"mode": "full"},
        strategy={"wakeup_policy": {"enabled": True, "max_per_hour": 2}},
        spawn_trader_fn=lambda reason, env: woken_calls.append((reason, env.get("ASTRA_EVENT_WAKEUP_REASON"))),
    )
    assert res1["woken"] is True
    assert res1["reason"] == f"shared_signal:{sig_id}"
    assert len(woken_calls) == 1

    # Second run with same signal_id must not wake again
    res2 = es.run_event_sentinel(
        state_path=state_file,
        trader_lock_path=lock_file,
        now_s=now + 60.0,
        session_state_fn=lambda: {"mode": "full"},
        strategy={"wakeup_policy": {"enabled": True, "max_per_hour": 2}},
        spawn_trader_fn=lambda reason, env: woken_calls.append((reason, env.get("ASTRA_EVENT_WAKEUP_REASON"))),
    )
    assert res2["woken"] is False
    assert res2["skipped_reason"] == "shared_signal_already_seen"
    assert len(woken_calls) == 1

    # New signal already consumed in local ai_brain_decisions.json (scheduled run) must not double-wake
    payload2 = publish_shared_signal(
        signal_file,
        standard_cache=_sample_publisher_cache(),
        packages=_sample_packages([("BTC-USDT-SWAP", "BTC", 70000.0, 1)]),
        publisher_venue="okx",
        now_s=now + 120.0,
    )
    cache_file = state_file.parent / "ai_brain_decisions.json"
    cache_file.write_text(
        json.dumps({"BTC_USDT": {"decision": {"shared_signal": {"signal_id": payload2["signal_id"]}}}}),
        encoding="utf-8",
    )
    res3 = es.run_event_sentinel(
        state_path=state_file,
        trader_lock_path=lock_file,
        now_s=now + 130.0,
        session_state_fn=lambda: {"mode": "full"},
        strategy={"wakeup_policy": {"enabled": True, "max_per_hour": 2}},
        spawn_trader_fn=lambda reason, env: woken_calls.append((reason, env.get("ASTRA_EVENT_WAKEUP_REASON"))),
    )
    assert res3["woken"] is False
    assert res3["skipped_reason"] == "shared_signal_already_consumed"
    assert len(woken_calls) == 1


def test_stage5_reeval_and_self_improvement_disabled_guards(tmp_path: Path, monkeypatch):
    from scripts.brain.stage5_reeval import run_stage5_reversal_reeval
    import scripts.self_improvement_engine as sie

    watch_file = tmp_path / "reversal_watch.json"
    watch_file.write_text(json.dumps({"BTC_USDT": {"instId": "BTC_USDT", "ts": time.time(), "reeval_done": False}}), encoding="utf-8")

    monkeypatch.setenv("ASTRA_SHARED_SIGNAL_ROLE", "subscriber")
    monkeypatch.setenv("ASTRA_SHARED_SIGNAL_FILE", str(tmp_path / "bus.json"))
    llm_spy = mock.MagicMock(side_effect=AssertionError("Stage 5 must not call LLM in subscriber mode"))
    out = run_stage5_reversal_reeval(
        watched_items=[{"instId": "BTC_USDT"}],
        all_factors=_sample_packages([("BTC_USDT", "BTC", 70000.0, 1)]),
        watch_path=str(watch_file),
        llm_request_fn=llm_spy,
    )
    assert out == {}
    assert llm_spy.call_count == 0
    assert json.loads(watch_file.read_text(encoding="utf-8"))["BTC_USDT"]["reeval_done"] is True

    # Self-improvement disabled guard
    monkeypatch.setenv("ASTRA_SELF_IMPROVEMENT_DISABLED", "1")
    monkeypatch.setattr(sie, "EVOLUTION_LOCK_FILE", str(tmp_path / ".evo.lock"))
    monkeypatch.setattr(sie, "LOG_FILE", str(tmp_path / "evo.log"))
    evo_res = sie.run_self_evolution(force=False)
    assert evo_res["status"] == "skipped"
    assert evo_res["reason"] == "disabled_by_env"
    assert get_shared_signal_config()["role"] == "subscriber"


def test_shared_signal_cycle_helpers_publish_and_parse_expected_id(tmp_path: Path):
    from scripts.brain.shared_signal_cycle import (
        extract_expected_signal_id,
        publish_cycle_shared_signal,
    )

    assert extract_expected_signal_id("shared_signal:okx-100-abc;extra") == "okx-100-abc"
    assert extract_expected_signal_id("BTC-USDT-SWAP:regime_shift") == ""

    pm_file = tmp_path / "ai_position_management.json"
    pm_file.write_text(json.dumps({
        "cycle_id": "cyc_pub_999",
        "instructions": [{
            "instId": "BTC-USDT-SWAP",
            "action": "CLOSE_MARKET",
            "invalidation_triggered": True,
            "confidence": 88.0,
            "reason": "支撑跌破",
        }],
    }), encoding="utf-8")
    bus_file = tmp_path / "bus" / "latest_signal.json"
    pub = publish_cycle_shared_signal(
        signal_file=str(bus_file),
        standard_cache=_sample_publisher_cache(),
        packages=_sample_packages([("BTC-USDT-SWAP", "BTC", 70000.0, 1)]),
        active_position_sides={"BTC-USDT-SWAP": "long"},
        ai_position_management_file=str(pm_file),
        policy_version="v10",
        policy_hash="h1",
        time_str="2026-12-22T20:00:00+08:00",
        json_mod=json,
        os_mod=os,
    )
    assert pub is not None
    assert "cyc_pub_999" in pub["signal_id"]
    assert "BTC" in pub["close_signals_by_base"]

