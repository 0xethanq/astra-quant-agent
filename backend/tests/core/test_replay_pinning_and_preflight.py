"""Tests for Task 01 (account-pinned replay inputs) and Task 07 (full stats, real usage, failure isolation, preflight)."""
from __future__ import annotations

from datetime import date
import json

from fastapi.testclient import TestClient
import pytest

from astra_backend import app as app_mod
from astra_backend import llm_manager
from astra_backend import strategy_replay_jobs as jobs
from astra_backend import strategy_workbench as wb
from astra_backend.editions import get_edition
from astra_backend.replay.loader import ReplayRequest, _model_decisions
from astra_backend.replay.metrics import compute_arm_comparison
from astra_backend.replay.preflight import run_replay_preflight
from astra_backend.replay.report import run_strategy_replay
from astra_backend.sandbox.data_warehouse import DEFAULT_DB_PATH, MarketReplayWarehouse
from astra_backend.strategy_hub import import_package
from astra_backend.strategy_hub.exporter import _starter_packages
from astra_backend.strategy_replay import BAR_MS, FOUR_HOURS_MS, _ms
from astra_backend.strategy_review import strategy_review
from astra_backend.strategy_workbench import StrategyDraft, freeze_draft, save_version, set_account_risk_overrides
from scripts import instrument_pool


def _stub_offline_llm(monkeypatch) -> None:
    rt = {
        "model": "deepseek-chat",
        "api_key": "offline-secret",
        "provider_id": "offline",
        "base_url": "https://offline.invalid",
        "reasoning_effort": "low",
        "api_format": "openai_chat",
    }
    monkeypatch.setattr(llm_manager, "get_active_llm_runtime", lambda: dict(rt))
    monkeypatch.setattr(llm_manager, "resolve_model_runtime", lambda _m: dict(rt))


def _seed_candles(warehouse: MarketReplayWarehouse, venue: str, symbol: str, start: date, end: date) -> None:
    start_ms = _ms(start)
    end_ms = _ms(end)
    for interval, step, warmup in (("15m", BAR_MS, 0), ("4h", FOUR_HOURS_MS, 100)):
        bars = []
        for idx, ts in enumerate(range(start_ms - warmup * step, end_ms, step)):
            px = 100.0 + (idx % 25) * 0.5
            bars.append([ts, px, px + 1.0, px - 1.0, px + 0.2, 1_000.0])
        warehouse.ingest_candles(venue, symbol, interval, bars)


