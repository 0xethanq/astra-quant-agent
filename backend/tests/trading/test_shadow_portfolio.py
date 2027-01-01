"""Regression tests for 2.3.0 multi-strategy parallel shadow portfolio, 3 official starters, and reviewed strategy activation."""
from __future__ import annotations

from unittest.mock import patch

import pytest


def _seed_versions(wb, account: str, count: int = 6) -> list[str]:
    ids: list[str] = []
    for idx in range(count):
        cadence = 60 if idx % 2 == 0 else 240
        ver = wb.save_version({
            "name": f"Suite {idx}",
            "mode": "llm_portfolio_v2",
            "schema_version": "llm_portfolio_v2",
            "cadence_minutes": cadence,
            "exit_policy": "managed",
            "counter_4h_policy": "llm_decides",
            "model_mode": "follow_active",
            "model_binding": {"model": "test-model", "provider_id": "test"},
            "prompt_snapshot": {"id": "p1", "trading_system": f"sys {idx}"},
        })
        ids.append(ver["id"])
    return ids


def test_shadow_portfolio_master_toggle_preserves_selection_and_cadence_throttling(tmp_path, monkeypatch):
    from astra_backend import shadow_portfolio as sp
    from astra_backend import strategy_workbench as wb
    from astra_backend.sandbox.data_warehouse import MarketReplayWarehouse
    from astra_backend.shadow_runner import step_shadow_for_account

    sv_path = tmp_path / "strategy_versions.json"
    state_dir = tmp_path / "shadow_runs"
    wh = MarketReplayWarehouse(tmp_path / "wh.db")
    account = "okx:demo:acct_shadow_test"

    monkeypatch.setattr(wb, "_path", lambda: sv_path)
    monkeypatch.setattr(wb, "account_key", lambda: account)
    monkeypatch.setattr(
        wb,
        "resolve_strategy_model",
        lambda _v: {"model": "test-model", "provider_id": "test", "api_key": "sk-test"},
    )

    vids = _seed_versions(wb, account, count=6)
    wb.activate(account, vids[0], expected=None, actor="admin", reason="init")

    # Cannot select active primary as shadow
    with pytest.raises(ValueError, match="Active primary strategy"):
        sp.update_shadow_portfolio(
            account,
            enabled=True,
            selected_version_ids=[vids[0], vids[1]],
            state_dir=state_dir,
        )

    # Select 2 shadow suites (vids[1]=240m, vids[2]=60m) with master toggle OFF
    view_off = sp.update_shadow_portfolio(
        account,
        enabled=False,
        selected_version_ids=[vids[1], vids[2]],
        initial_equity=12_000.0,
        max_daily_cost_usd=2.5,
        actor="admin",
        state_dir=state_dir,
    )
    assert view_off["portfolio"]["enabled"] is False
    assert view_off["portfolio"]["selected_version_ids"] == [vids[1], vids[2]]
    assert len(view_off["arms"]) == 2
    assert all(a["effective_status"] == "paused_by_master" for a in view_off["arms"])

    calls: list[str] = []

    def _fake_llm(**_kw):
        calls.append("hit")
        return (
            {"macro_assessment": "ok", "decisions": {"BTC-USDT-SWAP": {"action": "WAIT"}}},
            {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150, "estimated_cost_usd": 0.05},
        )

    factors = [{"instId": "BTC-USDT-SWAP", "name": "BTC", "price": 60_000.0, "open": 59_900.0, "high": 60_100.0, "low": 59_800.0}]

    # Master switch OFF => zero LLM calls
    res_off = step_shadow_for_account(
        account,
        all_factors=factors,
        live_equity_usdt=10_000.0,
        as_of_ms=1_700_000_000_000,
        state_dir=state_dir,
        warehouse=wh,
        llm_call_fn=_fake_llm,
    )
    assert res_off is None
    assert calls == []

    # Turn master switch ON => first tick evaluates both arms (1 call each)
    view_on = sp.toggle_shadow_portfolio(account, True, actor="admin", state_dir=state_dir)
    assert view_on["portfolio"]["enabled"] is True
    assert view_on["portfolio"]["selected_version_ids"] == [vids[1], vids[2]]

    t0 = 1_700_000_000_000
    res_t0 = step_shadow_for_account(
        account,
        all_factors=factors,
        live_equity_usdt=10_000.0,
        as_of_ms=t0,
        state_dir=state_dir,
        warehouse=wh,
        llm_call_fn=_fake_llm,
    )
    assert res_t0 is not None
    assert len(res_t0["arms"]) == 2
    assert len(calls) == 2

    # 15 minutes later: NEITHER 60m nor 240m arm is due for LLM call (mark-to-market only)
    calls.clear()
    res_t15 = step_shadow_for_account(
        account,
        all_factors=factors,
        live_equity_usdt=10_050.0,
        as_of_ms=t0 + 15 * 60_000,
        state_dir=state_dir,
        warehouse=wh,
        llm_call_fn=_fake_llm,
    )
    assert res_t15 is not None
    assert calls == []
    assert all(a["llm_evaluated"] is False for a in res_t15["arms"])

    # 60 minutes later: only the 60m arm (vids[2]) evaluates LLM; 240m arm (vids[1]) still skips
    calls.clear()
    res_t60 = step_shadow_for_account(
        account,
        all_factors=factors,
        live_equity_usdt=10_100.0,
        as_of_ms=t0 + 60 * 60_000,
        state_dir=state_dir,
        warehouse=wh,
        llm_call_fn=_fake_llm,
    )
    assert res_t60 is not None
    assert len(calls) == 1
    by_arm = {a["arm_id"]: a for a in res_t60["arms"]}
    assert by_arm[vids[2]]["llm_evaluated"] is True
    assert by_arm[vids[1]]["llm_evaluated"] is False

    # Uncheck vids[1] -> status paused (history preserved), then re-check -> resumed with prior cycles
    sp.update_shadow_portfolio(account, selected_version_ids=[vids[2]], state_dir=state_dir)
    v_paused = sp.get_shadow_portfolio_view(account, state_dir=state_dir)
    arm1_paused = next(a for a in v_paused["arms"] if a["arm_id"] == vids[1])
    assert arm1_paused["status"] == "paused"
    assert arm1_paused["cycles_evaluated"] == 1

    sp.update_shadow_portfolio(account, selected_version_ids=[vids[1], vids[2]], state_dir=state_dir)
    v_resumed = sp.get_shadow_portfolio_view(account, state_dir=state_dir)
    arm1_resumed = next(a for a in v_resumed["arms"] if a["arm_id"] == vids[1])
    assert arm1_resumed["status"] == "active"
    assert arm1_resumed["cycles_evaluated"] == 1

    # Reset arm clears cycles & virtual equity
    reset_rep = sp.reset_shadow_arm(account, vids[2], initial_equity=15_000.0, state_dir=state_dir)
    assert reset_rep["cycles_evaluated"] == 0
    assert reset_rep["initial_equity"] == 15_000.0


