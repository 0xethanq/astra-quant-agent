import time

import pytest

import astra_backend.exchanges  # noqa: F401
from astra_backend.sandbox.data_warehouse import MarketReplayWarehouse
from scripts.backtest.ingest_history import ingest_universe_history
from scripts.backtest.shadow_entries import MINUTE, build_entry_comparison, run_shadow_comparison


def plan(direction=1, *, atr=2, anchors=None, regime=None, price=100):
    decision = {"action": "BUY_LONG" if direction == 1 else "SELL_SHORT", "entry_price": 100,
                "stop_loss_price": 100 - 10 * direction, "take_profit_price": 100 + 30 * direction}
    if anchors is None:
        anchors = {"swing_high_1h_15": 108} if direction == 1 else {"swing_low_1h_15": 92}
    return build_entry_comparison(decision, anchors, price=price, min_rr=1.8, min_stop_atr=1.35,
                                  atr=atr, atr_floor_ratio=.005, precision=2, market_regime=regime)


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


@pytest.mark.parametrize("direction", [1, -1])
def test_invalidation_plan_sets_an_anchor_before_solving_entry(direction):
    decision = {"action": "BUY_LONG" if direction > 0 else "SELL_SHORT", "entry_price": 100,
                "stop_loss_price": 100 - 1.5 * direction, "take_profit_price": 100 + 30 * direction}
    anchors = {"swing_low_1h_15": 94, "swing_high_1h_15": 106,
               "swing_low_1h_48": 82, "swing_high_1h_48": 118}
    # Put the closest favorable obstacle far enough away for the buffered stop.
    anchors.pop("swing_high_1h_15" if direction > 0 else "swing_low_1h_15")
    result = build_entry_comparison(decision, anchors, price=100, min_rr=1.8, min_stop_atr=1.35,
                                    atr=2, atr_floor_ratio=.005, precision=2)
    assert result["reason"] == "stop_below_minimum"
    assert result["invalidation_anchor"] == 100 - 6 * direction
    quote = result["structure_invalidation"]
    assert quote["stop"] == 100 - 6.5 * direction
    assert quote["target"] == 100 + 18 * direction
    assert quote["net_rr"] >= 1.8
    assert direction * (quote["entry"] - result["invalidation_anchor"]) > 0


@pytest.mark.parametrize("spot,min_rr", [(100, 8), (93, 1.8)])
def test_invalidation_plan_refuses_a_limit_beyond_the_frozen_swing(spot, min_rr):
    decision = {"action": "BUY_LONG", "entry_price": 100, "stop_loss_price": 92, "take_profit_price": 110}
    anchors = {"swing_low_1h_15": 94, "swing_low_4h": 80, "swing_high_1h_15": 101}
    result = build_entry_comparison(decision, anchors, price=spot, min_rr=min_rr, min_stop_atr=1.35,
                                    atr=2, atr_floor_ratio=.005, precision=2)
    assert result["invalidation_anchor"] == 94
    assert result["invalidation_reason"] == "entry_beyond_invalidation"
    assert result["structure_invalidation"] is None


@pytest.mark.parametrize("direction", [1, -1])
def test_range_plan_moves_the_limit_to_the_favorable_edge(direction):
    anchors = {"swing_low_1h_15": 92, "swing_high_1h_15": 108}
    result = plan(direction, anchors=anchors, regime="CHOP_RANGE")
    quote = result["structure_range_edge"]
    assert result["range_edge_reason"] == "limit_candidate"
    assert direction * (quote["entry"] - 100) <= -4
    assert 92 < quote["entry"] < 108
    assert quote["target"] == 100 + 8 * direction
    assert direction * (quote["entry"] - quote["stop"]) >= 2.7
    assert quote["net_rr"] >= 1.8


def test_range_plan_requires_a_recognized_range_and_a_spot_inside_it():
    assert "structure_range_edge" not in plan(regime="STRONG_TREND_BULL")
    assert "structure_range_edge" not in plan()
    assert plan(regime="CHOP")["range_edge_reason"] == "missing_range_bounds"
    result = plan(anchors={"swing_low_1h_15": 92, "swing_high_1h_15": 108}, regime="CHOP", price=109)
    assert result["structure_range_edge"] is None
    assert result["range_edge_reason"] == "price_outside_range"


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
        assert scenario["structure"]["net_r_per_decision"] == 0


@pytest.mark.parametrize("version,exclusion", [("invalidation", "missing_policy_version"),
                                               ("range_edge", "outside_recorded_range_cohort")])
def test_replay_compares_only_decisions_archived_with_the_selected_policy(tmp_path, version, exclusion):
    warehouse = MarketReplayWarehouse(tmp_path / "replay.db")
    ts = 1_700_000_000_000 // MINUTE * MINUTE
    symbol = "BTC-USDT-SWAP"
    legacy = {k: v for k, v in plan().items() if "invalidation" not in k}
    current = plan(anchors={"swing_high_1h_15": 115, "swing_low_1h_15": 94}, regime="CHOP")
    warehouse.save_market_snapshot(ts + 1, symbol, {"environment": "demo", "entry_comparison": legacy})
    warehouse.save_market_snapshot(ts + MINUTE + 1, symbol, {"environment": "demo", "entry_comparison": current})
    rows = [[ts + index * MINUTE, 100, 100, 100, 100, 1] for index in range(333)]
    for venue in ("okx-demo", "okx-demo-mark"):
        warehouse.ingest_candles(venue, symbol, "1m", rows)
    result = run_shadow_comparison(warehouse, start_ts_ms=ts, end_ts_ms=rows[-1][0],
                                   structure_version=version)
    assert result["decisions"] == 1
    assert result["excluded"] == {exclusion: 1}
    scenario = result["scenarios"]["36"]
    assert scenario["baseline"]["submitted"] == 1
    assert scenario["structure"]["submitted"] == 1
    arm = scenario["structure"]
    assert arm["fills"] == (1 if version == "invalidation" else 0)
    assert arm["net_r_per_decision"] == pytest.approx(arm["net_usdt"] / 100)
    if version == "range_edge":
        assert scenario["structure_invalidation"]["fills"] == 1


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
