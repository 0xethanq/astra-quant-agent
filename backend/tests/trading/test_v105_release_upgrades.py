"""Focused regression tests for v1.0.5 upgrades:
- Cross-venue Shared Signal Bus heartbeats, savings accumulation, runtime controls, ops alerts
- Proposal queue v2 workflow actions & What-If apply-draft (strict draft-only boundary)
- Gate L2 orderbook WS parity & OKXAdapter.amend_order delegation
- Live position_exit delegation to exit_kernel
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from unittest import mock

import pytest
from fastapi.testclient import TestClient

from astra_backend.brain.shared_signal import (
    build_shared_signal_status,
    effective_shared_signal_config,
    publish_shared_signal,
    read_subscriber_heartbeats,
    save_shared_signal_control,
    write_subscriber_heartbeat,
)
from astra_backend.evolution.proposal_gate import (
    append_versioned_proposal,
    load_proposal_queue,
    update_proposal_status,
)
from astra_backend.exchanges.okx import OKXAdapter
from astra_backend.ops_alerts import evaluate_snapshot_rules
from scripts.market_stream import parse_frame, subscribe_payloads


def test_shared_signal_heartbeats_savings_and_visibility(tmp_path: Path):
    sig_file = tmp_path / "bus" / "latest_signal.json"
    now = 1_767_200_000.0
    publish_shared_signal(
        sig_file,
        standard_cache={
            "BTC-USDT-SWAP": {
                "market_context": {"price": 90000.0},
                "decision": {"action": "WAIT", "confidence": 40.0},
            }
        },
        packages=[{"instId": "BTC-USDT-SWAP", "price": 90000.0}],
        publisher_venue="okx",
        cycle_id="cyc_cost_1",
        cycle_llm_cost_usd=0.0425,
        publisher_health={"ok": True},
        now_s=now,
    )

    hb1 = write_subscriber_heartbeat(
        sig_file,
        venue="gate",
        status="synced",
        slot_15m=100,
        signal_id="okx-100-cyc_cost_1",
        published_at_ms=int(now * 1000),
        lag_seconds=2.5,
        adapted_count=4,
        drift_skip_count=1,
        saved_cost_usd_delta=0.0425,
        now_s=now + 3.0,
    )
    assert hb1["cycles_consumed"] == 1
    assert hb1["drift_skips_total"] == 1
    assert hb1["estimated_saved_usd_total"] == pytest.approx(0.0425)

    # Same signal id must not double-count saved USD
    hb2 = write_subscriber_heartbeat(
        sig_file,
        venue="gate",
        status="synced",
        slot_15m=100,
        signal_id="okx-100-cyc_cost_1",
        published_at_ms=int(now * 1000),
        lag_seconds=2.8,
        adapted_count=4,
        drift_skip_count=0,
        saved_cost_usd_delta=0.0425,
        now_s=now + 10.0,
    )
    assert hb2["estimated_saved_usd_total"] == pytest.approx(0.0425)

    # New signal id increments saved USD
    hb3 = write_subscriber_heartbeat(
        sig_file,
        venue="binance",
        status="synced",
        slot_15m=101,
        signal_id="okx-101-cyc_cost_2",
        published_at_ms=int((now + 900) * 1000),
        lag_seconds=1.2,
        adapted_count=4,
        drift_skip_count=0,
        saved_cost_usd_delta=0.0500,
        now_s=now + 902.0,
    )
    assert hb3["estimated_saved_usd_total"] == pytest.approx(0.05)

    cfg = {
        "role": "publisher",
        "signal_file": str(sig_file),
        "max_age_seconds": 600,
        "wait_seconds": 180,
        "fallback": "skip",
        "max_price_drift_pct": 0.02,
        "sync_closes": True,
    }
    public_view = build_shared_signal_status(cfg, now_s=now + 905.0, include_topology=False, root=tmp_path)
    assert set(public_view.keys()) == {"active", "role", "sync_status"}
    assert public_view["active"] is True

    admin_view = build_shared_signal_status(cfg, now_s=now + 905.0, include_topology=True, root=tmp_path)
    assert admin_view["subscriber_count"] == 2
    assert admin_view["total_estimated_saved_usd"] == pytest.approx(0.0925)
    assert len(read_subscriber_heartbeats(sig_file, max_age_seconds=600, now_s=now + 905.0)) == 2


def test_shared_signal_runtime_control_overrides_and_keeps_role_readonly(tmp_path: Path):
    save_shared_signal_control(paused=True, fallback_override="local", actor="ops", root=tmp_path)
    eff = effective_shared_signal_config(
        {"role": "subscriber", "signal_file": "/tmp/s.json", "fallback": "skip", "max_age_seconds": 600},
        root=tmp_path,
    )
    assert eff["role"] == "subscriber"
    assert eff["paused"] is True
    assert eff["env_fallback"] == "skip"
    assert eff["fallback"] == "local"
    assert eff["control_updated_by"] == "ops"

    with pytest.raises(ValueError):
        save_shared_signal_control(fallback_override="invalid", root=tmp_path)


def test_ops_alert_shared_signal_stale_and_recovery():
    rules_sub_stale = evaluate_snapshot_rules(
        {
            "generated_at": 1000.0,
            "shared_signal": {
                "active": True,
                "role": "subscriber",
                "paused": False,
                "signal_fresh": False,
                "signal_age_seconds": 750.0,
                "max_age_seconds": 600,
                "subscribers": [],
            },
        },
        now=1000.0,
    )
    by_id = {r["rule_id"]: r for r in rules_sub_stale}
    assert by_id["shared_signal_stale_or_offline"]["firing"] is True

    rules_sub_paused = evaluate_snapshot_rules(
        {
            "generated_at": 1000.0,
            "shared_signal": {
                "active": True,
                "role": "subscriber",
                "paused": True,
                "signal_fresh": False,
                "signal_age_seconds": 999.0,
                "max_age_seconds": 600,
            },
        },
        now=1000.0,
    )
    assert {r["rule_id"]: r for r in rules_sub_paused}["shared_signal_stale_or_offline"]["firing"] is False

    rules_pub_stale_sub = evaluate_snapshot_rules(
        {
            "generated_at": 1000.0,
            "shared_signal": {
                "active": True,
                "role": "publisher",
                "subscribers": [{"venue": "gate", "stale": True}],
            },
        },
        now=1000.0,
    )
    assert {r["rule_id"]: r for r in rules_pub_stale_sub}["shared_signal_stale_or_offline"]["firing"] is True


def test_control_plane_shared_signal_route_auth_and_forbid(tmp_path: Path):
    from astra_backend.app import app

    client = TestClient(app)
    r_unauth = client.get("/api/v1/admin/control-plane/shared-signal")
    assert r_unauth.status_code == 401

    with mock.patch("astra_backend.routers.control_plane.require_admin_header", return_value={"username": "viewer", "role": "admin"}):
        r_get = client.get("/api/v1/admin/control-plane/shared-signal")
        assert r_get.status_code == 200
        assert "role" in r_get.json()

    with mock.patch("astra_backend.routers.control_plane.require_superadmin", return_value={"username": "root", "role": "superadmin"}), \
         mock.patch("astra_backend.brain.shared_signal_hub.shared_signal_control_path", return_value=tmp_path / "ctrl.json"), \
         mock.patch("astra_backend.routers.control_plane.audit_record"):
        r_extra = client.patch(
            "/api/v1/admin/control-plane/shared-signal",
            json={"paused": True, "role": "publisher"},
        )
        assert r_extra.status_code == 422

        r_ok = client.patch(
            "/api/v1/admin/control-plane/shared-signal",
            json={"paused": True, "fallback_override": "local"},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["shared_signal"]["paused"] is True
        assert r_ok.json()["shared_signal"]["effective_fallback"] == "local"


def test_proposal_queue_update_status_preserves_gate(tmp_path: Path):
    q_path = tmp_path / "evolution_proposals_queue.json"
    entry = append_versioned_proposal(
        {"proposal_key": "shadow_comparison", "summary": "ΔR=+0.12"},
        r_samples=[0.4, 0.5, 0.2, 0.6, 0.3, 0.4, 0.5, 0.2, 0.3, 0.5, 0.4, 0.3, 0.6, 0.5, 0.4],
        queue_path=q_path,
    )
    assert entry["status"] == "ready_for_promotion"
    updated = update_proposal_status(
        "shadow_comparison",
        version=entry["version"],
        status="draft_created",
        draft_version_id="ver_abc123",
        actor="superadmin",
        queue_path=q_path,
    )
    assert updated is not None
    assert updated["status"] == "draft_created"
    assert updated["draft_version_id"] == "ver_abc123"
    assert updated["gate"]["approved"] is True
    loaded = load_proposal_queue(queue_path=q_path)
    assert len(loaded["proposals"]) == 1


def test_gate_order_book_ws_parity_and_okx_amend_order():
    payloads = subscribe_payloads("gate", "BTC_USDT", channels=("tickers", "books5"))
    channels = [p["channel"] for p in payloads]
    assert "futures.tickers" in channels
    assert "futures.order_book" in channels

    frame = json.dumps({
        "time": 1767200000,
        "time_ms": 1767200000123,
        "channel": "futures.order_book",
        "event": "update",
        "result": {
            "contract": "BTC_USDT",
            "t": 1767200000100,
            "bids": [{"p": "90000.0", "s": 12}, {"p": "89999.5", "s": 8}],
            "asks": [{"p": "90001.0", "s": 10}, {"p": "90001.5", "s": 15}],
        },
    })
    parsed = parse_frame("gate", frame, now_ms=1767200000200)
    assert parsed["error"] is None
    assert len(parsed["ticks"]) == 1
    tick = parsed["ticks"][0]
    assert tick["kind"] == "books5"
    assert tick["bid"] == pytest.approx(90000.0)
    assert tick["ask"] == pytest.approx(90001.0)
    assert len(tick["bids5"]) == 2
    assert len(tick["asks5"]) == 2

    adapter = OKXAdapter(api_key="k", secret_key="s", passphrase="p", environment="demo")
    with mock.patch("scripts.okx_rest.amend_order", return_value=[{"ordId": "123", "sCode": "0"}]) as m_amend:
        res = adapter.amend_order("BTC-USDT-SWAP", "123", price="90100.5", req_id="req1")
        assert res["venue"] == "okx"
        assert res["order_id"] == "123"
        m_amend.assert_called_once()
        assert m_amend.call_args.kwargs["new_px"] == "90100.5"
        assert m_amend.call_args.kwargs["req_id"] == "req1"


def test_position_exit_uses_exit_kernel_for_chandelier_step():
    from scripts.trader.position_exit import _manage_chandelier_4h_exit

    synced_stops: list[float] = []
    tracker = {
        "highWaterMark": 110.0,
        "trailingStopPx": 98.0,
        "atr_4h": 2.0,
        "trail_atr_mult": 3.0,
        "cloudProtection": {},
    }
    trackers = {"BTC-USDT-SWAP_long": tracker}
    actions: list[str] = []
    closed, _ = _manage_chandelier_4h_exit(
        inst_id="BTC-USDT-SWAP",
        name="BTC",
        pos_key="BTC-USDT-SWAP_long",
        pos_venue="okx",
        is_long=True,
        pos_sz=1.0,
        ct_val=1.0,
        cur_px=108.0,
        prec=2,
        atr=1.0,
        atr_4h=2.0,
        curr_pos={"upl": 10.0},
        t=tracker,
        trackers=trackers,
        timestamp_full="2026-12-23T00:00:00+08:00",
        executed_actions=actions,
        close_position_confirmed=lambda *a, **k: (True, "ok"),
        close_fee_fn=lambda *a, **k: 0.0,
        close_trade_payload_fn=lambda **k: k,
        record_trade=lambda *a, **k: None,
        add_stop_cooldown=lambda *a, **k: None,
        sync_cloud_algo_stop=lambda inst, side, sl, **k: (synced_stops.append(sl) or True),
        taker_fee_rate=0.0005,
    )
    assert closed is False
    assert synced_stops == [104.0]
    assert tracker["trailingStopPx"] == 104.0