def test_shadow_portfolio_primary_switch_and_daily_budget_halt(tmp_path, monkeypatch):
    from astra_backend import shadow_portfolio as sp
    from astra_backend import strategy_workbench as wb
    from astra_backend.sandbox.data_warehouse import MarketReplayWarehouse
    from astra_backend.shadow_runner import step_shadow_for_account

    sv_path = tmp_path / "strategy_versions.json"
    state_dir = tmp_path / "shadow_runs"
    wh = MarketReplayWarehouse(tmp_path / "wh.db")
    account = "okx:live:acct_switch"

    monkeypatch.setattr(wb, "_path", lambda: sv_path)
    monkeypatch.setattr(wb, "account_key", lambda: account)
    monkeypatch.setattr(
        wb,
        "resolve_strategy_model",
        lambda _v: {"model": "test-model", "provider_id": "test", "api_key": "sk-test"},
    )

    vids = _seed_versions(wb, account, count=3)
    wb.activate(account, vids[0], expected=None, actor="admin", reason="init")
    sp.update_shadow_portfolio(
        account,
        enabled=True,
        selected_version_ids=[vids[1]],
        max_daily_cost_usd=0.2,
        state_dir=state_dir,
    )

    # Simulate daily budget reached
    sp.record_daily_shadow_cost(account, 0.25, now_ms=1_700_000_000_000, state_dir=state_dir)
    cfg = sp.get_shadow_portfolio_config(account, state_dir=state_dir, now_ms=1_700_000_000_000)
    assert cfg["daily_budget_halted"] is True

    calls: list[int] = []
    factors = [{"instId": "BTC-USDT-SWAP", "name": "BTC", "price": 60_000.0}]
    res_halted = step_shadow_for_account(
        account,
        all_factors=factors,
        as_of_ms=1_700_000_000_000,
        state_dir=state_dir,
        warehouse=wh,
        llm_call_fn=lambda **_kw: (calls.append(1) or {}, {}),
    )
    assert res_halted is not None
    assert calls == []
    assert res_halted["arms"][0]["llm_evaluated"] is False

    # Promote vids[1] to primary and move old primary vids[0] into shadow
    wb.activate(account, vids[1], expected=vids[0], actor="admin", reason="direct_switch")
    view = sp.handle_primary_strategy_switch(
        account,
        vids[0],
        vids[1],
        move_old_to_shadow=True,
        actor="admin",
        state_dir=state_dir,
    )
    assert vids[1] not in view["portfolio"]["selected_version_ids"]
    assert vids[0] in view["portfolio"]["selected_version_ids"]
    arm_promoted = next(a for a in view["arms"] if a["arm_id"] == vids[1])
    assert arm_promoted["status"] == "promoted"


def test_three_official_starter_suites_validate_and_install_idempotently(tmp_path, monkeypatch):
    from astra_backend import strategy_workbench as wb
    from astra_backend.strategy_hub import ImportOptions, client_capabilities_payload, import_package, inspect_package

    sv_path = tmp_path / "strategy_versions.json"
    monkeypatch.setattr(wb, "_path", lambda: sv_path)

    caps = client_capabilities_payload()
    starters = [p for p in caps["starter_packages"] if p.get("kind") == "strategy"]
    pkg_ids = {p["package_id"] for p in starters}
    assert pkg_ids == {
        "astra-official/ai-volatility-squeeze",
        "astra-official/ai-trend-swing",
        "astra-official/ai-defensive-4h",
    }

    opts = ImportOptions(apply_advisory_risk=True, import_embedded_prompt=True, reuse_existing=True)
    first_ids: list[str] = []
    for pkg in starters:
        rep = inspect_package(pkg, opts)
        assert rep["ok"] is True, rep["errors"]
        res = import_package(pkg, opts, actor="admin", origin="file")
        assert res["ok"] is True
        first_ids.append(res["imported_id"])

    # Re-importing with reuse_existing=True returns the exact same IDs without duplicating
    for pkg, expected_id in zip(starters, first_ids):
        res2 = import_package(pkg, opts, actor="admin", origin="file")
        assert res2["reused_existing"] is True
        assert res2["imported_id"] == expected_id


def test_live_strategy_review_still_requires_evidence_with_parallel_shadows(tmp_path, monkeypatch):
    from astra_backend import strategy_review as sr
    from astra_backend import strategy_workbench as wb

    sv_path = tmp_path / "strategy_versions.json"
    account = "okx:live:acct_no_gate"
    monkeypatch.setattr(wb, "_path", lambda: sv_path)
    monkeypatch.setattr(wb, "account_key", lambda: account)
    monkeypatch.setattr(
        wb,
        "resolve_strategy_model",
        lambda _v: {"model": "test-model", "provider_id": "test", "api_key": "sk-test"},
    )
    with patch("astra_backend.shadow_runner.get_shadow_report", return_value=None):
        vids = _seed_versions(wb, account, count=2)
        rev = sr.strategy_review(account, vids[0], job_id=None)
        assert "live_requires_evidence" in rev["gaps"]
        assert rev["verdict"]["status"] == "reject"
        with pytest.raises(wb.StrategyChanged, match="live_requires_evidence"):
            sr.activate_reviewed(
                account, vids[0], expected=None, actor="admin", reason="operator_choice",
                job_id=None, review_id=rev["review_id"],
            )


