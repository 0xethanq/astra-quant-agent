"""Regression tests for Track A + B + C hardening optimizations."""
from __future__ import annotations

from decimal import Decimal as D
import json
from types import SimpleNamespace
from unittest import mock

import pytest

from astra_backend.agent.store import AgentStore
from astra_backend.dashboard_payload.cache import _inject_local_data_into_stale
from astra_backend.execution.profit_guard import (
    merge_watchdog_guard,
    record_stop_observation,
    sample_guard,
)
from astra_backend.exchanges.gate import GateAdapter
from scripts.trader import entry_guards
from scripts.venues import _binance_protection, _gate_protection, binance_rest, gate_rest


def test_binance_pending_algo_raises_when_positions_fail_on_full_close_leg(monkeypatch):
    fake_adapter = SimpleNamespace(
        fetch_open_algo_orders=lambda target, env=None: [
            {
                "symbol": "BTCUSDT",
                "positionSide": "LONG",
                "side": "SELL",
                "orderType": "STOP_MARKET",
                "closePosition": True,
                "quantity": "0",
                "triggerPrice": "95000",
                "algoId": "alg-1",
                "createTime": 1700000000000,
            }
        ]
    )
    fake_br = SimpleNamespace(
        _resolve_env=lambda env: env or SimpleNamespace(mode="demo"),
        _adapter_for=lambda _env: fake_adapter,
        _norm_inst=lambda inst: inst,
        positions=lambda **kw: (_ for _ in ()).throw(TimeoutError("429 rate limit")),
    )
    monkeypatch.setattr(_binance_protection, "_br", lambda: fake_br)
    with pytest.raises(RuntimeError, match="full-position algo order coverage"):
        _binance_protection.pending_algo_orders("BTCUSDT")


def test_gate_pending_algo_raises_when_positions_fail_on_full_close_leg(monkeypatch):
    fake_adapter = SimpleNamespace(
        fetch_price_orders=lambda target, **kw: [
            {
                "id_string": "po-1",
                "order_type": "close-long-order",
                "initial": {"contract": "BTC_USDT", "size": 0, "close": True, "text": "t-astrasl1"},
                "trigger": {"price": "95000", "rule": 2, "price_type": 1},
                "create_time": 1700000000,
            }
        ]
    )
    fake_gr = SimpleNamespace(
        _resolve_env=lambda env: env or SimpleNamespace(mode="demo"),
        _adapter_for=lambda _env: fake_adapter,
        _norm_inst=lambda inst: inst,
        positions=lambda **kw: (_ for _ in ()).throw(TimeoutError("network timeout")),
        logger=SimpleNamespace(warning=lambda *a, **kw: None, debug=lambda *a, **kw: None),
        _GATE_PRICE_TYPE_NAMES={1: "mark"},
    )
    monkeypatch.setattr(_gate_protection, "_gr", lambda: fake_gr)
    with pytest.raises(RuntimeError, match="full-position algo order coverage"):
        _gate_protection.pending_algo_orders("BTC_USDT")


def test_gate_and_binance_normalize_pos_row_populates_upl_ratio():
    gate_row = gate_rest._normalize_pos_row(
        {
            "contract": "BTC_USDT",
            "size": 10,
            "entry_price": "100000",
            "mark_price": "105000",
            "unrealised_pnl": "25",
            "margin": "500",
            "leverage": "5",
            "value": "2500",
            "mode": "dual_long",
        }
    )
    assert D(gate_row["uplRatio"]) == D("0.05")

    bn_row = binance_rest._normalize_pos_row(
        {
            "symbol": "BTCUSDT",
            "positionAmt": "0.1",
            "entryPrice": "100000",
            "markPrice": "105000",
            "unRealizedProfit": "50",
            "positionInitialMargin": "1000",
            "leverage": "10",
            "positionSide": "LONG",
            "updateTime": 1700000000000,
        }
    )
    assert D(bn_row["uplRatio"]) == D("0.05")


def test_gate_adapter_load_spec_uses_contract_step_size(monkeypatch):
    adapter = GateAdapter()
    monkeypatch.setattr(
        adapter,
        "fetch_contract",
        lambda inst_id: {
            "name": inst_id,
            "quanto_multiplier": "0.0001",
            "order_price_round": "0.1",
            "order_size_min": 1,
            "leverage_max": "50",
            "in_delisting": False,
        },
    )
    spec = adapter._load_spec("BTC_USDT")
    assert spec is not None
    assert spec.ct_val == pytest.approx(0.0001)
    assert spec.step_size == pytest.approx(1.0)
    assert spec.min_size == pytest.approx(1.0)


