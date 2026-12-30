"""End-to-end trade lifecycle archive, execution quality, fill wait, and API isolation tests."""
from __future__ import annotations

import json
import sqlite3
import time

from fastapi.testclient import TestClient
import pytest

from astra_backend import risk_incidents, trade_archive
from astra_backend.admin_auth import AdminAuthStore
from astra_backend.execution.risk_tiers import cycle_policy
from astra_backend.trace import trade_archive_repo
from astra_backend.trace_store import TraceStore
from scripts import okx_runtime
from scripts.trader.order_execution import order_execution_fields

ARCHIVE_URL = "/api/v1/admin/trade-archive"


@pytest.fixture
def env_scope(tmp_path, monkeypatch):
    env = okx_runtime.OKXEnvironment("demo", "acct-alpha-secret", "api-secret", "passphrase")
    db_path = tmp_path / "astra_trace.db"
    monkeypatch.setenv("ASTRA_TRACE_DB", str(db_path))
    monkeypatch.setattr(okx_runtime, "current_environment", lambda: env)
    return env, db_path, time.time_ns() // 1_000_000


def test_order_execution_fields_extracts_fill_timestamps_across_venues():
    ms_ts = 1_770_000_123_456
    sec_ts = 1_770_000_123
    okx_row = {"state": "filled", "accFillSz": "2", "avgPx": "100.5", "fee": "-0.12", "feeCcy": "USDT", "fillTime": str(ms_ts)}
    assert order_execution_fields(okx_row)["filled_ms"] == ms_ts

    gate_row = {"state": "filled", "filledSize": "1", "avgPx": "50", "finish_time": sec_ts}
    assert order_execution_fields(gate_row)["filled_ms"] == sec_ts * 1000

    binance_row = {"state": "filled", "accFillSz": "1", "avgPx": "50", "updateTime": ms_ts}
    assert order_execution_fields(binance_row)["filled_ms"] == ms_ts

    invalid_row = {"state": "filled", "accFillSz": "1", "avgPx": "50", "fillTime": "0", "uTime": "bad"}
    assert "filled_ms" not in order_execution_fields(invalid_row)


def test_filled_ms_survives_later_heartbeats_and_protection_updates(env_scope):
    env, db_path, now_ms = env_scope
    store = TraceStore(db_path)
    created = now_ms - 10_000
    filled = now_ms - 7_500
    store.upsert_order_intent(
        client_order_id="cl-wait-1",
        intent_id="int-wait-1",
        cycle_id="cyc-wait-1",
        account_key=env.identity,
        venue=env.venue,
        environment=env.mode,
        inst_id="BTC-USDT-SWAP",
        side="buy",
        pos_side="long",
        order_type="limit",
        planned_px=100.0,
        requested_sz=1.0,
        state="live",
        created_ms=created,
    )
    assert store.apply_order_execution(
        "cl-wait-1",
        state="filled",
        venue_order_id="ord-1",
        filled_sz=1.0,
        fill_px=100.1,
        fee_usdt=-0.05,
        filled_ms=filled,
        checked_ms=now_ms - 7_000,
    )
    # Later protection verification bumps updated_ms, must not change filled_ms.
    store.update_order_intent_state("cl-wait-1", protection_state="verified", updated_ms=now_ms)
    store.apply_order_execution("cl-wait-1", state="filled", checked_ms=now_ms + 120_000)

    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT created_ms, filled_ms, updated_ms, slippage_bps FROM order_intents WHERE client_order_id='cl-wait-1'"
        ).fetchone()
    assert row[0] == created
    assert row[1] == filled
    assert row[2] >= now_ms
    assert pytest.approx(row[3], rel=1e-4) == 10.0


