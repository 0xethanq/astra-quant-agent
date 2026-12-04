"""Regression cases for entry handoff and protective orders across exchanges."""
from __future__ import annotations

import json
from unittest.mock import Mock, patch

from scripts.trader.brackets import align_protection_price
from scripts.trader.cloud_protection import (
    _live_oco_coverage,
    cleanup_flat_protection_orders,
    confirm_filled_entry_protection,
    ensure_cloud_position_protection,
    sync_cloud_algo_stop,
)
from scripts.trader.entry_outcomes import resolve_position_entry_plan
from scripts.trader.ledger_writer import record_open_intent


def _pair(**overrides):
    return {
        "instId": "BTC_USDT", "posSide": "short", "state": "live", "side": "buy",
        "reduceOnly": "true", "sz": "34", "algoId": "sl|tp",
        "slAlgoId": "sl", "tpAlgoId": "tp", "slOwned": True, "tpOwned": True,
        "slTriggerPx": "150", "tpTriggerPx": "80", **overrides,
    }


def _cover(rows, pos_side):
    return _live_oco_coverage(rows, pos_side, _float_or_zero=float)


def test_gate_market_trigger_uses_tick_size_and_tightens_without_widening():
    assert align_protection_price(56858.50467740957, "0.1", is_long=False) == 56858.5
    assert align_protection_price(16536.571866288177, "0.1", is_long=False) == 16536.5
    assert align_protection_price("97.51", "0.25", is_long=True) == 97.75
    assert align_protection_price("97.51", "0.25", is_long=False) == 97.50


def test_known_fill_requires_readback_or_a_confirmed_safety_close():
    rest, close = Mock(), Mock(return_value=(True, "exchange position closed"))
    rest.pending_algo_orders.return_value = [_pair()]
    with patch("scripts.trader.cloud_protection.time.sleep"):
        status, _ = confirm_filled_entry_protection(
            "BTC_USDT", "short", 34, 80, 130, "submitted", "",
            okx_rest=rest, close_position_confirmed=close)
    assert status == "safety_closed"
    close.assert_called_once_with("BTC_USDT", "short", 34)
    rest.place_algo_oco.assert_not_called()


def test_independent_legs_verify_coverage_when_native_pairing_has_an_old_take_profit():
    rest, close = Mock(), Mock()
    rest.pending_algo_orders.return_value = [
        _pair(slTriggerPx="130", tpTriggerPx="90"),
        {"instId": "BTC_USDT", "posSide": "short", "side": "buy", "state": "live", "sz": "34",
         "tpAlgoId": "new_tp", "tpTriggerPx": "80"},
    ]
    status, detail = confirm_filled_entry_protection(
        "BTC_USDT", "short", 34, 80, 130, "submitted", "",
        okx_rest=rest, close_position_confirmed=close)
    assert status == "verified", detail
    close.assert_not_called()


def test_explicit_attachment_rejection_repairs_then_rechecks_both_legs():
    rest, close = Mock(), Mock()
    rest.pending_algo_orders.side_effect = [[], [], [], [], [_pair(slTriggerPx="130")]]
    with patch("scripts.trader.cloud_protection.time.sleep"):
        status, detail = confirm_filled_entry_protection(
            "BTC_USDT", "short", 34, 80, 130, "failed", "trigger rejected",
            okx_rest=rest, close_position_confirmed=close)
    assert status == "verified", detail
    assert rest.place_algo_oco.call_args.kwargs["sl_trigger_px"] == 130
    close.assert_not_called()


def test_trailing_amend_ack_is_not_a_readback_confirmation():
    rest = Mock()
    rest.pending_algo_orders.return_value = [_pair()]
    assert not sync_cloud_algo_stop(
        "BTC_USDT", "short", 130, okx_rest=rest, tighten_only=True, verify=True)
    updated = _pair(slTriggerPx="130")
    rest.pending_algo_orders.side_effect = [[_pair()], [updated]]
    assert sync_cloud_algo_stop(
        "BTC_USDT", "short", 130, okx_rest=rest, tighten_only=True, verify=True)


def test_trailing_update_retries_without_a_new_peak_and_checks_exchange_price():
    rest = Mock()
    old, updated = _pair(), _pair(slTriggerPx="130")
    rest.pending_algo_orders.side_effect = [[old], [old], [old], [updated]]
    rest.amend_algo_sl.side_effect = [RuntimeError("temporary rejection"), None]

    def reconcile():
        return ensure_cloud_position_protection(
            "BTC_USDT", "short", 34, 80, 130,
            okx_rest=rest, _live_oco_coverage=_cover, split_enabled=False, reconcile_stop=True)

    covered, detail = reconcile()
    assert covered and "read-back pending" in detail
    covered, detail = reconcile()
    assert covered and "trailing stop confirmed" in detail
    assert rest.amend_algo_sl.call_count == 2
    rest.place_algo_oco.assert_not_called()


