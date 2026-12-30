"""Incident lifecycle through the worker, real SQLite and authenticated HTTP."""
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from astra_backend import risk_incidents
from astra_backend.admin_auth import AdminAuthStore
from astra_backend.execution.risk_tiers import cycle_policy
from astra_backend.sqlite_kit import open_sqlite
from astra_backend.trace import risk_incident_repo as repo
from astra_backend.trace_store import TraceStore
from scripts import okx_runtime
from scripts.trader import cycle_stages, entry_execution, state_snapshot

URL = "/api/v1/admin/risk-incidents"


@pytest.fixture
def context(tmp_path, monkeypatch):
    env = okx_runtime.OKXEnvironment("demo", "acct-one", "secret", "passphrase")
    path = tmp_path / "trace.db"
    monkeypatch.setenv("ASTRA_TRACE_DB", str(path))
    monkeypatch.setattr(okx_runtime, "current_environment", lambda: env)
    return env, path, time.time_ns() // 1_000_000 - 5000


def observe(env, stamp, reason, **kwargs):
    policy = cycle_policy(reason, False, False)
    risk_incidents.record_cycle(env, dict(policy, clean=reason == "cycle_clean"), at_ms=stamp, **kwargs)


def test_worker_evidence_is_scoped_to_actionable_blocked_decisions(context, monkeypatch):
    env, path, _ = context
    TraceStore(path)
    symbols = ["BTC-USDT-SWAP", "ETH-USDT-SWAP", "WAIT", "DONE", "OTHER", "OMITTED"]
    decisions = {s: {"decision": {"action": "BUY_LONG", "summary_reason": "private text"}} for s in symbols}
    decisions["ETH-USDT-SWAP"]["decision"]["action"] = "SELL_SHORT"
    decisions["WAIT"]["decision"]["action"] = "WAIT"
    decisions["OMITTED"]["decision"]["gate_blocked"] = True
    outcomes = {s: dict(status="blocked", reason_code="health_market") for s in symbols}
    outcomes["DONE"]["status"] = "submitted"
    outcomes["OTHER"]["reason_code"] = "position_limit"
    monkeypatch.setattr(entry_execution, "ENTRY_OUTCOMES", outcomes)
    state_snapshot.emit_cycle_disclosure(
        env=env, decisions=decisions, factors=[dict(instId=symbols[1], position={"pos": "1"})],
        broken_venues=[], entries_blocked=True, session={}, health_block="health_market",
        disclosure_file=str(path.with_suffix(".json")), payload_fn=cycle_stages.cycle_disclosure_payload,
        summary_fn=cycle_stages.cycle_disclosure_summary, write_snapshot_fn=cycle_stages.write_cycle_disclosure_snapshot,
        write_json=state_snapshot.atomic_write_json)
    data = risk_incidents.review()
    assert data["items"][0]["blocked_count"] == 2
    assert data["events"][0]["blocked"] == [
        dict(symbol=symbols[0], action="BUY_LONG", scale_in=False, reason="health_market"),
        dict(symbol=symbols[1], action="SELL_SHORT", scale_in=True, reason="health_market"),
    ]
    assert all(key not in json.dumps(data) for key in (env.identity, "private text", "secret", "passphrase"))
    TraceStore(path)
    assert risk_incidents.review()["items"] == data["items"]


def test_lifecycle_controls_recovery_and_gap(context):
    env, _, start = context
    start -= 4_000_000
    for i, reason in enumerate(("paused", "session_restricted", "market_slow", "health_quote", "health_market",
                                "health_market", "breaker", "paused", "health_protection")):
        observe(env, start+i, reason)
    active = risk_incidents.review()
    assert len(active["items"]) == 1 and active["items"][0]["stale"]
    assert active["items"][0]["recovered_ms"] is None
    observe(env, start+4_000_000, "cycle_clean")
    observe(env, start+4_000_001, "cycle_clean")
    observe(env, start+4_000_002, "health_quote")
    assert len(risk_incidents.review(status="open")["items"]) == 1
    data = risk_incidents.review(status="recovered", peak="emergency")
    assert [r["transition"] for r in reversed(data["events"])] == [
        "opened", "escalated", "changed", "continued", "escalated", "suspended", "eased", "recovered"]
    item, = data["items"]
    assert item["cycles"] == 8 and item["has_gap"]
    assert item["duration_ms"] == 3_999_998
    assert item["last_reason"] == "health_protection"
    assert item["peak"] == "emergency"
    assert risk_incidents.review(peak="mild")["items"] == []


