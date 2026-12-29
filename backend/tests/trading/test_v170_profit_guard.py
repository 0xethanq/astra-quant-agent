"""1.7 stop policy, venue confirmation and account-isolated pause regression tests."""

from decimal import Decimal as D
import json
from types import SimpleNamespace

import pytest

from astra_backend.editions import get_edition
from astra_backend.execution.cooldowns import add_stop_cooldown, portfolio_pause
from astra_backend.execution.profit_guard import sample_guard
from scripts import instrument_pool, protection_watchdog
from scripts.trader.managed_exit_kernel import evaluate_managed_exit_step


@pytest.mark.parametrize("venue", ["okx", "gate", "binance"])
def test_four_instrument_defaults_are_independent(venue):
    items = instrument_pool.default_instruments_for(venue)
    assert [item["name"] for item in items] == ["BTC", "ETH", "SOL", "BNB"]
    assert all(D(item["tickSz"]) > 0 and D(str(item["ctVal"])) > 0 for item in items)
    items[0]["name"] = "changed"
    assert instrument_pool.default_instruments_for(venue)[0]["name"] == "BTC"


def sample(state, price, now=200, long=True, old=None, chop=False):
    return sample_guard(
        state,
        long=long,
        entry="100",
        initial_stop="90" if long else "110",
        current_stop=old or ("90" if long else "110"),
        mark=price,
        tick=".05",
        now_s=now,
        opened_s=100,
        atr="2",
        chop=chop,
    )


@pytest.mark.parametrize(
    ("price", "stop"),
    [
        ("108.50", "100.30"),
        ("110", "102.50"),
        ("115", "106.50"),
        ("120", "112"),
        ("130", "121"),
    ],
)
def test_long_and_short_protect_monotonically(price, stop):
    for long in [True, False]:
        mark, goal = (D(price), D(stop)) if long else (200 - D(price), 200 - D(stop))
        state = {}
        decision = sample(state, mark, long=long)
        assert decision.stop == goal and not decision.crossed
        assert sample(state, mark, long=long, old=goal) is None
        assert sample(state, mark, long=long, old=goal + (1 if long else -1)) is None
        assert sample(state, goal, long=long).crossed


def test_noise_and_missing_quotes_do_not_move_stops():
    state = {}
    for value in ("NaN", "Infinity", "0", "-1", None):
        assert sample(state, value) is None
    assert not state
    assert sample(state, "108.49") is None
    assert sample(state, "125", now=199) is None
    assert sample({}, "110", chop=True).stop == D("107.50")


def test_stale_profit_needs_repeat_confirmation_and_resets_on_a_new_high():
    state = {}
    sample(state, "110")
    assert sample(state, "107", 5600).stop == D("102.5")
    assert sample(state, "107", 5659).stop == D("102.5")
    assert sample(state, "107", 5660).crossed
    assert not sample(state, "111", 5661).crossed
    assert state["idle_s"] == 0 and state["peak_s"] == 5661


def test_loss_stagnation_and_data_gaps():
    state = {}
    assert sample(state, "97", 14600) is None
    assert sample(state, "97", 17000) is None
    assert sample(state, "97", 17060).stop == D("95")
    assert sample(state, "97", 17120, old="96") is None


def test_kernel_exits_on_confirmed_peak_reversal_without_retroactive_fill():
    state = {}
    sample(state, "110")
    guard = sample(state, "101", 300)
    d = evaluate_managed_exit_step(
        is_long=True,
        entry_px=100,
        cur_px=101,
        atr=2,
        prec=2,
        old_sl=90,
        peak_price=110,
        peak_profit_px=10,
        r_unit=10,
        guard=guard,
    )
    assert d.exit_action == "FLOOR_EXIT" and not d.sl_tightened
    assert d.dynamic_floor_sl == D("102.5")