def test_task01_replay_pins_account_suite_risk_across_account_switch(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ASTRA_REPLAY_INPROCESS", "1")
    _stub_offline_llm(monkeypatch)
    edition = get_edition()
    symbol = edition.btc_symbol
    monkeypatch.setattr(instrument_pool, "load_instruments", lambda: [{"instId": symbol}])

    acct_a = f"{edition.venue}:demo:acct_a"
    acct_b = f"{edition.venue}:demo:acct_b"
    current_acct = {"id": acct_a}
    monkeypatch.setattr(wb, "account_key", lambda: current_acct["id"])

    # Account A enforces strict leverage=2; Account B allows leverage=5
    set_account_risk_overrides(acct_a, {"ASTRA_MAX_LEVERAGE": 2})
    set_account_risk_overrides(acct_b, {"ASTRA_MAX_LEVERAGE": 5})

    pkg = next(p for p in _starter_packages() if p["package_id"].endswith("/v3-core-dual-engine"))
    imported = import_package(pkg)
    ver_id = imported["imported_id"]

    start, end = date(2026, 3, 1), date(2026, 3, 5)
    wh = MarketReplayWarehouse(tmp_path / DEFAULT_DB_PATH.name)
    _seed_candles(wh, edition.venue, symbol, start, end)

    # Pin job on disk as Account A without immediately running worker
    req = ReplayRequest(version_ids=[ver_id], symbols=[symbol], start=start, end=end, use_calibrated_costs=False)
    pinned = jobs._pin_versions_for_account(req.version_ids, acct_a)
    # Verify no secret keys can ever survive in pinned_versions
    assert "api_key" not in (pinned[ver_id].get("model_binding") or {})
    assert pinned[ver_id]["risk_overrides"]["ASTRA_MAX_LEVERAGE"] == 2

    job_id = "1" * 32
    jobs._dir().mkdir(parents=True, exist_ok=True)
    job_path = jobs._dir() / f"{job_id}.json"
    job_path.write_text(json.dumps({
        "id": job_id,
        "account_scope": acct_a,
        "actor": "alice",
        "status": "running",
        "request": req.model_dump(mode="json"),
        "venue": edition.venue,
        "risk_snapshot": jobs._risk_snapshot(),
        "pinned_versions": pinned,
    }), encoding="utf-8")

    # Switch active account to B and mutate B's risk BEFORE executing the job!
    current_acct["id"] = acct_b
    set_account_risk_overrides(acct_b, {"ASTRA_MAX_LEVERAGE": 9})

    jobs._execute_job_on_disk(job_path)

    # Account B must NOT be able to view Account A's replay job
    with pytest.raises(ValueError, match="not found"):
        jobs.get_replay_job(job_id)

    # Switch back to A and verify effective risk stayed pinned to A (leverage=2)
    current_acct["id"] = acct_a
    done = jobs.get_replay_job(job_id)
    assert not {"pinned_versions", "account_risk_overrides_snapshot", "risk_snapshot"}.intersection(done)
    assert done["status"] == "completed", done.get("error")
    assert done["report"]["account_scope"] == acct_a
    assert done["report"]["arm_effective_risks"][ver_id]["leverage"] == 2.0


def test_task07_real_provider_usage_decimal_pricing_and_cache_policy(tmp_path, monkeypatch):
    from astra_backend import llm_manager

    wh = MarketReplayWarehouse(tmp_path / "cache.db")
    calls = {"n": 0}

    def fake_exec(messages, **kwargs):
        calls["n"] += 1
        return (
            json.dumps({"macro_assessment": "ok", "veto_reviews": {}}),
            "",
            {
                "prompt_tokens": 1_000,
                "completion_tokens": 500,
                "cached_tokens": 200,
                "total_tokens": 1_500,
                "truncated": False,
            },
            42,
        )

    monkeypatch.setattr(llm_manager, "execute_llm_request", fake_exec)
    rt = {"model": "deepseek-chat", "base_url": "https://api.example.com", "api_key": "k"}
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]

    tracker1: dict = {}
    _model_decisions(msgs, rt, wh, schema_version="candidate_portfolio_v3", cache_meta={"version_id": "v1"}, usage_tracker=tracker1)
    assert calls["n"] == 1
    assert tracker1["prompt_tokens"] == 1_000
    assert tracker1["completion_tokens"] == 500
    assert tracker1["provider_cached_tokens"] == 200
    assert tracker1["usage_reported_calls"] == 1
    # deepseek-chat: (800*0.14 + 200*0.035 + 500*0.28) / 1e6 = 0.000259
    assert tracker1["estimated_cost_usd_str"] == "0.000259"

    # Copied version with different version_id MUST hit cache because version_id is excluded from cache hash
    tracker2: dict = {}
    _model_decisions(msgs, rt, wh, schema_version="candidate_portfolio_v3", cache_meta={"version_id": "v2_copy"}, usage_tracker=tracker2)
    assert calls["n"] == 1
    assert tracker2["cache_hits"] == 1

    # cache_policy="bypass_read" forces a fresh independent model call
    tracker3: dict = {}
    _model_decisions(
        msgs, rt, wh, schema_version="candidate_portfolio_v3",
        cache_policy="bypass_read", usage_tracker=tracker3,
    )
    assert calls["n"] == 2
    assert tracker3["cache_misses"] == 1


def test_task07_full_trace_comparison_does_not_truncate_beyond_200_bars():
    full_t0 = [{"as_of": i * 1000, "actions": {"BTC": "WAIT"}, "equity": 10000} for i in range(260)]
    full_t1 = [{"as_of": i * 1000, "actions": {"BTC": "WAIT"}, "equity": 10000} for i in range(260)]
    # Divergence occurs at bar 10 (outside last 200 bars!)
    full_t1[10]["actions"] = {"BTC": "BUY_LONG"}
    arm0 = {"metrics": {}, "decision_trace": full_t0[-200:], "_full_decision_trace": full_t0}
    arm1 = {"metrics": {}, "decision_trace": full_t1[-200:], "_full_decision_trace": full_t1}
    cmp_res = compute_arm_comparison(arm0, arm1)
    assert cmp_res["compared_windows"] == 260
    assert cmp_res["divergence_count"] == 1
    assert cmp_res["divergence_points"][0]["as_of"] == 10_000