@pytest.fixture
def portfolio_env(tmp_path, monkeypatch):
    from astra_backend import shadow_runner as sr, strategy_workbench as wb
    from astra_backend.routers.strategy import workbench as route

    account = "okx:demo:portfolio"
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(wb, "resolve_strategy_model", lambda v: {"model": "test"})
    monkeypatch.setattr(route, "account_key", lambda: account)
    monkeypatch.setattr(route, "require_superadmin", lambda s: {"username": "admin"})
    monkeypatch.setattr(route, "audit_record", lambda *a: None)
    a, b, c = _seed_versions(wb, account, 3)
    wb.activate(account, a, expected=None, actor="admin")
    calls = []

    def model(**kwargs):
        calls.append(kwargs)
        return {"decisions": {}}, {"prompt_tokens": 100, "completion_tokens": 50, "cost_usd": 0.08}

    def step(call=model):
        return sr.step_shadow_for_account(
            account, all_factors=[{"instId": "BTC-USDT-SWAP", "price": 60000}], llm_call_fn=call,
        )

    return account, a, b, c, calls, step


def test_legacy_single_appears_in_selection_and_honors_master(portfolio_env):
    from astra_backend import shadow_portfolio as sp, shadow_runner as sr
    acct, _, b, _, calls, step = portfolio_env
    session = sr.start_shadow_session(acct, b)
    view = sp.get_shadow_portfolio_view(acct)
    assert view["portfolio"]["enabled"]
    assert view["portfolio"]["selected_version_ids"] == [b]
    assert view["arms"][0]["session_id"] == session["session_id"]
    sp.toggle_shadow_portfolio(acct, False)
    assert step() is None and not calls
    sp.toggle_shadow_portfolio(acct, True)
    assert len(step()["arms"]) == 1 and len(calls) == 1


def test_daily_reservation_before_parallel_dispatch(portfolio_env):
    from astra_backend import shadow_portfolio as sp
    acct, _, b, c, calls, step = portfolio_env
    sp.update_shadow_portfolio(acct, enabled=True, selected_version_ids=[b, c], max_daily_cost_usd=0.1)
    step()
    assert len(calls) == 1
    arms = sp.get_shadow_portfolio_view(acct)["arms"]
    assert sorted(a["cycles_evaluated"] for a in arms) == [0, 1]
    assert next(a for a in arms if a["cycles_evaluated"] == 0)["last_llm_eval_at_ms"] is None
    assert sp.get_shadow_portfolio_config(acct)["daily_cost_spent_usd"] == 0.08


def test_activation_replay_after_switch_back_and_promoted_reset(portfolio_env, monkeypatch):
    from astra_backend import shadow_portfolio as sp, strategy_workbench as wb
    from astra_backend.routers.strategy import workbench as route
    from astra_backend.strategy_review import Activation, strategy_review
    acct, a, b, *_ = portfolio_env
    sp.update_shadow_portfolio(acct, enabled=True, selected_version_ids=[b])
    monkeypatch.setattr(wb, "account_key", lambda: acct)
    first = Activation(account_scope=acct, expected_version=a, version_id=b,
                       review_id=strategy_review(acct, b, None)["review_id"],
                       move_previous_to_shadow=True, idempotency_key="first")
    route.activate_version(first, "session")
    assert sp.reset_shadow_arm(acct, b)["status"] == "promoted"
    wb.activate(acct, a, expected=b, move_previous_to_shadow=True)
    replay = route.activate_version(first, "session")
    assert replay["active_version"] == a
    assert replay["shadow_portfolio"]["portfolio"]["selected_version_ids"] == [b]
    wb.rollback_to_version(acct, expected=a)
    assert sp.get_shadow_portfolio_config(acct)["selected_version_ids"] == []


def test_background_deadline_does_not_lose_charge(portfolio_env, monkeypatch):
    import threading
    from astra_backend import shadow_portfolio as sp, shadow_runner as sr
    acct, _, b, _, _, step = portfolio_env
    sp.update_shadow_portfolio(acct, enabled=True, selected_version_ids=[b])
    started, release, done = threading.Event(), threading.Event(), threading.Event()
    original = sr._step_single_session_file

    def observe(*args, **kwargs):
        try:
            return original(*args, **kwargs)
        finally:
            done.set()

    def delayed(**kwargs):
        started.set()
        assert release.wait(3)
        return {}, {"prompt_tokens": 1, "completion_tokens": 1, "cost_usd": 0.08}

    monkeypatch.setattr(sr, "_step_single_session_file", observe)
    monkeypatch.setattr(sr, "SHADOW_STEP_TIMEOUT", 0.05)
    try:
        assert step(delayed) is None
        assert started.wait(2)
        assert not done.is_set()
        assert sp.get_shadow_portfolio_view(acct)["arms"][0]["effective_status"] == "waiting_evaluation"
    finally:
        release.set()
    assert done.wait(3)
    assert sp.get_shadow_portfolio_config(acct)["daily_cost_spent_usd"] == 0.08


