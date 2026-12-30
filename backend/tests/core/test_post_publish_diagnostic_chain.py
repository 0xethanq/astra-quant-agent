"""Tests for Task 06: Post-publish loaded-version confirmation and end-to-end diagnostic trace chain."""
from __future__ import annotations

import time

from fastapi.testclient import TestClient

from astra_backend import app as app_mod
from astra_backend import llm_manager
from astra_backend import strategy_workbench as wb
from astra_backend.editions import get_edition
from astra_backend.strategy_hub import import_package
from astra_backend.strategy_hub.exporter import _starter_packages
from astra_backend.trace.post_publish_chain import build_runtime_diagnostics
from astra_backend.trace_store import TraceStore
from scripts import instrument_pool


def test_task06_runtime_confirmation_and_first_divergence_trace_chain(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    rt = {
        "model": "deepseek-chat", "api_key": "offline-secret", "provider_id": "offline",
        "base_url": "https://offline.invalid", "reasoning_effort": "low", "api_format": "openai_chat",
    }
    monkeypatch.setattr(llm_manager, "get_active_llm_runtime", lambda: dict(rt))
    monkeypatch.setattr(llm_manager, "resolve_model_runtime", lambda _m: dict(rt))
    edition = get_edition()
    acct_a = f"{edition.venue}:demo:diag_a"
    acct_b = f"{edition.venue}:demo:diag_b"
    symbol = edition.btc_symbol
    monkeypatch.setattr(wb, "account_key", lambda: acct_a)
    monkeypatch.setattr(instrument_pool, "load_instruments", lambda: [{"instId": symbol}])

    ver_id = wb.save_version(wb.freeze_draft(wb.OnlineStrategyDraft(name="AI V2", mode="llm_portfolio_v2")))["id"]
    wb.activate(acct_a, ver_id, expected=None, actor="superadmin", reason="publish")

    store = TraceStore(tmp_path / "trace.db")
    # 1. Immediately after publish with no cycles yet -> awaiting_runtime_confirmation
    diag_wait = build_runtime_diagnostics(acct_a, trace_store=store)
    assert diag_wait["loaded_version_status"] == "awaiting_runtime_confirmation"
    assert diag_wait["expected_version_id"] == ver_id
    assert diag_wait["auto_close_disabled"] is True

    # 2. Record another account's cycle -> MUST NOT leak into Account A!
    now_ms = int(time.time() * 1000) + 5_000
    store.record_cycle(
        account_key=acct_b,
        venue=edition.venue,
        environment="demo",
        as_of_ms=now_ms,
        strategy_version_id="other_ver_b",
        strategy_schema="candidate_portfolio_v3",
        trigger_type="scheduled",
        snapshot={"secret_prompt": "do_not_leak"},
        plan={"decisions": {}},
    )
    diag_isolated = build_runtime_diagnostics(acct_a, trace_store=store)
    assert diag_isolated["loaded_version_status"] == "awaiting_runtime_confirmation"
    assert diag_isolated["chains"] == []

    # 3. Record Account A cycle reporting the expected version with 3 explicit divergence scenarios
    cyc_id = store.record_cycle(
        account_key=acct_a,
        venue=edition.venue,
        environment="demo",
        as_of_ms=now_ms + 1_000,
        strategy_version_id=ver_id,
        strategy_schema="candidate_portfolio_v3",
        trigger_type="scheduled",
        snapshot={"raw_prompt": "hidden_from_readonly"},
        plan={"decisions": {}},
    )
    intent_ids = store.upsert_decision_items(cyc_id, [
        {
            "inst_id": symbol, "item_kind": "entry", "action": "BUY_LONG", "status": "blocked",
            "reject_stage": "ai_veto", "reject_code": "llm_timeout_fail_closed",
        },
        {
            "inst_id": "ETH-USDT-SWAP", "item_kind": "entry", "action": "BUY_LONG", "status": "blocked",
            "reject_stage": "quote", "reject_code": "post_only_rejected",
        },
        {
            "inst_id": "SOL-USDT-SWAP", "item_kind": "entry", "action": "BUY_LONG", "status": "filled",
        },
    ])
    store.upsert_order_intent(
        client_order_id="clord_sol_1",
        account_key=acct_a, venue=edition.venue, environment="demo",
        cycle_id=cyc_id, intent_id=intent_ids[2], inst_id="SOL-USDT-SWAP",
        side="buy", pos_side="long", order_type="market",
        state="filled", strategy_version_id=ver_id,
    )
    pos_uid = store.open_or_resolve_position(
        account_key=acct_a, venue=edition.venue, environment="demo",
        inst_id="SOL-USDT-SWAP", pos_side="long", open_ts_ms=now_ms + 1_500,
        open_px=150.0, initial_sz=1.0, open_client_order_id="clord_sol_1",
        open_cycle_id=cyc_id, strategy_version_id=ver_id,
    )

    diag_ok = build_runtime_diagnostics(
        acct_a,
        trace_store=store,
    )
    assert diag_ok["loaded_version_status"] == "confirmed"
    assert diag_ok["observed_version_id"] == ver_id
    assert "parity_audit" not in diag_ok
    # Raw prompts/snapshots never leak into diagnostics response
    assert "hidden_from_readonly" not in str(diag_ok)
    assert "do_not_leak" not in str(diag_ok)

    items = {it["inst_id"]: it for it in diag_ok["chains"][0]["items"]}
    assert items[symbol]["first_divergence_stage"] == "ai_fail_closed"
    assert items["ETH-USDT-SWAP"]["first_divergence_stage"] == "execution_quote_rejected"
    assert items["SOL-USDT-SWAP"]["first_divergence_stage"] == "filled"
    assert items["SOL-USDT-SWAP"]["position_uids"] == [pos_uid]
    assert "recent_ai_fail_closed" in diag_ok["anomalies"]

    # 4. Version mismatch detection
    store.record_cycle(
        account_key=acct_a, venue=edition.venue, environment="demo",
        as_of_ms=now_ms + 10_000, strategy_version_id="stale_old_ver",
        strategy_schema="candidate_portfolio_v3", trigger_type="scheduled",
        snapshot={}, plan={},
    )
    diag_mismatch = build_runtime_diagnostics(acct_a, trace_store=store)
    assert diag_mismatch["loaded_version_status"] == "version_mismatch"
    assert "runtime_version_mismatch" in diag_mismatch["anomalies"]

    # 5. HTTP read-only endpoint works cleanly
    from astra_backend.routers.strategy import workbench as wb_router

    monkeypatch.setattr(wb_router, "require_admin_header", lambda **_kw: {"username": "viewer", "role": "admin"})
    monkeypatch.setattr(wb_router, "account_key", lambda: acct_a)
    monkeypatch.setattr(wb_router, "get_trace_store", lambda: store)
    client = TestClient(app_mod.app)
    resp = client.get("/api/v1/admin/strategy-workbench/runtime-diagnostics")
    assert resp.status_code == 200
    assert resp.json()["loaded_version_status"] == "version_mismatch"


def test_only_uncertain_orders_trigger_recovery_guidance(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    store = TraceStore(tmp_path / "trace.db")
    acct = "okx:demo:orders"

    def order(state, account=acct):
        store.upsert_order_intent(
            client_order_id=account + state, account_key=account, venue="okx", environment="demo",
            cycle_id="cycle", intent_id=state, inst_id="BTC-USDT-SWAP", side="buy", order_type="limit",
            state=state,
        )

    for state in ("live", "accepted", "partially_filled", "reserving", "submitting", "submitted"):
        order(state)
    order("ambiguous", "okx:demo:other")
    diag = build_runtime_diagnostics(acct, trace_store=store, shadow_report={})
    assert diag["ambiguous_orders_count"] == 0
    assert not diag["anomalies"]
    assert "暂停" not in diag["recovery_guidance"]
    for state in ("ambiguous", "unresolved"):
        order(state)
    diag = build_runtime_diagnostics(acct, trace_store=store, shadow_report={})
    assert diag["ambiguous_orders_count"] == 2
    assert "ambiguous_or_unconfirmed_orders" in diag["anomalies"]
    assert len(store.list_ambiguous_or_live_intents(account_key=acct)) == 8
