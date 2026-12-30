"""Unit tests for v9.5 E8: native ops alert evaluator, Alertmanager webhook bridge, and observability rules."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from astra_backend.ops_alerts import (
    evaluate_snapshot_rules,
    format_alertmanager_webhook,
    run_ops_alert_evaluation,
)
from astra_gateway.store import GatewayStore


def _healthy_snapshot(now: float = 1_700_000_000.0) -> dict:
    return {
        "generated_at": now,
        "sources": {"protection_watchdog": True, "circuit_breaker": True},
        "protection_watchdog": {"ts": now - 15.0, "errors_count": 0},
        "circuit_breaker": {"active": False, "expires_at_ts": 0},
        "execution_backlog": {"unprotected_intents": 0, "deliveries": {"pending": 1, "retry": 0, "failed": 0}},
        "model_stats": {"total_calls": 10, "successful_calls": 9, "total_estimated_cost_usd": 1.25},
        "parity_audit": {"ts": now - 3600.0, "checked_cycles": 12, "drift_alerts_count": 0, "intent_match_rate_pct": 100.0},
        "market_stream_health": {"written_at_ms": int((now - 5.0) * 1000)},
    }


def test_evaluate_snapshot_rules_healthy_vs_firing():
    now = 1_700_000_000.0
    ok_rules = evaluate_snapshot_rules(_healthy_snapshot(now), now=now, ws_sidecar_enabled=True, llm_daily_usd_cap=10.0)
    assert all(not r["firing"] for r in ok_rules)

    bad = _healthy_snapshot(now)
    bad["protection_watchdog"] = {"ts": now - 600.0, "errors_count": 2}
    bad["circuit_breaker"] = {"active": True, "expires_at_ts": now + 600.0, "reason": "日亏损熔断"}
    bad["execution_backlog"] = {"unprotected_intents": 3, "deliveries": {"pending": 15, "retry": 6, "failed": 2}}
    bad["model_stats"] = {"total_calls": 10, "successful_calls": 5, "total_estimated_cost_usd": 12.5}
    bad["parity_audit"] = {"ts": now - 100.0, "checked_cycles": 8, "drift_alerts_count": 2, "intent_match_rate_pct": 70.0}
    bad["market_stream_health"] = {"written_at_ms": int((now - 300.0) * 1000)}

    bad_rules = {
        r["rule_id"]: r
        for r in evaluate_snapshot_rules(bad, now=now, ws_sidecar_enabled=True, llm_daily_usd_cap=10.0)
    }
    for rid in (
        "watchdog_coverage_gap",
        "circuit_breaker_tripped",
        "unprotected_intents_backlog",
        "delivery_backlog_high",
        "llm_failure_rate_high",
        "llm_cost_threshold_exceeded",
        "ws_sidecar_stale",
    ):
        assert bad_rules[rid]["firing"] is True, f"expected {rid} firing"


def test_ops_alert_dedup_cooldown_and_recovery(tmp_path: Path):
    store = GatewayStore(tmp_path / "gw.db")
    published: list[dict] = []

    def fake_publish(**kwargs):
        published.append(kwargs)
        return f"ev-{len(published)}"

    t0 = 1_700_000_000.0
    bad = _healthy_snapshot(t0)
    bad["circuit_breaker"] = {"active": True, "expires_at_ts": t0 + 3600.0, "reason": "test trip"}

    # First evaluation: fires alert
    r1 = run_ops_alert_evaluation(
        snapshot=bad, store=store, publish_fn=fake_publish, now=t0, cooldown_seconds=1800.0, ws_sidecar_enabled=False
    )
    assert r1["firing_count"] == 1
    assert len(published) == 1
    assert published[0]["event_type"] == "ops.alert"
    assert published[0]["payload"]["status"] == "firing"

    # Second evaluation inside cooldown: deduplicated (no duplicate publish)
    bad2 = _healthy_snapshot(t0 + 600.0)
    bad2["circuit_breaker"] = {"active": True, "expires_at_ts": t0 + 3600.0, "reason": "test trip"}
    r2 = run_ops_alert_evaluation(
        snapshot=bad2, store=store, publish_fn=fake_publish, now=t0 + 600.0, cooldown_seconds=1800.0, ws_sidecar_enabled=False
    )
    assert r2["firing_count"] == 1
    assert len(published) == 1

    # Third evaluation after cooldown: re-notifies
    bad3 = _healthy_snapshot(t0 + 1900.0)
    bad3["circuit_breaker"] = {"active": True, "expires_at_ts": t0 + 3600.0, "reason": "test trip"}
    run_ops_alert_evaluation(
        snapshot=bad3, store=store, publish_fn=fake_publish, now=t0 + 1900.0, cooldown_seconds=1800.0, ws_sidecar_enabled=False
    )
    assert len(published) == 2

    # Recovery: emits resolved notification
    good = _healthy_snapshot(t0 + 2000.0)
    r4 = run_ops_alert_evaluation(
        snapshot=good, store=store, publish_fn=fake_publish, now=t0 + 2000.0, cooldown_seconds=1800.0, ws_sidecar_enabled=False
    )
    assert r4["firing_count"] == 0
    assert len(published) == 3
    assert published[2]["payload"]["status"] == "resolved"
    assert "恢复" in published[2]["title"]


def test_format_alertmanager_webhook():
    payload = {
        "status": "firing",
        "alerts": [
            {
                "status": "firing",
                "labels": {"alertname": "ASTRAParityDriftDetected", "severity": "warning"},
                "annotations": {"summary": "漂移检测", "description": "匹配率下降"},
            },
            {
                "status": "resolved",
                "labels": {"alertname": "ASTRACircuitBreakerActive", "severity": "critical"},
                "annotations": {"summary": "熔断恢复"},
            },
        ],
    }
    entries = format_alertmanager_webhook(payload)
    assert len(entries) == 2
    assert entries[0]["event_type"] == "ops.alert"
    assert entries[0]["priority"] == 70
    assert entries[1]["payload"]["status"] == "resolved"
    assert entries[1]["priority"] == 55


def test_alertmanager_webhook_endpoint_auth_and_dispatch(monkeypatch):
    from astra_backend.app import app
    from astra_backend.routers.gateway import notifications as notify_router

    captured: list[dict] = []
    monkeypatch.setattr(notify_router, "refresh_settings", lambda: None)
    monkeypatch.setattr(
        notify_router,
        "notification_env",
        lambda: {"ASTRA_ALERTMANAGER_WEBHOOK_TOKEN": "secret-am-token"},
    )
    monkeypatch.setattr(notify_router, "audit_record", lambda *a, **kw: None)
    monkeypatch.setattr(
        "astra_gateway.publisher.publish",
        lambda **kw: (captured.append(kw), f"ev-{len(captured)}")[1],
    )

    client = TestClient(app)
    body = {
        "status": "firing",
        "alerts": [
            {
                "status": "firing",
                "labels": {"alertname": "ASTRABackendDown", "severity": "critical"},
                "annotations": {"summary": "Backend down"},
            }
        ],
    }
    # Wrong / missing token rejected
    resp_unauth = client.post("/api/v1/gateway/alertmanager-webhook", json=body)
    assert resp_unauth.status_code == 403

    # Valid Bearer token accepted
    resp_ok = client.post(
        "/api/v1/gateway/alertmanager-webhook",
        json=body,
        headers={"Authorization": "Bearer secret-am-token"},
    )
    assert resp_ok.status_code == 200
    data = resp_ok.json()
    assert data["accepted"] is True
    assert data["processed"] == 1
    assert len(captured) == 1
    assert captured[0]["event_type"] == "ops.alert"


def test_observability_files_valid_and_include_v94_v95_rules():
    obs_dir = ROOT / "deploy" / "observability"
    alerts_text = (obs_dir / "alerts.yml").read_text(encoding="utf-8")
    for expected in (
        "ASTRALLMModelFailureSpike",
        "ASTRALLMDailyCostHigh",
        "ASTRAWSSidecarStale",
    ):
        assert expected in alerts_text, f"missing alert rule {expected}"

    grafana = json.loads((obs_dir / "grafana-dashboard.json").read_text(encoding="utf-8"))
    panel_ids = {p["id"] for p in grafana["panels"]}
    assert 61 in panel_ids and 60 not in panel_ids


def test_watchdog_coverage_requires_fresh_positive_evidence_to_resolve(tmp_path):
    from astra_backend.metrics import collect_protection_watchdog, render_prometheus

    store = GatewayStore(tmp_path / "gw.db")
    state = tmp_path / "protection_watchdog_state.json"
    now = 1_700_000_000
    events = []

    def evaluate(report):
        state.write_text(json.dumps(report), encoding="utf-8")
        snapshot = _healthy_snapshot(now)
        snapshot["protection_watchdog"] = collect_protection_watchdog(state)
        result = run_ops_alert_evaluation(
            snapshot=snapshot, now=now, store=store,
            publish_fn=lambda **kw: events.append(kw["payload"]["status"]),
        )
        rule = next(r for r in result["rules"] if r["rule_id"] == "watchdog_coverage_gap")
        return rule, render_prometheus(snapshot)

    healthy = {"ts": now, "errors": [], "warnings": [], "checked_positions": 1}
    rule, metrics = evaluate({**healthy, "warnings": ["uncovered_missing_targets:BTC-USDT-SWAP:long"]})
    assert rule["firing"] and "未覆盖" in rule["detail"]
    assert "astra_protection_watchdog_uncovered_count 1" in metrics
    for unsafe in ({}, {"ts": now}, {**healthy, "ts": now - 301}, {**healthy, "errors": None}):
        rule, _ = evaluate(unsafe)
        assert rule["firing"] and "正常" not in rule["detail"]
        assert events == ["firing"]
    rule, _ = evaluate({**healthy, "warnings": ["trackers_unreadable_writeback_skipped"]})
    assert not rule["firing"]
    assert events == ["firing", "resolved"]
