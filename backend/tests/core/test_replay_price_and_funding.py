import pytest

import astra_backend.exchanges  # noqa: F401
from astra_backend.sandbox.replay import PointInTimeReplayEngine


START = 1_700_000_000_000
MINUTE = 60_000


def bars(*rows):
    return [[START + i * MINUTE, *row, 1] for i, row in enumerate(rows)]


def test_mark_stop_is_triggered_separately_from_trade_fill_and_settled_before_exit():
    last_rows = bars((100, 100, 100, 100), (100, 101, 100, 100), (103, 104, 101, 103))
    mark_rows = bars((100, 100, 100, 100), (100, 101, 100, 100), (101, 103, 100, 102))
    schedule = {"BTC": [
        {"ts_ms": START + MINUTE, "funding_rate": -.01, "realized_rate": 0.0},
        {"ts_ms": START + 2 * MINUTE, "funding_rate": -.02, "realized_rate": -.01},
    ]}

    def strategy(adapter, ts):
        if ts == START:
            return [{"symbol": "BTC", "side": "sell", "pos_side": "net", "contracts": 1,
                     "sl_px": 102, "order_type": "market"}]

    engine = PointInTimeReplayEngine(taker_fee=.001, slippage=0, stop_slippage=.01)
    metrics = engine.run_replay({"BTC": last_rows}, strategy, "1m", mark_candles={"BTC": mark_rows},
                                funding_by_symbol=schedule)
    trade, = metrics.trades
    assert metrics.trigger_price_source == "mark"
    assert metrics.funding_events_used == 2
    assert trade["trigger_price"] == 102
    assert trade["exit_price"] == pytest.approx(104.03)
    assert trade["funding_paid_usd"] == pytest.approx(-1.01)
    assert trade["entry_fee"] == pytest.approx(.1)
    assert trade["net_pnl"] == pytest.approx(100 - 104.03 - .10403 - .1 - 1.01)
    assert metrics.final_equity - metrics.initial_equity == pytest.approx(trade["net_pnl"], abs=.005)


def test_trade_price_crossing_cannot_trigger_mark_stop():
    trades = bars((100, 100, 100, 100), (100, 102, 92, 93))
    marks = bars((100, 100, 100, 100), (100, 102, 99, 100))
    def strategy(_, ts):
        return [{"symbol": "BTC", "side": "buy", "sl_px": 95, "order_type": "market"}] if ts == START else None

    engine = PointInTimeReplayEngine(slippage=0)
    metrics = engine.run_replay({"BTC": trades}, strategy, "1m", mark_candles={"BTC": marks})
    assert not metrics.trades
    with pytest.raises(ValueError, match="aligned mark candles"):
        engine.run_replay({"BTC": trades}, strategy, "1m", mark_candles={"BTC": marks[:1]})


def test_partial_exits_allocate_paid_fees_and_funding_once():
    prices = bars((100, 100, 100, 100), (100, 107, 100, 105), (106, 117, 104, 115))
    def strategy(_, ts):
        if ts == START:
            return [{"symbol": "BTC", "side": "buy", "contracts": 1, "sl_px": 90,
                     "tp1_px": 105, "tp_px": 115, "order_type": "market"}]

    engine = PointInTimeReplayEngine(taker_fee=.001, slippage=0)
    metrics = engine.run_replay({"BTC": prices}, strategy, "1m", mark_candles={"BTC": prices},
        funding_by_symbol={"BTC": [{"ts_ms": START + MINUTE, "realized_rate": .01}]})
    assert [r["exit_reason"] for r in metrics.trades] == ["SCALE_OUT_TP1", "TAKE_PROFIT"]
    assert sum(r["entry_fee"] for r in metrics.trades) == pytest.approx(.1)
    assert sum(r["funding_paid_usd"] for r in metrics.trades) == pytest.approx(-1.0)
    assert sum(r["net_pnl"] for r in metrics.trades) == pytest.approx(metrics.final_equity - metrics.initial_equity, abs=.005)


def test_replay_subpackage_modules_are_importable_and_bound():
    from astra_backend import strategy_replay
    from astra_backend.replay import loader, metrics, planner, report, simulator

    assert strategy_replay.ReplayRequest is loader.ReplayRequest
    assert strategy_replay.build_orders_from_v2_plan is planner.build_orders_from_v2_plan
    assert strategy_replay.compute_arm_comparison is metrics.compute_arm_comparison
    assert strategy_replay._run_version is simulator._run_version
    assert strategy_replay.run_strategy_replay is report.run_strategy_replay