def test_task07_review_flags_budget_halted_and_incomplete_llm_replays(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    _stub_offline_llm(monkeypatch)
    edition = get_edition()
    account = f"{edition.venue}:demo:llm_review"
    monkeypatch.setattr(wb, "account_key", lambda: account)
    symbol = edition.btc_symbol
    monkeypatch.setattr(instrument_pool, "load_instruments", lambda: [{"instId": symbol}])

    ver = save_version(freeze_draft(StrategyDraft(
        name="V3 LLM Review Check", mode="candidate_portfolio_v3",
        cadence_minutes=60, exit_policy="chandelier", veto_mode="llm_veto",
    )))
    job_id = "b" * 32
    jobs._dir().mkdir(parents=True, exist_ok=True)
    (jobs._dir() / f"{job_id}.json").write_text(json.dumps({
        "id": job_id,
        "account_scope": account,
        "status": "completed",
        "request": {"start": "2026-01-01", "end": "2026-02-05"},
        "report": {
            "venue": edition.venue,
            "symbols": [symbol],
            "data_from": "2026-01-01",
            "data_until_exclusive": "2026-02-05",
            "market_manifest": {symbol: {"sha256": "c" * 64}},
            "cost_model": {"source": "default", "default": {
                "maker_fee_bps": 2, "taker_fee_bps": 5, "slippage_bps": 3, "stop_slippage_bps": 5,
            }},
            "arms": [{
                "version_id": ver["id"],
                "news_events_enabled": False,
                "metrics": {"total_return_pct": 1.2, "max_drawdown_pct": 2.0, "total_trades": 5, "fees_usdt": 1.0},
                "rolling_validation": [{"test_start": "2026-01-29", "train_pct": "1.0", "test_pct": "0.2"}],
                "token_usage": {"estimated_cost_usd": 0.5, "budget_halted": True},
                "decisions": {"model_batches": 20, "model_failures": 5},
                "inference_health": {
                    "attempted_batches": 20, "succeeded_batches": 15, "failed_batches": 5,
                    "budget_halted": True, "inference_coverage_pct": 75.0,
                },
            }],
        },
    }), encoding="utf-8")

    review = strategy_review(account, ver["id"], job_id)
    assert "llm_budget_halted" in review["gaps"]
    assert "llm_incomplete" in review["gaps"]
    assert review["replay"]["arms"][0]["budget_halted"] is True
    assert review["replay"]["arms"][0]["inference_coverage_pct"] == 75.0


def test_task07_preflight_allows_v3_over_200_theoretical_windows_and_endpoint_works(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    _stub_offline_llm(monkeypatch)
    edition = get_edition()
    account = f"{edition.venue}:demo:preflight"
    monkeypatch.setattr(wb, "account_key", lambda: account)
    symbol = edition.btc_symbol
    monkeypatch.setattr(instrument_pool, "load_instruments", lambda: [{"instId": symbol}])

    ver = save_version(freeze_draft(StrategyDraft(
        name="V3 Long Window", mode="candidate_portfolio_v3",
        cadence_minutes=60, exit_policy="chandelier", veto_mode="llm_veto",
    )))
    # 12 days at 60m = 288 theoretical windows (> 200), but flat synthetic data has 0 eligible candidates!
    start, end = date(2026, 4, 1), date(2026, 4, 13)
    wh = MarketReplayWarehouse(tmp_path / DEFAULT_DB_PATH.name)
    _seed_candles(wh, edition.venue, symbol, start, end)

    req = ReplayRequest(
        version_ids=[ver["id"]], symbols=[symbol], start=start, end=end,
        use_calibrated_costs=False, max_llm_calls=200,
    )
    pf = run_replay_preflight(
        req, venue=edition.venue, risk=jobs._risk_snapshot(), warehouse=wh, account_scope=account,
    )
    assert pf["ready"] is True
    assert pf["arms"][0]["theoretical_windows"] == 288
    assert pf["arms"][0]["eligible_windows"] < 200
    assert pf["arms"][0]["zero_token_idle_pct"] > 50.0

    # Actual replay also succeeds without false 200-window rejection (zero API calls needed when no candidates)
    called = {"n": 0}

    def llm_stub(**kwargs):
        called["n"] += 1
        return {"macro_assessment": "ok", "veto_reviews": {}, "position_reviews": {}}, {
            "prompt_tokens": 200, "completion_tokens": 50, "total_tokens": 250,
        }

    report = run_strategy_replay(
        req, venue=edition.venue, risk=jobs._risk_snapshot(), progress=lambda _: None,
        llm_call_fn=llm_stub, warehouse=wh, account_scope=account,
    )
    assert len(report["arms"]) == 1
    assert report["arms"][0]["total_trace_points"] == 288
    assert report["arms"][0]["trace_truncated"] is True
    assert len(report["arms"][0]["decision_trace"]) == 200
    assert "_full_decision_trace" not in report["arms"][0]

    # Verify HTTP preflight route enforces extra="forbid" and admin auth
    from astra_backend.routers.strategy import workbench as wb_router

    monkeypatch.setattr(wb_router, "require_admin_header", lambda **_kw: {"username": "viewer", "role": "admin"})
    client = TestClient(app_mod.app)
    resp = client.post("/api/v1/admin/strategy-workbench/replay/preflight", json=req.model_dump(mode="json"))
    assert resp.status_code == 200
    assert resp.json()["arms"][0]["theoretical_windows"] == 288

    bad = client.post(
        "/api/v1/admin/strategy-workbench/replay/preflight",
        json={**req.model_dump(mode="json"), "unknown_field": 123},
    )
    assert bad.status_code == 422


def test_task07_v3_failure_isolation_separates_fail_closed_errors_from_genuine_veto(tmp_path, monkeypatch):
    from astra_backend.replay import simulator as sim_mod
    from scripts.factors.opportunity_bundle import OpportunityBundle, OpportunityCandidate

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    _stub_offline_llm(monkeypatch)
    edition = get_edition()
    account = f"{edition.venue}:demo:fail_iso"
    symbol = edition.btc_symbol
    monkeypatch.setattr(wb, "account_key", lambda: account)
    monkeypatch.setattr(instrument_pool, "load_instruments", lambda: [{"instId": symbol}])

    ver = save_version(freeze_draft(StrategyDraft(
        name="V3 Fail Isolation", mode="candidate_portfolio_v3",
        cadence_minutes=240, exit_policy="chandelier", veto_mode="llm_veto",
    )))
    start, end = date(2026, 5, 1), date(2026, 5, 3)
    wh = MarketReplayWarehouse(tmp_path / DEFAULT_DB_PATH.name)
    _seed_candles(wh, edition.venue, symbol, start, end)

    # Emit one synthetic candidate on every V3 scan so LLM is invoked on every 4H bar
    from scripts.factors import strategy_rules

    def fake_bundle(packages, **kwargs):
        px = float(packages[0]["price"])
        cand = OpportunityCandidate(
            candidate_id=f"c-{kwargs.get('as_of_ms')}",
            inst_id=symbol,
            name="BTC",
            playbook="trend_breakout_4h",
            direction="LONG",
            timeframe="4H",
            structure_state="BREAKOUT",
            entry_price=px,
            invalidation_price=px * 0.96,
            target_price=px * 1.10,
            hold_horizon_hours=48,
            expected_gross_edge_bps=120.0,
            expected_net_edge_bps=100.0,
            net_rr_after_cost=2.5,
            confidence=82.0,
        )
        return OpportunityBundle(
            as_of_ms=int(kwargs.get("as_of_ms") or 0),
            candidates=[cand],
            shadow_candidates=[],
            reevals=[],
            btc_ret_14d_pct=2.0,
        )

    monkeypatch.setattr(strategy_rules, "evaluate_rule_pool_bundle", fake_bundle)

    # Alternate: call 1 raises timeout (fail_closed_error), call 2 returns genuine VETO, rest return APPROVE
    call_idx = {"n": 0}

    def flaky_llm(**kwargs):
        call_idx["n"] += 1
        if call_idx["n"] == 1:
            raise TimeoutError("upstream timeout")
        if call_idx["n"] == 2:
            return {"macro_assessment": "risk", "veto_reviews": {symbol: {"verdict": "VETO", "summary_reason": "overextended"}}}, {
                "prompt_tokens": 500, "completion_tokens": 80, "total_tokens": 580,
            }
        return {"macro_assessment": "ok", "veto_reviews": {symbol: {"verdict": "APPROVE", "summary_reason": "clean"}}}, {
            "prompt_tokens": 500, "completion_tokens": 80, "total_tokens": 580,
        }

    req = ReplayRequest(
        version_ids=[ver["id"]], symbols=[symbol], start=start, end=end,
        use_calibrated_costs=False, cache_policy="bypass_read",
    )
    report = run_strategy_replay(
        req, venue=edition.venue, risk=jobs._risk_snapshot(), progress=lambda _: None,
        llm_call_fn=flaky_llm, warehouse=wh, account_scope=account,
    )
    arm = report["arms"][0]
    health = arm["inference_health"]
    assert health["failed_batches"] == 1
    assert health["fail_closed_candidates"] == 1
    assert health["genuine_veto"] == 1
    assert health["genuine_approve"] >= 1
    assert arm["decision_trace"][0]["decision_source"] == "fail_closed_error"
    assert arm["decision_trace"][0]["model_failed"] is True
    assert arm["decision_trace"][1]["decision_source"] == "llm_live"
    assert arm["decision_trace"][1]["veto_reviews"][symbol]["verdict"] == "VETO"
    assert sim_mod is not None