def test_archive_quality_metrics_dossier_and_non_filled_decisions(env_scope):
    env, db_path, now_ms = env_scope
    store = TraceStore(db_path)
    t0 = now_ms - 3_600_000
    t1 = now_ms - 1_800_000

    # Open cycle + decision items (1 filled entry, 1 risk-blocked entry, 1 wait)
    store.record_cycle(
        cycle_id="cyc-open-1",
        account_key=env.identity,
        venue=env.venue,
        environment=env.mode,
        strategy_version_id="ver-alpha",
        strategy_schema="pure_ai",
        trigger_type="scheduled",
        as_of_ms=t0 - 1_000,
        macro_assessment="trend_up",
        latency_ms=420,
        tokens_in=800,
        tokens_out=200,
        created_ms=t0 - 1_000,
    )
    store.upsert_decision_items("cyc-open-1", [
        {
            "intent_id": "int-btc-1",
            "item_kind": "entry",
            "inst_id": "BTC-USDT-SWAP",
            "action": "BUY_LONG",
            "setup_type": "breakout",
            "regime_label": "trend",
            "confidence": 0.78,
            "execution_style": "pullback_limit",
            "planned_entry_px": 100.0,
            "planned_sl_px": 98.0,
            "planned_tp_px": 106.0,
            "thesis_card": {"summary": "Momentum breakout above range"},
            "status": "filled",
            "created_ms": t0 - 500,
        },
        {
            "intent_id": "int-sol-blocked",
            "item_kind": "entry",
            "inst_id": "SOL-USDT-SWAP",
            "action": "SELL_SHORT",
            "planned_entry_px": 150.0,
            "status": "blocked",
            "reject_stage": "gate",
            "reject_code": "health_quote",
            "reject_detail": "stale_bbo",
            "created_ms": t0 - 400,
        },
        {
            "intent_id": "int-eth-wait",
            "item_kind": "entry",
            "inst_id": "ETH-USDT-SWAP",
            "action": "WAIT",
            "status": "wait",
            "created_ms": t0 - 300,
        },
    ])

    # Entry order (10 bps slippage, 1500 ms fill wait, verified protection)
    store.upsert_order_intent(
        client_order_id="cl-btc-open",
        intent_id="int-btc-1",
        cycle_id="cyc-open-1",
        account_key=env.identity,
        venue=env.venue,
        environment=env.mode,
        strategy_version_id="ver-alpha",
        inst_id="BTC-USDT-SWAP",
        side="buy",
        pos_side="long",
        order_type="limit",
        intent_kind="entry",
        planned_px=100.0,
        fill_px=100.1,
        slippage_bps=10.0,
        requested_sz=2.0,
        filled_sz=2.0,
        fee_usdt=-0.4,
        state="filled",
        protection_state="verified",
        created_ms=t0,
        filled_ms=t0 + 1500,
    )
    # Close order (20 bps slippage, 500 ms fill wait)
    store.record_cycle(
        cycle_id="cyc-close-1",
        account_key=env.identity,
        venue=env.venue,
        environment=env.mode,
        strategy_version_id="ver-alpha",
        trigger_type="scheduled",
        as_of_ms=t1,
        created_ms=t1,
    )
    store.upsert_order_intent(
        client_order_id="cl-btc-close",
        intent_id="int-btc-close",
        cycle_id="cyc-close-1",
        account_key=env.identity,
        venue=env.venue,
        environment=env.mode,
        strategy_version_id="ver-alpha",
        inst_id="BTC-USDT-SWAP",
        side="sell",
        pos_side="long",
        order_type="market",
        intent_kind="exit",
        planned_px=105.0,
        fill_px=104.79,
        slippage_bps=20.0,
        requested_sz=2.0,
        filled_sz=2.0,
        fee_usdt=-0.6,
        state="filled",
        protection_state="none",
        created_ms=t1,
        filled_ms=t1 + 500,
    )
    # Canceled order (should count in order funnel, not in slippage)
    store.upsert_order_intent(
        client_order_id="cl-eth-cancel",
        intent_id="int-eth-cancel",
        cycle_id="cyc-open-1",
        account_key=env.identity,
        venue=env.venue,
        environment=env.mode,
        strategy_version_id="ver-alpha",
        inst_id="ETH-USDT-SWAP",
        side="buy",
        pos_side="long",
        order_type="limit",
        intent_kind="entry",
        state="canceled",
        created_ms=t0 + 100,
    )

    uid = store.open_or_resolve_position(
        account_key=env.identity,
        venue=env.venue,
        environment=env.mode,
        inst_id="BTC-USDT-SWAP",
        pos_side="long",
        open_ts_ms=t0 + 1500,
        open_px=100.1,
        initial_sz=2.0,
        position_uid="pos-btc-001",
        open_cycle_id="cyc-open-1",
        open_intent_id="int-btc-1",
        open_client_order_id="cl-btc-open",
        strategy_version_id="ver-alpha",
        strategy_mode="pure_ai",
        exit_policy="trail_stop",
        entry_setup_type="breakout",
        entry_regime="trend",
        initial_sl_px=98.0,
        current_sl_px=101.0,
        tp1_px=106.0,
        hwm=106.5,
        lwm=99.5,
    )
    store.close_position_lifecycle(
        uid,
        close_ts_ms=t1 + 500,
        close_px=104.79,
        close_cause="take_profit",
        close_cycle_id="cyc-close-1",
        close_reason="ai_exit",
        gross_pnl=10.0,
        open_fee=-0.4,
        close_fee=-0.6,
        funding_fee=0.2,
        net_pnl=9.2,
        mfe_r=3.0,
        mae_r=-0.25,
        give_back_r=0.75,
        exit_efficiency_pct=75.0,
        entry_slippage_bps=10.0,
        exit_slippage_bps=20.0,
    )
    # Record a risk observation during the position holding window.
    policy = cycle_policy("market_slow", False, False)
    risk_incidents.record_cycle(env, dict(policy, clean=False), at_ms=t0 + 600_000)

    view = trade_archive.archive_view(window="24h")
    q = view["quality"]
    assert q["orders"]["total"] == 3
    assert q["orders"]["filled"] == 2
    assert q["orders"]["canceled"] == 1
    assert q["orders"]["fill_rate_pct"] == "66.67"
    assert q["orders"]["protection_verified_pct"] == "100.00"
    assert q["slippage"]["samples"] == 2
    assert q["slippage"]["avg_bps"] == "15.00"
    assert q["slippage"]["worst_bps"] == "20.00"
    assert q["fill_wait"]["samples"] == 2
    assert q["fill_wait"]["avg_ms"] == 1000
    assert q["fill_wait"]["max_ms"] == 1500
    assert q["costs"]["gross_pnl_usd"] == "10.0000"
    assert q["costs"]["open_fee_usd"] == "0.4000"
    assert q["costs"]["close_fee_usd"] == "0.6000"
    assert q["costs"]["total_fee_usd"] == "1.0000"
    assert q["costs"]["funding_fee_usd"] == "0.2000"
    assert q["costs"]["cost_drag_usd"] == "0.8000"
    assert q["costs"]["cost_to_gross_pct"] == "8.00"
    assert q["costs"]["net_pnl_usd"] == "9.2000"
    assert q["trade_quality"]["avg_exit_efficiency_pct"] == "75.00"
    assert len(view["items"]) == 1
    assert view["items"][0]["entry_wait_ms"] == 1500
    assert {nf["intent_id"] for nf in view["non_filled"]} == {"int-sol-blocked", "int-eth-wait"}
    assert env.identity not in json.dumps(view)

    dossier = trade_archive.dossier_view(uid)
    assert dossier["position"]["position_uid"] == uid
    assert dossier["open_cycle"]["cycle_id"] == "cyc-open-1"
    assert dossier["close_cycle"]["cycle_id"] == "cyc-close-1"
    assert dossier["open_item"]["intent_id"] == "int-btc-1"
    assert [o["client_order_id"] for o in dossier["orders"]] == ["cl-btc-open", "cl-btc-close"]
    assert [o["fill_wait_ms"] for o in dossier["orders"]] == [1500, 500]
    assert len(dossier["risk_events"]) == 1
    assert dossier["risk_events"][0]["reason"] == "market_slow"
    stages = {s["key"]: s["status"] for s in dossier["stages"]}
    assert stages["decision"] == "recorded"
    assert stages["risk_gate"] == "warning"
    assert stages["execution"] == "recorded"
    assert stages["protection"] == "recorded"
    assert stages["exit"] == "recorded"
    assert stages["settlement"] == "recorded"
    assert env.identity not in json.dumps(dossier)


