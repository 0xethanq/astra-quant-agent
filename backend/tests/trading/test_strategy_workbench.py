"""Strategy lifecycle, replay isolation and prompt version regressions."""
from __future__ import annotations

from datetime import date
import json
from threading import Event
from time import monotonic, sleep

import pytest
from pydantic import ValidationError

from astra_backend import strategy_workbench as workbench
from astra_backend.sandbox.data_warehouse import DEFAULT_DB_PATH, MarketReplayWarehouse
from astra_backend.strategy_replay import BAR_MS, FOUR_HOURS_MS, ReplayRequest, _ms, run_strategy_replay
from astra_backend.strategy_replay_jobs import ReplayBusy, get_replay_job, start_replay_job
from scripts.factors.strategy_rules import evaluate_rule_pool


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
    a = workbench.save_version(workbench.freeze_draft(workbench.StrategyDraft(name="S4/S5", mode="quant")))
    b = workbench.save_version(workbench.freeze_draft(workbench.StrategyDraft(name="Hourly S4/S5", mode="quant", cadence_minutes=60)))
    assert workbench.active_strategy("okx:demo:A") is None
    workbench.activate("okx:demo:A", a["id"], expected=None)
    workbench.activate("okx:demo:A", b["id"], expected=a["id"])
    assert workbench.list_versions("okx:demo:A")["previous_version"] == a["id"]
    assert workbench.active_strategy("okx:live:A") is None
    with pytest.raises(workbench.StrategyChanged):
        workbench.activate("okx:demo:A", None, expected=a["id"])
    workbench.activate("okx:demo:A", a["id"], expected=b["id"])
    assert workbench.active_strategy("okx:demo:A") == a


def test_workbench_api_rejects_a_stale_account_and_preserves_the_draft(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from astra_backend.routers.strategy import workbench as api

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(api, "require_admin_header", lambda **_: None)
    monkeypatch.setattr(api, "require_superadmin", lambda _: {"username": "test"})
    monkeypatch.setattr(api, "audit_record", lambda *_: None)
    monkeypatch.setattr(api, "account_key", lambda: "okx:demo:test")
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)
    path = "/api/v1/admin/strategy-workbench"
    created = client.post(f"{path}/versions", json={"name": "Deterministic", "mode": "quant"})
    assert created.status_code == 201
    version = created.json()
    assert client.get(path).json()["active_version"] is None
    body = {"version_id": version["id"], "expected_version": None}
    assert client.post(f"{path}/activation", json={**body, "account_scope": "okx:live:test"}).status_code == 409
    assert client.post(f"{path}/activation", json={**body, "account_scope": "okx:demo:test"}).status_code == 200
    assert client.get(path).json()["active_version"] == version["id"]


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
    assert spec["cadence_minutes"] == 15
    assert spec["prompt_snapshot"]["trading_system"] == "original"
    assert spec["prompt_override"] == "operator instruction\n\nwait if unclear"
    assert workbench.resolve_strategy_model(spec)["model"] == "example-model"
    assert "test-secret" not in json.dumps(spec)


def test_replay_prices_only_include_closed_signal_bars(monkeypatch, tmp_path):
    from scripts import instrument_pool

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    symbol = "BTC-USDT-SWAP"
    monkeypatch.setattr(instrument_pool, "load_instruments", lambda: [{"instId": symbol}])
    start, end = _ms(date(2026, 6, 1)), _ms(date(2026, 6, 2))
    version = workbench.save_version(workbench.freeze_draft(workbench.StrategyDraft.model_validate({
        "name": "Only breakout", "mode": "quant",
        "rules": {"long": [{"feature": "close_4h", "op": ">", "value": 110}]},
    })))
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
    report = run_strategy_replay(request, venue="okx", risk=risk, progress=lambda _: None)
    arm = report["arms"][0]
    assert arm["metrics"]["total_trades"] == 1
    trade = arm["metrics"]["trades"][0]
    assert trade["entry_price"] == pytest.approx(111 * 1.0002)
    assert trade["exit_reason"] == "TAKE_PROFIT"
    assert arm["metrics"]["fees_usdt"] > 0


def test_persistent_replay_job_does_not_duplicate_a_running_worker(monkeypatch, tmp_path):
    from astra_backend import strategy_replay_jobs

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    ready, finish = Event(), Event()

    def worker(_request, **kwargs):
        kwargs["progress"](24)
        ready.set()
        assert finish.wait(5)
        return {"arms": []}

    monkeypatch.setattr(strategy_replay_jobs, "run_strategy_replay", worker)
    version = workbench.save_version(workbench.freeze_draft(workbench.StrategyDraft(name="S4/S5", mode="quant")))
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
