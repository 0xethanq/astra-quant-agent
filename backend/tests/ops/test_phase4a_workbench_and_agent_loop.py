"""Offline tests for Phase 4A: LLM Strategy Workbench convergence, bug fixes, trace & proposal loop."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import importlib
import json
from pathlib import Path
from typing import Any, Dict, List

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest


def _mock_llm_env(monkeypatch, *, profile_override: str = "base override", model_id: str = "gpt-test") -> None:
    from astra_backend import llm_manager
    from scripts import ai_brain_trader, prompt_library

    monkeypatch.setattr(prompt_library, "active_profile", lambda: {
        "id": "candidate",
        "name": "Candidate",
        "trading_system": "Follow 4H trend and strict R:R >= 2.0",
    })
    monkeypatch.setattr(prompt_library, "get_profile", lambda pid: {
        "id": pid,
        "name": f"Profile {pid}",
        "trading_system": "Follow 4H trend and strict R:R >= 2.0",
    })
    monkeypatch.setattr(prompt_library, "resolve_profile", lambda p: dict(p))
    monkeypatch.setattr(ai_brain_trader, "read_prompt_override", lambda: profile_override)
    runtime = {
        "model": model_id,
        "api_key": "sk-test-never-leak",
        "provider_id": "openai-test",
        "base_url": "https://example.invalid/v1",
        "api_format": "openai_chat",
        "reasoning_effort": "medium",
        "thinking_timeout": 30,
    }
    monkeypatch.setattr(llm_manager, "get_active_llm_runtime", lambda: dict(runtime))
    monkeypatch.setattr(llm_manager, "resolve_model_runtime", lambda _m: dict(runtime))


def _seed_trace_db(tmp_path: Path, account: str = "okx:demo:test", version_id: str = "ver_v2_a") -> Dict[str, str]:
    from astra_backend.trace_store import TraceStore

    db_path = tmp_path / "trace.db"
    store = TraceStore(db_path=db_path)
    cid = store.record_cycle(
        account_key=account,
        venue="okx",
        environment="demo",
        trigger_type="scheduled",
        as_of_ms=1_700_000_000_000,
        snapshot={"market": "BTC-USDT-SWAP", "price": 65000.0},
        strategy_version_id=version_id,
        strategy_schema="llm_portfolio_v2",
        macro_assessment="BULL_PULLBACK",
        tokens_in=1200,
        tokens_out=320,
    )
    iid = store.make_intent_id(cid, "BTC-USDT-SWAP", "entry", "BUY")
    store.upsert_decision_items(cid, [{
        "intent_id": iid,
        "item_kind": "entry",
        "inst_id": "BTC-USDT-SWAP",
        "action": "BUY",
        "rank": 1,
        "setup_type": "4h_pullback",
        "regime_label": "uptrend",
        "confidence": 82.0,
        "execution_style": "post_only_maker",
        "risk_weight_r": 0.8,
        "planned_entry_px": 64800.0,
        "planned_sl_px": 63500.0,
        "planned_tp_px": 67800.0,
        "net_rr_after_cost": 2.25,
        "edge_cost_multiple": 4.5,
        "thesis_card": {"summary": "Strong 4H EMA21 bounce"},
        "status": "filled",
    }])
    cl_ord_id = "ordtest123456"
    store.upsert_order_intent(
        client_order_id=cl_ord_id,
        intent_id=iid,
        cycle_id=cid,
        account_key=account,
        venue="okx",
        environment="demo",
        inst_id="BTC-USDT-SWAP",
        side="BUY",
        order_type="limit",
        state="filled",
        protection_state="protected",
        strategy_version_id=version_id,
        pos_side="long",
        planned_px=64800.0,
        fill_px=64790.0,
        requested_sz=0.1,
        filled_sz=0.1,
        fee_usdt=1.2,
    )
    puid = store.open_or_resolve_position(
        account_key=account,
        venue="okx",
        environment="demo",
        inst_id="BTC-USDT-SWAP",
        pos_side="long",
        open_ts_ms=1_700_000_005_000,
        open_px=64790.0,
        initial_sz=0.1,
        open_cycle_id=cid,
        open_intent_id=iid,
        open_client_order_id=cl_ord_id,
        strategy_version_id=version_id,
        strategy_mode="llm_portfolio_v2",
        entry_setup_type="pullback_continuation",
        exit_policy="managed",
        thesis_card={"entry": "4h bounce"},
    )
    store.close_position_lifecycle(
        puid,
        close_cycle_id=cid,
        close_ts_ms=1_700_010_000_000,
        close_px=67500.0,
        close_reason="AI_TAKE_PROFIT",
        close_cause="ai_close",
        gross_pnl=271.0,
        open_fee=1.2,
        close_fee=1.3,
        net_pnl=268.5,
        mfe_r=2.3,
        mae_r=0.4,
        exit_efficiency_pct=91.3,
    )
    return {"cycle_id": cid, "intent_id": iid, "position_uid": puid, "db_path": str(db_path)}


def _hourly_candle_dicts(count: int = 100) -> List[Dict[str, Any]]:
    base_ms = 1_700_000_000_000
    rows: List[Dict[str, Any]] = []
    px = 60000.0
    for idx in range(count):
        drift = 180.0 if (idx // 10) % 2 == 0 else -110.0
        op = px
        cl = op + drift
        hi = max(op, cl) + 120.0
        lo = min(op, cl) - 100.0
        rows.append({
            "symbol": "BTC-USDT-SWAP",
            "timestamp": datetime.fromtimestamp((base_ms + idx * 3_600_000) / 1000, tz=timezone.utc).isoformat(),
            "ts_ms": base_ms + idx * 3_600_000,
            "open": round(op, 2),
            "high": round(hi, 2),
            "low": round(lo, 2),
            "close": round(cl, 2),
            "volume": 1500.0 + idx * 5.0,
        })
        px = cl
    return rows


def test_circular_import_free_between_strategy_replay_and_sandbox():
    mod_replay = importlib.import_module("astra_backend.strategy_replay")
    assert mod_replay.BAR_MS == 15 * 60_000
    assert mod_replay.FOUR_HOURS_MS == 4 * 60 * 60_000


def test_workbench_metadata_diff_multistep_rollback_and_risk_overrides(monkeypatch, tmp_path):
    from astra_backend import strategy_workbench as wb
    from pydantic import ValidationError

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    _mock_llm_env(monkeypatch, profile_override="Always log reason")

    benchmark = wb.save_version({"name": "Archived Quant", "mode": "quant"})
    v1 = wb.save_version(wb.freeze_draft(wb.OnlineStrategyDraft(name="AI baseline", parent_version_id=benchmark["id"])))

    with pytest.raises(ValidationError):
        wb.StrategyDraft(name="Bad Risk", mode="llm_portfolio_v2", risk_overrides={"UNKNOWN_KEY_XYZ": 1})

    v2_spec = wb.freeze_draft(wb.StrategyDraft(
        name="PortfolioV2 Alpha",
        mode="llm_portfolio_v2",
        parent_version_id=v1["id"],
        hypothesis="Tighter R:R gate avoids chopped entries",
        prompt_instruction="Require clean 4H trend alignment.",
        risk_overrides={"ASTRA_MIN_RISK_REWARD": 2.2},
    ))
    v2 = wb.save_version(v2_spec)
    assert wb.public_version(v2)["read_only_benchmark"] is False
    assert v2["parent_version_id"] == v1["id"]
    assert v2["hypothesis"] == "Tighter R:R gate avoids chopped entries"
    assert v2["risk_snapshot"]["ASTRA_MIN_RISK_REWARD"] == 2.2
    assert "created_at" in v2
    assert wb.save_version(v2_spec)["id"] == v2["id"]

    v3 = wb.save_version(wb.freeze_draft(wb.StrategyDraft(
        name="PortfolioV2 Beta",
        mode="llm_portfolio_v2",
        parent_version_id=v2["id"],
        hypothesis="Further raise R:R to 2.8 and enforce pullback",
        prompt_instruction="Never chase breakout candles > 2 ATR.",
        risk_overrides={"ASTRA_MIN_RISK_REWARD": 2.8},
    )))

    detail = wb.get_version_detail(v2["id"])
    assert "Require clean 4H trend alignment." in detail["prompt_override"]
    assert detail["prompt_snapshot_summary"]["id"] == "candidate"
    assert "sk-test-never-leak" not in json.dumps(detail)

    diff = wb.diff_versions(v2["id"], v3["id"])
    assert diff["base_version_id"] == v2["id"]
    assert diff["target_version_id"] == v3["id"]
    assert any(r["key"] == "ASTRA_MIN_RISK_REWARD" and r["before"] == 2.2 and r["after"] == 2.8 for r in diff["risk_diffs"])
    assert any("-Require clean 4H trend alignment." in line for line in diff["prompt_diff"])
    assert any("+Never chase breakout candles > 2 ATR." in line for line in diff["prompt_diff"])

    acct = "okx:demo:test"
    wb.activate(acct, v1["id"], expected=None, actor="alice", reason="step1")
    wb.activate(acct, v2["id"], expected=v1["id"], actor="alice", reason="step2")
    wb.activate(acct, v3["id"], expected=v2["id"], actor="alice", reason="step3")

    listing = wb.list_versions(acct)
    assert listing["active_version"] == v3["id"]
    assert len(listing["activation_history"]) == 3
    assert listing["activation_history"][0]["to_version"] == v3["id"]

    with pytest.raises(wb.StrategyChanged):
        wb.rollback_to_version(acct, steps=1, expected=v1["id"])

    rb2 = wb.rollback_to_version(acct, steps=2, expected=v3["id"], actor="ops", reason="jump back 2")
    assert rb2["from_version"] == v3["id"]
    assert rb2["to_version"] == v1["id"]
    assert wb.active_strategy(acct)["id"] == v1["id"]

    with pytest.raises(ValueError, match="saved"):
        wb.rollback_to_version(acct, to_default=True, expected=v1["id"], actor="ops")
    with pytest.raises(ValueError, match="Only AI strategy versions can be published"):
        wb.rollback_to_version(acct, target_version_id=benchmark["id"], expected=v1["id"], actor="ops")
    assert wb.active_strategy(acct)["id"] == v1["id"]

    updated_ovr = wb.set_account_risk_overrides(acct, {"ASTRA_MAX_LEVERAGE": 4.0, "ASTRA_MIN_RISK_REWARD": 2.4})
    assert updated_ovr == {"ASTRA_MAX_LEVERAGE": 4.0, "ASTRA_MIN_RISK_REWARD": 2.4}
    eff = wb.effective_risk_for_account(acct, v2)
    assert eff["ASTRA_MAX_LEVERAGE"] == 4.0
    assert eff["ASTRA_MIN_RISK_REWARD"] == 2.4
    cleared = wb.set_account_risk_overrides(acct, {"ASTRA_MAX_LEVERAGE": None})
    assert "ASTRA_MAX_LEVERAGE" not in cleared


def test_policy_capture_includes_strategy_workbench_and_preserves_fingerprints(monkeypatch, tmp_path):
    from astra_backend import strategy_workbench as wb
    from astra_backend.policy.capture import capture_full_strategy_package
    from astra_backend.policy.fingerprints import canonical_package_projection

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(wb, "account_key", lambda: "okx:demo:cap")
    _mock_llm_env(monkeypatch)
    v1 = wb.save_version(wb.freeze_draft(wb.OnlineStrategyDraft(name="V2 capture")))
    wb.activate("okx:demo:cap", v1["id"], expected=None)

    pkg = capture_full_strategy_package(tmp_path, root_dir=tmp_path)
    assert pkg["strategy_workbench"]["account_scope"] == "okx:demo:cap"
    assert pkg["strategy_workbench"]["active_version"] == v1["id"]
    assert pkg["strategy_workbench"]["version_count"] == 1
    assert sorted(canonical_package_projection(pkg).keys()) == [
        "council_config",
        "evolution_memory",
        "prompt_config",
        "risk_config",
    ]


def test_workbench_and_control_plane_http_endpoints(monkeypatch, tmp_path):
    from astra_backend import strategy_replay_jobs
    from astra_backend.routers import control_plane as cp_api
    from astra_backend.routers.strategy import workbench as api
    from astra_backend.trace_store import TraceStore

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    _mock_llm_env(monkeypatch)
    monkeypatch.setattr(api, "require_admin_header", lambda **_: None)
    monkeypatch.setattr(api, "require_superadmin", lambda _: {"username": "superops"})
    monkeypatch.setattr(api, "audit_record", lambda *_: None)
    monkeypatch.setattr(api, "account_key", lambda: "okx:demo:http")
    monkeypatch.setattr(cp_api, "require_admin_header", lambda *_, **__: None)
    monkeypatch.setattr(cp_api, "load_council_config", lambda: {"enabled": False, "roles": {}})
    monkeypatch.setattr(cp_api, "seat_model_health", lambda *_a, **_kw: {})
    monkeypatch.setattr(cp_api, "load_trading_session", lambda: {})
    monkeypatch.setattr(cp_api, "load_evolution_config", lambda: {"enabled": False})
    monkeypatch.setattr("astra_backend.strategy_workbench.account_key", lambda: "okx:demo:http")

    seeded = _seed_trace_db(tmp_path, account="okx:demo:http", version_id="ver_trace_demo")
    monkeypatch.setattr(
        "astra_backend.agent.tools_trace.get_trace_store",
        lambda: TraceStore(db_path=seeded["db_path"]),
    )
    monkeypatch.setattr(
        api,
        "get_trace_store",
        lambda: TraceStore(db_path=seeded["db_path"]),
    )

    app = FastAPI()
    app.include_router(api.router)
    app.include_router(cp_api.router)
    client = TestClient(app)
    base = "/api/v1/admin/strategy-workbench"

    r_v1 = client.post(f"{base}/versions", json={"name": "BaselineV2"})
    r_v2 = client.post(f"{base}/versions", json={
        "name": "CandidateV2",
        "mode": "llm_portfolio_v2",
        "hypothesis": "Improve pullback precision",
        "prompt_instruction": "Only enter with 4H trend",
        "risk_overrides": {"ASTRA_MIN_RISK_REWARD": 2.3},
    })
    assert r_v1.status_code == 201 and r_v2.status_code == 201
    v1_id, v2_id = r_v1.json()["id"], r_v2.json()["id"]

    wb_home = client.get(base)
    assert wb_home.status_code == 200
    assert "golden_scenarios" not in wb_home.json()
    assert wb_home.json()["shadow"] is None

    det = client.get(f"{base}/versions/{v2_id}")
    assert det.status_code == 200
    assert "Only enter with 4H trend" in det.json()["prompt_override"]

    diff_resp = client.get(f"{base}/diff", params={"base": v1_id, "target": v2_id})
    assert diff_resp.status_code == 200
    assert diff_resp.json()["summary"]["risk_changes"] >= 1

    assert client.post(f"{base}/activation", json={
        "review_id": client.get(f"{base}/review", params={"candidate": v1_id}).json()["review_id"],
        "account_scope": "okx:demo:http", "version_id": v1_id, "expected_version": None,
    }).status_code == 200
    assert client.post(f"{base}/activation", json={
        "review_id": client.get(f"{base}/review", params={"candidate": v2_id}).json()["review_id"],
        "account_scope": "okx:demo:http", "version_id": v2_id, "expected_version": v1_id,
    }).status_code == 200

    assert client.put(f"{base}/risk-overrides", json={
        "account_scope": "okx:live:http", "overrides": {"ASTRA_MAX_LEVERAGE": 3.0},
    }).status_code == 409
    r_ovr = client.put(f"{base}/risk-overrides", json={
        "account_scope": "okx:demo:http", "overrides": {"ASTRA_MAX_LEVERAGE": 3.0},
    })
    assert r_ovr.status_code == 200
    assert client.get(f"{base}/risk-overrides").json()["overrides"]["ASTRA_MAX_LEVERAGE"] == 3.0

    rb_resp = client.post(f"{base}/rollback", json={
        "account_scope": "okx:demo:http", "steps": 1, "expected_version": v2_id,
    })
    assert rb_resp.status_code == 200
    assert rb_resp.json()["active_version"] == v1_id

    job_id = "a" * 32
    replay_dir = strategy_replay_jobs._dir()
    replay_dir.mkdir(parents=True, exist_ok=True)
    (replay_dir / f"{job_id}.json").write_text(json.dumps({
        "id": job_id,
        "account_scope": strategy_replay_jobs.strategy_workbench.account_key(),
        "status": "completed",
        "venue": "okx",
        "request": {"version_ids": [v1_id, v2_id], "symbols": ["BTC-USDT-SWAP"]},
        "report": {
            "comparison": {"return_diff_pct": 4.2, "divergence_count": 3},
            "arms": [{
                "version_id": v2_id,
                "name": "CandidateV2",
                "mode": "llm_portfolio_v2",
                "schema_version": "llm_portfolio_v2",
                "token_usage": {"total_tokens": 900},
                "metrics": {
                    "total_return_pct": 5.5,
                    "action_counts": {"BUY": 2, "CLOSE_MARKET": 1},
                    "trades": [
                        {"symbol": "BTC-USDT-SWAP", "net_pnl": 120.0, "fee": 1.0, "entry_fee": 1.0, "exit_reason": "AI_TAKE_PROFIT"},
                        {"symbol": "ETH-USDT-SWAP", "net_pnl": -30.0, "fee": 0.5, "entry_fee": 0.5, "exit_reason": "SL_HIT"},
                    ],
                    "equity_curve": [{"ts_ms": 1, "equity": 10000}],
                },
            }],
        },
    }), encoding="utf-8")
    attr_resp = client.get(f"{base}/replays/{job_id}/attribution")
    assert attr_resp.status_code == 200
    arm0 = attr_resp.json()["arms"][0]
    assert arm0["by_symbol"]["BTC-USDT-SWAP"]["wins"] == 1
    assert arm0["by_exit_reason"]["AI_TAKE_PROFIT"]["net_pnl_usdt"] == 120.0
    assert "equity_curve" not in arm0["metrics_summary"]

    assert client.get(f"{base}/golden-scenarios").status_code == 404

    sh_start = client.post(f"{base}/shadow/start", json={"candidate_version_id": v2_id, "account_scope": "okx:demo:http"})
    assert sh_start.status_code == 200
    assert sh_start.json()["shadow"]["status"] == "active"
    assert client.get(f"{base}/shadow").json()["shadow"]["candidate_version_id"] == v2_id
    sh_stop = client.post(f"{base}/shadow/stop", params={"account_scope": "okx:demo:http"})
    assert sh_stop.status_code == 200
    assert sh_stop.json()["shadow"]["status"] == "stopped"

    cp_resp = client.get("/api/v1/admin/control-plane/state")
    assert cp_resp.status_code == 200
    assert cp_resp.json()["strategy_workbench"]["active_version"] == v1_id
    assert cp_resp.json()["strategy_workbench"]["shadow_status"] == "stopped"

    tr_cycles = client.get(f"{base}/trace/cycles")
    assert tr_cycles.status_code == 200 and len(tr_cycles.json()["cycles"]) == 1
    assert "entry_funnel" in tr_cycles.json()
    tr_cyc = client.get(f"{base}/trace/cycles/{seeded['cycle_id']}")
    assert tr_cyc.status_code == 200 and tr_cyc.json()["items"][0]["inst_id"] == "BTC-USDT-SWAP"
    tr_pos = client.get(f"{base}/trace/positions/{seeded['position_uid']}")
    assert tr_pos.status_code == 200 and tr_pos.json()["position"]["net_pnl"] == 268.5
    assert client.get(f"{base}/trace/cycles/missing_cyc").status_code == 404
    monkeypatch.setattr(api, "account_key", lambda: "okx:live:http")
    monkeypatch.setattr("astra_backend.strategy_workbench.account_key", lambda: "okx:live:http")
    assert client.get(f"{base}/replays/{job_id}").status_code == 404
    assert client.get(f"{base}/replays/{job_id}/attribution").status_code == 404
    assert client.get(base).json()["replays"] == []
    assert client.get(f"{base}/trace/cycles").json()["cycles"] == []
    assert client.get(f"{base}/trace/cycles").json()["entry_funnel"]["entries"] == 0
    assert client.get(f"{base}/trace/cycles", params={"account_scope": "okx:demo:http"}).status_code == 403
    assert client.get(f"{base}/trace/cycles/{seeded['cycle_id']}?include_snapshot=true").status_code == 404
    assert client.get(f"{base}/trace/positions/{seeded['position_uid']}?include_snapshot=true").status_code == 404


def test_all_five_agent_tool_bugs_fixed(monkeypatch, tmp_path):
    from astra_backend import strategy_replay_jobs
    from astra_backend.agent import tools_read, tools_verify
    from astra_backend.sandbox.data_warehouse import DEFAULT_DB_PATH, MarketReplayWarehouse

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))

    from astra_backend import dependencies
    monkeypatch.setattr(dependencies, "DATA_DIR", tmp_path)

    # Bug #1, #2, #3: newest-first ai_brain_history + top_opportunities + gate_reason + council_status
    history = [
        {
            "time": "2026-12-06 15:00:00",
            "top_opportunities": [
                {
                    "inst": "BTC-USDT-SWAP",
                    "action": "WAIT",
                    "confidence": 64,
                    "council_adopted": "momentum_lead",
                    "gate_blocked": True,
                    "gate_reason": "RR_TOO_LOW (1.3 < 2.0)",
                },
            ],
            "council_status": {
                "consensus_mode": "weighted",
                "arbitrator_model": "gpt-arb",
                "seats": [{"role_id": "momentum_lead", "status": "ok", "model_used": "gpt-m1"}],
            },
            "council_transcript": {
                "consensus_mode": "weighted",
                "seats": [{"role_id": "momentum_lead", "action": "BUY", "status": "ok"}],
            },
        },
        {
            "time": "2026-12-06 14:45:00",
            "top_opportunities": [
                {"inst": "ETH-USDT-SWAP", "action": "WAIT", "council_adopted": "NONE", "reason": "older"},
            ],
        },
        {
            "time": "2026-12-06 14:30:00",
            "top_opportunities": [
                {"inst": "SOL-USDT-SWAP", "action": "WAIT", "council_adopted": "NONE", "reason": "oldest"},
            ],
        },
    ]
    (tmp_path / "ai_brain_history.json").write_text(json.dumps(history), encoding="utf-8")
    (tmp_path / "trading_ledger.json").write_text(json.dumps([
        {"status": "closed", "instId": "BTC-USDT-SWAP", "close_time": "2026-12-06 12:00:00"},
    ]), encoding="utf-8")

    # Bug #1 check
    mfd = tools_read.execute_read_tool("get_market_factors_and_decisions", {"include_history": True, "history_limit": 2})
    assert [row["time"] for row in mfd["recent_history"]] == ["2026-12-06 15:00:00", "2026-12-06 14:45:00"]

    # Bug #2 check
    funnel = tools_read.execute_read_tool("diagnose_order_funnel", {"cycles": 1})
    assert funnel["cycles_analyzed"] == 1
    assert funnel["adopted_role_counts"].get("momentum_lead") == 1
    assert funnel["gate_blocked_slots"] == 1
    assert funnel["gate_reason_counts"][0]["reason"].startswith("RR_TOO_LOW")
    assert funnel["latest_trade_time"] == "2026-12-06 12:00:00"

    # Bug #3 check
    debates = tools_read.execute_read_tool("inspect_council_debates", {"cycles": 1})
    assert debates["cycles_scanned"] == 1
    assert len(debates["council_rounds"]) == 1
    rnd = debates["council_rounds"][0]
    assert rnd["timestamp"] == "2026-12-06 15:00:00"
    assert rnd["advisors"][0]["role_id"] == "momentum_lead"
    assert rnd["decisions_summary"]["BTC-USDT-SWAP"]["adopted_role"] == "momentum_lead"

    # Bug #4 check: ts_ms + volume dicts in walk_forward_backtest and _run_portfolio_variant
    candles = _hourly_candle_dicts(100)
    monkeypatch.setattr("scripts.backtest_engine.fetch_okx_candles", lambda _s, **_kw: candles)
    monkeypatch.setattr("scripts.instrument_pool.load_instruments", lambda: [{"instId": "BTC-USDT-SWAP"}])
    wf_res = tools_verify.execute_verify_tool("walk_forward_backtest", {"symbols": ["BTC-USDT-SWAP"], "limit": 100})
    assert wf_res["ok"] is True and wf_res["symbols"] == ["BTC-USDT-SWAP"]

    variant = tools_verify._run_portfolio_variant(
        {"BTC-USDT-SWAP": candles},
        {"ASTRA_RISK_PER_TRADE_RATIO": 0.02, "ASTRA_MIN_RISK_REWARD": 2.0, "ASTRA_MIN_ENTRY_CONFIDENCE": 70.0},
    )
    assert variant["engine"] == "PointInTimeReplayEngine+WalkForward"

    # Bug #4 also prefers MarketReplayWarehouse locally when populated
    wh_file = strategy_replay_jobs._dir().parent / DEFAULT_DB_PATH.name
    wh = MarketReplayWarehouse(wh_file)
    wh.ingest_candles("okx", "BTC-USDT-SWAP", "1h", [
        [c["ts_ms"], c["open"], c["high"], c["low"], c["close"], c["volume"]] for c in candles
    ])
    monkeypatch.setattr("scripts.backtest_engine.fetch_okx_candles", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not fetch network")))
    wf_local = tools_verify.execute_verify_tool("walk_forward_backtest", {"symbols": ["BTC-USDT-SWAP"], "limit": 100})
    assert wf_local["ok"] is True

    # Bug #5 check: deep copy preserves cached row + comparison + token_usage
    job_id = "b" * 32
    replay_dir = strategy_replay_jobs._dir()
    replay_dir.mkdir(parents=True, exist_ok=True)
    raw_job = {
        "id": job_id,
        "account_scope": strategy_replay_jobs.strategy_workbench.account_key(),
        "status": "completed",
        "report": {
            "comparison": {"return_diff_pct": 1.8},
            "arms": [{
                "version_id": "v1",
                "action_counts": {"BUY": 1},
                "token_usage": {"total_tokens": 500},
                "metrics": {"total_return_pct": 3.0, "trades": [{"symbol": "BTC-USDT-SWAP"}], "equity_curve": [[1, 10000]]},
            }],
        },
    }
    (replay_dir / f"{job_id}.json").write_text(json.dumps(raw_job), encoding="utf-8")
    res_rep = tools_verify.execute_verify_tool("get_strategy_replay", {"job_id": job_id})
    assert res_rep["report"]["comparison"] == {"return_diff_pct": 1.8}
    assert res_rep["report"]["arms"][0]["token_usage"] == {"total_tokens": 500}
    assert "trades" not in res_rep["report"]["arms"][0]["metrics"]
    on_disk = strategy_replay_jobs.get_replay_job(job_id)
    assert len(on_disk["report"]["arms"][0]["metrics"]["trades"]) == 1


def test_trace_tools_proposals_rbac_and_engine_closed_loop(monkeypatch, tmp_path):
    from astra_backend import council_manager, dependencies as deps, policy_snapshot, strategy_replay_jobs, strategy_workbench as wb
    from astra_backend.agent import engine, proposals, tools_read, tools_trace, tools_verify, tools_write
    from astra_backend.agent.store import AgentStore
    from astra_backend.policy import archive as policy_archive
    from astra_backend.trace_store import TraceStore

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(deps, "DATA_DIR", tmp_path)
    monkeypatch.setattr(council_manager, "COUNCIL_CONFIG_FILE", tmp_path / "council_config.json")
    monkeypatch.setattr(policy_snapshot, "ARCHIVE_DIR", tmp_path / "policy_archives")
    monkeypatch.setattr(policy_archive, "ARCHIVE_DIR", tmp_path / "policy_archives")
    _mock_llm_env(monkeypatch, profile_override="base")
    monkeypatch.setattr(wb, "account_key", lambda: "okx:demo:loop")
    monkeypatch.setattr(tools_write, "account_key", lambda: "okx:demo:loop")

    seeded = _seed_trace_db(tmp_path, account="okx:demo:loop", version_id="ver_v1")
    monkeypatch.setattr(tools_trace, "get_trace_store", lambda: TraceStore(db_path=seeded["db_path"]))

    # 1. Read-only trace tools
    cycles_res = tools_read.execute_read_tool("trace_cycle_decision", {"limit": 5})
    assert cycles_res["ok"] is True and cycles_res["count"] == 1
    single_cyc = tools_read.execute_read_tool("trace_cycle_decision", {"cycle_id": seeded["cycle_id"]})
    assert single_cyc["ok"] is True and single_cyc["items"][0]["intent_id"] == seeded["intent_id"]

    attr_agg = tools_read.execute_read_tool("trace_trade_attribution", {"strategy_version_id": "ver_v1"})
    assert attr_agg["ok"] is True and attr_agg["total_closed"] == 1
    assert attr_agg["by_symbol"]["BTC-USDT-SWAP"]["wins"] == 1
    attr_pos = tools_read.execute_read_tool("trace_trade_attribution", {"position_uid": seeded["position_uid"]})
    assert attr_pos["ok"] is True and attr_pos["position"]["close_reason"] == "AI_TAKE_PROFIT"

    with monkeypatch.context() as other:
        other.setattr(wb, "account_key", lambda: "okx:live:other")
        assert tools_read.execute_read_tool("trace_cycle_decision", {})["count"] == 0
        assert not tools_read.execute_read_tool("trace_cycle_decision", {"cycle_id": seeded["cycle_id"]})["ok"]
        assert not tools_read.execute_read_tool("trace_trade_attribution", {"position_uid": seeded["position_uid"]})["ok"]
        assert tools_read.execute_read_tool("trace_trade_attribution", {})["total_closed"] == 0

    # 2. Version comparison & replay attribution tools
    v1 = wb.save_version(wb.freeze_draft(wb.StrategyDraft(
        name="V1", mode="llm_portfolio_v2", hypothesis="baseline", prompt_instruction="Rule A",
    )))
    v2 = wb.save_version(wb.freeze_draft(wb.StrategyDraft(
        name="V2", mode="llm_portfolio_v2", parent_version_id=v1["id"], hypothesis="strict", prompt_instruction="Rule B",
    )))
    cmp_res = tools_read.execute_read_tool("compare_strategy_versions", {
        "base_version_id": v1["id"], "target_version_id": v2["id"],
    })
    assert cmp_res["ok"] is True and cmp_res["summary"]["prompt_diff_lines"] >= 2

    job_id = "c" * 32
    replay_dir = strategy_replay_jobs._dir()
    replay_dir.mkdir(parents=True, exist_ok=True)
    (replay_dir / f"{job_id}.json").write_text(json.dumps({
        "id": job_id,
        "account_scope": strategy_replay_jobs.strategy_workbench.account_key(),
        "status": "completed",
        "request": {"version_ids": [v1["id"], v2["id"]], "symbols": ["BTC-USDT-SWAP"]},
        "report": {"arms": [{"version_id": v2["id"], "metrics": {"trades": [
            {"symbol": "BTC-USDT-SWAP", "net_pnl": 55.0, "exit_reason": "AI_CLOSE_MARKET"},
        ]}}]},
    }), encoding="utf-8")
    rep_attr = tools_read.execute_read_tool("get_strategy_replay_attribution", {"job_id": job_id})
    assert rep_attr["ok"] is True and rep_attr["arms"][0]["by_exit_reason"]["AI_CLOSE_MARKET"]["net_pnl_usdt"] == 55.0

    # 3. Summary & Inspector expose strategy_workbench
    summary = tools_read.build_state_summary()
    inspector = tools_read.build_inspector_payload()
    assert summary["strategy_workbench"]["version_count"] == 2
    assert inspector["workbench"]["version_count"] == 2

    # The console no longer starts shadow sessions, even for superadmins.
    assert not hasattr(tools_trace, "execute_shadow_start_tool")

    seen_non_admin_tools: List[str] = []

    async def fake_stream(_runtime, _msgs, tools, temperature=0.2):
        _ = temperature
        seen_non_admin_tools.extend(t["name"] for t in tools)
        yield {"type": "text_delta", "delta": "read only done"}
        yield {"type": "done", "finish_reason": "stop"}

    store = AgentStore(path=tmp_path / "agent.db")
    sess = store.create_session(actor="viewer", title="rbac")
    monkeypatch.setattr(engine, "resolve_agent_llm_runtime", lambda *_a, **_kw: {"model": "mock"})
    monkeypatch.setattr(engine, "stream_llm_turn", fake_stream)
    monkeypatch.setattr(engine, "build_state_summary", lambda: {"ok": True})

    async def _run_non_admin():
        return [ev async for ev in engine.run_agent_chat(store, session_id=sess["id"], user_message="audit", actor="viewer", is_superadmin=False)]

    events = asyncio.run(_run_non_admin())
    assert events[-1]["type"] == "done"
    assert {"get_system_overview", "load_capability"} <= set(seen_non_admin_tools)
    assert len(seen_non_admin_tools) < len(tools_read.READ_TOOL_SCHEMAS)
    assert "dry_run_decision_preview" not in seen_non_admin_tools
    assert "start_shadow_comparison" not in seen_non_admin_tools
    assert not any(name.startswith("propose_") for name in seen_non_admin_tools)

    # 5. Proposal loop: create LLM version -> activate (demo vs live redline) -> rollback -> undo proposal
    monkeypatch.setattr(proposals, "_capture_extra_pre_state", lambda: {
        "strategy_workbench": {
            "account_scope": wb.account_key(),
            "active_version": wb.list_versions(wb.account_key()).get("active_version"),
        },
    })
    prop_item_v3 = tools_write.build_proposal_item("propose_llm_strategy_version", {
        "name": "V3 Agent Candidate",
        "mode": "llm_portfolio_v2",
        "parent_version_id": v2["id"],
        "hypothesis": "Cut whipsaw via stricter pullback",
        "evidence": "Shadow + trace attribution",
        "prompt_instruction": "Rule C pullback only",
        "risk_overrides": {"ASTRA_MIN_RISK_REWARD": 2.5},
    })
    assert prop_item_v3["action"] == "create_version"
    assert any("+Rule C pullback only" in ln for ln in prop_item_v3["unified_diff"])

    p_create = store.create_proposal(sess["id"], "create v3", [prop_item_v3], summary="")
    applied_create = proposals.apply_proposal(store, p_create["id"], actor="superops")
    assert applied_create["proposal"]["status"] == "applied"
    v3_id = next(
        v["id"] for v in wb.list_versions("okx:demo:loop")["versions"] if v["name"] == "V3 Agent Candidate"
    )

    wb.activate("okx:demo:loop", v1["id"], expected=None)
    act_item = tools_write.build_proposal_item("propose_strategy_activation", {
        "version_id": v3_id, "reason": "Promote V3 after evidence",
    })
    assert act_item["high_risk"] is False and act_item["required_phrase"] == ""
    p_act = store.create_proposal(sess["id"], "activate v3", [act_item], summary="")
    proposals.apply_proposal(store, p_act["id"], actor="superops")
    assert wb.active_strategy("okx:demo:loop")["id"] == v3_id

    # Rollback the activation proposal itself via AgentStore
    undone = proposals.rollback_proposal(store, p_act["id"], actor="superops")
    assert undone["ok"] is True
    assert wb.active_strategy("okx:demo:loop")["id"] == v1["id"]

    # Re-activate v2 -> v3 and test multi-step propose_strategy_rollback
    wb.activate("okx:demo:loop", v2["id"], expected=v1["id"])
    wb.activate("okx:demo:loop", v3_id, expected=v2["id"])
    rb_item = tools_write.build_proposal_item("propose_strategy_rollback", {"steps": 2, "reason": "Revert 2 steps to v1"})
    assert rb_item["payload"]["target_version_id"] == v1["id"]
    assert rb_item["high_risk"] is False
    p_rb = store.create_proposal(sess["id"], "rb 2 steps", [rb_item], summary="")
    proposals.apply_proposal(store, p_rb["id"], actor="superops")
    assert wb.active_strategy("okx:demo:loop")["id"] == v1["id"]

    # LIVE account enforces PUBLISH LIVE STRATEGY / ROLLBACK LIVE STRATEGY confirm phrases
    monkeypatch.setattr(wb, "account_key", lambda: "okx:live:loop")
    monkeypatch.setattr(tools_write, "account_key", lambda: "okx:live:loop")
    with pytest.raises(ValueError, match="历史"):
        tools_write.build_proposal_item("propose_strategy_rollback", {"target_version_id": v1["id"]})
    wb.activate("okx:live:loop", v1["id"], expected=None)
    # Live publish hard gate blocks activation when neither replay nor shadow evidence exists.
    with pytest.raises(ValueError, match="live_requires_evidence"):
        tools_write.build_proposal_item("propose_strategy_activation", {"version_id": v3_id, "reason": "Go live"})
    from astra_backend import strategy_review as sr_mod
    monkeypatch.setattr(sr_mod, "get_shadow_report", lambda acc: {
        "account_key": acc,
        "candidate_version_id": v3_id,
        "session_id": "sh-live-loop",
        "started_at_ms": 1_770_000_000_000,
        "last_step_at_ms": 1_770_003_600_000,
        "cycles_evaluated": 8,
        "virtual_return_pct": 0.5,
        "max_drawdown_pct": 0.2,
        "divergence_count": 0,
    })
    live_act = tools_write.build_proposal_item("propose_strategy_activation", {"version_id": v3_id, "reason": "Go live"})
    assert live_act["high_risk"] is True
    assert live_act["required_phrase"] == "PUBLISH LIVE STRATEGY"
    p_live = store.create_proposal(sess["id"], "live act", [live_act], summary="")
    with pytest.raises(ValueError, match="PUBLISH LIVE STRATEGY"):
        proposals.apply_proposal(store, p_live["id"], actor="superops", confirmations={live_act["id"]: "WRONG"})
    proposals.apply_proposal(
        store,
        p_live["id"],
        actor="superops",
        confirmations={live_act["id"]: "PUBLISH LIVE STRATEGY"},
    )
    assert wb.active_strategy("okx:live:loop")["id"] == v3_id

    live_rb = tools_write.build_proposal_item("propose_strategy_rollback", {
        "target_version_id": v1["id"], "reason": "Emergency revert",
    })
    assert live_rb["high_risk"] is True
    assert live_rb["required_phrase"] == "ROLLBACK LIVE STRATEGY"


def test_gate_review_filters_account_version_time_and_outcome(tmp_path):
    from datetime import datetime, timezone
    from astra_backend.trace.market_context import gate_review
    from astra_backend.trace_store import TraceStore

    store = TraceStore(tmp_path / "review.db")
    now = datetime(2026, 12, 28, 1, tzinfo=timezone.utc)
    for offset, account, version, status in [
        (0, "a", "v1", "blocked"), (-86400, "a", "v1", "rejected"),
        (-1, "a", "v1", "filled"), (-2, "a", "v2", "blocked"),
        (-3, "b", "v1", "blocked"), (1, "a", "v1", "blocked"),
    ]:
        cid = store.record_cycle(account_key=account, venue="okx", environment="demo",
                                 trigger_type="scheduled", strategy_version_id=version,
                                 as_of_ms=(int(now.timestamp()) + offset) * 1000)
        store.upsert_decision_items(cid, [{"item_kind": "entry", "inst_id": "BTC", "action": "WAIT",
                                           "status": status, "reject_stage": "gate", "reject_code": "risk"}])
    assert gate_review(store, "a", "v1", now=now) == [
        {"stage": "gate", "code": "risk", "today": 1, "yesterday": 1, "week": 1, "last_week": 1}
    ]
    assert gate_review(store, "a", now=now)[0]["week"] == 2
