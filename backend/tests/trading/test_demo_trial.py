"""BTC trial qualification, risk sizing and durable execution against real SQLite."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from types import SimpleNamespace

import pytest

from astra_backend.execution import demo_trial
from astra_backend.trace.order_intent_repo import TrialBlocked
from astra_backend.trace_store import TraceStore
from scripts.trader import entry_execution
from tests.trading.test_entry_execution_gates import Harness

VENUES = [("okx", "BTC-USDT-SWAP"), ("gate", "BTC_USDT"), ("binance", "BTCUSDT")]


def environment(venue="okx"):
    return SimpleNamespace(
        mode="demo",
        venue=venue,
        identity=venue + ":demo:test",
        configured=True,
        simulated=True,
    )


def signal(raw=66):
    return dict(
        market_context={"market_regime": "TREND_EXPANSION"},
        decision=dict(
            confidence=raw,
            calibrated_confidence=raw - 12,
            action="BUY_LONG",
            decision_source="model",
            schema_version="llm_portfolio_v2",
            strategy_mode="llm_portfolio_v2",
            playbook="trend_continuation",
            cycle_id="test",
            leverage=4,
            margin_usdt=100,
            strategy_version="v2",
        ),
    )


def history(tmp_path, monkeypatch, env, exact=0):
    store = TraceStore(tmp_path / "trace.db")
    monkeypatch.setattr(demo_trial, "get_trace_store", lambda: store)
    monkeypatch.setattr(demo_trial, "resolve_data_dir", lambda: tmp_path)
    ledger = []
    for i in range(10):
        symbol = "BTC" if i < exact else "ETH"
        uid = store.open_or_resolve_position(
            account_key=env.identity,
            venue=env.venue,
            environment="demo",
            inst_id=symbol,
            pos_side="long",
            open_ts_ms=i + 1,
            open_px=100,
            initial_sz=1,
        )
        store.close_position_lifecycle(uid, net_pnl=-1)
        ledger.append(
            dict(
                inst=symbol,
                side="long",
                venue=env.venue,
                environment="demo",
                status="closed",
                position_uid=uid,
                pnl=-1,
                playbook="trend_continuation",
                market_regime="BEAR_TREND",
            )
        )
    (tmp_path / "trading_ledger.json").write_text(json.dumps(ledger))


@pytest.mark.parametrize("venue,inst", VENUES)
def test_scoped_trial_scan(tmp_path, monkeypatch, venue, inst):
    env = environment(venue)
    history(tmp_path, monkeypatch, env, exact=2)
    monkeypatch.setattr(entry_execution, "current_environment", lambda: env)
    monkeypatch.setattr(
        entry_execution, "resolve_account_equity_usdt", lambda *a, **kw: 1000
    )
    monkeypatch.setattr(entry_execution, "RISK_PER_TRADE_EQUITY_RATIO", 0.015)
    monkeypatch.setattr(entry_execution, "MAX_RISK_PER_TRADE_USDT", 0)
    monkeypatch.setenv("ASTRA_MIN_ENTRY_CONFIDENCE", "62")
    monkeypatch.setenv("ASTRA_CONFIDENCE_TIER_SIZING_ENABLED", "1")
    h = Harness()
    h.factor["instId"] = inst
    h.entry_conf_gate = 62
    h.brain = {inst: signal()}
    h.run()
    args, kwargs = h.submitted[0]
    plan = kwargs["venue_ctx"]["entry_plan"]
    assert plan["demo_trial"] and plan["admission_score"] == "62"
    assert plan["risk_weight_r"] == 0.25 and Decimal(plan["trial_unit_usdt"]) == 15
    assert 0 < Decimal(str(args[3])) * 5000 * Decimal("0.01") <= Decimal("3.75")
    assert h.intents[0]["ai_conf"] == 54
    assert "_demo_trial" not in h.brain[inst]["decision"]
    assert not demo_trial.qualify(signal(65.9), inst, env, 62)
    assert not demo_trial.qualify(signal(), inst, env, 70)
    assert not demo_trial.qualify(signal(74), inst, env, 62)
    assert not demo_trial.qualify(signal(), "ETH", env, 62)
    for field, value in [
        ("action", "WAIT"),
        ("action", "SELL_SHORT"),
        ("strategy_mode", "quant_pure"),
        ("gate_blocked", True),
        ("calibrated_confidence", 51),
    ]:
        info = signal()
        info["decision"][field] = value
        assert not demo_trial.qualify(info, inst, env, 62)
    env.identity += "other"
    assert not demo_trial.qualify(signal(), inst, env, 62)
    env.mode = "live"
    assert not demo_trial.qualify(signal(), inst, env, 62)


def test_exact_samples_never_get_trial(tmp_path, monkeypatch):
    env = environment()
    history(tmp_path, monkeypatch, env, exact=3)
    assert not demo_trial.qualify(signal(), "BTC", env, 62)


def test_reprice_only_reduces_size_and_refuses_minimum():
    ctx = dict(
        entry_plan=dict(trial_unit_usdt="100", trial_scale="0.25"),
        ct_val="0.01",
        min_sz="0.01",
    )
    assert demo_trial.capped_size(ctx, 3, 51000, 50000) == Decimal("2.5")
    assert demo_trial.capped_size(ctx, 1, 51000, 50000) == 1
    ctx["min_sz"] = 3
    assert not demo_trial.capped_size(ctx, 3, 51000, 50000)
    assert not demo_trial.capped_size(ctx, 3, None, 50000)


def submit(store, key, account="okx:demo:test", mode="demo"):
    return store.upsert_order_intent(
        client_order_id=key,
        cycle_id="cycle-" + key,
        intent_id=key,
        account_key=account,
        venue="okx",
        environment=mode,
        inst_id="BTC-USDT-SWAP",
        side="buy",
        pos_side="long",
        order_type="ioc",
        state="submitting",
        trial_unit_usdt="100",
    )


def close(store, key, when, pnl, protection="verified"):
    assert store.apply_order_execution(
        key, state="canceled", filled_sz=1, protection_state=protection
    )
    uid = store.open_or_resolve_position(
        account_key="okx:demo:test",
        venue="okx",
        environment="demo",
        inst_id="BTC-USDT-SWAP",
        pos_side="long",
        open_ts_ms=when,
        open_client_order_id=key,
        open_px=100,
        initial_sz=1,
    )
    store.close_position_lifecycle(uid, net_pnl=pnl)


def test_order_slot_serialized_across_connections_and_restarts(tmp_path):
    path = tmp_path / "trace.db"
    stores = [TraceStore(path), TraceStore(path)]

    def attempt(i):
        try:
            return submit(stores[i], str(i))
        except TrialBlocked:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = [r for r in pool.map(attempt, range(2)) if r]
    assert len(winners) == 1
    store = TraceStore(path)
    with pytest.raises(TrialBlocked, match="duplicate"):
        submit(store, winners[0])
    assert store.apply_order_execution(winners[0], state="ambiguous")
    with pytest.raises(TrialBlocked, match="pending"):
        submit(store, "blocked")
    assert submit(store, "other", "okx:demo:other")
    assert store.apply_order_execution(winners[0], state="canceled", filled_sz=0)
    assert submit(store, "blocked")
    with pytest.raises(TrialBlocked, match="invalid_scope"):
        submit(store, "real", "okx:live:test", "live")


def test_daily_counts_use_open_time_and_partial_fills(tmp_path, monkeypatch):
    store = TraceStore(tmp_path / "trace.db")
    midnight = 1798387200000
    monkeypatch.setattr(time, "time", lambda: midnight // 1000 + 60)
    for key, stamp in [
        ("yesterday", midnight - 1),
        ("today", midnight),
        ("next", midnight + 1),
    ]:
        submit(store, key)
        assert store.apply_order_execution(key, state="partially_filled", filled_sz=1)
        with pytest.raises(TrialBlocked, match="pending"):
            submit(store, "concurrent")
        close(store, key, stamp, -5)
    with pytest.raises(TrialBlocked, match="daily_limit"):
        submit(TraceStore(store.db_path), "tomorrow")
    monkeypatch.setattr(time, "time", lambda: midnight // 1000 + 86401)
    assert submit(store, "tomorrow")


@pytest.mark.parametrize(
    "pnl,state,reason",
    [(-100, "verified", "loss_limit"), (1, "unverified", "protection")],
)
def test_loss_and_protection_halts(tmp_path, pnl, state, reason):
    store = TraceStore(tmp_path / "trace.db")
    submit(store, "first")
    close(store, "first", 1000, pnl, state)
    with pytest.raises(TrialBlocked, match=reason):
        submit(store, "second")


@pytest.mark.parametrize("venue,inst", VENUES)
def test_submission_reserves_before_dispatch_and_rejects_live(
    tmp_path, monkeypatch, venue, inst
):
    from scripts.trader import order_submit

    store = TraceStore(tmp_path / "trace.db")
    env = environment(venue)
    monkeypatch.setattr("astra_backend.trace_store.get_trace_store", lambda: store)
    monkeypatch.setattr(order_submit, "_active_venue", lambda: venue)
    monkeypatch.setattr(
        order_submit, "_shared_venue_entry_gate", lambda **kw: (True, "")
    )
    monkeypatch.setattr(
        "astra_backend.exchanges.listing.ensure_contract_listed",
        lambda *a: SimpleNamespace(ok=True),
    )
    monkeypatch.setattr(
        "scripts.trader.order_validation.load_trading_env",
        lambda: {"order_mode": "smart"},
    )
    orders = []

    def place(inst_id, side, qty, **kw):
        assert (
            store.list_ambiguous_or_live_intents(account_key=env.identity)[0][
                "client_order_id"
            ]
            == kw["cl_ord_id"]
        )
        assert (
            Decimal(qty)
            * Decimal("0.01")
            * (Decimal(str(kw["px"])) - Decimal(str(kw["attach_sl"])))
            <= 25
        )
        orders.append(qty)
        return [dict(ordId="test", state="live")]

    def send():
        ctx = dict(
            cycle_id="cycle",
            intent_id="intent",
            schema_version="llm_portfolio_v2",
            execution_style="pullback_limit",
            confidence=55,
            confidence_tier="low",
            trial_account=env.identity,
            ct_val="0.01",
            min_sz="0.01",
            tick_size="0.1",
            entry_plan=dict(demo_trial=True, trial_unit_usdt="100", trial_scale="0.25"),
        )
        return order_submit.submit_protected_limit_order(
            inst,
            "buy",
            "long",
            5,
            65000,
            69000,
            63000,
            ctx,
            confirm_signal_reservation=lambda *a: None,
            record_open_intent=lambda *a, **kw: None,
            release_signal_reservation=lambda *a: None,
            route_and_reserve_signal=lambda *a, **kw: {"ok": True, "venue": venue},
            MAX_LEVERAGE=8,
            MIN_LEVERAGE=2,
            canonical_base=lambda i: "BTC",
            current_environment=lambda: env,
            fetch_ticker=lambda i: dict(last="65000"),
            okx_rest=SimpleNamespace(
                place_order=place,
                ticker=lambda *a, **kw: dict(
                    last="65000", bidPx="64999", askPx="65001"
                ),
            ),
            quantize_size=lambda v, s: v,
            venue_registry=SimpleNamespace(native_symbol_pure=lambda *a: inst),
        )

    assert send() == (True, "test")
    assert send() == (False, "trial_duplicate")
    env.mode = "live"
    assert send() == (False, "trial_invalid_scope")
    assert len(orders) == 1