def test_legacy_db_without_filled_ms_column_is_read_safely(env_scope):
    env, db_path, now_ms = env_scope
    with sqlite3.connect(db_path) as conn:
        conn.executescript("""
            CREATE TABLE order_intents (
                client_order_id TEXT PRIMARY KEY, intent_id TEXT NOT NULL, cycle_id TEXT NOT NULL,
                account_key TEXT NOT NULL, venue TEXT NOT NULL, environment TEXT NOT NULL,
                strategy_version_id TEXT, inst_id TEXT NOT NULL, side TEXT NOT NULL, pos_side TEXT,
                order_type TEXT NOT NULL, intent_kind TEXT NOT NULL DEFAULT 'entry', venue_order_id TEXT,
                planned_px REAL, fill_px REAL, slippage_bps REAL, requested_sz REAL,
                filled_sz REAL NOT NULL DEFAULT 0, fee_usdt REAL NOT NULL DEFAULT 0,
                state TEXT NOT NULL, protection_state TEXT NOT NULL, protection_algo_ids_json TEXT,
                created_ms INTEGER NOT NULL, updated_ms INTEGER NOT NULL
            );
            CREATE TABLE position_lifecycle (
                position_uid TEXT PRIMARY KEY, account_key TEXT NOT NULL, venue TEXT NOT NULL,
                environment TEXT NOT NULL, inst_id TEXT NOT NULL, pos_side TEXT NOT NULL,
                open_cycle_id TEXT, open_intent_id TEXT, open_client_order_id TEXT,
                strategy_version_id TEXT, strategy_mode TEXT, exit_policy TEXT,
                entry_setup_type TEXT, entry_regime TEXT, entry_snapshot_hash TEXT, thesis_card_json TEXT,
                open_ts_ms INTEGER NOT NULL, open_px REAL NOT NULL, initial_sz REAL NOT NULL,
                initial_sl_px REAL, current_sl_px REAL, tp1_px REAL, current_tp_px REAL,
                hwm REAL, lwm REAL, scale_in_count INTEGER NOT NULL DEFAULT 0,
                scale_out_phase INTEGER NOT NULL DEFAULT 0, close_ts_ms INTEGER, close_px REAL,
                close_cause TEXT, close_cycle_id TEXT, close_reason TEXT,
                gross_pnl REAL, open_fee REAL, close_fee REAL, funding_fee REAL, net_pnl REAL,
                mfe_r REAL, mae_r REAL, give_back_r REAL, exit_efficiency_pct REAL,
                entry_slippage_bps REAL, exit_slippage_bps REAL, state TEXT NOT NULL
            );
        """)
        conn.execute(
            "INSERT INTO order_intents VALUES ('cl-legacy','i1','c1',?,?,?,NULL,'BTC-USDT-SWAP','buy','long','limit','entry',NULL,100,100.05,5.0,1,1,0.1,'filled','verified',NULL,?,?)",
            (env.identity, env.venue, env.mode, now_ms - 2000, now_ms),
        )
    view = trade_archive.archive_view(window="24h")
    assert view["quality"]["slippage"]["avg_bps"] == "5.00"
    assert view["quality"]["fill_wait"]["samples"] == 0
    assert view["quality"]["fill_wait"]["avg_ms"] is None


