"""Strategy lifecycle, replay isolation and prompt version regressions."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date
import json
from threading import Barrier, Event
from time import monotonic, sleep

import pytest
from pydantic import ValidationError

from astra_backend import strategy_workbench as workbench
from astra_backend.sandbox.data_warehouse import DEFAULT_DB_PATH, MarketReplayWarehouse
from astra_backend.strategy_replay import BAR_MS, FOUR_HOURS_MS, ReplayRequest, _ms, run_strategy_replay
from astra_backend.strategy_replay_jobs import ReplayBusy, get_replay_job, start_replay_job
from scripts.factors.strategy_rules import evaluate_rule_pool


def test_rolling_validation_skips_only_windows_with_internal_gaps_or_invalid_baselines():
    from astra_backend.replay.metrics import rolling_validation

    week = 7 * 24 * 4
    curve = [{"ts_ms": 0, "equity": "100"}] + [
        {"ts_ms": index * BAR_MS, "equity": "100"} for index in range(6 * week)
    ]
    first, second = rolling_validation(curve)
    curve[10]["ts_ms"] += BAR_MS
    assert rolling_validation(curve) == [second]
    curve[10]["ts_ms"] -= BAR_MS
    curve[-2]["ts_ms"] -= BAR_MS
    assert rolling_validation(curve) == [first]
    curve[-2]["ts_ms"] += BAR_MS
    curve[0]["equity"] = "NaN"
    assert rolling_validation(curve) == [second]


def test_replay_payoff_ratio_uses_average_win_and_loss_and_ignores_flat_exits():
    from astra_backend.replay.metrics import payoff_ratio

    rows = [{"net_pnl": value} for value in ("0.1", "0.3", "0", "-0.05")]
    assert payoff_ratio(rows) == "4.0000"
    assert payoff_ratio(rows[:-1]) is None
    assert payoff_ratio(rows[-1:]) is None
    assert payoff_ratio([]) is None


def test_rules_reject_unknown_indicators_and_both_sides_conflicting():
    with pytest.raises(ValidationError):
        workbench.Rules.model_validate({"long": [{"feature": "model_text", "op": ">", "value": 1}]})
    rules = workbench.Rules.model_validate({
        "long": [{"feature": "ema21_4h", "op": ">", "value": "ema55_4h"}],
        "short": [{"feature": "ret_14d_pct", "op": ">", "value": 10}],
    }).model_dump()
    packages = [{"instId": "BTC-USDT-SWAP", "price": 105, "features_4h": {
        "ema21_4h": 100, "ema55_4h": 95, "atr_4h": 2, "ret_14d_pct": 11,
    }}]
    signals, candidates, _ = evaluate_rule_pool(packages, rules, min_net_rr=1.6, max_gross_rr=10)
    assert not candidates
    assert signals["BTC-USDT-SWAP"]["action"] == "WAIT"


def test_activation_is_account_scoped_and_compare_and_swap(monkeypatch, tmp_path):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(workbench, "resolve_strategy_model", lambda _: {})
    a = workbench.save_version(workbench.OnlineStrategyDraft(name="V2").model_dump(exclude_none=True))
    b = workbench.save_version(workbench.OnlineStrategyDraft(name="Hourly V2", cadence_minutes=60).model_dump(exclude_none=True))
    assert workbench.active_strategy("okx:demo:A") is None
    workbench.activate("okx:demo:A", a["id"], expected=None)
    workbench.activate("okx:demo:A", b["id"], expected=a["id"])
    assert workbench.list_versions("okx:demo:A")["previous_version"] == a["id"]
    assert workbench.active_strategy("okx:live:A") is None
    with pytest.raises(workbench.StrategyChanged):
        workbench.activate("okx:demo:A", None, expected=a["id"])
    workbench.activate("okx:demo:A", a["id"], expected=b["id"])
    assert workbench.active_strategy("okx:demo:A") == a


def test_concurrent_publish_and_rollback_only_commit_once(monkeypatch, tmp_path):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(workbench, "resolve_strategy_model", lambda _: {})
    account = "okx:demo:race"
    previous, current, candidate = [
        workbench.save_version({"name": name, "mode": "llm_portfolio_v2"})["id"]
        for name in ("previous", "current", "candidate")
    ]
    workbench.activate(account, previous, expected=None)
    workbench.activate(account, current, expected=previous)
    ready = Barrier(2, timeout=5)

    def change(operation, target):
        ready.wait()
        try:
            return operation(account, target, expected=current)["to_version"]
        except workbench.StrategyChanged:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        publish = pool.submit(change, workbench.activate, candidate)
        rollback = pool.submit(change, workbench.rollback_to_version, previous)
        results = [publish.result(), rollback.result()]

    state = workbench.list_versions(account)
    assert results.count(None) == 1
    assert state["active_version"] in (previous, candidate)
    assert state["active_version"] in results
    assert state["previous_version"] == current
    assert len(state["activation_history"]) == 3


def test_workbench_api_rejects_legacy_and_stale_account_and_preserves_the_draft(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from astra_backend.routers.strategy import workbench as api

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(api, "require_admin_header", lambda **_: None)
    monkeypatch.setattr(api, "require_superadmin", lambda _: {"username": "test"})
    monkeypatch.setattr(api, "audit_record", lambda *_: None)
    monkeypatch.setattr(api, "account_key", lambda: "okx:demo:test")
    monkeypatch.setattr(workbench, "account_key", api.account_key)
    monkeypatch.setattr(workbench, "resolve_strategy_model", lambda _: {})
    monkeypatch.setattr(api, "freeze_draft", lambda draft: draft.model_dump(exclude_none=True))
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)
    path = "/api/v1/admin/strategy-workbench"
    for mode in ("quant", "hybrid", "llm"):
        assert client.post(f"{path}/versions", json={"name": "Retired", "mode": mode}).status_code == 422
    legacy = workbench.save_version({"name": "Historical", "mode": "llm"})
    denied = {"version_id": legacy["id"], "expected_version": None, "account_scope": "okx:demo:test"}
    denied["review_id"] = client.get(f"{path}/review", params={"candidate": legacy["id"]}).json()["review_id"]
    assert client.post(f"{path}/activation", json=denied).status_code == 400
    created = client.post(f"{path}/versions", json={"name": "Portfolio"})
    assert created.status_code == 201
    version = created.json()
    assert client.get(path).json()["active_version"] is None
    body = {"version_id": version["id"], "expected_version": None}
    assert client.post(f"{path}/activation", json={**body, "account_scope": "okx:demo:test"}).status_code == 422
    body["review_id"] = client.get(f"{path}/review", params={"candidate": version["id"]}).json()["review_id"]
    assert client.post(f"{path}/activation", json={**body, "account_scope": "okx:live:test"}).status_code == 409
    assert client.post(f"{path}/activation", json={**body, "account_scope": "okx:demo:test"}).status_code == 200
    assert client.get(path).json()["active_version"] == version["id"]
    assert client.post(f"{path}/rollback", json={
        "target_version_id": legacy["id"], "expected_version": version["id"], "account_scope": "okx:demo:test",
    }).status_code == 400
    other = workbench.save_version(workbench.OnlineStrategyDraft(name="Other").model_dump(exclude_none=True))
    workbench.activate("okx:live:test", other["id"], expected=None)
    workbench.activate("okx:live:test", version["id"], expected=other["id"])
    rollback = {"target_version_id": other["id"], "account_scope": "okx:demo:test"}
    assert client.post(f"{path}/rollback", json={**rollback, "expected_version": None}).status_code == 409
    assert client.post(f"{path}/rollback", json={**rollback, "expected_version": version["id"]}).status_code == 400
    assert client.get(path).json()["active_version"] == version["id"]


def test_migration_preserves_version_data_and_excludes_legacy_rollback(monkeypatch, tmp_path):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(workbench, "resolve_strategy_model", lambda _: {})
    account = "okx:demo:test"
    old = workbench.save_version({
        "name": "Existing", "mode": "llm", "cadence_minutes": 30, "exit_policy": "chandelier",
        "model_binding": {"model": "m", "provider_id": "p"}, "prompt_snapshot": {"id": "base"},
        "prompt_override": "keep thesis", "position_handoff": "adopt_existing",
        "risk_overrides": {"ASTRA_MIN_RISK_REWARD": 2.0},
    })
    state = workbench._read(workbench._path())
    state["active"][account] = old["id"]
    workbench._atomic_write_json(workbench._path(), state)
    with pytest.raises(ValueError, match="Only AI strategy versions"):
        workbench.online_strategy(account)
    with pytest.raises(workbench.StrategyChanged):
        workbench.migrate_active_llm_strategy(account, expected="stale", actor="ops")

    migrated = workbench.migrate_active_llm_strategy(account, expected=old["id"], actor="ops")
    assert migrated["mode"] == migrated["schema_version"] == "llm_portfolio_v2"
    assert migrated["parent_version_id"] == old["id"]
    for key in ("cadence_minutes", "exit_policy", "model_binding", "prompt_snapshot", "prompt_override", "risk_overrides"):
        assert migrated[key] == old[key]
    assert migrated["position_handoff"] == "isolate_legacy"
    assert workbench.get_version(old["id"]) == old
    assert workbench.online_strategy(account) == migrated
    assert workbench.list_versions(account)["rollback_version_ids"] == []
    assert workbench.migrate_active_llm_strategy(account, expected=migrated["id"], actor="ops") == migrated
    assert len(workbench.list_versions(account)["activation_history"]) == 1


def test_llm_prompt_version_freezes_model_and_prompt(monkeypatch):
    from astra_backend import llm_manager
    from scripts import ai_brain_trader, prompt_library

    profile = {"id": "candidate", "trading_system": "original"}
    monkeypatch.setattr(prompt_library, "active_profile", lambda: dict(profile))
    monkeypatch.setattr(ai_brain_trader, "read_prompt_override", lambda: "operator instruction")
    monkeypatch.setattr(llm_manager, "get_active_llm_runtime", lambda: {
        "model": "example-model", "api_key": "test-secret", "provider_id": "provider",
        "base_url": "https://example.invalid", "reasoning_effort": "low", "api_format": "openai_chat",
    })
    spec = workbench.freeze_draft(workbench.StrategyDraft(name="Candidate", mode="llm", prompt_instruction="wait if unclear"))
    profile["trading_system"] = "edited"
    assert spec["cadence_minutes"] == 60
    assert spec["mode"] == "llm_portfolio_v2"
    assert spec["prompt_snapshot"]["trading_system"] == "original"
    assert spec["prompt_override"] == "operator instruction\n\nwait if unclear"
    assert workbench.resolve_strategy_model(spec)["model"] == "example-model"
    assert "test-secret" not in json.dumps(spec)


def test_market_manifest_is_stable_and_detects_changes_per_symbol():
    from astra_backend.replay.report import _market_manifest

    bars = {symbol: [[i * BAR_MS, "100"] for i in range(1025)] for symbol in ("BTC", "ETH")}
    higher = {symbol: ([0], [[-FOUR_HOURS_MS, "98"]]) for symbol in bars}
    funding = {"BTC": [{"ts_ms": 0, "funding_rate": "0.001"}]}
    data = bars, higher, None, funding
    original = _market_manifest(data, {}, {})
    funding["BTC"][0] = {"funding_rate": "0.001", "ts_ms": 0}
    assert _market_manifest(data, {}, {}) == original
    assert original["ETH"]["counts"]["mark"] == 0
    bars["BTC"][-1][1] = "101"
    changed = _market_manifest(data, {}, {})
    assert changed["BTC"]["sha256"] != original["BTC"]["sha256"]
    assert changed["ETH"] == original["ETH"]
    higher["ETH"][1][0][1] = "97"
    assert _market_manifest(data, {}, {})["ETH"]["sha256"] != original["ETH"]["sha256"]


def test_market_study_restricts_forward_labels_to_observed_bars():
    from astra_backend.replay.metrics import market_study

    history = [[i * FOUR_HOURS_MS, 1, 1, 1, 100 + i % 13] for i in range(118)]
    result = market_study(history, 100 * FOUR_HOURS_MS)
    assert result["samples"] == 12
    assert set(result["momentum_rank_ic"]) == {"4", "12", "24"}
    assert result["transitions"][0]["at_ms"] == 101 * FOUR_HOURS_MS
    flat = [[i * FOUR_HOURS_MS, 1, 1, 1, 100] for i in range(118)]
    assert market_study(flat, 100 * FOUR_HOURS_MS)["momentum_rank_ic"] == {}


def test_market_study_keeps_past_states_and_rejects_broken_history():
    from astra_backend.replay.metrics import market_study

    start = 100 * FOUR_HOURS_MS
    history = [[i * FOUR_HOURS_MS, 1, 1, 1, 100 + i] for i in range(110)]
    before = market_study(history[:-1], start)
    assert before["samples"] == 3
    assert before["momentum_rank_ic"] == {"4": 1, "12": 1, "24": 1}
    history[-1][4] = 5
    after = market_study(history, start)
    assert [row for row in after["transitions"] if row["at_ms"] <= history[-1][0]] == before["transitions"]
    assert market_study(history[:101] + history[102:], start) == {}
    history[-1][4] = "missing"
    assert market_study(history, start) == {}


def test_rolling_validation_uses_full_curve_and_never_looks_ahead():
    from astra_backend.replay.metrics import rolling_validation

    week = 7 * 24 * 4
    curve = [{"ts_ms": 0, "equity": "100"}] + [
        {"ts_ms": index * BAR_MS, "equity": "110" if index < 4 * week else "99"}
        for index in range(6 * week)
    ]
    assert not rolling_validation(curve[:5 * week])
    first, second = rolling_validation(curve)
    assert first == {"test_start": "1970-01-29", "train_pct": "10.0000", "test_pct": "-10.0000"}
    assert second["test_start"] == "1970-02-05"
    curve[-1]["equity"] = "120"
    assert rolling_validation(curve)[0] == first
    assert rolling_validation(curve)[1]["train_pct"] == second["train_pct"]


def test_replay_prices_only_include_closed_signal_bars(monkeypatch, tmp_path):
    from astra_backend import llm_manager
    from scripts import instrument_pool

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    symbol = "BTC-USDT-SWAP"
    monkeypatch.setattr(instrument_pool, "load_instruments", lambda: [{"instId": symbol}])
    rt = {"model": "deepseek-chat", "api_key": "k", "provider_id": "p", "base_url": "https://x.invalid", "api_format": "openai_chat"}
    monkeypatch.setattr(llm_manager, "get_active_llm_runtime", lambda: dict(rt))
    start, end = _ms(date(2026, 6, 1)), _ms(date(2026, 6, 2))
    version = workbench.save_version(workbench.freeze_draft(workbench.OnlineStrategyDraft(
        name="Pure AI Closed Bar", cadence_minutes=240,
    )))
    warehouse = MarketReplayWarehouse(tmp_path / DEFAULT_DB_PATH.name)
    higher = [[ts, 100, 101, 99, 100, 20] for ts in range(start - 100 * FOUR_HOURS_MS, end, FOUR_HOURS_MS)]
    higher[-2] = [end - 2 * FOUR_HOURS_MS, 100, 112, 99, 111, 20]
    higher[-1] = [end - FOUR_HOURS_MS, 111, 130, 111, 130, 20]
    fast = []
    for ts in range(start, end, BAR_MS):
        price = 100 if ts < end - FOUR_HOURS_MS - BAR_MS else 111 + (ts - (end - FOUR_HOURS_MS - BAR_MS)) / BAR_MS * 2
        fast.append([ts, price, price + 0.3, price - 0.3, price, 1])
    warehouse.ingest_candles("okx", symbol, "4h", higher)
    warehouse.ingest_candles("okx", symbol, "15m", fast)
    request = ReplayRequest(version_ids=[version["id"]], start="2026-06-01", end="2026-06-02")
    risk = {"min_rr": 1.6, "max_rr": 10, "max_positions": 3, "max_direction": 2,
            "margin_ratio": 0.2, "leverage": 3, "risk_usdt": 0}

    def _ai_breakout(messages, **_kw):
        body = json.loads(messages[1]["content"])
        insts = (body.get("canonical_snapshot") or {}).get("instruments") or []
        px = float((insts[0] if insts else {}).get("price") or 0)
        if px >= 111:
            return {
                "macro_assessment": "breakout",
                "decisions": {
                    symbol: {
                        "action": "BUY_LONG",
                        "execution_style": "market_ioc",
                        "entry_price": px,
                        "stop_loss_price": px - 5.0,
                        "take_profit_price": px + 10.0,
                        "confidence": 85,
                        "leverage": 3,
                    }
                },
            }, {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}
        return {"macro_assessment": "wait", "decisions": {symbol: {"action": "WAIT"}}}, {
            "prompt_tokens": 100, "completion_tokens": 30, "total_tokens": 130,
        }

    report = run_strategy_replay(request, venue="okx", risk=risk, progress=lambda _: None, llm_call_fn=_ai_breakout)
    manifest = report["market_manifest"][symbol]
    assert manifest["counts"]["15m"] == 96
    assert manifest["counts"]["4h"] == 106
    assert len(manifest["sha256"]) == 64
    arm = report["arms"][0]
    assert arm["metrics"]["payoff_ratio"] is None
    assert arm["metrics"]["total_trades"] == 1
    trade = arm["metrics"]["trades"][0]
    assert trade["entry_price"] == pytest.approx(111 * 1.0002)
    assert trade["exit_reason"] == "TAKE_PROFIT"
    assert arm["metrics"]["fees_usdt"] > 0

    from astra_backend import strategy_replay_jobs as jobs
    from astra_backend.strategy_review import strategy_review

    account = "okx:demo:review"
    job_id = "d" * 32
    jobs._dir().mkdir(parents=True, exist_ok=True)
    (jobs._dir() / f"{job_id}.json").write_text(json.dumps({
        "id": job_id, "account_scope": account, "status": "completed",
        "request": request.model_dump(mode="json"), "report": report,
    }))
    review = strategy_review(account, version["id"], job_id)
    assert review["gaps"] == ["windows", "shadow"]
    assert review["replay"]["fingerprints"][symbol] == manifest["sha256"]
    summary = review["replay"]["arms"][0]
    for key in ("fees_usdt", "total_trades", "total_return_pct", "max_drawdown_pct"):
        assert summary[key] == arm["metrics"][key]
    assert summary["estimated_cost_usd"] == arm["token_usage"]["estimated_cost_usd"]


def test_trend_guard_replay_rejects_shock_breakouts(monkeypatch, tmp_path):
    from astra_backend import llm_manager
    from scripts import instrument_pool

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    symbol = "BTC-USDT-SWAP"
    start, end = _ms(date(2025, 10, 10)), _ms(date(2025, 10, 11))
    warehouse = MarketReplayWarehouse(tmp_path / DEFAULT_DB_PATH.name)
    monkeypatch.setattr(instrument_pool, "load_instruments", lambda: [{"instId": symbol}])
    rt = {"model": "deepseek-chat", "api_key": "k", "provider_id": "p", "base_url": "https://x.invalid", "api_format": "openai_chat"}
    monkeypatch.setattr(llm_manager, "get_active_llm_runtime", lambda: dict(rt))
    ver = workbench.save_version(workbench.freeze_draft(workbench.OnlineStrategyDraft(name="Geometry Guard", cadence_minutes=240)))
    request = ReplayRequest(version_ids=[ver["id"]], start="2025-10-10", end="2025-10-11")

    higher = [[ts, 100, 101, 99, 100, 20] for ts in range(start - 100 * FOUR_HOURS_MS, end, FOUR_HOURS_MS)]
    fast = [[ts, 100, 101, 99, 100, 1] for ts in range(start, end, BAR_MS)]
    warehouse.ingest_candles("okx", symbol, "4h", higher)
    warehouse.ingest_candles("okx", symbol, "15m", fast)
    risk = {"min_rr": 1.6, "max_rr": 10, "max_positions": 3, "max_direction": 2,
            "margin_ratio": 0.2, "leverage": 3, "risk_usdt": 0}
    # Pure-AI geometry guard rejects inverted stop_loss > entry for BUY_LONG without aborting the cycle
    arm = run_strategy_replay(
        request, venue="okx", risk=risk, progress=lambda _: None,
        llm_call_fn=lambda **_kw: (
            {"macro_assessment": "bad_geom", "decisions": {symbol: {
                "action": "BUY_LONG", "execution_style": "market_ioc",
                "entry_price": 100.0, "stop_loss_price": 105.0, "take_profit_price": 112.0, "confidence": 85,
            }}},
            {"prompt_tokens": 50, "completion_tokens": 30, "total_tokens": 80},
        ),
    )["arms"][0]
    assert arm["metrics"]["total_trades"] == 0


def test_diversified_entries_share_the_budget_and_locked_profit_releases_risk(monkeypatch):
    from astra_backend.risk_config import suite_values
    from scripts.trader import entry_execution as entry

    preset = suite_values("diversified")
    monkeypatch.setenv("ASTRA_MAX_INITIAL_ENTRY_RISK_R", str(preset["ASTRA_MAX_INITIAL_ENTRY_RISK_R"]))
    monkeypatch.setenv("ASTRA_MAX_CORRELATED_RISK_R", str(preset["ASTRA_MAX_CORRELATED_RISK_R"]))
    monkeypatch.setattr(entry, "MAX_PORTFOLIO_OPEN_RISK_R", 3)
    monkeypatch.setattr(entry, "RISK_PER_TRADE_EQUITY_RATIO", 0.02)
    monkeypatch.setattr(entry, "MAX_RISK_PER_TRADE_USDT", 0)
    monkeypatch.setattr(entry, "_CYCLE_BUDGET", {})
    monkeypatch.setattr(entry, "ENTRY_OUTCOMES", {})
    monkeypatch.setattr(entry, "resolve_account_equity_usdt", lambda *_args, **_kwargs: 5000)
    entry._reset_cycle_budget()

    # Large locked-in gains previously exhausted the risk budget through abs(entry - stop).
    factors = [
        {"instId": "BTC-USDT-SWAP", "ctVal": 1, "position": {"pos": 50, "side": "long", "avgPx": 100}},
        {"instId": "ETH-USDT-SWAP", "ctVal": 1, "position": {"pos": 50, "side": "short", "avgPx": 100}},
    ]
    trackers = {"BTC-USDT-SWAP_long": {"trailingStopPx": 120}, "ETH-USDT-SWAP_short": {"trailingStopPx": 80}}

    def check(inst_id):
        return entry._apply_phase2b_entry_risk_controls(
            is_long=True, f={"instId": inst_id, "trend_4h_bullish": True}, ai_conf=90,
            limit_px=100, sl_px=98, actual_sz=50, ai_margin=600, ai_lever=5,
            ct_val=1, step_sz=0.1, min_sz=0.1, usdt_available=5000, asset_margin_cap=1000,
            all_factors=factors, trackers=trackers,
        )

    for index in range(preset["ASTRA_MAX_SAME_DIRECTION_POSITIONS"]):
        inst_id = f"COIN{index}-USDT-SWAP"
        ok, size, _, reason = check(inst_id)
        assert ok, reason
        assert size == pytest.approx(25)
        entry._record_submission(inst_id, True, index, {})

    assert entry._CYCLE_BUDGET["open_risk_r"] == pytest.approx(3)
    assert not check("NEXT-USDT-SWAP")[0]
    entry._reset_cycle_budget({"PREVIOUS-ORDER-USDT-SWAP"})
    assert check("NEXT-USDT-SWAP")[0]
    entry._record_submission("UNKNOWN-SIZE-ORDER-USDT-SWAP", True, "order-7", {})
    assert entry._CYCLE_BUDGET["pending_inst_ids"] == {
        "PREVIOUS-ORDER-USDT-SWAP", "UNKNOWN-SIZE-ORDER-USDT-SWAP",
    }


def test_replay_diversified_fits_six_same_side_entries_in_three_r(monkeypatch, tmp_path):
    from astra_backend import strategy_replay

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    version = {"id": "test", "name": "Portfolio breadth", "mode": "llm_portfolio_v2", "cadence_minutes": 240,
               "exit_policy": "managed"}
    monkeypatch.setattr(strategy_replay, "get_version", lambda _: version)
    start = _ms(date(2026, 6, 1))
    symbols = [f"COIN{i}-USDT-SWAP" for i in range(8)]
    fast = [
        [start + i * BAR_MS, 100, 101 if i < 16 else 105, 99, 100, 20]
        for i in range(32)
    ]
    minutes = {symbol: fast for symbol in symbols}
    four_hours = {symbol: ([], []) for symbol in symbols}
    monkeypatch.setattr(strategy_replay, "_series", lambda *_: (minutes, four_hours, None, {}))

    def _ai_all_long(**_kw):
        return {
            "macro_assessment": "broad rally",
            "decisions": {
                sym: {
                    "action": "BUY_LONG",
                    "execution_style": "market_ioc",
                    "confidence": 90,
                    "entry_price": 100.0,
                    "stop_loss_price": 98.0,
                    "take_profit_price": 104.0,
                    "risk_weight_r": 1.0,
                    "leverage": 5,
                }
                for sym in symbols
            },
        }, {"prompt_tokens": 100, "completion_tokens": 80, "total_tokens": 180}

    request = ReplayRequest(version_ids=["test"], start="2026-06-01", end="2026-06-02",
                            initial_equity=5000, risk_ratio=0.02, cache_policy="bypass_read")
    risk = {"min_rr": 1.6, "max_rr": 2.8, "max_positions": 0, "margin_ratio": 0.2,
            "leverage": 5, "risk_usdt": 0, "max_portfolio_open_r": 3, "max_correlated_r": 6}
    for same_side, entry_r, expected in [(4, 1, 3), (6, 0.5, 6)]:
        report = run_strategy_replay(request, venue="okx", progress=lambda _: None,
                                     llm_call_fn=_ai_all_long,
                                     risk={**risk, "max_direction": same_side, "max_initial_entry_r": entry_r})
        assert report["arms"][0]["metrics"]["total_trades"] == expected


def test_persistent_replay_job_does_not_duplicate_a_running_worker(monkeypatch, tmp_path):
    from astra_backend import llm_manager, strategy_replay_jobs

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    rt = {"model": "deepseek-chat", "api_key": "k", "provider_id": "p", "base_url": "https://x.invalid", "api_format": "openai_chat"}
    monkeypatch.setattr(llm_manager, "get_active_llm_runtime", lambda: dict(rt))
    ready, finish = Event(), Event()

    def worker(_request, **kwargs):
        kwargs["progress"](24)
        ready.set()
        assert finish.wait(5)
        return {"arms": []}

    monkeypatch.setattr(strategy_replay_jobs, "run_strategy_replay", worker)
    version = workbench.save_version(workbench.freeze_draft(workbench.OnlineStrategyDraft(name="AI Replay Job")))
    request = ReplayRequest(version_ids=[version["id"]], start="2026-06-01", end="2026-06-02")
    job = start_replay_job(request)
    try:
        assert ready.wait(5)
        assert get_replay_job(job["id"])["steps"] == 24
        with pytest.raises(ReplayBusy):
            start_replay_job(request)
    finally:
        finish.set()
    deadline = monotonic() + 5
    while monotonic() < deadline and get_replay_job(job["id"])["status"] == "running":
        sleep(0.01)
    assert get_replay_job(job["id"])["report"] == {"arms": []}
    assert job["account_scope"] == workbench.account_key()
    assert strategy_replay_jobs.list_replay_jobs(limit=1)[0]["id"] == job["id"]
    monkeypatch.setattr(workbench, "account_key", lambda: "other:demo:test")
    assert strategy_replay_jobs.list_replay_jobs() == []
    with pytest.raises(ValueError, match="not found"):
        get_replay_job(job["id"])


def test_unscoped_replay_remains_unmodified_and_cannot_be_claimed(monkeypatch, tmp_path):
    from astra_backend import strategy_replay_jobs as jobs

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    jobs._dir().mkdir(parents=True)
    path = jobs._dir() / ("a" * 32 + ".json")
    legacy = json.dumps({"id": path.stem, "status": "running", "venue": "okx"})
    path.write_text(legacy)
    assert jobs.list_replay_jobs() == []
    with pytest.raises(ValueError, match="not found"):
        jobs.get_replay_job(path.stem)
    assert path.read_text() == legacy


def test_trace_market_reads_only_recorded_account_symbol(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from astra_backend.routers.strategy import workbench as api
    from astra_backend.trace_store import TraceStore

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    store = TraceStore(db_path=tmp_path / "trace.db")
    account = "okx:demo:test"
    symbol = "BTC-USDT-SWAP"
    stamp = _ms(date(2026, 5, 4))
    cycle_id = store.record_cycle(
        account_key=account, venue="okx", environment="demo", trigger_type="scheduled",
        as_of_ms=stamp, snapshot={"packages": [{"instId": symbol, "rsi_15m": 51, "private": "omitted"}]},
    )
    warehouse = MarketReplayWarehouse(tmp_path / DEFAULT_DB_PATH.name)
    warehouse.ingest_candles("okx", symbol, "15m", [[stamp, 100, 102, 99, 101, 5]])
    monkeypatch.setattr(api, "get_trace_store", lambda: store)
    monkeypatch.setattr(api, "account_key", lambda: account)
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)
    url = f"/api/v1/admin/strategy-workbench/trace/cycles/{cycle_id}/market"
    assert client.get(url, params={"symbol": symbol}).status_code in (401, 403)
    monkeypatch.setattr(api, "require_admin_header", lambda **_: None)
    assert client.get(url).status_code == 422
    assert client.get(url, params={"symbol": "OTHER"}).status_code == 404
    data = client.get(url, params={"symbol": symbol}).json()
    assert data["factors"] == {"rsi_15m": "51"}
    assert data["candles"][0][0] == stamp
    assert data["start_ms"] == stamp - 32 * BAR_MS
    assert len(data["candles"]) == 1
    warehouse.db_path.unlink()
    assert client.get(url, params={"symbol": symbol}).json()["candles"] == []
    assert not warehouse.db_path.exists()
    monkeypatch.setattr(api, "account_key", lambda: "okx:live:test")
    assert client.get(url, params={"symbol": symbol}).status_code == 404


def test_review_uses_owned_evidence_and_does_not_mutate_jobs(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from astra_backend import strategy_replay_jobs as jobs, strategy_review
    from astra_backend.routers.strategy import workbench as api

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    account = "okx:demo:test"
    monkeypatch.setattr(api, "account_key", lambda: account)
    monkeypatch.setattr(workbench, "resolve_strategy_model", lambda _: {})
    base, target = [workbench.save_version({"name": name, "mode": "llm_portfolio_v2", "prompt_override": "private"})["id"]
                    for name in ("base", "target")]
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)
    url = "/api/v1/admin/strategy-workbench/review"
    assert client.get(url, params={"candidate": target}).status_code in (401, 403)
    monkeypatch.setattr(api, "require_admin_header", lambda **_: None)
    assert client.get(url, params={"candidate": target, "job_id": "../bad"}).status_code == 422
    assert client.get(url, params={"candidate": "missing"}).status_code == 404
    first = client.get(url, params={"candidate": target}).json()
    assert first["baseline"] is None and first["diff"] is None
    assert first["gaps"] == ["replay", "shadow"]
    workbench.activate(account, base, expected=None)
    job_id = "e" * 32
    params = {"candidate": target, "job_id": job_id}
    jobs._dir().mkdir(parents=True)
    path = jobs._dir() / f"{job_id}.json"
    job = {"id": job_id, "account_scope": "okx:live:test", "status": "running"}
    path.write_text(json.dumps(job))
    assert client.get(url, params=params).status_code == 404
    job["account_scope"] = account
    path.write_text(json.dumps(job))
    assert "incomplete" in client.get(url, params=params).json()["gaps"]
    assert json.loads(path.read_text()) == job
    run = {"account_key": account, "candidate_version_id": target, "cycles_evaluated": 1, "last_step_at_ms": 20}
    monkeypatch.setattr(strategy_review, "get_shadow_report", lambda _: {
        **run, "last_step_at_ms": 10, "arms": [run, {**run, "account_key": "other", "last_step_at_ms": 30}],
    })
    job.update(status="completed", request={"start": "2026-01-01", "end": "2026-02-20"}, report={
        "venue": "okx", "symbols": ["BTC"], "data_from": "2026-01-01", "data_until_exclusive": "2026-02-20",
        "arms": [{"version_id": vid, "news_events_enabled": vid == target, "metrics": {"total_trades": 0},
                  "decision_trace": ["private"]} for vid in (base, target)],
    })
    path.write_text(json.dumps(job))
    review = client.get(url, params=params).json()
    assert review["shadow"]["last_step_at_ms"] == 20
    assert review["baseline"]["id"] == base and review["candidate"]["id"] == target
    assert review["diff"]["field_diffs"][0]["field"] == "name"
    assert set(review["gaps"]) == {"market", "costs", "news", "windows", "trades"}
    assert review["replay"]["arms"][0]["fees_usdt"] is None
    assert "private" not in json.dumps(review)
    assert workbench.list_versions(account)["active_version"] == base


def test_reviewed_activation_rejects_changed_evidence_and_replay_of_confirmation(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from astra_backend import strategy_review
    from astra_backend.routers.strategy import workbench as api

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    account = "okx:demo:review"
    monkeypatch.setattr(workbench, "account_key", lambda: account)
    monkeypatch.setattr(workbench, "resolve_strategy_model", lambda _: {})
    monkeypatch.setattr(api, "account_key", lambda: account)
    monkeypatch.setattr(api, "require_admin_header", lambda **_: None)
    monkeypatch.setattr(api, "audit_record", lambda *_: None)
    base, target = [workbench.save_version({"name": name, "mode": "llm_portfolio_v2"})["id"]
                    for name in ("base", "candidate")]
    workbench.activate(account, base, expected=None)
    shadow = {"account_key": account, "candidate_version_id": target, "cycles_evaluated": 4, "last_step_at_ms": 500}
    monkeypatch.setattr(strategy_review, "get_shadow_report", lambda _: shadow)
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)
    root = "/api/v1/admin/strategy-workbench"
    url = root + "/activation"
    body = {"account_scope": account, "expected_version": base, "version_id": target,
            "review_id": client.get(root + "/review", params={"candidate": target}).json()["review_id"]}
    assert client.post(url, json=body).status_code in (401, 403)
    monkeypatch.setattr(api, "require_superadmin", lambda _: {"username": "reviewer"})
    assert client.post(url, json={**body, "shadow": shadow}).status_code == 422
    shadow["cycles_evaluated"] = 5
    assert client.post(url, json=body).status_code == 409
    assert workbench.list_versions(account)["active_version"] == base
    body["review_id"] = client.get(root + "/review", params={"candidate": target}).json()["review_id"]
    response = client.post(url, json=body)
    assert response.status_code == 200
    saved = response.json()["activation_history"][0]
    assert saved["actor"] == "reviewer" and saved["at"].endswith("+00:00")
    assert saved["review"]["review_id"] == body["review_id"]
    assert saved["review"]["diff"]["fields"] == ["name"]
    assert saved["review"]["shadow"]["cycles_evaluated"] == 5
    assert saved["review"]["gaps"] == ["replay"]
    assert client.post(url, json=body).status_code == 409
    assert len(workbench.list_versions(account)["activation_history"]) == 2
    workbench.rollback_to_version(account, base, expected=target)
    assert client.post(url, json=body).status_code == 409
    assert workbench.list_versions(account)["activation_history"][1] == saved


def test_reviewed_activation_failed_write_leaves_strategy_and_history_unchanged(monkeypatch, tmp_path):
    from astra_backend import strategy_review

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    account = "okx:demo:atomic"
    monkeypatch.setattr(workbench, "account_key", lambda: account)
    monkeypatch.setattr(workbench, "resolve_strategy_model", lambda _: {})
    target = workbench.save_version({"name": "test", "mode": "llm_portfolio_v2"})["id"]
    review = strategy_review.strategy_review(account, target, None)
    before = workbench._path().read_bytes()

    def fail_write(path, state):
        assert state["active"][account] == target
        assert state["activation_history"][account][0]["review"]["review_id"] == review["review_id"]
        raise OSError("unavailable storage")

    monkeypatch.setattr(workbench, "_atomic_write_json", fail_write)
    with pytest.raises(OSError, match="unavailable storage"):
        strategy_review.activate_reviewed(account, target, expected=None, actor="reviewer",
                                          reason="", job_id=None, review_id=review["review_id"])
    assert workbench._path().read_bytes() == before


def test_two_reviewers_cannot_commit_against_the_same_baseline(monkeypatch, tmp_path):
    from astra_backend import strategy_review

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    account = "okx:demo:concurrent"
    monkeypatch.setattr(workbench, "account_key", lambda: account)
    monkeypatch.setattr(workbench, "resolve_strategy_model", lambda _: {})
    ids = [workbench.save_version({"name": name, "mode": "llm_portfolio_v2"})["id"] for name in ("a", "b")]
    ready = Barrier(2, timeout=5)
    original = workbench.activate

    def synchronized(*args, **kwargs):
        ready.wait()
        return original(*args, **kwargs)

    monkeypatch.setattr(strategy_review, "activate", synchronized)

    def confirm(candidate):
        review = strategy_review.strategy_review(account, candidate, None)
        try:
            strategy_review.activate_reviewed(account, candidate, expected=None, actor=candidate,
                                              reason="", job_id=None, review_id=review["review_id"])
        except workbench.StrategyChanged:
            return None
        return candidate

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(confirm, ids))
    assert results.count(None) == 1
    state = workbench.list_versions(account)
    assert len(state["activation_history"]) == 1
    entry = state["activation_history"][0]
    assert entry["review"]["candidate"]["id"] == entry["actor"] == state["active_version"]
    assert state["active_version"] in results


def test_review_lock_rechecks_current_account_and_risk_changes(monkeypatch, tmp_path):
    from astra_backend import strategy_review

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    account = "okx:demo:old"
    target = workbench.save_version({"name": "test", "mode": "quant_pure"})["id"]
    review = strategy_review.strategy_review(account, target, None)
    monkeypatch.setattr(workbench, "account_key", lambda: "okx:live:new")
    with pytest.raises(workbench.StrategyChanged):
        workbench.activate(account, target, expected=None, review=review)
    monkeypatch.setattr(workbench, "account_key", lambda: account)
    state = workbench._read(workbench._path())
    state["account_risk_overrides"][account] = {"ASTRA_MAX_LEVERAGE": 3}
    workbench._atomic_write_json(workbench._path(), state)
    with pytest.raises(workbench.StrategyChanged):
        workbench.activate(account, target, expected=None, review=review)
    assert workbench.list_versions(account)["activation_history"] == []