def test_shadow_route_auth_and_stale_delete(portfolio_env, monkeypatch):
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient
    from astra_backend import shadow_portfolio as sp
    from astra_backend.routers.strategy import shadow
    acct, _, b, *_ = portfolio_env
    other = "okx:demo:other"
    for scope in (acct, other):
        sp.update_shadow_portfolio(scope, enabled=True, selected_version_ids=[b])
    monkeypatch.setattr(shadow, "account_key", lambda: other)

    def authorize(token):
        if token != "root":
            raise HTTPException(status_code=403 if token else 401)
        return {"username": "admin"}

    monkeypatch.setattr(shadow, "require_superadmin", authorize)
    app = FastAPI()
    app.include_router(shadow.router)
    client = TestClient(app)
    url = f"{shadow.router.prefix}/arms/{b}"
    root = {"X-Astra-Session": "root"}
    assert client.delete(url, params={"account_scope": acct}).status_code == 401
    assert client.delete(url, params={"account_scope": acct}, headers={"X-Astra-Session": "reader"}).status_code == 403
    assert client.delete(url, headers=root).status_code == 422
    assert client.delete(url, params={"account_scope": acct}, headers=root).status_code == 409
    assert client.put(shadow.router.prefix + "/portfolio", headers=root,
                      json={"account_scope": other, "expected_revision": 0}).status_code == 409
    assert sp.get_shadow_portfolio_config(other)["selected_version_ids"] == [b]


@pytest.mark.parametrize("local_cap,expected", [(10, 9), (5, 5)])
def test_primary_risk_does_not_constrain_shadow(portfolio_env, tmp_path, local_cap, expected):
    from astra_backend.policy.io import _atomic_write_json
    from astra_backend.strategy_workbench_risk import applied_strategy_risk, resolved_suite_version, resolve_version_risk_dict
    from astra_backend.shadow_report import _default_shadow_risk
    acct = portfolio_env[0]
    key = "ASTRA_MAX_LEVERAGE"
    _atomic_write_json(tmp_path / "trading_settings.json", {key: str(local_cap)})
    with applied_strategy_risk(acct, {"suite": {"revision": 1}, "risk_snapshot": {key: 2, "ASTRA_MIN_LEVERAGE": 1}}):
        shadow = resolved_suite_version({"suite": {"revision": 1}, "risk_snapshot": {key: 9}}, acct)
        risk, _ = resolve_version_risk_dict(_default_shadow_risk(2), shadow, universe_size=2, apply_replay_limits=False)
        assert risk["leverage"] == expected


def test_comparison_uses_matching_samples_and_closed_trades_only(tmp_path):
    from astra_backend.shadow_comparison import compare, record_baseline, DAY
    for ts, equity in [(1, 90), (DAY, 100), (2 * DAY, 110)]:
        record_baseline(tmp_path, "main", ts, equity)
    sessions = {"b": {"equity_curve": [{"ts_ms": DAY, "equity": 200}, {"ts_ms": 2 * DAY, "equity": 240}],
                      "adapter_state": {"trades": [{"ts_ms": DAY, "net_pnl": -1}, {"ts_ms": DAY + 1, "net_pnl": 3}]}}}
    result = compare(tmp_path, "main", sessions, window="24h", now_ms=2 * DAY)
    assert result["start_ms"] == DAY
    assert result["rows"]["primary"]["return_pct"] == 10
    assert result["rows"]["b"]["alpha_pct"] == 10
    assert result["rows"]["b"]["win_rate"] == 100
    assert result["ranking"] == ["b"]


def test_worker_discards_stale_account_and_processes_latest_once(portfolio_env, monkeypatch):
    from astra_backend import shadow_worker as worker, shadow_portfolio as sp
    acct, _, b, *_ = portfolio_env
    sp.update_shadow_portfolio(acct, enabled=True, selected_version_ids=[b])
    queued = []
    monkeypatch.setattr(worker, "account_key", lambda: acct)
    monkeypatch.setattr(worker, "step_shadow_for_account", lambda **kwargs: queued.append(kwargs))
    args = dict(all_factors=[{"instId": "BTC-USDT-SWAP"}], live_equity_usdt=100, live_brain_cache={})
    for ts in (1, 2):
        assert worker.enqueue_snapshot(acct, as_of_ms=ts, **args)
    assert not queued
    worker.consume_snapshot(acct, 3)
    worker.consume_snapshot(acct, 4)
    assert [row["as_of_ms"] for row in queued] == [2]
    assert worker.enqueue_snapshot(acct, as_of_ms=5, **args)
    monkeypatch.setattr(worker, "account_key", lambda: "other")
    worker.consume_snapshot(acct, 6)
    assert len(queued) == 1


def test_legacy_http_writes_share_selection_and_reject_account_switch(portfolio_env):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from astra_backend import shadow_portfolio as sp
    from astra_backend.routers.strategy import workbench as route

    acct, a, b, c, _, step = portfolio_env
    app = FastAPI()
    app.include_router(route.router)
    client = TestClient(app)
    base = route.router.prefix + "/shadow"
    sp.update_shadow_portfolio(acct, enabled=True, selected_version_ids=[b])
    assert client.post(base + "/start", json={"candidate_version_id": c}).status_code == 422
    assert client.post(base + "/start", json={"candidate_version_id": a, "account_scope": acct}).status_code == 400
    assert client.post(base + "/start", json={"candidate_version_id": c, "account_scope": acct}).status_code == 200
    assert sp.get_shadow_portfolio_config(acct)["selected_version_ids"] == [b, c]
    assert len(step()["arms"]) == 2
    assert client.post(base + "/stop", params={"account_scope": "other"}).status_code == 409
    assert client.post(base + "/stop", params={"account_scope": acct}).status_code == 200
    assert sp.get_shadow_portfolio_config(acct)["selected_version_ids"] == [b]
    assert client.post(base + "/arms/" + b + "/stop", params={"account_scope": "other"}).status_code == 409
    assert client.post(base + "/arms/" + b + "/stop", params={"account_scope": acct}).status_code == 200
    assert sp.get_shadow_portfolio_config(acct)["selected_version_ids"] == []


