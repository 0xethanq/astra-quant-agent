"""Real trace/gateway storage, private cache binding, and health failure precedence."""
from datetime import datetime, timezone
import json
import time

import pytest

from astra_backend import dashboard_cache, health_center
from astra_backend.trace_store import TraceStore
from astra_gateway.store import GatewayStore
from scripts import okx_runtime


def checks():
    return {item["area"]: item for item in health_center.health_snapshot()["checks"]}


def write(base, filename, **data):
    (base / filename).write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture
def scope(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("ASTRA_OPS_ALERT_LLM_DAILY_USD", raising=False)
    monkeypatch.delenv("ASTRA_TRACE_DB", raising=False)
    monkeypatch.delenv("ASTRA_GATEWAY_DB", raising=False)
    env = okx_runtime.OKXEnvironment("demo", "private-id", "secret", "passphrase")
    monkeypatch.setattr(okx_runtime, "current_environment", lambda: env)
    monkeypatch.setattr(health_center.settings, "trading_paused", False)
    cache = dict(environment=env.mode, data_health={"status": "LIVE"}, positions=[],
                 timestamp=datetime.now(timezone.utc).isoformat())
    monkeypatch.setattr(dashboard_cache, "CACHE_DATA", cache)
    monkeypatch.setattr(dashboard_cache, "_POSITION_SOURCE", (cache, env.identity))
    return env, cache


def model_call(store, model="gpt-4o", status="success"):
    store.record_model_call(dict(
        caller="private-caller", model=model, reasoning_effort="", status=status,
        started_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ"), duration_ms=123,
        input_chars=10, output_chars=20, prompt_fingerprint="private-prompt", prompt_transport="test",
        input_tokens=1000, output_tokens=100, cached_tokens=0, cache_status="", usage_keys="", error_type="",
    ))


def test_missing_sources_do_not_create_stores_or_infer_flat(scope, tmp_path, monkeypatch):
    monkeypatch.setattr(dashboard_cache, "_POSITION_SOURCE", (scope[1], "another-account"))
    snapshot = health_center.health_snapshot()
    assert len(snapshot["checks"]) == 8
    assert all(c["state"] == "unknown" for c in snapshot["checks"])
    assert not list(tmp_path.iterdir())


def test_healthy_and_precedence(scope, tmp_path, monkeypatch):
    env, cache = scope
    now = int(time.time())
    TraceStore(tmp_path / "astra_trace.db")
    model_call(GatewayStore(tmp_path / "astra_gateway.db"))
    (tmp_path / ".astra_gateway_heartbeat").write_text(str(now))
    write(tmp_path, "market_data_health.json", written_at_ms=now*1000, schema_version=1,
          calls={"ticker": 3}, last_success_ms={"ticker": now*1000})
    write(tmp_path, "cycle_disclosure.json", written_at_ms=now*1000, clean=True, entries_blocked=False)
    write(tmp_path, "protection_watchdog_state.json", ts=now, warnings=[], errors=[])
    snapshot = health_center.health_snapshot()
    assert snapshot["state"] == "healthy", snapshot
    assert checks()["cost"]["metrics"]["usd"] == "0.003500"
    assert all(value not in json.dumps(snapshot) for value in (env.identity, "private-", "passphrase"))
    cache["positions"].append({"stopCoverageVerified": None})
    assert checks()["protection"]["state"] == "unknown"
    monkeypatch.setattr(health_center.settings, "trading_paused", True)
    assert health_center.health_snapshot()["state"] == "blocked"
    cache["positions"][0]["stopCoverageVerified"] = False
    assert health_center.health_snapshot()["state"] == "critical"
    assert checks()["risk"]["metrics"]["paused"] is True
    cache["positions"][0]["stopCoverageVerified"] = True
    write(tmp_path, "protection_watchdog_state.json", ts=now, warnings=["uncovered_missing_targets:private"], errors=[])
    assert checks()["protection"]["state"] == "critical"


def test_uncertain_is_account_scoped_and_not_limited_to_recent_orders(scope, tmp_path):
    env, _ = scope
    store = TraceStore(tmp_path / "astra_trace.db")
    def order(key, state, account=env.identity, mode="demo", created_ms=None):
        store.upsert_order_intent(client_order_id=key, intent_id=key, cycle_id="cycle", account_key=account,
                                  venue="okx", environment=mode, inst_id="BTC-USDT-SWAP",
                                  side="buy", order_type="limit", state=state, created_ms=created_ms)

    order("open", "live")
    order("part", "partially_filled")
    order("other", "ambiguous", account="other")
    order("wrong-mode", "unresolved", mode="live")
    assert checks()["execution"]["state"] == "healthy"
    order("old", "submit_unverified", created_ms=1234)
    execution = checks()["execution"]
    assert execution["state"] == "critical"
    assert execution["metrics"] == dict(uncertain=1, orders=2, filled=0, rejected=0)


def test_stale_corrupt_and_partial_sources(scope, tmp_path):
    now = int(time.time())
    scope[1]["data_health"]["status"] = "PARTIAL"
    (tmp_path / ".astra_gateway_heartbeat").write_text(str(now - 95))
    write(tmp_path, "market_data_health.json", schema_version=1, written_at_ms=now*1000,
          calls={"a": 2, "b": 1}, last_success_ms={"a": now*1000})
    write(tmp_path, "protection_watchdog_state.json", ts=now-301, warnings=[], errors=[])
    write(tmp_path, "cycle_disclosure.json", written_at_ms=(now-3000)*1000, entries_blocked=True, clean=False)
    write(tmp_path, "circuit_breaker.json", active=True, expires_at_ts=now-1)
    (tmp_path / "astra_gateway.db").write_bytes(b"corrupt")
    result = checks()
    assert result["market"]["reason"] == "market_gap"
    assert result["system"]["reason"] == "heartbeat_stale"
    assert result["risk"]["state"] == "unknown"
    assert result["account"]["state"] == "degraded"
    assert result["protection"]["reason"] == "watchdog_stale"
    assert result["ai"]["state"] == "unknown"
    write(tmp_path, "circuit_breaker.json", active=True, expires_at_ts=now+300)
    assert checks()["risk"]["reason"] == "breaker"
    scope[1]["timestamp"] = "2000-01-01T00:00:00Z"
    assert checks()["account"]["state"] == "unknown"


def test_unknown_model_price_does_not_look_free(scope, tmp_path):
    store = GatewayStore(tmp_path / "astra_gateway.db")
    assert checks()["ai"]["reason"] == "no_calls"
    model_call(store, "unlisted", "failed")
    result = checks()
    assert result["ai"]["state"] == "degraded"
    assert result["cost"]["reason"] == "no_price"
    assert "usd" not in result["cost"]["metrics"]

def test_cost_limit_is_decimal_and_latency_is_per_feed(scope, tmp_path, monkeypatch):
    model_call(GatewayStore(tmp_path / "astra_gateway.db"))
    now = int(time.time())
    write(tmp_path, "market_data_health.json", written_at_ms=now*1000, schema_version=1,
          calls={"ticker": 3}, last_success_ms={"ticker": now*1000}, latency={"ticker": {"p95_ms": 3000.01}})
    monkeypatch.setenv("ASTRA_OPS_ALERT_LLM_DAILY_USD", "0.003500")
    result = checks()
    assert result["market"]["reason"] == "market_slow"
    assert result["cost"]["reason"] == "cost_high"
    monkeypatch.setenv("ASTRA_OPS_ALERT_LLM_DAILY_USD", "0.003501")
    assert checks()["cost"]["state"] == "healthy"
    monkeypatch.setenv("ASTRA_OPS_ALERT_LLM_DAILY_USD", "NaN")
    assert checks()["cost"]["state"] == "unknown"
    assert checks()["ai"]["state"] == "healthy"


def test_execution_drag_and_trading_costs_surface_in_health_center(scope, tmp_path):
    env, _ = scope
    now_ms = int(time.time() * 1000)
    model_call(GatewayStore(tmp_path / "astra_gateway.db"))
    store = TraceStore(tmp_path / "astra_trace.db")
    store.upsert_order_intent(
        client_order_id="cl-fast",
        intent_id="i-fast",
        cycle_id="c-1",
        account_key=env.identity,
        venue=env.venue,
        environment=env.mode,
        inst_id="BTC-USDT-SWAP",
        side="buy",
        order_type="limit",
        planned_px=100.0,
        fill_px=100.3,
        slippage_bps=30.0,
        filled_sz=1.0,
        fee_usdt=-0.25,
        state="filled",
        created_ms=now_ms - 5_000,
        filled_ms=now_ms - 3_500,
    )
    # Cross-account order must not pollute metrics.
    store.upsert_order_intent(
        client_order_id="cl-other",
        intent_id="i-other",
        cycle_id="c-other",
        account_key="other-acct",
        venue=env.venue,
        environment=env.mode,
        inst_id="BTC-USDT-SWAP",
        side="buy",
        order_type="limit",
        slippage_bps=1.0,
        filled_sz=1.0,
        state="filled",
        created_ms=now_ms - 5_000,
        filled_ms=now_ms - 4_900,
    )
    uid = store.open_or_resolve_position(
        account_key=env.identity,
        venue=env.venue,
        environment=env.mode,
        inst_id="BTC-USDT-SWAP",
        pos_side="long",
        open_ts_ms=now_ms - 3_500,
        open_px=100.3,
        initial_sz=1.0,
    )
    store.close_position_lifecycle(
        uid,
        close_ts_ms=now_ms - 1_000,
        close_px=101.0,
        open_fee=-0.25,
        close_fee=-0.35,
        funding_fee=0.10,
        net_pnl=0.20,
    )
    result = checks()
    assert result["execution"]["state"] == "degraded"
    assert result["execution"]["reason"] == "high_slippage"
    assert result["execution"]["metrics"]["avg_slippage_bps"] == "30.00"
    assert result["execution"]["metrics"]["avg_fill_wait_ms"] == 1500
    assert result["cost"]["metrics"]["trade_fee_usd"] == "0.6000"
    assert result["cost"]["metrics"]["funding_usd"] == "0.1000"
