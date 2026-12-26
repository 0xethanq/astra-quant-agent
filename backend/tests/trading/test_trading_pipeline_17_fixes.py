"""Regression tests for the 17 trading pipeline functional bug fixes.

Covers signal/decision handoff (#1-#7), order sizing/dispatch/lifecycle (#8-#12),
and cloud protection, scale-out, position management, watchdog & close settlement (#13-#17).
"""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


class TestSignalAndDecisionPipelineFixes(unittest.TestCase):
    """Fixes #1-#7: signal generation, V3 veto/handoff, depth ctVal, Binance ticker & shock SL."""

    def test_01_and_05_v3_min_rr_floor_and_strategy_metadata_preserved(self):
        from astra_backend.math_utils import safe_float
        from scripts.brain.decisions import assemble_decision_cache, validate_and_filter_decision

        p = {"instId": "BTC-USDT-SWAP", "name": "BTC", "price": 100.0, "atr": 1.0, "data_quality": "valid", "position": None}
        d_item = {
            "action": "BUY_LONG",
            "entry_price": 100.0,
            "stop_loss_price": 98.0,
            "take_profit_price": 103.5,  # RR = 1.75 (valid for V3 min_rr=1.6, rejected by legacy 2.0)
            "confidence": 74,
            "schema_version": "candidate_portfolio_v3",
            "min_rr_floor": 1.6,
            "strategy_version": "v3_prod",
            "strategy_mode": "candidate_portfolio_v3",
            "strategy_exit_policy": "chandelier_4h",
            "position_handoff": "adopt_existing",
            "counter_4h_policy": "forbid",
        }
        action, reason, rr = validate_and_filter_decision(p, d_item, set(), {}, safe_float=safe_float)
        self.assertEqual(action, "BUY_LONG", f"1.75R V3 signal must not be demoted to WAIT: {reason}")
        self.assertAlmostEqual(rr, 1.75, places=2)

        with tempfile.TemporaryDirectory() as td:
            cache = assemble_decision_cache(
                packages=[p],
                decisions_dict={"BTC-USDT-SWAP": d_item},
                active_inst_ids=set(),
                active_position_sides={},
                time_str="2026-01-01 00:00:00",
                macro_summary="neutral",
                data_dir=td,
                max_leverage=20,
                min_leverage=1,
                safe_float=safe_float,
                get_system_version_tag=lambda: "v1.1.3",
                validate=lambda pkg, item, act_ids, act_sides: validate_and_filter_decision(
                    pkg, item, act_ids, act_sides, safe_float=safe_float
                ),
            )
        dec = cache["BTC-USDT-SWAP"]["decision"]
        self.assertEqual(dec["action"], "BUY_LONG")
        # Fix #5: strategy metadata unconditionally preserved even without trace_store/cycle_id
        self.assertEqual(dec["min_rr_floor"], 1.6)
        self.assertEqual(dec["strategy_version"], "v3_prod")
        self.assertEqual(dec["strategy_mode"], "candidate_portfolio_v3")
        self.assertEqual(dec["strategy_exit_policy"], "chandelier_4h")
        self.assertEqual(dec["position_handoff"], "adopt_existing")
        self.assertEqual(dec["counter_4h_policy"], "forbid")

    def test_02_stage5_reeval_uses_json_object_for_v3_strategy(self):
        from scripts.brain import stage5_reeval

        captured = {}

        def _fake_exec(**kwargs):
            captured["response_format"] = kwargs.get("response_format")
            return '{"veto_reviews": {}}', {}, "mock", None

        rt = {
            "model": "m", "api_key": "k", "base_url": "https://example.invalid",
            "api_format": "openai_chat", "reasoning_effort": "low", "thinking_timeout": 20,
        }
        with patch("astra_backend.llm_manager.get_active_llm_runtime", return_value=rt), \
             patch("astra_backend.llm_manager.execute_llm_request", side_effect=_fake_exec):
            stage5_reeval._default_llm_call(
                [{"role": "user", "content": "hi"}],
                strategy={"mode": "candidate_portfolio_v3"},
            )
        self.assertEqual(captured["response_format"], {"type": "json_object"})

        captured.clear()
        with patch("astra_backend.llm_manager.get_active_llm_runtime", return_value=rt), \
             patch("astra_backend.llm_manager.execute_llm_request", side_effect=_fake_exec):
            stage5_reeval._default_llm_call(
                [{"role": "user", "content": "hi"}],
                strategy={"mode": "ai_portfolio_v2"},
            )
        self.assertEqual(captured["response_format"]["type"], "json_schema")

    def test_03_freeze_draft_preserves_council_enabled_false_for_v3(self):
        from astra_backend.strategy_models import StrategyDraft
        from astra_backend.strategy_workbench import freeze_draft

        v3_draft = StrategyDraft(
            name="v3-single-model",
            mode="candidate_portfolio_v3",
            veto_mode="llm_veto",
            council_enabled=False,
        )
        rt = {"model": "gpt-4o-mini", "api_key": "sk-test", "provider_id": "openai", "api_format": "openai_chat"}
        with patch("astra_backend.llm_manager.get_active_llm_runtime", return_value=rt):
            frozen = freeze_draft(v3_draft)
        self.assertIn("council_enabled", frozen)
        self.assertIs(frozen["council_enabled"], False)

    def test_04_v3_position_reviews_maps_short_symbol_alias(self):
        from astra_backend.brain.portfolio_allocator import allocate_portfolio_v3
        from astra_backend.brain.veto import parse_v3_veto_response
        from scripts.factors.opportunity_bundle import OpportunityBundle

        parsed = parse_v3_veto_response(
            {"position_reviews": {"BTC": {"verdict": "CLOSE_THESIS_INVALIDATED", "reason": "structure broken"}}},
            candidates=[],
            fail_closed=True,
            open_positions=[{"inst_id": "BTC-USDT-SWAP"}],
        )
        pos_rev = parsed["position_reviews"]
        self.assertIn("BTC-USDT-SWAP", pos_rev)
        self.assertEqual(pos_rev["BTC-USDT-SWAP"]["verdict"], "CLOSE_THESIS_INVALIDATED")

        # Also verify portfolio allocator matches short-keyed review directly via _canonical_base
        bundle = OpportunityBundle(as_of_ms=1700000000000, candidates=[], reevals=[])
        alloc = allocate_portfolio_v3(
            bundle=bundle,
            packages=[{"instId": "BTC-USDT-SWAP", "price": 90000.0}],
            live_positions=[{"instId": "BTC-USDT-SWAP", "side": "long", "pos": 1.0, "avgPx": 89000.0}],
            equity_usdt=10000.0,
            risk={"max_concurrent_positions": 3},
            veto_reviews={},
            position_reviews={"BTC": {"verdict": "CLOSE_THESIS_INVALIDATED", "reason": "structure broken"}},
        )
        pm_rows = alloc.get("position_management") or []
        btc_pm = [r for r in pm_rows if r.get("instId") == "BTC-USDT-SWAP"]
        self.assertEqual(len(btc_pm), 1)
        self.assertEqual(btc_pm[0]["action"], "CLOSE_MARKET")

    def test_06_depth_factors_and_ws_buffer_scale_by_ct_val_and_keep_channels(self):
        from scripts.factors.okx_indicators import compute_depth_factors
        from scripts.market_stream import TickBuffer

        bids = [[0.1000 - i * 0.00005, 100.0] for i in range(6)]
        asks = [[0.1001 + i * 0.00005, 100.0] for i in range(6)]
        res_unscaled = compute_depth_factors({"bids": bids, "asks": asks}, price=0.10005, ct_val=1.0)
        res_scaled = compute_depth_factors({"bids": bids, "asks": asks}, price=0.10005, ct_val=100.0)
        self.assertFalse(res_unscaled["depth_reliable"])
        self.assertTrue(res_scaled["depth_reliable"])
        self.assertGreater(res_scaled["depth_usd_50bps"], res_unscaled["depth_usd_50bps"] * 90.0)

        buf = TickBuffer()
        buf.put({
            "venue": "okx", "symbol": "DOGE-USDT-SWAP", "kind": "books5", "local_ms": 1000,
            "bid": 0.1, "ask": 0.1001,
            "bids5": [[0.1, 10.0]], "asks5": [[0.1001, 10.0]],
        })
        buf.put({
            "venue": "okx", "symbol": "DOGE-USDT-SWAP", "kind": "ticker", "local_ms": 2000,
            "price": 0.10005, "bid": 0.1, "ask": 0.1001,
        })
        with patch("scripts.market_stream._ws_ct_val", return_value=1000.0):
            prices = buf.latest_prices()
        row = prices["DOGE-USDT-SWAP"]
        self.assertEqual(row["last"], 0.10005)
        self.assertAlmostEqual(row["bid_depth_usdt"], 1000.0, places=2)
        self.assertAlmostEqual(row["ask_depth_usdt"], 1001.0, places=2)

    def test_07_shock_continuation_rejects_wrong_side_stop_and_binance_ticker_merges_book(self):
        from scripts import market_data_service as mds
        from scripts.factors.opportunity_bundle import evaluate_1h_shock_candidates

        bars_1h = [
            [str(1700000000000 + i * 3600000), "100.0", "100.4", "99.6", "100.1", "100.0", "0", "0", "1"]
            for i in range(25)
        ]
        bars_1h.append([str(1700000000000 + 25 * 3600000), "100.0", "106.0", "99.8", "105.0", "600.0", "0", "0", "1"])
        cands = evaluate_1h_shock_candidates(
            "ETH-USDT-SWAP", "ETH", bars_1h, price=99.5, precision=2, round_trip_cost_bps=12.0, allow_experimental=True,
        )
        for c in cands:
            if c.playbook == "shock_continuation":
                if c.direction == "BUY_LONG":
                    self.assertLess(c.stop_price, c.entry_price)
                else:
                    self.assertGreater(c.stop_price, c.entry_price)

        def _fake_bn_get(path, params=None, timeout=3.5):
            if path == "/fapi/v1/ticker/24hr":
                return {"symbol": "BTCUSDT", "lastPrice": "90000.0", "openPrice": "89000.0"}
            if path == "/fapi/v1/ticker/bookTicker":
                return {"symbol": "BTCUSDT", "bidPrice": "89999.5", "askPrice": "90000.5"}
            if path == "/fapi/v1/premiumIndex":
                return {"symbol": "BTCUSDT", "markPrice": "90001.2", "indexPrice": "90001.0"}
            return None

        with patch.object(mds, "_is_binance_edition", return_value=True), \
             patch.object(mds, "_binance_public_get", side_effect=_fake_bn_get):
            tick = mds.fetch_ticker("BTC-USDT-SWAP")
        self.assertEqual(tick["bidPx"], "89999.5")
        self.assertEqual(tick["askPx"], "90000.5")
        self.assertEqual(tick["markPx"], "90001.2")