def test_excess_legs_cleaned_only_when_current_bracket_confirmed_and_owned():
    rest = Mock()
    rest.pending_orders.return_value = []
    rest.pending_algo_orders.return_value = [
        _pair(slTriggerPx="130"),
        {"instId": "BTC_USDT", "posSide": "short", "state": "live", "tpAlgoId": "stale_tp",
         "tpTriggerPx": "90", "tpOwned": True},
        {"instId": "BTC_USDT", "posSide": "short", "state": "live", "tpAlgoId": "manual_tp"},
        {"instId": "BTC_USDT", "posSide": "short", "state": "live", "slAlgoId": "tighter_sl",
         "slTriggerPx": "120", "slOwned": True},
    ]
    ok, _ = ensure_cloud_position_protection(
        "BTC_USDT", "short", 34, 80, 130, okx_rest=rest, _live_oco_coverage=_cover,
        split_enabled=False, reconcile_stop=True)
    assert ok
    rest.cancel_algo_orders.assert_called_once_with("stale_tp", inst_id="BTC_USDT")


def test_flat_cleanup_rechecks_position_and_pending_entry_before_cancel():
    rest = Mock()
    rest.pending_algo_orders.return_value = [_pair(), _pair(
        instId="ETH_USDT", slAlgoId="keep_sl", tpAlgoId="keep_tp")]
    rest.positions.side_effect = [[], [{"instId": "ETH_USDT", "posSide": "short", "pos": "1"}]]
    rest.pending_orders.return_value = []
    cleanup_flat_protection_orders([], set(), okx_rest=rest)
    assert [c.args[0] for c in rest.cancel_algo_orders.call_args_list] == ["sl", "tp"]


def test_open_intent_plan_is_bound_to_order_fill_and_account(tmp_path):
    intent_path = tmp_path / "intents.json"
    age = 1796385640000
    account = "gate:demo:test"
    plan = {"account": account, "order_id": "new", "dual_engine_setup": "S4_DONCHIAN_BREAKOUT",
            "trail_atr_mult": 3.5, "atr_4h": 1900, "stop_loss": 56858.5, "take_profit": 16536.5}
    record_open_intent("BTC_USDT", "sell", age, OPEN_INTENT_FILE=intent_path,
                       OPEN_INTENT_TTL_MS=6000, entry_plan=plan,
                       _atomic_write_json=lambda path, rows: path.write_text(json.dumps(rows)))
    rest = Mock()
    rest.orders_history.return_value = [
        {"ordId": "other", "uTime": age, "avgPx": "51101.25", "accFillSz": "34"},
        {"ordId": "new", "uTime": age, "avgPx": "51101.25", "accFillSz": "34"},
    ]
    kwargs = dict(intents=json.loads(intent_path.read_text()), data_dir=tmp_path,
                  cache_path=tmp_path / "cache.json", okx_rest=rest)
    position = {"cTime": age, "avgPx": "51101.25", "pos": "34"}
    assert resolve_position_entry_plan("BTC_USDT", "short", position, account=account, **kwargs) == plan
    assert not resolve_position_entry_plan("BTC_USDT", "short", position, account="gate:live:test", **kwargs)
    assert not resolve_position_entry_plan("BTC_USDT", "short", {**position, "avgPx": "52000"},
                                           account=account, **kwargs)


def test_existing_s4_tracker_can_be_recovered_without_applying_newer_cache(tmp_path):
    cache_path = tmp_path / "cache.json"
    account, timestamp, check = "gate:demo:test", "2026-12-04 20:00:12", 1796385648
    outcome = {"account": account, "time": timestamp, "rows": [
        {"instId": "BTC_USDT", "action": "SELL_SHORT", "status": "filled", "checked_at": check,
         "average_price": "51101.25", "filled_size": "34", "stop_loss": 56858.5, "take_profit": 16536.5}]}
    (tmp_path / "entry_outcomes.json").write_text(json.dumps([outcome]))
    kwargs = dict(account=account, intents=[], data_dir=tmp_path, cache_path=cache_path, okx_rest=Mock())
    position = {"cTime": "1796385640000", "avgPx": "51101.25", "pos": "34"}
    decision = {"action": "SELL_SHORT", "dual_engine_setup": "S4_DONCHIAN_BREAKOUT",
                "trail_atr_mult": 3.5, "atr_4h": 1914.3}
    cache_path.write_text(json.dumps({"BTC_USDT": {"time_str": timestamp, "decision": decision}}))
    assert resolve_position_entry_plan("BTC_USDT", "short", position, **kwargs)["trail_atr_mult"] == 3.5
    cache_path.write_text(json.dumps({"BTC_USDT": {"time_str": "2026-12-05 00:00:12", "decision": decision}}))
    assert "dual_engine_setup" not in resolve_position_entry_plan("BTC_USDT", "short", position, **kwargs)
