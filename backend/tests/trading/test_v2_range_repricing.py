from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts.brain import packages
from scripts.brain.portfolio_v2 import validate_and_normalize_portfolio_plan_v2
from scripts.factors.range_repricing import BAR_MS, build_range_setup, closed_range_bars
from scripts.trader import entry_execution, order_lifecycle, order_submit


SYMBOL = "SOL-USDT-SWAP"
ROWS_START = 1_800_000_000_000
SIGNAL_CLOSE = ROWS_START + 25 * BAR_MS


def _candle(index, high, low, close, confirmed="1"):
    return [ROWS_START + index * BAR_MS, close, high, low, close, 1, 0, 0, confirmed]


def _range_history(is_long):
    swings = [(94, 90, 92), (101, 97, 99), (110, 106, 108), (103, 99, 101)]
    bars = [_candle(i, *swings[i % 4]) for i in range(24)]
    rejection = (95, 89.5, 92) if is_long else (110.5, 105, 108)
    return bars + [_candle(24, *rejection)]


def _setup(is_long):
    rows = closed_range_bars(_range_history(is_long), as_of_ms=SIGNAL_CLOSE)
    return build_range_setup(rows, as_of_ms=SIGNAL_CLOSE)


def _decision(is_long):
    return {
        "action": "BUY_LONG" if is_long else "SELL_SHORT",
        "playbook": "wide_range_repricing",
        "execution_style": "market_ioc",
        "confidence": 75,
        "risk_weight_r": 1.0,
        "entry_price": 90.5 if is_long else 109.5,
        "stop_loss_price": 89.0 if is_long else 111.0,
        "take_profit_price": 100.0,
        "schema_version": "llm_portfolio_v2",
        "counter_4h_policy": "strict_4h",
    }


@pytest.mark.parametrize("is_long", [True, False])
def test_closed_rejection_promotes_both_sides_and_rules_out_wrong_side(is_long):
    setup = _setup(is_long)
    assert (setup["low"], setup["midpoint"], setup["high"]) == (90, 100, 110)
    pkg = {"instId": SYMBOL, "range_setup_15m": setup,
           "macro_4h": "BEAR" if is_long else "BULL", "structure_1h": "CHOP"}
    for candidate_long in (is_long, not is_long):
        decision = _decision(candidate_long)
        plan, errors = validate_and_normalize_portfolio_plan_v2(
            {"decisions": {SYMBOL: decision}}, packages=[pkg], strict_v2=True,
        )
        assert not errors
        result = plan["decisions"][SYMBOL]
        if candidate_long == is_long:
            assert result["action"] == decision["action"]
            assert result["execution_style"] == "post_only_maker"
            assert result["risk_weight_r"] == 0.5
        else:
            assert result["action"] == "WAIT"
            assert result["original_action"] == decision["action"]
            assert result["gate_reason"] == "range_missing_closed_rejection"


def test_forming_candle_and_later_confirmed_breakout_do_not_qualify():
    *history, sweep = _range_history(False)
    sweep[-1] = "0"
    assert build_range_setup(
        closed_range_bars([sweep, *reversed(history)], as_of_ms=SIGNAL_CLOSE),
        as_of_ms=SIGNAL_CLOSE,
    ) is None
    bars = _range_history(False) + [_candle(25, 113, 106, 112), _candle(26, 108, 103, 106)]
    assert build_range_setup(
        closed_range_bars(bars, as_of_ms=SIGNAL_CLOSE + 2 * BAR_MS),
        as_of_ms=SIGNAL_CLOSE + 2 * BAR_MS,
    ) is None


def test_cached_factor_package_keeps_range_evidence():
    setup = _setup(False)
    pkg = packages.build_package_from_cached_sources(
        {"instId": SYMBOL},
        prefetched_factor={
            "price": 108.0, "market_data_valid": True, "range_setup_15m": setup,
            "trend_1h_bullish": False, "trend_1h_bearish": False, "trend_4h_bullish": True,
        },
        snapshot_entry={"trend_momentum": {}, "microstructure": {}, "smart_money_derivatives": {}},
    )
    assert pkg["range_setup_15m"] == setup


