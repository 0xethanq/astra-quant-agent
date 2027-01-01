import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from astra_backend.execution.limit_expiry import check_limit_expiry
from astra_backend.trace_store import TraceStore
from scripts import protection_watchdog, risk_constants
from scripts.trader.order_lifecycle import cancel_expired_or_drifted_limit_orders
from scripts.trader.order_protection_attach import finalize_accepted_order

START = 1_798_617_721_676
TTL = 900_000


@pytest.fixture
def entry(tmp_path, request, monkeypatch):
    venue = getattr(request, "param", "okx")
    iid = {"okx": "BTC-USDT-SWAP", "gate": "BTC_USDT", "binance": "BTCUSDT"}[venue]
    env = SimpleNamespace(venue=venue, mode="demo", identity=f"{venue}:demo:test")
    store = TraceStore(tmp_path / "trace.db")
    store.upsert_order_intent(client_order_id="cid", intent_id="intent", cycle_id="c", account_key=env.identity,
                              venue=venue, environment="demo", inst_id=iid, side="buy", order_type="limit",
                              state="live", venue_order_id="123", created_ms=START)
    row = dict(instId=iid, ordId="123", clOrdId="x-tag-cid" if venue == "binance" else "cid", side="buy", state="live", cTime=str(START),
               reduceOnly="false", ordType="limit", accFillSz="0")
    rest = Mock()
    rest.order_details.return_value = row
    rest.pending_orders.return_value = [row]
    record = Mock()
    monkeypatch.setattr(risk_constants, "LIMIT_ORDER_TTL_MINUTES", 15)
    finalize_accepted_order(rows=[row], inst_id=iid, side="buy", pos_side="long", ord_type="limit",
                            target_venue=venue, effective_tp=120, effective_sl=80, want_lever=1, watch=None,
                            scenario_exit=None, entry_plan={}, venue_ctx={}, env=env, cl_ord_id="cid",
                            trace_store=store, reservation=None, okx_rest=rest, record_open_intent=record,
                            confirm_signal_reservation=Mock(), release_signal_reservation=Mock(),
                            confirm_filled_protection=Mock())
    plan = record.call_args.kwargs["entry_plan"]
    assert plan["limit_ttl_ms"] == TTL
    monkeypatch.setattr(risk_constants, "LIMIT_ORDER_TTL_MINUTES", 45)
    rest.reset_mock()
    intent = dict(instId=iid, side="buy", ts=START, entry_plan=plan)
    return SimpleNamespace(store=store, env=env, rest=rest, intent=intent, row=row)


def check(e, now=START + TTL):
    return check_limit_expiry(intents=[e.intent, e.intent], environment=e.env, rest=e.rest,
                              now_ms=now, deadline=time.monotonic() + 10, store=e.store)


@pytest.mark.parametrize("entry", ["okx", "gate", "binance"], indirect=True)
def test_watchdog_frozen_deadline_and_terminal_dedup(entry, tmp_path, monkeypatch):
    e = entry
    assert not check(e, START + TTL - 1)
    e.rest.order_details.assert_not_called()
    e.rest.order_details.side_effect = [e.row, dict(e.row, state="canceled")]
    e.rest.positions.return_value = e.rest.pending_algo_orders.return_value = []
    monkeypatch.setattr("scripts.okx_runtime.current_environment", lambda: e.env)
    monkeypatch.setattr("astra_backend.trace_store.get_trace_store", lambda: e.store)
    (tmp_path / "open_order_intents.json").write_text(json.dumps([e.intent]))
    report = protection_watchdog.run_protection_watchdog(
        okx_rest_mod=e.rest, load_trackers_fn=dict, tracker_path=tmp_path / "tracker.json",
        state_path=tmp_path / "report.json", now_s=(START + TTL) / 1000,
    )
    assert report["limit_expiry"][0]["state"] == "canceled"
    assert report["limit_expiry"][0]["overdue_ms"] == 0
    assert not check(e)
    e.rest.cancel_order.assert_called_once_with(e.row["instId"], "123", env=e.env)