@pytest.mark.parametrize("verified", [True, False])
@pytest.mark.parametrize("mark,target", [("110", "102.5"), ("93", "92.5"), ("92", "91.5")])
def test_watchdog_advances_only_after_full_readback(tmp_path, monkeypatch, verified, mark, target):
    from scripts import okx_runtime
    from scripts.trader import brackets, cycle_helpers, data_shape

    monkeypatch.setattr(
        okx_runtime,
        "current_environment",
        lambda: SimpleNamespace(identity="acct", mode="demo", simulated=True),
    )
    monkeypatch.setattr(brackets, "instrument_price_tick", lambda _: ".1")
    monkeypatch.setattr(protection_watchdog, "instrument_price_tick", lambda _: ".1")
    inst = get_edition().btc_symbol
    pos = dict(instId=inst, posSide="long", avgPx="100", markPx=mark, pos="2")
    tr = dict(
        instId=inst,
        side="long",
        strategy_exit_policy="managed",
        guard_account="acct",
        profit_guard={},
        entryPx=100,
        entryTs=100,
        initialStopPx=90,
        trailingStopPx=90,
        waterMarkSource="mark",
        atr_1h=2,
    )
    path = tmp_path / "positions.json"
    key = inst + "_long"
    path.write_text(json.dumps({key: tr}))
    leg = dict(
        instId=inst,
        posSide="long",
        side="sell",
        algoId="1",
        sz="2",
        state="live",
        tpTriggerPx="125",
        slTriggerPx="90",
        reduceOnly=True,
    )
    calls = []

    def amend(leg_id, price, **kwargs):
        calls.append(leg_id)
        if verified:
            leg["slTriggerPx"] = str(price)
        return [{"algoId": leg_id}]

    venue = SimpleNamespace(
        positions=lambda **kw: [pos],
        pending_algo_orders=lambda *a, **kw: [leg],
        amend_algo_sl=amend,
    )
    params = dict(
        okx_rest_mod=venue,
        now_s=200,
        tracker_path=path,
        state_path=tmp_path / "state.json",
    )
    if mark != "110":
        pos["markPx"] = "94"
        protection_watchdog.run_protection_watchdog(**dict(params, now_s=140))
        assert not calls
        pos["markPx"] = mark
    report = protection_watchdog.run_protection_watchdog(**params)
    assert calls == ["1"]
    assert bool(report["errors"]) is not verified
    stored = json.loads(path.read_text())[key]
    assert D(str(stored["trailingStopPx"])) == (D(target) if verified else D(90))
    assert not data_shape.validate_trackers({key: stored})[0]
    if mark == "110":
        assert stored["profit_guard"]["peak_s"] == 200
    elif verified:
        assert stored["stage_desc"] == "逆势减险"
        protection_watchdog.run_protection_watchdog(**dict(params, now_s=230))
        assert calls == ["1"]
    memory = {key: tr}
    cycle_helpers.merge_disk_tracker_protection_state(memory, lambda: {key: stored})
    assert tr["trailingStopPx"] == stored["trailingStopPx"]
    assert tr["profit_guard"] == stored["profit_guard"]
    stored["guard_account"] = "other"
    pos["markPx"] = "120"
    path.write_text(json.dumps({key: stored}))
    protection_watchdog.run_protection_watchdog(**params)
    assert calls == ["1"]


def test_pause_clusters_repeated_stops_survives_overwrite_and_expires(
    tmp_path, monkeypatch
):
    from astra_backend.execution import cooldowns

    path = tmp_path / "stops.json"

    def stop(ts, side="long", reason="硬止损"):
        monkeypatch.setattr(cooldowns.time, "time", lambda: ts)
        add_stop_cooldown(
            "BTC",
            side,
            path,
            reason=reason,
            environment="demo",
            account="a",
            atomic_write_json=lambda p, x: p.write_text(json.dumps(x)),
        )

    def pause(ts, side="long", account="a", mode="demo"):
        return portfolio_pause(
            path, environment=mode, account=account, side=side, now=ts
        )

    stop(100)
    stop(120)
    stop(125, reason="云端保护失效")
    assert pause(125) == "direction_stop_pause"
    assert (
        not pause(125, "short")
        and not pause(125, account="b")
        and not pause(125, mode="live")
    )
    assert not pause(3720)
    stop(4000)
    assert pause(8000) == "direction_two_stop_waves"
    stop(8200, "short")
    assert pause(8300, "short") == pause(8300) == "portfolio_three_stop_waves"
    assert not pause(29800)
    path.write_text("{")
    assert pause(30000) == "stop_history_unreadable"