class TestOrderDispatchAndLifecycleFixes(unittest.TestCase):
    """Fixes #8-#12: pending_fill protection, sizing, lotSz/plain decimal, lifecycle & Binance cancel."""

    def test_08_pending_fill_repaired_and_non_okx_missing_status_watched(self):
        from scripts.trader import cloud_protection, order_protection_attach

        mock_rest = MagicMock()
        mock_rest.pending_algo_orders.return_value = []
        mock_close = MagicMock(return_value=(True, "closed"))
        with patch.object(cloud_protection, "ensure_cloud_position_protection", return_value=(True, "repaired")) as mock_repair, \
             patch.object(cloud_protection.time, "sleep"):
            ok, detail = cloud_protection.confirm_filled_entry_protection(
                "BTCUSDT", "long", 0.5, 95000.0, 88000.0, "pending_fill", "initial",
                okx_rest=mock_rest, close_position_confirmed=mock_close,
            )
        self.assertTrue(ok)
        self.assertEqual(detail, "repaired")
        mock_repair.assert_called_once()
        mock_close.assert_not_called()

        recorded_plans = []
        venue_ctx = {"entry_plan": {"px": 90000.0}}
        ok2, _msg2 = order_protection_attach.finalize_accepted_order(
            rows=[{"ordId": "12345", "state": "live", "accFillSz": "0"}],
            inst_id="BTCUSDT", side="buy", pos_side="long", ord_type="limit",
            target_venue="binance", effective_tp=95000.0, effective_sl=88000.0,
            want_lever=3.0, watch={}, scenario_exit={}, entry_plan={"px": 90000.0},
            venue_ctx=venue_ctx, env=SimpleNamespace(mode="live", identity="acct1"),
            cl_ord_id="cid1", trace_store=None, reservation=None,
            okx_rest=MagicMock(),
            record_open_intent=lambda inst, side, *, entry_plan=None: recorded_plans.append(entry_plan),
            confirm_signal_reservation=MagicMock(),
            release_signal_reservation=MagicMock(),
            confirm_filled_protection=MagicMock(return_value=(True, "ok")),
        )
        self.assertTrue(ok2)
        self.assertEqual(len(recorded_plans), 1)
        self.assertTrue(recorded_plans[0].get("needs_fill_protection_watch"))

    def test_09_size_for_decision_zero_base_and_min_sz_floor(self):
        from astra_backend.execution.sizing import max_size_within_margin, quantize_size
        from scripts.trader.sizing import size_for_decision

        sz = size_for_decision(
            ai_margin=100.0, ai_lever=5.0, price=100.0, ct_val=1.0,
            step_sz=0.1, base_sz=0.0, usdt_available=10000.0, actual_sz=0.0,
            quantize_size=quantize_size, max_size_within_margin=max_size_within_margin,
            min_sz=1.0, allow_zero_base=True,
        )
        self.assertAlmostEqual(sz, 5.0, places=4)

        sz_small = size_for_decision(
            ai_margin=5.0, ai_lever=1.0, price=10.0, ct_val=1.0,
            step_sz=0.1, base_sz=0.0, usdt_available=10000.0, actual_sz=0.0,
            quantize_size=quantize_size, max_size_within_margin=max_size_within_margin,
            min_sz=1.0, allow_zero_base=True,
        )
        self.assertEqual(sz_small, 0.0)

    def test_10_instrument_pool_lot_sz_min_notional_and_format_decimal_plain(self):
        from astra_backend.execution.sizing import format_decimal_plain
        from scripts.instrument_pool import from_binance_symbol, from_gate_contract, from_okx_instrument

        bn = from_binance_symbol({
            "symbol": "PEPEUSDT",
            "filters": [
                {"filterType": "PRICE_FILTER", "tickSize": "0.0000001"},
                {"filterType": "LOT_SIZE", "minQty": "100", "stepSize": "1"},
                {"filterType": "MIN_NOTIONAL", "notional": "5.0"},
            ],
        })
        self.assertEqual(bn["minSz"], "100")
        self.assertEqual(bn["lotSz"], "1")
        self.assertEqual(bn["minNotional"], 5.0)

        okx_e = from_okx_instrument({"instId": "BTC-USDT-SWAP", "tickSz": "0.1", "minSz": "0.01", "lotSz": "0.001", "ctVal": "0.01"})
        self.assertEqual(okx_e["minSz"], "0.01")
        self.assertEqual(okx_e["lotSz"], "0.001")

        gate_e = from_gate_contract({"name": "ETH_USDT", "order_price_round": "0.01", "order_size_min": "5", "order_size_step": "1", "quanto_multiplier": "0.01"})
        self.assertEqual(gate_e["minSz"], "5")
        self.assertEqual(gate_e["lotSz"], "1")

        self.assertEqual(format_decimal_plain(1.23e-5), "0.0000123")
        self.assertEqual(format_decimal_plain(1_000_000.0), "1000000")
        self.assertEqual(format_decimal_plain(1234567.89), "1234567.89")

    def test_11_clean_stale_open_orders_ignores_already_terminal_errors(self):
        from scripts.trader import order_lifecycle

        mock_rest = MagicMock()
        mock_rest.pending_orders.return_value = [
            {"instId": "BTC-USDT-SWAP", "ordId": "111", "state": "live", "cTime": "1000"},
        ]
        mock_rest.cancel_order.side_effect = RuntimeError("Binance -2011 Unknown order sent")
        ok, detail = order_lifecycle.clean_stale_open_orders(
            keep_ord_ids=set(),
            load_open_intents=lambda: [],
            OPEN_INTENT_TTL_MS=3600_000,
            _BROKEN_VENUES=set(),
            current_environment=lambda: SimpleNamespace(mode="live"),
            load_instruments=lambda: [],
            okx_rest=mock_rest,
            venue_registry=None,
        )
        self.assertTrue(ok, f"Terminal cancel race should not abort cycle: {detail}")

    def test_12_binance_cancel_rejects_empty_id_and_applies_broker_prefix(self):
        from astra_backend.exchanges._binance_trading_mixin import _BinanceTradingMixin
        from scripts.venues import binance_rest

        class _DummyMixin(_BinanceTradingMixin):
            def native_symbol(self, s):
                return "BTCUSDT"

            def signed_request(self, *a, **kw):
                raise AssertionError("Must not call signed_request when both order_id and client_order_id are empty")

        dummy = _DummyMixin()
        with self.assertRaises(ValueError):
            dummy.cancel_order("BTC-USDT-SWAP", "")

        fake_adapter = MagicMock()
        with patch.object(binance_rest, "_resolve_env", return_value=SimpleNamespace(mode="live")), \
             patch.object(binance_rest, "_adapter_for", return_value=fake_adapter), \
             patch("astra_backend.broker_attribution.format_binance_client_id", return_value="x-BROKER-rawcid"):
            binance_rest.cancel_order("BTC-USDT-SWAP", "", cl_ord_id="rawcid")
        fake_adapter.cancel_order.assert_called_once()
        self.assertEqual(fake_adapter.cancel_order.call_args.kwargs["client_order_id"], "x-BROKER-rawcid")