def test_timeout_keeps_estimate_without_inventing_wait(portfolio_env):
    from astra_backend import shadow_portfolio as sp, shadow_runner as sr

    acct, _, b, _, _, _ = portfolio_env
    sp.update_shadow_portfolio(acct, enabled=True, selected_version_ids=[b])

    def fail(**kw):
        raise TimeoutError("provider")

    result = sr.step_shadow_for_account(
        acct, all_factors=[{"instId": "BTC-USDT-SWAP", "price": 60000}],
        live_brain_cache={"BTC-USDT-SWAP": {"action": "BUY_LONG"}}, llm_call_fn=fail,
    )
    assert result["diverged_symbols"] == []
    view = sp.get_shadow_portfolio_view(acct)
    assert view["portfolio"]["daily_cost_spent_usd"] == 0.1
    assert view["arms"][0]["last_error"] == "timeout"
    assert view["arms"][0]["token_usage"]["unconfirmed_calls"] == 1
    assert sr._live_action_from_cache({}, "BTC-USDT-SWAP") is None


def test_report_and_budget_roll_over_in_beijing_and_preserve_previous_primary(tmp_path):
    from astra_backend.policy.io import _atomic_write_json
    from astra_backend.shadow_comparison import compare, record_baseline, yesterday_report
    from astra_backend.shadow_portfolio import _budget_day

    midnight = 1_704_124_800_000  # 2024-01-02 00:00 UTC+8
    assert _budget_day(midnight) == "2024-01-02"
    assert _budget_day(midnight - 1) == "2024-01-01"
    (tmp_path / "arms").mkdir()
    points = []
    for ts, equity in [(midnight - 60000, 100), (midnight - 1, 105)]:
        record_baseline(tmp_path, "a", ts, equity, activation="first")
        points.append({"ts_ms": ts, "equity": equity})
    session = {"candidate_version_id": "b", "equity_curve": points, "status": "paused"}
    _atomic_write_json(tmp_path / "arms/b.json", session)
    daily = yesterday_report(tmp_path, midnight)
    assert daily["day"] == "2024-01-01"
    assert daily["ranking"] == ["b"]
    assert daily["rows"]["primary"]["return_pct"] == 5
    assert daily["primary_id"] == "a"
    record_baseline(tmp_path, "a", midnight, 180, activation="second")
    assert yesterday_report(tmp_path, midnight + 1) == daily
    assert "primary" not in compare(tmp_path, "a", {"b": session}, window="24h", now_ms=midnight,
                                    activation="second")["rows"]


def test_starter_install_never_resumes_unrelated_arms(portfolio_env):
    from astra_backend import shadow_portfolio as sp, strategy_workbench as wb

    account, a, b, c, _, _ = portfolio_env
    sp.update_shadow_portfolio(account, enabled=False, selected_version_ids=[b])
    with pytest.raises(wb.StrategyChanged):
        sp.enable_installed_shadows(account, [a], actor="tester")
    assert not sp.get_shadow_portfolio_config(account)["enabled"]
    view = sp.enable_installed_shadows(account, [a, c], actor="tester")
    assert view["portfolio"]["selected_version_ids"] == [b, c]
    assert view["portfolio"]["enabled"]


def test_interrupted_handoff_recovers_once_on_refresh(portfolio_env, monkeypatch):
    from astra_backend import shadow_portfolio as sp, strategy_workbench as wb

    account, a, b, _, _, _ = portfolio_env
    with monkeypatch.context() as m:
        m.setattr(sp, "reconcile_transition", lambda *a, **kw: None)
        wb.activate(account, b, expected=a, actor="admin", move_previous_to_shadow=True)
    repaired = sp.get_shadow_portfolio_view(account)
    assert repaired["portfolio"]["selected_version_ids"] == [a]
    assert sp.get_shadow_portfolio_view(account)["portfolio"]["revision"] == repaired["portfolio"]["revision"]


def test_move_to_shadow_respects_paused_master_and_rollback_role(portfolio_env):
    from astra_backend import shadow_portfolio as sp, strategy_workbench as wb

    account, a, b, c, calls, step = portfolio_env
    view = sp.update_shadow_portfolio(account, enabled=True, selected_version_ids=[b, c])
    assert {arm["effective_status"] for arm in view["arms"]} == {"waiting_market"}
    sp.toggle_shadow_portfolio(account, False)
    wb.activate(account, b, expected=a, actor="admin", move_previous_to_shadow=True)
    view = sp.get_shadow_portfolio_view(account)
    assert view["portfolio"]["enabled"] is False
    assert set(view["portfolio"]["selected_version_ids"]) == {a, c}
    assert step() is None and not calls
    wb.rollback_to_version(account, expected=b, actor="admin", target_version_id=a)
    view = sp.get_shadow_portfolio_view(account)
    assert view["primary"]["version_id"] == a
    assert next(arm for arm in view["arms"] if arm["arm_id"] == b)["effective_status"] == "paused"


def test_quick_starters_do_not_apply_advisory_risk_by_default(portfolio_env, monkeypatch):
    from astra_backend.routers import strategy_hub as hub
    from astra_backend import strategy_workbench as wb

    monkeypatch.setattr(hub, "require_superadmin", lambda token: {"username": "admin"})
    monkeypatch.setattr(hub, "audit_record", lambda *args: None)
    result = hub.strategy_hub_install_starters(hub.StarterInstallRequest())
    assert len(result["installed"]) == 3
    experimental = hub.strategy_hub_install_starters(hub.StarterInstallRequest(
        package_ids=["astra-official/ai-range-reclaim"],
    ))
    item, = experimental["installed"]
    assert wb.get_version(item["version_id"])["cadence_minutes"] == 15
    assert item["version_id"] not in {v["version_id"] for v in result["installed"]}
    assert all(not wb.get_version(item["version_id"]).get("risk_overrides") for item in result["installed"])


def test_equal_shadow_scores_share_rank(tmp_path):
    from astra_backend.shadow_comparison import compare

    arms = {key: {"equity_curve": [{"ts_ms": 1, "equity": 100}, {"ts_ms": 2, "equity": eq}]}
            for key, eq in [("x", 102), ("y", 102), ("z", 99)]}
    result = compare(tmp_path, None, arms, window="common", now_ms=2)
    assert [result["rows"][key]["rank"] for key in result["ranking"]] == [1, 1, 3]


