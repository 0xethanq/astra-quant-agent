"""Offline exercise of the cycle gate through the order pipeline and health dashboard."""
import json
import time
from unittest.mock import Mock

import pytest

from astra_backend.execution.entry_health import EntryHealthGate, candle_expiry_ms
from astra_backend.health_center import _risk
from scripts.okx_runtime import OKXEnvironment
from scripts.trader import cycle_stages, entry_execution, state_snapshot
from tests.trading.test_entry_execution_gates import Harness
from tests.trading.test_order_submit_guards import INST, Rig


@pytest.fixture
def env():
    return OKXEnvironment("live", "account", "key", "pass")


def candidate(env, *, position=None):
    gate = EntryHealthGate(env.identity)
    factor = dict(instId=INST, market_data_valid=True, market_expiry_ms=int(time.time()*1000)+600_000,
                  position=position)
    assert not gate.check_candidates([factor], {INST: {"decision": {"action": "BUY_LONG"}}})
    return gate


def client(rig):
    rest = rig.okx
    rest.balances = Mock(return_value=[{"details": [{"ccy": "USDT", "availBal": "500"}]}])
    rest.positions = Mock(return_value=[])
    rest.pending_algo_orders = Mock(return_value=[])
    rest.ticker = Mock(return_value={"last": "100000", "bidPx": "99999", "askPx": "100001",
                                     "ts": str(int(time.time()*1000))})
    return rest


def submit(rig, env, gate):
    return rig.run(venue_ctx={"margin_usdt": "50"}, current_environment=lambda: env,
                   entry_health=gate, record_open_intent=lambda *args, **kwargs: None)


