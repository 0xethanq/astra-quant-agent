"""Point-in-time and risk boundaries for the 4H initial take-profit."""
import pytest

from scripts.factors.dual_engine import compute_4h_features
from scripts.factors.initial_take_profit import select_initial_take_profit


@pytest.mark.parametrize(
    "is_long,stop,levels,price,source",
    [(True, 95, [86, 113, 112], 111.5, "4H阻力前"),
     (False, 105, [115, 88, 89], 89.5, "4H支撑前")],
)
def test_nearest_meaningful_structure_and_tick_round_towards_entry(is_long, stop, levels, price, source):
    target, reason = select_initial_take_profit(
        entry=100, stop=stop, is_long=is_long, tick_size="0.25",
        plan={"atr_4h": 2.2, "levels": levels},
    )
    assert target is not None, reason
    assert target["price"] == price
    assert target["source"] == source
    assert target["net_rr"] >= 1.6


def test_close_resistance_is_not_bypassed_to_reach_the_next_level():
    target, reason = select_initial_take_profit(
        entry=100, stop=95, is_long=True, plan={"atr_4h": 2, "levels": [117, 105.5]},
    )
    assert target is None
    assert "最近4H阻力 105.5" in reason


def test_atr_projection_is_bounded_and_can_refuse_unachievable_minimum_rr():
    target, reason = select_initial_take_profit(
        entry=100, stop=110, is_long=False, plan={"atr_4h": 10, "levels": [60]},
    )
    assert target is not None, reason
    assert target["source"] == "4H波动投影"
    assert target["price"] == 75
    target, reason = select_initial_take_profit(
        entry=100, stop=120, is_long=False, plan={"atr_4h": 10, "levels": []},
    )
    assert target is None
    assert "止盈距离上限" in reason


def test_rounding_cannot_move_target_past_the_net_floor():
    args = dict(entry=100, stop=95, is_long=True, plan={"atr_4h": 2, "levels": [108.63]})
    target, reason = select_initial_take_profit(**args, tick_size="0.01")
    assert target is not None, reason
    target, reason = select_initial_take_profit(**args, tick_size="1")
    assert target is None
    assert "步长取整" in reason


def test_unclosed_confirmation_bar_does_not_create_a_pivot():
    rows = []
    for i in range(21):
        high = 110 if i == 18 else 103
        rows.append([1500000000000 + i * 14400000, 100, high, 99, 101, 10, 10, 10, "1"])
    rows[-1][-1] = "0"
    assert 110 not in compute_4h_features(rows)["tp_resistance_4h"]
    rows[-1][-1] = "1"
    assert 110 in compute_4h_features(rows)["tp_resistance_4h"]