def test_evaluation_state_grace_and_stale_market(tmp_path):
    from astra_backend.shadow_report import _evaluation_status

    minute = 60_000
    arm = {"cadence_minutes": 60, "last_llm_eval_at_ms": minute, "last_step_at_ms": minute}
    path = tmp_path / "arm.json"
    fresh = {"cadence_minutes": 60, "started_at_ms": minute}
    assert _evaluation_status(fresh, path, 2 * minute) == "waiting_market"
    assert _evaluation_status(fresh, path, 121 * minute) == "market_stale"
    assert _evaluation_status(arm, path, 66 * minute) == "active"
    assert _evaluation_status(arm, path, 67 * minute) == "evaluation_delayed"
    assert _evaluation_status(arm, path, 121 * minute) == "market_stale"
    arm["last_step_at_ms"] = 120 * minute
    assert _evaluation_status(arm, path, 121 * minute) == "evaluation_delayed"


def test_missing_model_is_diagnostic_only(portfolio_env, monkeypatch):
    from astra_backend import shadow_portfolio as sp, strategy_workbench as wb

    account, _, b, *_ = portfolio_env
    sp.update_shadow_portfolio(account, enabled=True, selected_version_ids=[b])

    def unavailable(version):
        raise ValueError("Unavailable")

    monkeypatch.setattr(wb, "resolve_strategy_model", unavailable)
    view = sp.get_shadow_portfolio_view(account)
    assert not view["default_model_ready"]
    assert view["arms"][0]["effective_status"] == "model_missing"
    assert view["portfolio"]["enabled"]
    assert sp.toggle_shadow_portfolio(account, False)["arms"][0]["effective_status"] == "paused_by_master"


def test_default_primary_and_unmatched_new_baseline(tmp_path):
    from astra_backend.shadow_comparison import compare, record_baseline

    session = {"b": {"equity_curve": [{"ts_ms": ts, "equity": 100 + ts} for ts in (1, 2, 3)]}}
    for ts in (1, 2):
        record_baseline(tmp_path, None, ts, 100)
    default = compare(tmp_path, None, session, window="common", now_ms=3)
    assert default["rows"]["primary"]["return_pct"] == 0
    for ts in (3, 4):
        record_baseline(tmp_path, "new", ts, 101)
    history = compare(tmp_path, "new", session, window="common", now_ms=4)
    assert list(history["rows"]) == ["b"]
    assert "alpha_pct" not in history["rows"]["b"]
    assert history["start_ms"] == 1


@pytest.mark.parametrize(("configured", "expected"), [(300, 300), (25, 25), (1800, 300)])
def test_shadow_reasoning_deadline_and_settlement(portfolio_env, monkeypatch, configured, expected):
    from astra_backend import llm_manager, shadow_portfolio as sp, shadow_runner as sr

    account, _, _, _, _, step = portfolio_env
    view = sp.get_shadow_portfolio_view(account)
    sp.update_shadow_portfolio(account, enabled=True, selected_version_ids=list(view["experiments"].values()),
                               expected_revision=view["portfolio"]["revision"])
    monkeypatch.setattr(sr, "resolve_strategy_model", lambda _: {
        "model": "deepseek-v4.1-flash", "base_url": "https://example.test", "api_key": "test",
        "thinking_timeout": configured,
    })
    with patch.object(llm_manager, "execute_llm_request", return_value=(
        '{"decisions":{"BTC-USDT-SWAP":{"action":"WAIT"}}}', "",
        {"prompt_tokens": 15000, "completion_tokens": 15684, "cost_usd": "0.003"}, 217042,
    )) as request:
        step(None)
    assert request.call_count == 4
    for call in request.call_args_list:
        assert call.kwargs["timeout"] == call.kwargs["total_timeout"] == expected
        assert call.kwargs["allow_fallback"] is False
        assert 15684 <= call.kwargs["replay_output_limit"] <= 24576
        assert sr.SHADOW_STEP_TIMEOUT > 2 * expected
    report = sp.get_shadow_portfolio_view(account)
    assert report["portfolio"]["daily_cost_spent_usd"] == 0.012
    for arm in report["arms"]:
        assert arm["successful"] == 1
        assert arm["token_usage"]["committed_tokens"] == 30684


@pytest.mark.parametrize("content", ['{"decisions":', '{"decisions":{"BTC-USDT-SWAP":{"action":"WAIT"}}}'])
def test_shadow_truncation_is_charged_but_never_compared(portfolio_env, monkeypatch, content):
    from astra_backend import llm_manager, shadow_portfolio as sp, shadow_runner as sr

    account, _, version, _, _, step = portfolio_env
    sp.update_shadow_portfolio(account, enabled=True, selected_version_ids=[version], max_total_tokens_per_arm=30000)
    monkeypatch.setattr(sr, "resolve_strategy_model", lambda _: {
        "model": "deepseek-v4.1-flash", "base_url": "https://example.test", "api_key": "test",
    })
    with patch.object(llm_manager, "execute_llm_request", return_value=(
        content, "", {"prompt_tokens": 100, "completion_tokens": 50, "cost_usd": "0.01", "truncated": True}, 4500,
    )) as request:
        step(None)
    assert 0 < request.call_args.kwargs["replay_output_limit"] < 24576
    report = sp.get_shadow_portfolio_view(account)
    assert report["portfolio"]["daily_cost_spent_usd"] == 0.01
    arm = report["arms"][0]
    assert arm["last_error"] == "truncated"
    assert arm["successful"] == 0
    assert not arm.get("compared_actions")