class TestProtectionScaleOutWatchdogAndCloseFixes(unittest.TestCase):
    """Fixes #13-#17: Binance -4130, scale_out monotonic/safe SL, UPDATE_SL direction, watchdog & close."""

    def test_13_binance_4130_reuses_live_sl_and_never_cancels_reused_leg(self):
        from astra_backend.exchanges._binance_trading_mixin import BinanceAPIError, _BinanceTradingMixin
        from scripts.trader import cloud_protection

        cancelled = []

        class _DummyBinance(_BinanceTradingMixin):
            def native_symbol(self, s):
                return "BTCUSDT"

            def place_algo_order(self, symbol, pos_side, *, trigger_px, kind, **kw):
                if kind == "sl":
                    raise BinanceAPIError("-4130", "exists")
                return {"algoId": "fresh_tp_1"}

            def fetch_open_algo_orders(self, symbol, env=None):
                return [{"algoId": "existing_sl_1", "closePosition": "true", "side": "SELL", "orderType": "STOP_MARKET"}]

            def cancel_algo_order(self, symbol, algo_id, env=None):
                cancelled.append(algo_id)

        res = _DummyBinance().attach_protective_orders("BTCUSDT", "long", tp_px=95000.0, sl_px=88000.0)
        self.assertEqual(res["sl"], "existing_sl_1")
        self.assertEqual(res["tp"], "fresh_tp_1")
        self.assertEqual(cancelled, [])

        # If SL is already 100% live and TP repair fails, ensure_cloud_position_protection returns True (no forced close)
        mock_rest = MagicMock()
        mock_rest.pending_algo_orders.return_value = [
            {"algoId": "sl1", "posSide": "long", "state": "live", "sz": "1", "slTriggerPx": "88000"},
        ]
        mock_rest.place_algo_oco.side_effect = RuntimeError("tp error -4130")
        from astra_backend.math_utils import safe_float

        ok, msg = cloud_protection.ensure_cloud_position_protection(
            "BTCUSDT", "long", 1.0, 95000.0, 88000.0,
            okx_rest=mock_rest,
            _live_oco_coverage=lambda rows, side: cloud_protection._live_oco_coverage(
                rows, side, _float_or_zero=safe_float
            ),
        )
        self.assertTrue(ok)
        self.assertIn("TP repair deferred", msg)

    def test_14_scale_out_monotonic_sl_safe_side_and_net_pos_side(self):
        from scripts.trader import scale_out

        placed_orders = []
        placed_ocos = []

        class _FakeRest:
            def place_order(self, *args, **kwargs):
                placed_orders.append((args, kwargs))
                return [{"ordId": "o1", "sCode": "0"}]

            def order_details(self, inst_id, ord_id, cl_ord_id=None):
                return {"ordId": ord_id, "state": "filled", "accFillSz": "1", "avgPx": "110.0"}

            def pending_algo_orders(self, inst_id, **kwargs):
                return [{"algoId": "old1", "posSide": "net", "state": "live", "sz": "2", "slTriggerPx": "106", "tpTriggerPx": "120"}]

            def place_algo_oco(self, *args, **kwargs):
                placed_ocos.append((args, kwargs))
                return [{"algoId": "new1"}]

            def cancel_algo_orders(self, ids, inst_id=None):
                return None

        trackers = {
            "SOL-USDT-SWAP_long": {
                "initialStopPx": 90.0,
                "trailingStopPx": 108.0,
                "takeProfitPx": 120.0,
                "scale_out_tp": 109.0,
                "scaled_out": False,
            }
        }
        curr_pos = {"pos": 2.0, "side": "long", "posSide": "net", "mgnMode": "isolated", "avgPx": 100.0, "lever": 3.0}
        f = {
            "instId": "SOL-USDT-SWAP", "name": "SOL", "price": 110.0, "atr": 2.0,
            "ctVal": 1.0, "minSz": 0.1, "precision": 2, "market_data_valid": True,
        }
        actions = []
        ok, detail = scale_out.execute_scale_out_if_eligible(
            f, curr_pos, trackers, "2026-01-01 00:00:00", actions,
            okx_rest=_FakeRest(),
        )
        self.assertTrue(ok, f"scale_out failed: {detail}")
        self.assertEqual(placed_orders[0][1]["pos_side"], "net")
        self.assertEqual(placed_orders[0][1]["td_mode"], "isolated")
        self.assertEqual(placed_ocos[0][1]["sl_trigger_px"], 108.0)
        self.assertEqual(trackers["SOL-USDT-SWAP_long"]["trailingStopPx"], 108.0)

    def test_15_position_mgmt_update_sl_direction_and_effective_state(self):
        from scripts.trader import position_mgmt

        amended = []

        class _FakeRest:
            def pending_algo_orders(self, inst_id, ord_type=None):
                return [{"algoId": "a1", "posSide": "long", "state": "effective", "slTriggerPx": "95.0", "tpTriggerPx": "120.0"}]

            def amend_algo_sl(self, algo_id, new_sl, *, inst_id=None, new_sl_ord_px="-1"):
                amended.append((algo_id, new_sl))
                return [{"algoId": algo_id}]

        real_pos = {
            "BTC-USDT-SWAP": {
                "instId": "BTC-USDT-SWAP", "name": "BTC", "side": "long", "posSide": "long",
                "pos": 1.0, "avgPx": 100.0, "markPx": 105.0, "ctVal": 1.0, "minSz": 0.1,
            }
        }
        trackers = {"BTC-USDT-SWAP_long": {"initialStopPx": 95.0, "trailingStopPx": 95.0, "strategy_exit_policy": "managed"}}
        actions = []
        with tempfile.TemporaryDirectory() as td:
            pm_file = Path(td) / "ai_pm.json"
            pm_file.write_text(json.dumps({
                "timestamp": int(time.time()),
                "instructions": [
                    {
                        "instId": "BTC-USDT-SWAP",
                        "action": "UPDATE_SL",
                        "suggested_sl_price": 98.06,  # tick=0.1 -> long stop aligns UP (tighter) to 98.1
                        "confidence": 85,
                        "reason": "tighten stop",
                    }
                ],
            }), encoding="utf-8")
            with patch("scripts.trader.brackets.instrument_price_tick", return_value=0.1):
                position_mgmt.execute_ai_position_management(
                    real_pos, trackers, "2026-01-01 00:00:00", actions,
                    ai_position_management_file=str(pm_file),
                    ai_tightens_stop=lambda *a, **kw: True,
                    close_position_confirmed=MagicMock(),
                    okx_rest=_FakeRest(),
                    venue_registry=None,
                    current_environment=lambda: SimpleNamespace(mode="live"),
                )
        self.assertEqual(len(amended), 1, f"Expected UPDATE_SL amend, actions={actions}")
        self.assertAlmostEqual(float(amended[0][1]), 98.1, places=4)

    def test_16_watchdog_corrupt_trackers_not_overwritten_and_merge_keeps_stale_ids(self):
        from scripts import protection_watchdog as pw
        from scripts.trader.cycle_helpers import merge_disk_tracker_protection_state

        with tempfile.TemporaryDirectory() as td:
            tr_path = Path(td) / "position_trackers.json"
            corrupt = "{broken json"
            tr_path.write_text(corrupt, encoding="utf-8")
            data, readable = pw._load_json_dict_checked(tr_path)
            self.assertEqual(data, {})
            self.assertFalse(readable)
            self.assertEqual(tr_path.read_text(encoding="utf-8"), corrupt)

        mem = {"BTC-USDT-SWAP_long": {"trailingStopPx": 90000.0}}
        disk = {"BTC-USDT-SWAP_long": {"leg_algo_ids": ["a1"], "leg_stale_ids": ["s1"]}}
        merge_disk_tracker_protection_state(mem, lambda: disk)
        self.assertEqual(mem["BTC-USDT-SWAP_long"]["leg_stale_ids"], ["s1"])

    def test_17_close_mgnmode_unique_cl_ord_id_and_multileg_venue_close(self):
        from scripts.trader import venue_query
        from scripts.venues import binance_rest, gate_rest

        seen_calls = []

        class _FakeOkx:
            def pending_orders(self, inst_id):
                return []

            def close_position(self, inst_id, pos_side, *, td_mode="cross", auto_cxl=True, cl_ord_id=None):
                seen_calls.append((td_mode, cl_ord_id))
                return [{"sCode": "0"}]

        pos_state = [[{"instId": "BTC-USDT-SWAP", "pos": "1.0", "posSide": "long", "mgnMode": "isolated", "minSz": "0.01"}], []]
        idx = {"n": 0}

        def _query_pos():
            i = min(idx["n"], len(pos_state) - 1)
            idx["n"] += 1
            return True, pos_state[i], ""

        with patch.object(venue_query.time, "sleep"):
            ok1, _ = venue_query.close_position_confirmed(
                "BTC-USDT-SWAP", "long", 1.0,
                okx_rest=_FakeOkx(),
                current_environment=lambda: SimpleNamespace(mode="live"),
                query_positions=_query_pos,
                fetch_other_venue_positions=lambda *a, **kw: (True, [], ""),
            )
            idx["n"] = 0
            ok2, _ = venue_query.close_position_confirmed(
                "BTC-USDT-SWAP", "long", 1.0,
                okx_rest=_FakeOkx(),
                current_environment=lambda: SimpleNamespace(mode="live"),
                query_positions=_query_pos,
                fetch_other_venue_positions=lambda *a, **kw: (True, [], ""),
            )
        self.assertTrue(ok1 and ok2)
        self.assertEqual(seen_calls[0][0], "isolated")
        self.assertNotEqual(seen_calls[0][1], seen_calls[1][1])

        # Binance multi-leg net close uses distinct client_order_id per leg
        bn_cids = []
        fake_bn = MagicMock()
        fake_bn.detect_position_mode.return_value = "hedge"
        fake_bn.place_order.side_effect = lambda *a, **kw: (bn_cids.append(kw.get("client_order_id")), {"orderId": "1"})[1]
        with patch.object(binance_rest, "_resolve_env", return_value=SimpleNamespace(mode="live")), \
             patch.object(binance_rest, "_adapter_for", return_value=fake_bn), \
             patch.object(binance_rest, "positions", return_value=[
                 {"instId": "BTCUSDT", "posSide": "long", "pos": "1", "_raw": {"positionSide": "LONG"}},
                 {"instId": "BTCUSDT", "posSide": "short", "pos": "1", "_raw": {"positionSide": "SHORT"}},
             ]):
            binance_rest.close_position("BTC-USDT-SWAP", "net", cl_ord_id="closebase")
        self.assertEqual(len(set(bn_cids)), 2)

        # Gate multi-leg net close uses distinct text per leg
        gt_cids = []
        fake_gt = MagicMock()
        fake_gt.detect_position_mode.return_value = "dual"
        fake_gt.place_order.side_effect = lambda *a, **kw: (gt_cids.append(kw.get("text")), {"id": "1"})[1]
        with patch.object(gate_rest, "_resolve_env", return_value=SimpleNamespace(mode="live")), \
             patch.object(gate_rest, "_adapter_for", return_value=fake_gt), \
             patch.object(gate_rest, "positions", return_value=[
                 {"instId": "BTC_USDT", "posSide": "long", "pos": "1", "_raw": {}},
                 {"instId": "BTC_USDT", "posSide": "short", "pos": "1", "_raw": {}},
             ]):
            gate_rest.close_position("BTC-USDT-SWAP", "net", cl_ord_id="closebase")
        self.assertEqual(len(set(gt_cids)), 2)