def test_edge_consumed_by_fees_rejects_only_that_candidate():
    plan, errors = validate_and_normalize_portfolio_plan_v2(
        {"decisions": {SYMBOL: {**_decision(True), "take_profit_price": 90.51}}},
        packages=[{"instId": SYMBOL, "range_setup_15m": _setup(True)}], strict_v2=True,
    )
    assert not errors
    assert plan["decisions"][SYMBOL]["action"] == "WAIT"
    assert "wide_range_edge_below_4x_cost" in plan["decisions"][SYMBOL]["gate_reason"]


@pytest.mark.parametrize("is_long", [True, False])
def test_range_relieves_only_local_direction_threshold(monkeypatch, is_long):
    monkeypatch.setattr(entry_execution, "COUNTER_4H_MIN_CONFIDENCE", 80.0)
    monkeypatch.setattr(entry_execution, "COUNTER_4H_RISK_SCALE", 0.5)
    monkeypatch.setattr(entry_execution, "max_initial_entry_risk_r", lambda: 1.0)
    monkeypatch.setattr(entry_execution, "macro_counter_filter_enabled", lambda: True)
    size = Mock(return_value=(1, 1, 50))
    monkeypatch.setattr(entry_execution, "size_for_stop_risk", size)
    monkeypatch.setattr(entry_execution, "_CYCLE_BUDGET", {})
    decision = _decision(is_long)
    bias = "BEAR" if is_long else "BULL"
    kwargs = {
        "is_long": is_long, "ai_conf": 75, "limit_px": decision["entry_price"], "sl_px": decision["stop_loss_price"],
        "actual_sz": 1, "ai_margin": 50, "ai_lever": 3, "ct_val": 1, "step_sz": 1, "min_sz": 1,
        "usdt_available": 1000, "asset_margin_cap": 500, "all_factors": [], "trackers": {},
        "f": {"instId": SYMBOL, "price": 92 if is_long else 108, "macro_4h": bias,
              "atr_1h": 1, "range_setup_15m": _setup(is_long)},
    }
    allowed, _, _, reason = entry_execution._apply_phase2b_entry_risk_controls(ai_decision=decision, **kwargs)
    assert allowed, reason
    assert size.call_args.kwargs["risk_scale"] == 0.25

    normal = {**decision, "playbook": "trend_continuation"}
    assert not entry_execution._apply_phase2b_entry_risk_controls(ai_decision=normal, **kwargs)[0]

    kwargs["all_factors"] = [{"instId": "BTC-USDT-SWAP", "macro_4h": bias}]
    allowed, _, _, reason = entry_execution._apply_phase2b_entry_risk_controls(ai_decision=decision, **kwargs)
    assert not allowed
    assert "逆大盘" in reason


@pytest.mark.parametrize("is_long", [True, False])
def test_pending_invalidation_cancels_only_the_matching_entry(is_long):
    side = "buy" if is_long else "sell"
    breakout = _candle(25, 94, 87, 88) if is_long else _candle(25, 113, 108, 112)
    order = {"instId": SYMBOL, "side": side, "ordId": "range"}
    rest = SimpleNamespace(
        pending_orders=lambda: [order, {**order, "ordId": "other"}, {**order, "reduceOnly": True}],
        cancel_order=Mock(),
    )
    intent = {"instId": SYMBOL, "side": side, "entry_plan": {
        "account": "current", "order_id": "range", "playbook": "wide_range_repricing",
        "range_setup_15m": _setup(is_long), "take_profit": 100,
    }}
    other_account_intent = {**intent, "entry_plan": {**intent["entry_plan"], "account": "other", "order_id": "other"}}
    cancelled = order_lifecycle.cancel_expired_or_drifted_limit_orders(
        all_factors=[{"instId": SYMBOL, "range_bars_15m": [breakout]}],
        open_intents=[intent, other_account_intent], account="current",
        okx_rest=rest, now_ms=SIGNAL_CLOSE + BAR_MS, ttl_minutes=0, drift_atr=0,
    )
    assert [item["reason"] for item in cancelled] == ["range_closed_breakout_or_target_reached"]
    rest.cancel_order.assert_called_once_with(SYMBOL, "range")