@pytest.mark.parametrize("marks,stop", [([110], "102.5"), ([94, 93], "92.5")])
def test_sandbox_managed_stop_is_installed_before_reversal(marks, stop):
    from astra_backend.sandbox import SandboxExchangeAdapter

    adapter = SandboxExchangeAdapter(initial_balance=10000, slippage=0, taker_fee=0)

    def bar(ts, opening, closing):
        candle = dict(
            open=opening,
            high=max(opening, closing),
            low=min(opening, closing),
            close=closing,
        )
        adapter.step({"BTC": dict(candle, ts_ms=ts)}, mark_snapshot={"BTC": candle})

    bar(100000, 100, 100)
    adapter.place_order(
        "BTC",
        "buy",
        contracts=2,
        price=100,
        order_type="market",
        atr=2,
        initial_sl_px=90,
        attached_sl_px=90,
        attached_tp_px=150,
        exit_policy="managed",
    )
    for i, px in enumerate(marks):
        bar(200000 + i * 60000, 100 if not i else marks[i-1], px)
    assert next(iter(adapter._algo_orders.values()))["sl_trigger_px"] == D(stop)
    gap_open = 99 if len(marks) == 1 else 91
    bar(300000, gap_open, gap_open - 1)
    trade = adapter._trades[-1]
    assert trade["trigger_price"] == D(stop)
    assert trade["exit_price"] <= gap_open


def test_other_asset_loss_blocks_before_leverage_change(tmp_path):
    from tests.trading.test_order_submit_guards import Rig
    from astra_backend.file_locks import file_lock

    state = tmp_path / "stops.json"
    env = SimpleNamespace(mode="demo", simulated=True, identity="demo-okx")
    add_stop_cooldown(
        "ETH-USDT-SWAP",
        "long",
        state,
        reason="硬止损",
        environment=env.mode,
        account=env.identity,
        lock=file_lock,
        atomic_write_json=lambda p, row: p.write_text(json.dumps(row)),
    )
    rig = Rig(simulated=True, price=99950, tp=108000, sl=95000)
    rig.okx.ticker = lambda *a, **kw: {"last": 100000, "bidPx": 99999, "askPx": 100001}
    ok, detail = rig.run(
        venue_ctx={"leverage": 2},
        stop_cooldown_file=state,
        current_environment=lambda: env,
    )
    assert not ok and detail == "direction_stop_pause"
    assert not rig.okx.orders and not rig.okx.leverage_calls


def test_only_new_managed_trackers_collect_marks(monkeypatch):
    from scripts import okx_runtime
    from tests.trading.test_position_exit_failure_branches import (
        _Rig,
        _f,
        manage_position_tp_and_trailing,
    )

    monkeypatch.setattr(
        okx_runtime,
        "current_environment",
        lambda: SimpleNamespace(identity="demo-okx", mode="demo", simulated=True),
    )
    rig = _Rig()
    f = _f(instId=get_edition().btc_symbol)
    rig._pos.update(instId=f["instId"], markPx="70010")
    plan = {
        "strategy_version": "v2",
        "strategy_exit_policy": "managed",
        "stop_loss": 69000,
        "take_profit": 73000,
    }
    trackers = {}
    kwargs = {**rig.kwargs(), "load_position_entry_plan": lambda *args: plan}

    def manage():
        manage_position_tp_and_trailing(
            f, rig._pos, trackers, "2026-12-27 12:00:00", rig.actions, **kwargs
        )

    manage()
    tracker = next(iter(trackers.values()))
    assert tracker["guard_account"] == "demo-okx"
    assert D(tracker.pop("profit_guard")["peak"]) == 10
    manage()
    assert "profit_guard" not in tracker