class TestPhase1PipelineAndParityHardening(unittest.TestCase):
    """Phase 1 fixes: Binance testnet, V3 risk_weight_r & max_leverage, dispatch_v3 handoff, REDUCE_PARTIAL mgnMode, watchdog watch."""

    def test_binance_testnet_ledger_sync_health_and_daily_isolation(self):
        from astra_backend.execution.ledger_amounts import sync_health, validate_daily

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "trading_ledger.json"
            p.write_text("[]", encoding="utf-8")
            st = Path(td) / "ledger_sync_status.json"
            now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            st.write_text(json.dumps({
                "generated_at": now_iso,
                "environment": "testnet",
                "venues": {"binance": {"status": "ok", "ledger_mtime_ns": p.stat().st_mtime_ns}},
            }), encoding="utf-8")
            self.assertEqual(sync_health(p, "testnet"), "ok")
            # Cross-environment rows (testnet vs live) must be filtered cleanly without raising
            rows = [
                {"id": "1", "venue": "binance", "environment": "testnet", "status": "closed", "close_time": now_iso, "net_pnl": 100.0, "pnl": 100.0},
                {"id": "2", "venue": "binance", "environment": "live", "status": "closed", "close_time": now_iso, "net_pnl": -50.0, "pnl": -50.0},
            ]
            validate_daily(rows, "testnet", now_iso[:10], p)

    def test_v3_risk_weight_not_double_scaled_and_respects_instrument_max_leverage(self):
        from astra_backend.brain.portfolio_allocator import allocate_portfolio_v3
        from scripts.factors.opportunity_bundle import OpportunityBundle, OpportunityCandidate
        from scripts.trader import entry_execution

        cand = OpportunityCandidate(
            candidate_id="c1", inst_id="ALT-USDT-SWAP", name="ALT", playbook="S4_DONCHIAN_BREAKOUT",
            direction="BUY_LONG", timeframe="4h", structure_state="breakout",
            entry_price=100.0, invalidation_price=95.0, target_price=112.0,
            hold_horizon_hours=24, expected_gross_edge_bps=1200.0, expected_net_edge_bps=1180.0,
            cost_bps=20.0, net_rr_after_cost=2.3, confidence=82.0, atr_4h=2.0,
            trail_atr_mult=3.5, btc_beta=1.0,
        )
        bundle = OpportunityBundle(as_of_ms=1_000_000, candidates=[cand], reevals=[])
        alloc = allocate_portfolio_v3(
            bundle=bundle,
            packages=[{"instId": "ALT-USDT-SWAP", "name": "ALT"}],
            equity_usdt=10_000.0,
            free_margin_usdt=10_000.0,
            risk={"leverage": 10, "risk_ratio": 0.01, "max_positions": 4, "max_same_dir": 3, "max_open_r": 4.0, "max_init_r": 1.0, "corr_cap_r": 3.0},
            veto_reviews={"ALT-USDT-SWAP": {"verdict": "REDUCE", "reason": "caution"}},
            instrument_specs={"ALT": {"ctVal": 1.0, "lotSz": 0.1, "minSz": 0.1, "max_leverage": 3}},
            strategy_mode="candidate_portfolio_v3",
        )
        dec = alloc["decisions"]["ALT-USDT-SWAP"]
        self.assertEqual(dec["leverage"], 3)
        self.assertAlmostEqual(dec["risk_weight_r"], 0.5, places=3)

        base_f = {
            "instId": "ALT-USDT-SWAP", "atr": 2.0, "atr_1h": 1.0, "tier": "tier_2_momentum",
            "trend_4h_bullish": True, "trend_4h_bearish": False, "ctVal": 1.0,
            "relative_strength": {"btc_beta": 1.0}, "_veto_risk_scale": 0.5,
        }
        dec_full = {**dec, "risk_weight_r": 1.0, "veto_risk_scale": 1.0}
        dec_half = {**dec, "risk_weight_r": 0.5, "veto_risk_scale": 0.5}
        with patch.dict("os.environ", {
            "ASTRA_MAX_PORTFOLIO_OPEN_RISK_R": "5.0",
            "ASTRA_RISK_PER_TRADE_RATIO": "0.01",
            "ASTRA_MAX_RISK_PER_TRADE_USDT": "0",
            "ASTRA_MACRO_COUNTER_FILTER": "0",
        }):
            ok1, sz1, _, _ = entry_execution._apply_phase2b_entry_risk_controls(
                is_long=True, f={**base_f, "_veto_risk_scale": 1.0}, ai_conf=82.0,
                limit_px=100.0, sl_px=95.0, actual_sz=1.0, ai_margin=0.0, ai_lever=3.0,
                ct_val=1.0, step_sz=0.01, min_sz=0.01, usdt_available=10000.0, asset_margin_cap=5000.0,
                all_factors=[base_f], trackers={}, is_scale_in=False, ai_decision=dec_full,
            )
            ok2, sz2, _, _ = entry_execution._apply_phase2b_entry_risk_controls(
                is_long=True, f={**base_f, "_veto_risk_scale": 0.5}, ai_conf=82.0,
                limit_px=100.0, sl_px=95.0, actual_sz=1.0, ai_margin=0.0, ai_lever=3.0,
                ct_val=1.0, step_sz=0.01, min_sz=0.01, usdt_available=10000.0, asset_margin_cap=5000.0,
                all_factors=[base_f], trackers={}, is_scale_in=False, ai_decision=dec_half,
            )
        self.assertTrue(ok1 and ok2)
        self.assertAlmostEqual(sz2 / sz1, 0.5, delta=0.05)

    def test_watchdog_filled_entry_plan_honors_needs_fill_protection_watch(self):
        from scripts.protection_watchdog import _filled_entry_plan

        now_s = 1_700_100_000.0
        # 10 hours old (> 6h OPEN_INTENT_TTL_S), flagged with needs_fill_protection_watch
        intents = [{
            "instId": "ETH-USDT-SWAP",
            "side": "buy",
            "ts": (now_s - 36_000) * 1000,
            "entry_plan": {
                "account": "binance:live:abc",
                "order_id": "ord-watch-1",
                "stop_loss": 2900.0,
                "take_profit": 3200.0,
                "needs_fill_protection_watch": True,
            },
        }]
        pos = {"instId": "ETH-USDT-SWAP", "cTime": str(int((now_s - 200) * 1000)), "avgPx": "3000.0", "pos": "2.0"}
        fake_rest = MagicMock()
        fake_rest.order_details.return_value = {
            "ordId": "ord-watch-1", "side": "buy",
            "uTime": str(int(now_s * 1000)), "avgPx": "3005.0", "accFillSz": "1.5",
        }
        matched = _filled_entry_plan(intents, pos, "long", "binance:live:abc", fake_rest, now_s)
        self.assertEqual(matched.get("order_id"), "ord-watch-1")


if __name__ == "__main__":
    unittest.main()