def test_replays_concurrency_pagination_and_rollback(context):
    env, path, start = context
    scope = env.identity, env.venue, env.mode
    observe(env, start, "cycle_clean")
    def append(stamp):
        return repo.append(path, scope, stamp, "health_quote", 2, 0, [], suspended=False)
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(append, [start+1]*8)) == 1
    assert not append(start)
    with open_sqlite(path) as conn:
        conn.execute("""CREATE TRIGGER fail_event BEFORE INSERT ON risk_observations
                        BEGIN SELECT RAISE(ABORT,'rollback'); END""")
        with pytest.raises(sqlite3.IntegrityError):
            append(start+2)
        conn.execute("DROP TRIGGER fail_event")
    assert risk_incidents.review()["items"][0]["cycles"] == 1
    for i in range(2, 24):
        assert append(start+i)
    observe(env, start+24, "cycle_clean")
    observe(env, start+25, "breaker")
    first = risk_incidents.review(limit=1)
    second = risk_incidents.review(limit=1, before=first["next_before"])
    assert second["selected"] == start+1
    assert len(second["events"]) == 20
    older = risk_incidents.review(incident_id=start+1, before_event=second["next_event"])
    assert len(older["events"]) == 4
    assert older["events"][0]["at_ms"] < second["events"][-1]["at_ms"]
    assert older["next_event"] is None


def test_route_real_session_isolation_and_degraded_reads(context, tmp_path, monkeypatch):
    from astra_backend import app as app_module

    env, path, start = context
    store = AdminAuthStore(tmp_path / "admin.db")
    store.initialize_from_legacy("InitialAdmin123456")
    monkeypatch.setattr(app_module, "admin_auth", store)
    client = TestClient(app_module.app)
    try:
        assert client.get(URL).status_code in (401, 403)
        token = store.login("admin", "InitialAdmin123456")["session_token"]
        headers = {"X-Astra-Session": token}
        def get(**params):
            return client.get(URL, headers=headers, params=params)
        for bad in (dict(account="other"), dict(peak="invalid"), dict(limit=51), dict(before=-1),
                    dict(before_event=start), dict(status="other"), dict(incident_id=2**63)):
            assert get(**bad).status_code == 422
        assert get().json()["latest_ms"] is None and not path.exists()
        observe(env, start, "health_market")
        result = get(incident_id=start)
        assert result.status_code == 200 and "no-store" in result.headers["cache-control"]
        assert result.json()["events"][0]["transition"] == "opened"
        for other in (okx_runtime.OKXEnvironment("demo", "acct-two", "s", "p"),
                      okx_runtime.OKXEnvironment("live", "acct-one", "s", "p"),
                      okx_runtime.OKXEnvironment("demo", "acct-one", "s", "p", venue="gate")):
            monkeypatch.setattr(okx_runtime, "current_environment", lambda: other)
            assert get().json()["items"] == []
            assert get(incident_id=start).status_code == 404
        path.write_bytes(b"damaged")
        unavailable = get()
        assert unavailable.status_code == 503 and unavailable.json()["request_id"]
        assert str(tmp_path) not in unavailable.text
        observe(env, start+1, "health_quote")  # Write failures must not propagate to the trader.
    finally:
        client.close()


def test_skipped_scan_cannot_confirm_recovery(context):
    env, _, start = context
    observe(env, start, "health_account")
    observe(env, start+1, "cycle_clean", assessed=False)
    review = risk_incidents.review()
    assert review["items"][0]["recovered_ms"] is None
    assert review["events"][0]["reason"] == "not_assessed"
    observe(env, start+2, "cycle_clean")
    assert risk_incidents.review()["items"][0]["recovered_ms"] == start+2