@pytest.mark.parametrize("long", [True, False])
def test_adverse_move_requires_persistence_and_worsening(long):
    def observe(loss, now, old=None):
        return sample(state, 100 - loss if long else 100 + loss, now, long, old)

    state = {}
    assert observe(D("5.49"), 120) is None
    assert observe(D("5.5"), 200) is None
    assert observe(D("5.99"), 260) is None
    decision = observe(6, 261)
    assert decision.stop == (D("92.50") if long else D("107.50"))
    assert decision.reason == "逆势减险" and not decision.crossed
    assert observe(7, 291, old=decision.stop) is None
    assert observe(8, 321).crossed


@pytest.mark.parametrize("second,when", [("94.2", 230), ("96", 230), ("93.5", 291)])
def test_adverse_rebound_or_sampling_gap_restarts_confirmation(second, when):
    state = {}
    assert sample(state, "94", 200) is None
    assert sample(state, second, when) is None
    assert sample(state, "93", when + 30) is None


def test_adverse_sol_mark_tightens_before_original_stop():
    state = {}

    def mark(px, ts):
        return sample_guard(
            state, long=True, entry="59.680", initial_stop="59.260",
            current_stop="59.260", mark=px, tick=".001", now_s=ts,
            opened_s=100, atr=".4", chop=False,
        )

    assert mark("59.440", 200) is None
    assert mark("59.410", 230) is None
    decision = mark("59.380", 260)
    assert decision.stop == D("59.365") and not decision.crossed


@pytest.mark.parametrize("confirmed", [True, False])
def test_crossed_adverse_stop_requires_confirmed_exit(monkeypatch, confirmed):
    from scripts import okx_runtime
    from scripts.trader import position_exit
    from scripts.trader.close_evidence import exit_cause_label
    from tests.trading.test_position_exit_failure_branches import _Rig, _f

    monkeypatch.setattr(okx_runtime, "current_environment", lambda: SimpleNamespace(identity="acct"))
    monkeypatch.setattr(position_exit, "instrument_price_tick", lambda _: ".1")
    rig = _Rig(close=(confirmed, "test"), entry_ts=100)
    f = _f(instId=get_edition().btc_symbol)
    key, trackers = rig.trackers(f)
    trackers[key].update(strategy_exit_policy="managed", guard_account="acct", profit_guard={},
                         position_uid="test", initialStopPx=69000, waterMarkSource="mark")
    rig._pos.update(instId=f["instId"], upl=-10)

    def run(now, price):
        monkeypatch.setattr(position_exit, "time", SimpleNamespace(time=lambda: now))
        rig._pos["markPx"] = price
        return position_exit.manage_position_tp_and_trailing(
            f, rig._pos, trackers, "2026-12-29 12:00:00", rig.actions, **rig.kwargs()
        )

    assert not run(200, "69400")[0]
    assert not rig.close_calls
    closed, detail = run(260, "69200")
    assert closed == confirmed
    assert len(rig.close_calls) == 1 and not rig.synced
    if confirmed:
        assert exit_cause_label(detail) == "risk_cut"
        assert rig.cooldowns == [(f["instId"], "long", "逆势减险")]
        assert rig.trades[0]["action_type"] == "逆势减险"
        assert key not in trackers
    else:
        assert key in trackers and not rig.trades and not rig.cooldowns


def test_guard_merge_keeps_stricter_stop_and_isolates_reopened_positions():
    from astra_backend.execution.profit_guard import merge_watchdog_guard

    local = dict(instId="SOL", side="short", entryPx=100, initialStopPx=110,
                 guard_account="a", entryTs=100, profit_guard={}, trailingStopPx=105)
    disk = dict(local, trailingStopPx=107, profit_guard=dict(
        observed_s=200, requested_stop="107", stop_status="verified",
    ))
    for other in (dict(guard_account="b"), dict(entryTs=101), dict(entryPx=101)):
        merge_watchdog_guard(local, dict(disk, **other))
        assert not local["profit_guard"]
    merge_watchdog_guard(local, disk)
    assert local["trailingStopPx"] == 105
    assert local["profit_guard"]["observed_s"] == 200
