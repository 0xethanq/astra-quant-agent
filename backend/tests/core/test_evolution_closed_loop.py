"""Tests for continuous validation: live evidence gate, post-publish observation, and 6-dim AI scorecard."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import time

from fastapi.testclient import TestClient
import pytest

from astra_backend import evolution_eval, risk_incidents, strategy_review, strategy_workbench, trace_store as trace_store_mod
from astra_backend.admin_auth import AdminAuthStore
from astra_backend.agent import capabilities
from astra_backend.agent.tools_read import execute_read_tool
from astra_backend.execution.risk_tiers import cycle_policy
from astra_backend.strategy_clone import CloneCandidateRequest, clone_strategy_version
from astra_backend.strategy_hub import import_package
from astra_backend.strategy_hub.exporter import _starter_packages
from astra_backend.trace.post_publish_chain import build_runtime_diagnostics
from astra_backend.trace_store import TraceStore
from astra_gateway.store import GatewayStore
from scripts import okx_runtime


def _create_pure_ai_version(name: str, parent_id: str | None = None) -> dict:
    if parent_id is None:
        pkg = _starter_packages()[0]
        imp = import_package(pkg)
        parent_id = imp["imported_id"]
    return clone_strategy_version(
        CloneCandidateRequest(parent_version_id=parent_id, name=name, hypothesis=f"test {name}")
    )


def test_live_account_requires_replay_or_shadow_evidence_while_demo_remains_permissive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(strategy_review, "get_shadow_report", lambda _: None)
    monkeypatch.setattr(strategy_workbench, "resolve_strategy_model", lambda *a, **k: {"id": "gpt-4o"})
    ver = _create_pure_ai_version("cand-v1")

    demo_acc = "okx:demo:acct-gate"
    monkeypatch.setattr(strategy_workbench, "account_key", lambda: demo_acc)
    demo_rev = strategy_review.strategy_review(demo_acc, ver["id"], None)
    assert demo_rev["verdict"]["environment_policy"] == "demo_permissive"
    assert demo_rev["verdict"]["status"] == "needs_evidence"
    assert "live_requires_evidence" not in demo_rev["gaps"]
    strategy_review.activate_reviewed(
        demo_acc, ver["id"], expected=None, actor="admin", reason="demo test",
        job_id=None, review_id=demo_rev["review_id"],
    )

    live_acc = "okx:live:acct-gate"
    monkeypatch.setattr(strategy_workbench, "account_key", lambda: live_acc)
    live_rev = strategy_review.strategy_review(live_acc, ver["id"], None)
    assert live_rev["verdict"]["environment_policy"] == "live_strict"
    assert live_rev["verdict"]["status"] == "reject"
    assert "live_requires_evidence" in live_rev["verdict"]["blocking_gaps"]
    with pytest.raises(strategy_workbench.StrategyChanged, match="live_requires_evidence"):
        strategy_review.activate_reviewed(
            live_acc, ver["id"], expected=None, actor="admin", reason="unverified live",
            job_id=None, review_id=live_rev["review_id"],
        )

    # Once shadow evidence exists for this live account & candidate, hard live block clears.
    monkeypatch.setattr(
        strategy_review,
        "get_shadow_report",
        lambda acc: {
            "account_key": acc,
            "candidate_version_id": ver["id"],
            "session_id": "sh-1",
            "started_at_ms": 1_770_000_000_000,
            "last_step_at_ms": 1_770_003_600_000,
            "cycles_evaluated": 12,
            "virtual_return_pct": 1.2,
            "max_drawdown_pct": 0.4,
            "divergence_count": 0,
        },
    )
    live_rev_shadow = strategy_review.strategy_review(live_acc, ver["id"], None)
    assert "live_requires_evidence" not in live_rev_shadow["gaps"]
    assert live_rev_shadow["verdict"]["status"] == "needs_evidence"
    res = strategy_review.activate_reviewed(
        live_acc, ver["id"], expected=None, actor="admin", reason="shadow validated",
        job_id=None, review_id=live_rev_shadow["review_id"],
    )
    assert res["to_version"] == ver["id"]


def test_post_publish_observation_baseline_comparison_and_rollback_advisory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    trace_db = tmp_path / "astra_trace.db"
    monkeypatch.setenv("ASTRA_TRACE_DB", str(trace_db))
    env = okx_runtime.OKXEnvironment("demo", "acct-obs", "s", "p")
    monkeypatch.setattr(okx_runtime, "current_environment", lambda: env)
    monkeypatch.setattr(strategy_workbench, "resolve_strategy_model", lambda *a, **k: {"id": "gpt-4o"})

    account = env.identity
    monkeypatch.setattr(strategy_workbench, "account_key", lambda: account)
    v1 = _create_pure_ai_version("base-v1")
    v2 = _create_pure_ai_version("cand-v2", parent_id=v1["id"])
    strategy_workbench.activate(account, v1["id"], expected=None, actor="admin", reason="init")
    strategy_workbench.activate(account, v2["id"], expected=v1["id"], actor="admin", reason="upgrade")

    store = TraceStore(trace_db)
    now_ms = time.time_ns() // 1_000_000
    act_ms = now_ms - 7_200_000

    # Baseline version history (low slippage 4 bps)
    store.upsert_order_intent(
        client_order_id="cl-base-1", intent_id="i-b1", cycle_id="c-b1",
        account_key=env.identity, venue="okx", environment="demo",
        strategy_version_id=v1["id"], inst_id="BTC-USDT-SWAP", side="buy", order_type="limit",
        slippage_bps=4.0, filled_sz=1.0, state="filled", created_ms=act_ms - 86_400_000, filled_ms=act_ms - 86_399_000,
    )
    b_uid = store.open_or_resolve_position(
        account_key=env.identity, venue="okx", environment="demo", inst_id="BTC-USDT-SWAP", pos_side="long",
        open_ts_ms=act_ms - 86_400_000, open_px=100.0, initial_sz=1.0, strategy_version_id=v1["id"],
    )
    store.close_position_lifecycle(b_uid, close_ts_ms=act_ms - 80_000_000, close_px=102.0, net_pnl=10.0)

    # 0 post-publish trades -> observing
    obs_early = evolution_eval.build_post_publish_observation(
        account, trace_store=store, activation_ms=act_ms, active_version=v2["id"],
        baseline_version=v1["id"], loaded_status="confirmed", anomalies=[], stage_counts={}, now_ms=now_ms,
    )
    assert obs_early["status"] == "observing"
    assert obs_early["sample_sufficient"] is False
    assert obs_early["auto_rollback_disabled"] is True

    # Add 3 healthy post-publish trades with 6 bps slippage -> healthy
    for idx in range(3):
        t_ord = act_ms + (idx + 1) * 600_000
        store.upsert_order_intent(
            client_order_id=f"cl-new-{idx}", intent_id=f"i-n{idx}", cycle_id=f"c-n{idx}",
            account_key=env.identity, venue="okx", environment="demo",
            strategy_version_id=v2["id"], inst_id="BTC-USDT-SWAP", side="buy", order_type="limit",
            slippage_bps=6.0, filled_sz=1.0, fee_usdt=-0.2, state="filled", created_ms=t_ord, filled_ms=t_ord + 800,
        )
        uid = store.open_or_resolve_position(
            account_key=env.identity, venue="okx", environment="demo", inst_id="BTC-USDT-SWAP", pos_side="long",
            open_ts_ms=t_ord + 800, open_px=100.0, initial_sz=1.0, strategy_version_id=v2["id"],
        )
        store.close_position_lifecycle(
            uid, close_ts_ms=t_ord + 300_000, close_px=101.5, open_fee=-0.2, close_fee=-0.2, net_pnl=5.0,
        )

    obs_ok = evolution_eval.build_post_publish_observation(
        account, trace_store=store, activation_ms=act_ms, active_version=v2["id"],
        baseline_version=v1["id"], loaded_status="confirmed", anomalies=[], stage_counts={}, now_ms=now_ms,
    )
    assert obs_ok["status"] == "healthy"
    assert obs_ok["sample_sufficient"] is True
    assert obs_ok["baseline_comparison"]["slippage_delta_bps"] == "2.00"

    # Trigger a severe risk incident AFTER publish -> rollback_advised (never auto-closes)
    policy = cycle_policy("health_protection", False, False)
    risk_incidents.record_cycle(env, dict(policy, clean=False), at_ms=int(time.time() * 1000) + 1_000)

    diag = build_runtime_diagnostics(account, trace_store=store, limit=6)
    obs = diag["post_publish_observation"]
    assert obs["status"] == "rollback_advised"
    assert "severe_risk_incident_post_publish" in obs["rollback_reasons"]
    assert obs["rollback_target"] == v1["id"]
    assert obs["auto_rollback_disabled"] is True
    assert "severe_risk_incident_post_publish" in diag["anomalies"]


def test_evolution_scorecard_api_and_agent_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from astra_backend import app as app_module
    from astra_backend.routers.strategy import workbench as wb_router

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    trace_db = tmp_path / "astra_trace.db"
    gw_db = tmp_path / "astra_gateway.db"
    monkeypatch.setenv("ASTRA_TRACE_DB", str(trace_db))
    monkeypatch.setenv("ASTRA_GATEWAY_DB", str(gw_db))
    env = okx_runtime.OKXEnvironment("demo", "acct-score", "s", "p")
    monkeypatch.setattr(okx_runtime, "current_environment", lambda: env)
    account = env.identity
    monkeypatch.setattr(wb_router, "account_key", lambda: account)
    monkeypatch.setattr(strategy_workbench, "account_key", lambda: account)

    store = TraceStore(trace_db)
    monkeypatch.setattr(wb_router, "get_trace_store", lambda: store)
    monkeypatch.setattr(trace_store_mod, "get_trace_store", lambda: store)
    now_ms = time.time_ns() // 1_000_000
    store.upsert_order_intent(
        client_order_id="cl-s1", intent_id="i-s1", cycle_id="c-s1",
        account_key=env.identity, venue="okx", environment="demo",
        inst_id="ETH-USDT-SWAP", side="buy", order_type="limit",
        slippage_bps=8.0, filled_sz=1.0, fee_usdt=-0.3, state="filled",
        created_ms=now_ms - 5_000, filled_ms=now_ms - 4_000,
    )
    gw = GatewayStore(gw_db)
    gw.record_model_call(dict(
        caller="brain", model="gpt-4o", reasoning_effort="", status="success",
        started_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ"), duration_ms=250,
        input_chars=10, output_chars=20, prompt_fingerprint="fp", prompt_transport="test",
        input_tokens=1000, output_tokens=200, cached_tokens=0, cache_status="", usage_keys="", error_type="",
    ))

    auth_store = AdminAuthStore(tmp_path / "admin.db")
    auth_store.initialize_from_legacy("InitialAdmin123456")
    monkeypatch.setattr(app_module, "admin_auth", auth_store)
    client = TestClient(app_module.app)
    try:
        url = "/api/v1/admin/strategy-workbench/evolution-scorecard"
        assert client.get(url).status_code in (401, 403)
        token = auth_store.login("admin", "InitialAdmin123456")["session_token"]
        headers = {"X-Astra-Session": token}
        assert client.get(url, headers=headers, params={"window": "bad"}).status_code == 422
        assert client.get(url, headers=headers, params={"extra": "nope"}).status_code == 422

        resp = client.get(url, headers=headers, params={"window": "7d"})
        assert resp.status_code == 200
        assert "no-store" in resp.headers["cache-control"]
        body = resp.json()
        assert body["execution_drag"]["slippage"]["avg_bps"] == "8.00"
        assert body["execution_drag"]["fill_wait"]["avg_ms"] == 1000
        assert body["model_reliability"]["calls"] == 1
        assert body["model_reliability"]["scope"] == "instance_wide"
        assert body["evidence_discipline"]["separates_realized_from_counterfactual"] is True
        assert "small_closed_trade_sample" in body["evidence_discipline"]["limitations"]
    finally:
        client.close()

    tool_res = execute_read_tool("inspect_evolution_scorecard", {"window": "7d"})
    assert tool_res["ok"] is True
    assert tool_res["scorecard"]["account_scope"] == account
    tb = capabilities.Toolbox("analysis", False, "请评估最近策略发布后的进化记分卡和回滚风险")
    assert "inspect_evolution_scorecard" in {s["name"] for s in tb.tools}