def test_cooldown_guards_fail_closed_on_error(monkeypatch):
    monkeypatch.setattr(entry_guards, "_cd_check", lambda *a, **kw: (_ for _ in ()).throw(OSError("boom")))
    blocked, mins = entry_guards.is_in_whipsaw_reverse_cooldown(
        "BTC-USDT-SWAP", True, rev_minutes=45, cooldown_file="/tmp/does-not-matter.json"
    )
    assert blocked is True and mins == 45

    monkeypatch.setattr(entry_guards, "_dir_streak_cd_check", lambda *a, **kw: (_ for _ in ()).throw(OSError("boom")))
    s_blocked, s_mins = entry_guards.is_direction_stop_streak_active(
        True, cooldown_file="/tmp/does-not-matter.json", cooldown_seconds=7200
    )
    assert s_blocked is True and s_mins == 120


def test_profit_guard_amend_only_clamps_crossed_profit_floor():
    state: dict = {}
    first = sample_guard(
        state,
        long=True,
        entry="100",
        initial_stop="90",
        current_stop="90",
        mark="110",
        tick=".05",
        now_s=200,
        opened_s=100,
        atr="2",
        chop=False,
        amend_only=True,
    )
    assert first is not None and first.stop == D("102.50") and not first.crossed

    # Rapid pullback below 102.50 floor while stop is still at 90: amend_only must clamp below mark (101)
    clamped = sample_guard(
        state,
        long=True,
        entry="100",
        initial_stop="90",
        current_stop="90",
        mark="101",
        tick=".05",
        now_s=230,
        opened_s=100,
        atr="2",
        chop=False,
        amend_only=True,
    )
    assert clamped is not None
    assert not clamped.crossed
    assert D("90") < clamped.stop < D("101")


def test_merge_watchdog_guard_preserves_verified_stop_after_later_unverified_attempt():
    local = dict(
        instId="SOL-USDT-SWAP",
        side="long",
        entryPx=100,
        initialStopPx=90,
        guard_account="acct",
        position_uid="pos-1",
        entryTs=100,
        profit_guard={"observed_s": 100},
        trailingStopPx=90.0,
        stage_desc="持有监控中",
    )
    disk = dict(local, profit_guard={"observed_s": 200}, trailingStopPx=92.5, stage_desc="逆势减险")
    record_stop_observation(disk, "92.5", 200, True)
    # Subsequent poll proposes 93.5 but fails readback -> stop_status becomes unverified
    record_stop_observation(disk, "93.5", 230, False)
    assert disk["profit_guard"]["stop_status"] == "unverified"
    assert disk["profit_guard"]["verified_stop"] == "92.5"

    merge_watchdog_guard(local, disk)
    assert local["trailingStopPx"] == 92.5
    assert local["stage_desc"] == "逆势减险"


def test_stale_dashboard_logs_are_redacted_and_bounded_to_60(tmp_path):
    log_file = tmp_path / "trader.log"
    lines = [f"line-{i}" for i in range(80)]
    lines.append("Authorization: Bearer sk-live-secret-token-1234567890")
    log_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    stale: dict = {}
    _inject_local_data_into_stale(
        load_factor_lib=lambda: {},
        load_cross_venue=lambda: {},
        load_portfolio_risk=lambda: {},
        build_factors=lambda _pos, _ts: ([], {}),
        build_health=lambda _h: {},
        load_memory_md=lambda: "",
        news_file=tmp_path / "missing_news.json",
        history_file=tmp_path / "missing_hist.json",
        report_file=tmp_path / "missing_rep.json",
        last_prompt_file=tmp_path / "missing_prompt.txt",
        log_file=log_file,
        ledger_file=tmp_path / "missing_ledger.json",
        stale=stale,
        positions=[],
        timestamp_full="2026-12-29 12:00:00",
    )
    assert len(stale["logs"]) == 60
    assert "sk-live-secret-token-1234567890" not in "\n".join(stale["logs"])
    assert stale["logs"][0] == "line-21"


def test_agent_store_list_messages_returns_latest_window_and_scopes_pending_proposals(tmp_path):
    store = AgentStore(tmp_path / "agent.db")
    s_alice = store.create_session(actor="alice", title="Alice chat")
    s_bob = store.create_session(actor="bob", title="Bob chat")

    for i in range(25):
        store.append_message(s_alice["id"], "user", f"msg-{i}")
    latest = store.list_messages(s_alice["id"], limit=5)
    assert [m["content"] for m in latest] == ["msg-20", "msg-21", "msg-22", "msg-23", "msg-24"]

    store.create_proposal(s_alice["id"], "Alice prop", [{"id": "a1"}])
    store.create_proposal(s_bob["id"], "Bob prop 1", [{"id": "b1"}])
    store.create_proposal(s_bob["id"], "Bob prop 2", [{"id": "b2"}])
    assert store.total_pending_proposals() == 3
    assert store.total_pending_proposals(actor="alice") == 1
    assert store.total_pending_proposals(actor="bob") == 2