def test_http_routes_auth_validation_isolation_and_degraded_reads(env_scope, tmp_path, monkeypatch):
    from astra_backend import app as app_module

    env, db_path, now_ms = env_scope
    auth_store = AdminAuthStore(tmp_path / "admin.db")
    auth_store.initialize_from_legacy("InitialAdmin123456")
    monkeypatch.setattr(app_module, "admin_auth", auth_store)
    client = TestClient(app_module.app)
    try:
        assert client.get(ARCHIVE_URL).status_code in (401, 403)
        assert client.get(f"{ARCHIVE_URL}/pos-1").status_code in (401, 403)
        token = auth_store.login("admin", "InitialAdmin123456")["session_token"]
        headers = {"X-Astra-Session": token}

        for bad in (
            {"account": "other"},
            {"window": "99d"},
            {"status": "bogus"},
            {"limit": 99},
            {"before": -5},
            {"symbol": "bad symbol!"},
        ):
            assert client.get(ARCHIVE_URL, headers=headers, params=bad).status_code == 422
        assert client.get(f"{ARCHIVE_URL}/bad%20uid!", headers=headers).status_code == 422

        # Missing DB returns empty archive without creating a file.
        assert trade_archive_repo.archive_snapshot(
            db_path, (env.identity, env.venue, env.mode),
            since_ms=0, status="all", symbol=None, version=None, before=None, limit=10,
        ) is None
        empty = client.get(ARCHIVE_URL, headers=headers)
        assert empty.status_code == 200
        assert "no-store" in empty.headers["cache-control"]
        assert empty.json()["items"] == [] and not db_path.exists()

        store = TraceStore(db_path)
        uid = store.open_or_resolve_position(
            account_key=env.identity,
            venue=env.venue,
            environment=env.mode,
            inst_id="BTC-USDT-SWAP",
            pos_side="long",
            open_ts_ms=now_ms - 5000,
            open_px=100.0,
            initial_sz=1.0,
            position_uid="pos-iso-1",
        )
        ok_resp = client.get(f"{ARCHIVE_URL}/{uid}", headers=headers)
        assert ok_resp.status_code == 200 and "no-store" in ok_resp.headers["cache-control"]
        assert ok_resp.json()["position"]["position_uid"] == uid

        # Cross-account, cross-environment, and cross-venue isolation.
        for other in (
            okx_runtime.OKXEnvironment("demo", "acct-beta", "s", "p"),
            okx_runtime.OKXEnvironment("live", env.identity, "s", "p"),
            okx_runtime.OKXEnvironment("demo", env.identity, "s", "p", venue="gate"),
        ):
            monkeypatch.setattr(okx_runtime, "current_environment", lambda other=other: other)
            assert client.get(ARCHIVE_URL, headers=headers).json()["items"] == []
            assert client.get(f"{ARCHIVE_URL}/{uid}", headers=headers).status_code == 404

        monkeypatch.setattr(okx_runtime, "current_environment", lambda: env)
        db_path.write_bytes(b"corrupt-sqlite")
        degraded = client.get(ARCHIVE_URL, headers=headers)
        assert degraded.status_code == 503
        assert str(tmp_path) not in degraded.text
        assert client.get(f"{ARCHIVE_URL}/{uid}", headers=headers).status_code == 503
    finally:
        client.close()