@pytest.mark.parametrize("now_offset, price, expected", [
    (0, 100, None),
    (0, 108, "entry_watch_order_outside_band"),
    (1, 100, "entry_watch_order_expired"),
])
def test_conditional_limit_order_is_reconciled_by_account_and_id(now_offset, price, expected):
    order = {"instId": SYMBOL, "side": "buy", "ordId": "watch", "state": "partially_filled"}
    rest = SimpleNamespace(
        pending_orders=lambda: [order, {**order, "ordId": "other"}, {**order, "reduceOnly": True}],
        cancel_order=Mock(),
    )
    intent = {"instId": SYMBOL, "side": "buy", "entry_plan": {
        "account": "current", "order_id": "watch",
        "entry_watch_guard": {"action": "BUY_LONG", "invalidation_price": 95, "entry_limit": 105,
                              "valid_until_ms": SIGNAL_CLOSE + 1},
    }}
    other = {**intent, "entry_plan": {**intent["entry_plan"], "account": "other", "order_id": "other"}}
    cancelled = order_lifecycle.cancel_expired_or_drifted_limit_orders(
        all_factors=[{"instId": SYMBOL, "price": price}], open_intents=[intent, other],
        account="current", okx_rest=rest, now_ms=SIGNAL_CLOSE + now_offset,
        ttl_minutes=0, drift_atr=0,
    )
    if expected:
        assert [item["reason"] for item in cancelled] == [expected]
        rest.cancel_order.assert_called_once_with(SYMBOL, "watch")
    else:
        assert not cancelled
        rest.cancel_order.assert_not_called()


@pytest.mark.parametrize("is_long", [True, False])
def test_order_boundary_forces_maker_and_rechecks_price(monkeypatch, is_long):
    monkeypatch.setattr(order_submit.time, "time", lambda: SIGNAL_CLOSE / 1000)
    monkeypatch.setattr(order_submit, "_active_venue", lambda: "okx")
    monkeypatch.setattr(order_submit, "_shared_venue_entry_gate", lambda **_: (True, ""))
    monkeypatch.setattr(
        "astra_backend.exchanges.listing.ensure_contract_listed",
        lambda *args: SimpleNamespace(ok=True),
    )
    decision = _decision(is_long)
    side, pos_side = ("buy", "long") if is_long else ("sell", "short")
    price = 92.0 if is_long else 108.0
    place_order = Mock(return_value=[{"ordId": "confirmed"}])
    quote = {"last": price, "bidPx": price - 0.01, "askPx": price + 0.01}
    rest = SimpleNamespace(ticker=lambda *a, **kw: quote, place_order=place_order)
    record_intent = Mock()
    release = Mock()
    ctx = {**decision, "entry_plan": {"playbook": decision["playbook"], "range_setup_15m": _setup(is_long)}}
    kwargs = {
        "confirm_signal_reservation": Mock(), "record_open_intent": record_intent,
        "release_signal_reservation": release, "route_and_reserve_signal": lambda *a, **kw: {"ok": True},
        "MAX_LEVERAGE": 10, "MIN_LEVERAGE": 1, "canonical_base": lambda s: "SOL",
        "current_environment": lambda: SimpleNamespace(mode="live", simulated=False, identity="test"),
        "fetch_ticker": lambda s: quote, "okx_rest": rest, "quantize_size": lambda s, size: (size, ""),
        "venue_registry": SimpleNamespace(native_symbol_pure=lambda base, venue: base),
    }
    args = (SYMBOL, side, pos_side, 1.0, decision["entry_price"], 100.0, decision["stop_loss_price"])
    assert order_submit.submit_protected_limit_order(*args, venue_ctx=ctx, **kwargs) == (True, "confirmed")
    assert place_order.call_args.kwargs["ord_type"] == "post_only"
    assert record_intent.call_args.kwargs["entry_plan"]["range_setup_15m"] == _setup(is_long)
    assert record_intent.call_args.kwargs["entry_plan"]["scenario_exit"]["invalidation_price"] == (
        _setup(is_long)["low" if is_long else "high"]
    )

    quote.update(last=100, bidPx=99.99, askPx=100.01)
    assert order_submit.submit_protected_limit_order(*args, venue_ctx=ctx, **kwargs) == (False, "range_entry_no_longer_valid")
    place_order.assert_called_once()
    release.assert_called_once()