@pytest.mark.parametrize("change", [dict(reduceOnly="true"), dict(clOrdId="other"), dict(side="sell"),
                                    dict(instId="ETHUSDT"), dict(ordId="124"), dict(ordType="market"),
                                    dict(cTime=str(START + 1)), dict(cTime="0"), dict(state="unknown")])
def test_fail_closed_on_mismatch_or_young_exchange_order(entry, change):
    entry.rest.order_details.return_value = dict(entry.row, **change)
    assert check(entry)[0]["state"] == "unconfirmed"
    entry.rest.cancel_order.assert_not_called()


def test_no_legacy_or_cross_account_cancellation(entry):
    entry.intent["entry_plan"].pop("limit_ttl_ms")
    assert not check(entry)
    entry.intent["entry_plan"]["limit_ttl_ms"] = TTL
    entry.env.identity = "okx:demo:other"
    assert not check(entry)
    entry.intent["entry_plan"]["account"] = entry.env.identity
    assert not check(entry)
    entry.rest.order_details.assert_not_called()


@pytest.mark.parametrize("reply,expected,qty", [
    (None, "partially_filled", 1), (TimeoutError(), "partially_filled", 1),
    (dict(state="live"), "partially_filled", 1), (dict(state="canceled", accFillSz="1"), "canceled", 1),
    (dict(state="filled", accFillSz="2"), "filled", 2),
])
def test_partial_and_racing_fills_survive_cancel(entry, reply, expected, qty):
    partial = dict(entry.row, state="partially_filled", accFillSz="1")
    entry.rest.order_details.side_effect = [partial, dict(entry.row, **reply) if isinstance(reply, dict) else reply]
    result = check(entry)
    assert result[0]["state"] == ("unconfirmed" if expected == "partially_filled" else expected)
    assert entry.store.list_ambiguous_or_live_intents(states=[expected])[0]["filled_sz"] == qty
    assert entry.rest.cancel_order.call_count == 1


def test_main_cycle_honors_frozen_deadline_without_releasing_on_missing_receipt(entry):
    entry.rest.order_details.return_value = None
    args = dict(okx_rest=entry.rest, all_factors=[], open_intents=[entry.intent], account=entry.env.identity)
    assert not cancel_expired_or_drifted_limit_orders(now_ms=START + TTL - 1, **args)
    entry.rest.cancel_order.assert_not_called()
    assert not cancel_expired_or_drifted_limit_orders(now_ms=START + TTL, **args)
    entry.rest.cancel_order.assert_called_once()


def test_terminal_before_cancel_and_timeout_do_not_resubmit(entry):
    entry.rest.cancel_order.side_effect = TimeoutError()
    result = check(entry)
    assert result[0]["state"] == "unconfirmed" and result[0]["error"] == "TimeoutError"
    entry.rest.order_details.return_value = dict(entry.row, state="filled", accFillSz="1")
    assert check(entry)[0]["state"] == "filled"
    entry.rest.cancel_order.assert_called_once()


def test_cancellation_race_does_not_reopen_slot(entry, monkeypatch):
    monkeypatch.setattr("astra_backend.trace_store.get_trace_store", lambda: entry.store)
    entry.rest.order_details.return_value = dict(entry.row, state="filled", accFillSz="1")
    assert not cancel_expired_or_drifted_limit_orders(
        now_ms=START + TTL, okx_rest=entry.rest, all_factors=[], open_intents=[entry.intent],
        account=entry.env.identity,
    )
    assert entry.store.list_ambiguous_or_live_intents(states=["filled"])[0]["filled_sz"] == 1


@pytest.mark.parametrize("entry", ["binance"], indirect=True)
def test_acknowledged_broker_tag_must_match_not_just_the_suffix(entry):
    entry.rest.order_details.return_value = dict(entry.row, clOrdId="x-other-cid")
    assert check(entry)[0]["state"] == "unconfirmed"
    entry.rest.cancel_order.assert_not_called()