def test_candle_deadline_and_gaps(monkeypatch):
    now = 1_800_000_000_000
    monkeypatch.setattr(time, "time", lambda: now // 1000)
    windows = [[[str(now)], [str(now - interval)]] for interval in (900_000, 3_600_000, 14_400_000)]
    assert candle_expiry_ms(*windows) == now + 1_800_000
    windows[1][1][0] = str(now - 7_200_000)
    assert candle_expiry_ms(*windows) == 0
    assert candle_expiry_ms(None, [], []) == 0


@pytest.mark.parametrize("action", ["BUY_LONG", "SELL_SHORT"])
@pytest.mark.parametrize("in_position", [True, False])
def test_market_failure_vetoes_both_entry_and_scale_in(env, monkeypatch, action, in_position):
    h = Harness()
    h.brain = {INST: {"decision": {"action": action, "confidence": 95, "margin_usdt": 100}}}
    h.factor.update(market_data_valid=True, market_expiry_ms=int(time.time()*1000) - 1)
    if in_position:
        side = "long" if action == "BUY_LONG" else "short"
        h.factor["position"] = {"side": side, "instId": INST, "pos": 2, "upl": 10, "uplRatio": 1,
                                "margin": 200, "avgPx": 95000 if side == "long" else 105000}
        h.trackers = {f"{INST}_{side}": {"scale_count": 0}}
        h.pyramiding = (True, True)
    gate = EntryHealthGate(env.identity)
    monkeypatch.setattr("tests.trading.test_entry_execution_gates.execute_entry_scan",
                        lambda **kw: entry_execution.execute_entry_scan(**kw, entry_health=gate))
    assert h.run() is True
    assert not h.submitted and not h.notified
    assert entry_execution.ENTRY_OUTCOMES[INST]["reason_code"] == "health_market"
    gate = EntryHealthGate(env.identity)
    h.factor.update(market_expiry_ms=int(time.time()*1000) + 60_000)
    assert h.run() is False
    assert h.submitted[0][1]["entry_health"] is gate


@pytest.mark.parametrize("source", ["positions", "balances", "pending_algo_orders"])
def test_account_or_stop_probe_failure_latches_before_reserving(env, source):
    rig = Rig()
    rest = client(rig)
    rest.positions.return_value = [{"instId": "OTHER", "pos": "1", "posSide": "long"}]
    getattr(rest, source).side_effect = TimeoutError("private")
    gate = candidate(env)
    reason = "health_protection" if source == "pending_algo_orders" else "health_account"
    assert submit(rig, env, gate) == (False, reason)
    getattr(rest, source).side_effect = None
    rest.positions.return_value = []
    assert submit(rig, env, gate) == (False, reason)
    assert not rig.released and not rest.orders and not rest.leverage_calls
    rest.ticker.assert_not_called()
    assert submit(rig, env, candidate(env))[0] is True
    assert len(rest.orders) == 1


def test_stops_must_be_live_distinct_reducing_and_cover_actual_size(env):
    rig = Rig()
    rest = client(rig)
    pos = {"instId": INST, "pos": "-2", "posSide": "net"}
    rest.positions.return_value = [pos]
    stop = dict(instId=INST, state="live", side="buy", slTriggerPx="105000", algoId="1", sz="1")
    rest.pending_algo_orders.return_value = [
        stop, stop, {**stop, "algoId": "8", "expireTime": "1"}, {**stop, "algoId": "2", "side": "sell"}, {**stop, "algoId": "3", "state": "canceled"},
        {**stop, "algoId": "4", "reduceOnly": "false"}, {**stop, "algoId": "5", "slTriggerPx": "0"},
        {**stop, "algoId": "6", "instId": "OTHER"}, {**stop, "algoId": "7", "sz": "0.997999999999999999"},
    ]
    assert submit(rig, env, candidate(env, position=pos)) == (False, "health_protection")
    rest.pending_algo_orders.return_value = [stop, {**stop, "algoId": "2", "sz": "0.998"}]
    assert not candidate(env, position=pos).check_account(rest, env, INST, "50")
    rest.pending_algo_orders.return_value = [{**stop, "sz": "", "closePosition": True}]
    assert not candidate(env, position=pos).check_account(rest, env, INST, "50")
    assert candidate(env).check_account(rest, env, INST, "50") == "health_account"
    assert not rest.orders


@pytest.mark.parametrize("change", [{"instId": "OTHER"}, {"venue": "other"}, {"ts": 1}, {"ts": None}, {"bidPx": 0}, {"askPx": "NaN"}, {"last": ""}])
def test_bad_execution_quote_releases_reservation_without_dispatch(env, change):
    rig = Rig()
    rest = client(rig)
    rest.ticker.return_value.update(change)
    assert submit(rig, env, candidate(env)) == (False, "health_quote")
    assert rig.released == [("res-1", "health_quote")]
    assert not rig.confirmed and not rest.orders


def test_expiry_during_venue_preflight(env, monkeypatch):
    from scripts.trader import order_submit

    rig = Rig()
    rest = client(rig)
    original = order_submit.validate_pre_submission_gates
    def slow_preflight(**kwargs):
        result = original(**kwargs)
        rest.ticker.return_value["ts"] = "0"
        return result
    monkeypatch.setattr(order_submit, "validate_pre_submission_gates", slow_preflight)
    assert submit(rig, env, candidate(env)) == (False, "health_quote")
    assert not rest.orders and rig.released == [("res-1", "health_quote")]


def test_disclosure_round_trip_and_recovery(tmp_path):
    path = tmp_path / "cycle_disclosure.json"
    for reason in ("health_market", "health_account", "health_protection", "health_quote", ""):
        state_snapshot.emit_cycle_disclosure(
            broken_venues=[], entries_blocked=bool(reason), session={}, health_block=reason,
            disclosure_file=str(path), payload_fn=cycle_stages.cycle_disclosure_payload,
            summary_fn=cycle_stages.cycle_disclosure_summary,
            write_snapshot_fn=cycle_stages.write_cycle_disclosure_snapshot, write_json=state_snapshot.atomic_write_json)
        check = _risk(tmp_path, int(time.time()), False, None)
        assert check["state"] == ("blocked" if reason else "healthy")
        assert check["reason"] == (reason or "cycle_clean")
        assert json.loads(path.read_text())["clean"] is (not reason)


@pytest.mark.parametrize("bad", [None, [], [{}], [{"details": [{"ccy": "USDT", "availBal": "NaN"}]}]])
def test_malformed_account_fails_before_any_order(env, bad):
    rig = Rig()
    rest = client(rig)
    rest.balances.return_value = bad
    assert submit(rig, env, candidate(env)) == (False, "health_account")
    assert not rest.orders and not rig.released


@pytest.mark.parametrize("positions, pending, balance", [
    (None, [], "0"), ([{"pos": "NaN"}], [], "0"), ([], None, "0"),
    ([], [], None), ([], [], "NaN"), ([], [], "invalid"),
])
def test_unreadable_initial_snapshot_aborts_cycle(env, positions, pending, balance):
    rest = client(Rig())
    rest.pending_orders = Mock(return_value=pending)
    rest.balances.return_value = None if balance is None else [{"details": [{"ccy": "USDT", "availBal": balance}]}]
    assert cycle_stages.fetch_positions_and_reconcile(
        entries_blocked=False, current_environment=lambda: env, okx_rest=rest,
        query_positions=lambda: (True, positions, ""), reconcile_reservation_ledger=Mock(),
    ) is None


def test_account_binding_and_expiry(env, monkeypatch):
    rest = client(Rig())
    other = OKXEnvironment("demo", "account", "key", "pass")
    assert candidate(env).check_account(rest, other, INST, "50") == "health_account"
    rest.balances.assert_not_called()
    gate = candidate(env)
    assert not gate.check_account(rest, env, INST, "50")
    future = time.time() + 61
    monkeypatch.setattr(time, "time", lambda: future)
    assert gate.check_quote(rest.ticker.return_value, env, env.venue) == "health_account"


@pytest.mark.parametrize("reason,level,budget", [
    ("cycle_clean", "normal", 100), ("market_slow", "mild", 50),
    ("health_market", "moderate", 0), ("health_quote", "moderate", 0),
    ("health_protection", "severe", 0), ("health_account", "severe", 0),
    ("breaker", "emergency", 0),
])
def test_policy_round_trip(tmp_path, reason, level, budget):
    from astra_backend.metrics import render_prometheus
    from astra_backend.ops_alerts import evaluate_snapshot_rules

    path = tmp_path / "cycle_disclosure.json"
    state_snapshot.emit_cycle_disclosure(
        broken_venues=[], entries_blocked=False, session={}, risk_reason=reason,
        disclosure_file=str(path), payload_fn=cycle_stages.cycle_disclosure_payload,
        summary_fn=cycle_stages.cycle_disclosure_summary,
        write_snapshot_fn=cycle_stages.write_cycle_disclosure_snapshot, write_json=state_snapshot.atomic_write_json)
    cycle = json.loads(path.read_text())
    now = int(time.time())
    assert cycle["entries_blocked"] is (budget == 0)
    assert cycle["clean"] is (budget == 100)
    check = _risk(tmp_path, now, False, None)
    assert check["reason"] == reason
    assert check["metrics"]["risk_level"] == level
    assert check["metrics"]["entry_budget_pct"] == budget
    assert check["metrics"]["breaker"] is (level == "emergency")
    assert _risk(tmp_path, now, True, None)["metrics"]["entry_budget_pct"] == 0
    assert _risk(tmp_path, now + 2800, False, None)["state"] == "unknown"
    metrics = render_prometheus({"cycle_disclosure": cycle, "generated_at": now})
    ordinal = ("normal", "mild", "moderate", "severe", "emergency").index(level)
    assert f"astra_cycle_risk_level {ordinal}\n" in metrics
    assert f"astra_cycle_entry_budget_percent {budget}\n" in metrics
    expired = render_prometheus({"cycle_disclosure": cycle, "generated_at": now + 2800})
    assert "astra_cycle_risk_level" not in expired

    def firing(ts):
        rules = evaluate_snapshot_rules({"cycle_disclosure": cycle}, now=ts)
        return next(row for row in rules if row["rule_id"] == "circuit_breaker_tripped")["firing"]
    assert firing(now) is (level == "emergency")
    assert not firing(now + 2800)
    cycle["entry_budget_pct"] = 75
    path.write_text(json.dumps(cycle))
    assert _risk(tmp_path, now, False, None)["state"] == "unknown"


@pytest.mark.parametrize("side", ["long", "short"])
@pytest.mark.parametrize("delay,size,margin", [(3000, "3", 60), (3001, "1.5", 30)])
def test_budget_reaches_venue_reservation_and_real_trace(env, tmp_path, monkeypatch, side, delay, size, margin):
    from decimal import Decimal
    from astra_backend.trace_store import TraceStore

    trace = TraceStore(tmp_path / "trace.db")
    monkeypatch.setattr("astra_backend.trace_store.get_trace_store", lambda: trace)
    rig = Rig() if side == "long" else Rig(tp=95000, sl=105000)
    rest = client(rig)
    reserve = Mock(return_value=rig.routing)
    gate = candidate(env)
    gate.observe_latency({"latency": {"ticker": {"p95_ms": delay}}})
    gate.observe_latency({"latency": {"ticker": {"p95_ms": 10}}})
    ctx = dict(margin_usdt="60", leverage=5, ct_val="0.001", min_sz="0.1", notional_usdt="300")
    ok, reason = rig.run(venue_ctx=ctx, pos_side=side, current_environment=lambda: env, entry_health=gate,
                         route_and_reserve_signal=reserve, record_open_intent=lambda *a, **kw: None)
    assert ok, reason
    assert reserve.call_args.kwargs["margin_usdt"] == margin
    assert reserve.call_args.kwargs["notional_usdt"] == margin * 5
    assert Decimal(rest.orders[0][2]) == Decimal(size)
    rows = trace.list_ambiguous_or_live_intents(account_key=env.identity, states=["accepted", "live"])
    assert len(rows) == 1 and Decimal(str(rows[0]["requested_sz"])) == Decimal(size)
    assert candidate(env).risk_reason == "cycle_clean"


def test_slow_feed_minimum_lot_cannot_restore_original_budget(env):
    rig = Rig()
    rest = client(rig)
    gate = candidate(env)
    gate.observe_latency({"latency": {"candles": {"p95_ms": 3100}}})
    ctx = dict(margin_usdt="39.96", leverage=5, ct_val="0.001", min_sz="1")
    assert rig.run(venue_ctx=ctx, current_environment=lambda: env, entry_health=gate) == (False, "health_budget")
    assert not rest.orders and rig.released == [("res-1", "health_budget")]
    assert gate.risk_reason == "market_slow"


def test_breaker_trips_during_preflight_and_cannot_relax_in_cycle(env, tmp_path, monkeypatch):
    from scripts.trader import order_submit

    path = tmp_path / "circuit_breaker.json"
    rig = Rig()
    rest = client(rig)
    gate = candidate(env)
    gate.breaker_file = path
    validate = order_submit.validate_pre_submission_gates

    def trip(**kwargs):
        result = validate(**kwargs)
        path.write_text(json.dumps({"active": True}))
        return result
    monkeypatch.setattr(order_submit, "validate_pre_submission_gates", trip)
    assert submit(rig, env, gate) == (False, "breaker")
    assert not rest.orders and rig.released == [("res-1", "breaker")]
    path.write_text(json.dumps({"active": True, "expires_at_ts": time.time()-1}))
    assert gate.block("health_quote") == "breaker"
    assert not EntryHealthGate(env.identity, breaker_file=str(path)).check_breaker()
    path.write_text("broken")
    assert EntryHealthGate(env.identity, breaker_file=str(path)).check_breaker() == "breaker_error"


def test_stops_checked_without_entry_signals_and_amend_requires_clearance(env):
    rest = client(Rig())
    gate = EntryHealthGate(env.identity)
    positions = [dict(instId=INST, pos="2", posSide="long")]
    assert gate.check_protection(rest, env, positions) == "health_protection"
    assert not gate.allow_amend(lambda: (False, ""))
    gate.after_scan({"latency": {}}, True)
    assert gate.risk_reason == "breaker"
    fresh = EntryHealthGate(env.identity)
    assert fresh.allow_amend(lambda: (False, ""))
    assert not fresh.allow_amend(lambda: (True, ""))
    assert fresh.risk_reason == "breaker"


def test_market_snapshot_and_risk_share_counter():
    from scripts import ai_factor_trader, market_data_service

    assert ai_factor_trader.market_health.note_call is market_data_service.note_call
    assert ai_factor_trader.market_health.write_snapshot is ai_factor_trader.write_market_data_health_snapshot


def test_risk_tiers_prioritize_blocks_and_validate_budget_precision():
    from astra_backend.execution.risk_tiers import apply_reduced_budget, cycle_policy, within_reduced_budget

    assert cycle_policy("market_slow", True, False)["risk_reason"] == "reconciliation"
    assert cycle_policy("market_slow", False, True)["entry_budget_pct"] == 0
    assert cycle_policy("health_protection", True, True)["risk_level"] == "severe"
    assert cycle_policy("breaker", True, True)["risk_level"] == "emergency"
    ctx = dict(margin_usdt="0.123456789123456789", leverage=2, ct_val=1, min_sz="0.0001")
    assert apply_reduced_budget(ctx)
    assert within_reduced_budget(ctx, "1", "0.123456789123456789")
    assert not within_reduced_budget(ctx, "1", "0.123456789123456790")
    for bad in ["NaN", "Infinity", None, "0", "-1"]:
        assert not apply_reduced_budget({**ctx, "margin_usdt": bad})


def test_unsafe_reprice_uses_existing_drift_cancel_and_preserves_exits(env, monkeypatch):
    from scripts.trader.order_lifecycle import cancel_expired_or_drifted_limit_orders

    monkeypatch.setenv("ASTRA_SMART_AMEND_ENABLED", "1")
    monkeypatch.setattr("scripts.trader.brackets.instrument_price_tick", lambda symbol: 0.1)
    rest = Mock()
    order = dict(instId=INST, ordId="order1", side="buy", state="live", ordType="post_only", px="100")
    rest.pending_orders.return_value = [order, {**order, "ordId": "exit", "reduceOnly": True}]
    rest.order_details.return_value = {"state": "canceled"}
    gate = EntryHealthGate(env.identity)
    gate.block("health_protection")
    permission = Mock(side_effect=lambda: gate.allow_amend(lambda: (False, "")))
    cancel_expired_or_drifted_limit_orders(
        all_factors=[dict(instId=INST, price=102, bid=101.8, ask=102, atr=1)], okx_rest=rest,
        open_intents=[dict(instId=INST, side="buy", entry_plan=dict(account=env.identity,
                           order_id="order1", stop_loss=97, take_profit=112))],
        account=env.identity, drift_atr=1.5, can_amend=permission,
    )
    permission.assert_called_once()
    rest.amend_order.assert_not_called()
    rest.cancel_order.assert_called_once_with(INST, "order1")
    fresh = EntryHealthGate(env.identity)
    assert not fresh.allow_amend(Mock(side_effect=TimeoutError()))
    assert fresh.reason == "breaker_error"


def test_under_minimum_after_health_reduction_has_a_reviewable_code(env):
    rig = Rig()
    rest = client(rig)
    gate = candidate(env)
    gate.observe_latency({"latency": {"candles": {"p95_ms": 3100}}})
    ctx = dict(margin_usdt="25", leverage=5, ct_val="0.001", min_sz="1")
    assert rig.run(venue_ctx=ctx, current_environment=lambda: env, entry_health=gate) == (False, "health_budget")
    assert not rest.orders and len(rig.released) == 1
