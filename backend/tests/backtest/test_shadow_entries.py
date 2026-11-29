import time

import pytest

import astra_backend.exchanges  # noqa: F401
from astra_backend.sandbox.data_warehouse import MarketReplayWarehouse
from scripts.backtest.ingest_history import ingest_universe_history
from scripts.backtest.shadow_entries import MINUTE, build_entry_comparison, run_shadow_comparison


def plan(direction=1, *, atr=2, anchors=None):
    decision = {"action": "BUY_LONG" if direction == 1 else "SELL_SHORT", "entry_price": 100,
                "stop_loss_price": 100 - 10 * direction, "take_profit_price": 100 + 30 * direction}
    if anchors is None:
        anchors = {"swing_high_1h_15": 108} if direction == 1 else {"swing_low_1h_15": 92}
    return build_entry_comparison(decision, anchors, price=100, min_rr=1.8, min_stop_atr=1.35,
                                  atr=atr, atr_floor_ratio=.005, precision=2)


@pytest.mark.parametrize("direction,target", [(1, 108), (-1, 92)])
def test_first_structure_caps_target_and_finds_cost_adjusted_entry(direction, target):
    result = plan(direction)
    quote = result["structure"]
    assert quote["target"] == target
    assert direction * (quote["entry"] - 100) < 0
    assert 1.8 <= quote["net_rr"] < 1.81
    assert quote["unit_risk"] > abs(quote["entry"] - quote["stop"])


def test_shadow_waits_if_nearest_target_requires_stop_below_floor():
    result = plan(atr=10)
    assert result["structure"] is None
    assert result["reason"] == "stop_below_minimum"
    assert plan(anchors={})["reason"] == "missing_structure_or_price"


def test_offline_comparison_uses_future_closed_bars_and_reports_stop_stress(tmp_path):
    warehouse = MarketReplayWarehouse(tmp_path / "replay.db")
    ts = 1_700_000_000_000 // MINUTE * MINUTE
    symbol = "BTC-USDT-SWAP"
    warehouse.save_market_snapshot(ts + 1, symbol, {"environment": "demo", "entry_comparison": plan()})
    # Only the first, already observed minute touches the improved entry.
    # The next minute may fill the baseline, but cannot fill the improved limit.
    rows = [[ts + index * MINUTE, 100, 100, 100, 100, 1] for index in range(331)]
    rows[0][3] = 92
    for venue in ("okx-demo", "okx-demo-mark"):
        warehouse.ingest_candles(venue, symbol, "1m", rows)
    result = run_shadow_comparison(warehouse, start_ts_ms=ts, end_ts_ms=rows[-1][0])
    assert result["decisions"] == 1
    for scenario in result["scenarios"].values():
        assert scenario["baseline"]["fills"] == 1
        assert scenario["structure"]["submitted"] == 1
        assert scenario["structure"]["fills"] == 0
        assert scenario["structure"]["mean_net_r"] is None


def test_demo_ingest_keeps_mark_bars_and_actual_funding_separate(tmp_path):
    warehouse = MarketReplayWarehouse(tmp_path / "ingest.db")
    now = int(time.time() * 1000) // MINUTE * MINUTE
    symbol = "BTC-USDT-SWAP"

    def request(path, _):
        if path.endswith("funding-rate-history"):
            return [{"fundingTime": str(now - MINUTE), "fundingRate": "0.01", "realizedRate": "0"}]
        if path.endswith("mark-price-candles"):
            return [[now, 101, 101, 101, 101, "0"], [now - MINUTE, 99, 100, 98, 99, "1"]]
        return [[now - MINUTE, 100, 100, 100, 100, 1, 1, 100, "1"]]

    ingest_universe_history(warehouse, symbols=[symbol], bars=["1m"], days=1, environment="demo",
                            include_mark=True, request_fn=request)
    assert warehouse.query_candles("okx-demo", symbol, "1m")[0][4] == 100
    assert [c[4] for c in warehouse.query_candles("okx-demo-mark", symbol, "1m")] == [99]
    assert warehouse.query_funding_history("okx-demo", symbol)[0]["realized_rate"] == 0
    assert warehouse.count_candles("okx", symbol) == 0