def test_snapshot_coverage_requires_latest_closed_valid_range(portfolio_env):
    from astra_backend import shadow_portfolio as sp, shadow_runner as sr

    account, _, version, _, _, _ = portfolio_env
    sp.update_shadow_portfolio(account, enabled=True, selected_version_ids=[version])
    interval = 900_000
    ts = 2_000_000 * interval
    bar = [ts, 100, 105, 95, 101, 10]
    samples = [
        [bar],
        [[ts - interval, *bar[1:]]],
        [[ts + interval, *bar[1:]]],
        [[*bar, 0, 0, "0"]],
        [[ts, 100, 98, 95, 101, 10]],
        [],
    ]
    for i, bars in enumerate(samples):
        sr.step_shadow_for_account(
            account, as_of_ms=ts + interval + i * 1000,
            all_factors=[{"instId": "BTC-USDT-SWAP", "price": 102, "range_bars_15m": bars}],
            llm_call_fn=lambda **_: {"decisions": {}},
        )
        assert sp.get_shadow_portfolio_view(account)["arms"][0]["price_only"] == i


def test_quote_experiments_do_not_share_cached_decisions(portfolio_env, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from astra_backend import shadow_portfolio as sp, shadow_runner

    # Make the first response available before the second request reaches the cache.
    monkeypatch.setattr(shadow_runner, "ThreadPoolExecutor", lambda **kw: ThreadPoolExecutor(max_workers=1))
    account, _, _, _, calls, step = portfolio_env
    view = sp.get_shadow_portfolio_view(account)
    pair = list(view["experiments"].values())
    sp.update_shadow_portfolio(account, enabled=True, selected_version_ids=pair,
                               expected_revision=view["portfolio"]["revision"])
    step()
    report = sp.get_shadow_portfolio_view(account)
    assert len(calls) == 4
    assert report["portfolio"]["daily_cost_spent_usd"] == 0.32
    assert {arm["candidate_version_id"] for arm in report["arms"]} == set(pair)
    for arm in report["arms"]:
        assert arm["token_usage"]["attempts"] == 1
        assert arm["token_usage"]["cache_hits"] == 0


def test_simulations_bound_to_active_version_and_revision(portfolio_env):
    from astra_backend import shadow_portfolio as sp, strategy_workbench as wb

    account, a, b, c, calls, step = portfolio_env
    view = sp.get_shadow_portfolio_view(account)
    ids = view["experiments"]
    assert set(ids) == {"mirror", "half", "lock", "confirm"}
    with pytest.raises(ValueError, match="simulated primary"):
        sp.get_shadow_portfolio_view(account, simulated=True)
    with pytest.raises(wb.StrategyChanged):
        sp.update_shadow_portfolio(account, enabled=True, selected_version_ids=[ids["half"]])
    revision = view["portfolio"]["revision"]
    sp.update_shadow_portfolio(account, enabled=True, selected_version_ids=[*ids.values(), c],
                               expected_revision=revision)
    with pytest.raises(wb.StrategyChanged):
        sp.enable_installed_shadows(account, [b], actor="admin", expected_revision=revision)
    step()
    assert len(calls) == 5
    report = sp.get_shadow_portfolio_view(account, candidate=c, simulated=True)
    assert report["comparison"]["simulated_id"] == ids["mirror"]
    assert report["primary"]["live_equity_usdt"] is None
    assert {v["id"] for v in wb.list_versions(account)["versions"]} == {a, b, c}
    wb.activate(account, b, expected=a, actor="admin")
    switched = sp.get_shadow_portfolio_view(account)
    assert switched["portfolio"]["selected_version_ids"] == [c]
    assert switched["experiments"]["half"] != ids["half"]


def test_hourly_evidence_closed_only_replay_parity_and_gaps():
    from astra_backend.market_evidence import HOUR, instrument_evidence
    from scripts.factors.opportunity_bundle import aggregate_15m_to_1h

    start = 1_800_000_000_000
    end = start + 32 * HOUR
    hours = [[start + i * HOUR, 100, 101, 99, 100, 40] for i in range(31)]
    hours.extend([[end - HOUR, 100, 105, 98, 104, 80], [end, 104, 999, 1, 200, 999]])
    quarters = [[r[0] + j * HOUR // 4, *r[1:5], r[5] // 4] for r in hours for j in range(4)]
    direct = instrument_evidence({"bars_1h": hours, "fundingRate": "0.01", "funding_rate_available": True}, end)
    replay = instrument_evidence({"bars_1h": aggregate_15m_to_1h(quarters, as_of_ms=end),
                                  "fundingRate": "0.0001", "funding_rate_unit": "fraction",
                                  "funding_rate_available": True}, end)
    assert direct == replay
    assert direct["funding_rate_fraction"] == "0.0001"
    hourly = direct["hourly_evidence"]
    assert hourly["swing_high_24h"] == "101" and hourly["swing_low_24h"] == "99"
    assert hourly["vol_ratio_1h"] == "2.000000"
    assert hourly["prior_squeeze"] and hourly["compression_at_ms"] == end - HOUR
    assert instrument_evidence({"bars_1h": hours[:9] + hours[10:]}, end)["hourly_evidence"]["gap"] == "missing_hour"


def test_passive_quote_bounds_and_tick_rounding():
    from decimal import Decimal
    from astra_backend.shadow_experiments import passive_quote

    assert passive_quote(99, 100, 99, 101, "0.2", 98, 105, long=True, half=True) == Decimal("99.4")
    assert passive_quote(101, 100, 99, 101, "0.2", 102, 95, long=False, half=True) == Decimal("100.6")
    for ask, tick in [(99, 1), (101, None), (101, "NaN"), ("99.5", "0.1")]:
        assert passive_quote(99, 100, 99, ask, tick, 98, 105, long=True, half=True) is None


def test_range_experiment_is_explicit_and_valid():
    from astra_backend.strategy_hub import inspect_package
    from astra_backend.strategy_hub.exporter import client_capabilities_payload

    capabilities = client_capabilities_payload()
    package, = capabilities["experimental_starters"]
    assert inspect_package(package)["ok"]
    assert package["payload"]["cadence_minutes"] == 15
    assert "wide_range_repricing" in package["payload"]["prompt_instruction"]
    assert package not in capabilities["starter_packages"]


def test_simulated_pair_uses_only_shared_ticks_and_samples(tmp_path):
    from astra_backend.shadow_comparison import compare, DAY

    def series(days):
        return {"equity_curve": [{"ts_ms": day * DAY, "equity": 100 + day, "events": day * 2,
                                   "calls": day, "gaps": 0} for day in days]}

    sessions = {"mirror": series([1, 10, 29, 30]), "earlier": series([1, 10, 29, 30]), "new": series([29, 30])}
    all_rows = compare(tmp_path, "active", sessions, now_ms=30 * DAY, window="common", simulated_id="mirror")
    assert all_rows["start_ms"] == 29 * DAY
    assert all_rows["rows"]["earlier"]["observation_only"]
    sessions.pop("new")
    pair = compare(tmp_path, "active", sessions, now_ms=30 * DAY, window="common", simulated_id="mirror")
    assert pair["start_ms"] == DAY and pair["rows"]["earlier"]["samples"] == 4
    assert pair["rows"]["earlier"]["events"] == 58
    assert pair["ranking"] == ["earlier"]
    for point in sessions["earlier"]["equity_curve"][-2:]:
        point["segment"] = 2
    changed = compare(tmp_path, "active", sessions, now_ms=30 * DAY, window="common", simulated_id="mirror")
    assert changed["start_ms"] == 29 * DAY


def test_strict_virtual_fill_and_join_by_decision_id():
    from astra_backend.sandbox.adapter import SandboxExchangeAdapter
    from astra_backend.sandbox.replay import dispatch_sandbox_signals
    from astra_backend.shadow_report import comparison_details

    adapter = SandboxExchangeAdapter(initial_balance=10_000)
    iid = "SOL-USDT-SWAP"

    def step(ts, low):
        adapter.step({iid: {"ts_ms": ts, "open": 101, "close": 101, "low": low, "high": 102}})

    step(1_800_000_000_000, 101)
    dispatch_sandbox_signals(adapter, [{"symbol": iid, "action": "BUY_LONG", "order_type": "limit", "price": 100,
                                        "contracts": 1, "decision_id": "d", "strict_limit_fill": True}], {},
                             entries_only=True)
    step(1_800_000_060_000, 100)
    assert len(adapter.open_orders()) == 1
    step(1_800_000_120_000, 99)
    session = {"adapter_state": adapter.export_state(),
               "comparison_log": [{"decision_id": "d", "shadow_state": "pending"}]}
    assert comparison_details(session)[0]["shadow_state"] == "filled"


def test_quote_variant_rechecks_reward_after_moving_entry():
    from astra_backend.shadow_experiments import reprice_plan

    iid = "SOL-USDT-SWAP"
    packages = [{"instId": iid, "price": 100, "bidPx": "99.99", "askPx": "100.01", "tickSz": "0.01"}]
    plan = {"decisions": {iid: {"action": "BUY_LONG", "execution_style": "pullback_limit",
                                "playbook": "trend_continuation", "entry_price": 98,
                                "stop_loss_price": 97, "take_profit_price": 101}}}
    original, _ = reprice_plan(plan, packages, {}, half=False, min_rr="1.4")
    variant, audit = reprice_plan(plan, packages, {}, half=True, min_rr="1.4")
    assert original["decisions"][iid]["action"] == "BUY_LONG"
    assert variant["decisions"][iid]["action"] == "WAIT" and audit[iid]["adjusted"] is None
    assert plan["decisions"][iid]["entry_price"] == 98


def test_confirm_observation_persists_only_in_c_and_rechecks_price(portfolio_env):
    from astra_backend import shadow_portfolio as sp, shadow_runner as sr

    acct, primary, *_ = portfolio_env
    view = sp.get_shadow_portfolio_view(acct)
    ids = view["experiments"]
    sp.update_shadow_portfolio(acct, enabled=True, selected_version_ids=[ids["lock"], ids["confirm"]],
                               expected_revision=view["portfolio"]["revision"])
    iid = "BTC-USDT-SWAP"
    t = 1_800_000_000_000
    bar = 900_000
    plan = dict(action="BUY_LONG", entry_price=100, stop_loss_price=90, take_profit_price=120,
                playbook="trend_continuation", execution_style="pullback_limit", confidence=80,
                summary_reason="pullback")
    pkg = dict(instId=iid, price=103, askPx=104, bidPx=102, tickSz="0.1",
               range_bars_15m=[[t + j*bar, 100, 104, 98, 102, 1] for j in range(-1, 4)],
               volume_money_flow={"cvd_5m_usd": -10})

    def evaluate(at):
        def model(**kwargs):
            return {"decisions": {iid: dict(plan)}}, {"prompt_tokens": 50, "completion_tokens": 10, "cost_usd": 0.01}
        sr.step_shadow_for_account(acct, all_factors=[pkg], llm_call_fn=model, as_of_ms=at)
        return {key: sr._read_session(sr._arm_state_path(acct, ids[key])) for key in ("lock", "confirm")}

    first = evaluate(t)
    assert first["confirm"]["pullback_watches"][iid]["anchor"] == "100"
    assert not first["confirm"]["adapter_state"]["open_orders"]
    assert first["lock"]["adapter_state"]["open_orders"] and "pullback_watches" not in first["lock"]
    assert next(iter(first["lock"]["adapter_state"]["open_orders"].values()))["exit_policy"] == "shadow_lock"
    plan["entry_price"] = 101
    pkg["volume_money_flow"]["cvd_5m_usd"] = 20
    second = evaluate(t + 4*bar)
    c = second["confirm"]
    assert not c["pullback_watches"]
    assert c["token_usage"]["confirmation"][iid]["votes"] == ["reclaim", "flow"]
    order, = c["adapter_state"]["open_orders"].values()
    assert order["price"] == 101 and order["strict_limit_fill"]
    assert sp.get_shadow_portfolio_config(acct)["experiment_primary"] == primary