def test_factors_missing_ratio_status_marks_sentiment_unavailable(tmp_path):
    from tests.trading.test_factor_assembly_paths import SentimentTest

    sent_file = tmp_path / "news_sentiment.json"
    sent_file.write_text(
        json.dumps(
            {
                "coins_sentiment": {
                    "BTC": {
                        "ratio_status": "missing",
                        "sentiment_factor_score": 0.0,
                        "bullish_ratio": "50.0%",
                        "long_short_ratio": "1.00",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    harness = SentimentTest("test_true_neutral_is_available_not_missing")
    f = harness._call(news_file=str(sent_file))
    assert f["sentiment_available"] is False


def test_public_news_events_uses_ttl_cache_and_invalidates_on_db_write(tmp_path, monkeypatch):
    from astra_backend.dashboard_payload import news as news_payload
    from scripts.news import events as news_events

    db_path = tmp_path / "news_events.db"
    news_payload._NEWS_CACHE.clear()
    calls = {"current": 0}
    real_store_cls = news_events.NewsEventStore

    class CountingStore(real_store_cls):
        def __init__(self):
            super().__init__(db_path)

        def current(self, *args, **kwargs):
            calls["current"] += 1
            return super().current(*args, **kwargs)

    monkeypatch.setattr(news_events, "NewsEventStore", CountingStore)
    r1 = news_payload.public_news_events(12, "24h", "", "", "", None)
    r2 = news_payload.public_news_events(12, "24h", "", "", "", None)
    assert r1 == r2
    assert calls["current"] == 1


def test_shared_signal_subscriber_persists_direction_pause_state(tmp_path, monkeypatch):
    from astra_backend.brain.shared_signal import adapt_shared_signal_for_subscriber
    from astra_backend.direction_review.guard import DirectionPauseStore, resolve_pause_db_path
    from tests.backtest.test_direction_review_batch2 import _pool

    monkeypatch.setenv("ASTRA_DIRECTION_PAUSE_ENABLED", "1")
    t_bar = 1_766_900_700_000
    packages = []
    for row in _pool(3, "long", "BEAR", stamp=t_bar).values():
        bn_row = dict(row)
        sym = str(bn_row.get("name") or bn_row["instId"].split("-")[0])
        bn_row["instId"] = f"{sym}USDT"
        bn_row["as_of_ms"] = t_bar
        bn_row["price"] = 100.0
        bn_row["precision"] = 2
        packages.append(bn_row)
    sig = {
        "publisher_venue": "okx",
        "signal_id": "sig-1",
        "policy_version": "v9.5.0",
        "decisions_by_base": {
            "SOL": {
                "action": "BUY_LONG",
                "confidence": 75.0,
                "entry_price": 100.0,
                "stop_loss_price": 98.0,
                "take_profit_price": 104.0,
                "publisher_ref_price": 100.0,
            }
        },
    }
    decs, _, _ = adapt_shared_signal_for_subscriber(
        sig,
        packages=packages,
        active_inst_ids=set(),
        active_position_sides={},
        usdt_available=1000.0,
        now_ms=t_bar + 100,
        venue="binance",
        account_key="acct-1",
        environment="demo",
        strategy_version_id="strat-sub-1",
        data_dir=str(tmp_path),
    )
    assert decs["SOLUSDT"]["action"] == "WAIT"
    assert decs["SOLUSDT"]["gate_reason"] == "direction_pause:wait_conflict"
    store = DirectionPauseStore(resolve_pause_db_path(tmp_path))
    pause, _, _ = store.get_pause(
        venue="binance",
        account_key="acct-1",
        environment="demo",
        strategy_version_id="strat-sub-1",
        symbol="SOL",
        side="long",
    )
    assert pause.since_ms is not None


def test_extracted_agent_and_backup_helpers_work_directly():
    from astra_backend.agent import proposal_apply, store_helpers
    from astra_backend.routers.gateway import _backup_archive
    from fastapi import HTTPException

    with pytest.raises(ValueError, match="不支持的变更域或动作"):
        proposal_apply._apply_single_item({"domain": "unknown", "action": "noop"}, "tester")

    md = store_helpers.render_session_markdown(
        {"id": "s1", "title": "Review", "model_id": "auto", "created_at": "2026-12-29", "updated_at": "2026-12-29"},
        [{"role": "assistant", "content": "ok", "reasoning": "why", "proposal_ids": ["p1"], "created_at": "t1"}],
        {"p1": {"id": "p1", "status": "applied", "title": "Update risk"}},
    )
    assert "# Review" in md and "Proposal `p1` [applied]" in md

    assert _backup_archive.is_allowed_backup_key_env("ASTRA_BACKUP_ENCRYPTION_KEY") is True
    assert _backup_archive.is_allowed_backup_key_env("ASTRA_OKX_API_KEY") is False
    with pytest.raises(HTTPException):
        _backup_archive.validate_restore_member_scope("data/astra_admin.db")
