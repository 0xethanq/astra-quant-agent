"""Regression tests for end-to-end trading pipeline audit fixes and optimizations."""
from __future__ import annotations

import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


class TradingPipelineAuditRemediationsTest(unittest.TestCase):
    def test_v3_veto_parser_accepts_candidate_id_and_string_conflicts(self):
        from scripts.brain.veto import parse_v3_veto_response

        cands = [{"candidate_id": "cand_btc_1", "inst_id": "BTC-USDT-SWAP"}]
        raw = {
            "macro_assessment": "ok",
            "veto_reviews": {"cand_btc_1": {"verdict": "APPROVE", "reason": "aligned"}},
            "position_reviews": {"BTC": {"verdict": "REDUCE_PARTIAL", "reduce_pct": 0.5, "reason": "trim"}},
            "regime_conflicts": ["BTC 1H overextended"],
        }
        parsed = parse_v3_veto_response(raw, cands, fail_closed=True)
        self.assertEqual(parsed["veto_reviews"]["BTC-USDT-SWAP"]["verdict"], "APPROVE")
        self.assertEqual(parsed["position_reviews"]["BTC-USDT-SWAP"]["verdict"], "REDUCE_PARTIAL")
        self.assertEqual(parsed["regime_conflicts"], [{"note": "BTC 1H overextended"}])

    def test_load_entry_watches_survives_corrupted_cache(self):
        from scripts.brain.entry_watches import load_entry_watches

        with tempfile.TemporaryDirectory() as td:
            cache = Path(td) / "ai_brain_decisions.json"
            cache.write_text("{corrupt json", encoding="utf-8")
            watches = load_entry_watches(
                cache,
                {"account_key": "a", "venue": "okx", "environment": "demo", "strategy_version": "v1"},
                [{"instId": "BTC-USDT-SWAP", "price": 100.0}],
                now_ms=1_700_000_000_000,
            )
            self.assertEqual(watches, {})

    def test_reconcile_entry_watches_blocks_alias_key_and_corrupt_cooldown(self):
        from scripts.brain.entry_watches import reconcile_entry_watches

        plan = {"decisions": {"BTC": {"action": "BUY_LONG", "entry_price": 100.0}}}
        pkgs = [{"instId": "BTC-USDT-SWAP", "price": 100.0, "data_quality": "valid"}]
        reconcile_entry_watches(
            plan,
            {},
            pkgs,
            active_inst_ids=set(),
            now_ms=1_700_000_000_000,
            completed_ms=1_700_000_001_000,
            reentry_stops={},
            reentry_corrupt=True,
        )
        self.assertEqual(plan["decisions"]["BTC"]["action"], "WAIT")
        self.assertEqual(plan["decisions"]["BTC"]["gate_reason"], "entry_watch_reentry_cooldown_corrupt")

    def test_strategy_workbench_syncs_main_and_max_concurrent_positions(self):
        from astra_backend.strategy_workbench_risk import _sync_risk_consumers

        fake_main = types.ModuleType("__main__")
        fake_main.__file__ = "/app/backend/scripts/ai_factor_trader.py"
        fake_main.MAX_LEVERAGE = 5
        fake_main.MAX_CONCURRENT_POSITIONS_CAP = 3
        fake_main.MAX_CONCURRENT_POSITIONS = 3
        fake_main.TARGET_INSTRUMENTS = [{"instId": f"SYM{i}-USDT-SWAP"} for i in range(10)]

        fake_rc = types.SimpleNamespace(
            MAX_LEVERAGE=9,
            MAX_CONCURRENT_POSITIONS_CAP=6,
            effective_max_positions=lambda n: min(n, 6),
        )
        with mock.patch.dict(sys.modules, {"__main__": fake_main}):
            saved = _sync_risk_consumers(fake_rc)
            self.assertEqual(fake_main.MAX_LEVERAGE, 9)
            self.assertEqual(fake_main.MAX_CONCURRENT_POSITIONS, 6)
            self.assertIn((fake_main, "MAX_CONCURRENT_POSITIONS"), saved)

    def test_risk_reservation_release_succeeds_after_limit_lowered(self):
        from astra_backend.risk_reservation import RiskReservationManager, STATE_CLOSED, STATE_PENDING

        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "res.db"
            mgr = RiskReservationManager(str(db), total_limit_usdt=1000.0)
            mgr.reserve(("okx", "demo", "acc1"), "BTC-USDT-SWAP:BUY_LONG:1", 800.0, STATE_PENDING)
            mgr.total_limit_usdt = 500.0
            released = mgr.release(("okx", "demo", "acc1"), "BTC-USDT-SWAP:BUY_LONG:1", state=STATE_CLOSED)
            self.assertEqual(released["state"], STATE_CLOSED)
            self.assertEqual(released["released"], 1)

    def test_reservation_reconcile_recognizes_okx_net_mode_positions(self):
        from astra_backend.risk_reservation import RiskReservationManager, STATE_CONFIRMED
        from scripts.trader.reservation_reconcile import reconcile_reservation_ledger

        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "res.db"
            mgr = RiskReservationManager(str(db), total_limit_usdt=1000.0)
            mgr.reserve(("okx", "demo", "acc1"), "BTC-USDT-SWAP:BUY_LONG:1", 200.0, STATE_CONFIRMED)
            released_n = reconcile_reservation_ledger(
                real_pos_dict={"BTC-USDT-SWAP": {"instId": "BTC-USDT-SWAP", "posSide": "net", "pos": "2", "venue": "okx"}},
                pending_inst_ids=set(),
                environment="demo",
                ttl_s=0.0,
                default_ttl_s=7200.0,
                venue_snapshot={},
                reservation_manager=lambda: mgr,
                fetch_other_venue_positions=lambda env: (True, {}, ""),
                state_closed="closed",
            )
            self.assertEqual(released_n, 0)
            rows = mgr.list_unreleased("demo")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["state"], STATE_CONFIRMED)

    def test_gate_cancel_order_refuses_empty_and_forwards_cl_ord_id(self):
        from astra_backend.exchanges._gate_trading_mixin import _GateTradingMixin
        from scripts.venues import gate_rest

        class _DummyMixin(_GateTradingMixin):
            def native_symbol(self, s):
                return "BTC_USDT"

            def signed_request(self, method, path, **kwargs):
                self.called = (method, path, kwargs)
                return {}

        mixin = _DummyMixin()
        with self.assertRaises(ValueError):
            mixin.cancel_order("BTC_USDT", "")

        fake_adapter = mock.MagicMock()
        fake_env = types.SimpleNamespace(configured=True, mode="demo", identity="g1", base_url="https://api-testnet.gateapi.io")
        with mock.patch.object(gate_rest, "_resolve_env", return_value=fake_env), \
             mock.patch.object(gate_rest, "_adapter_for", return_value=fake_adapter):
            gate_rest.cancel_order("BTC_USDT", "", cl_ord_id="aq123456")
            args, _ = fake_adapter.cancel_order.call_args
            self.assertEqual(args[0], "BTC_USDT")
            self.assertTrue(str(args[1]).startswith("t-"))

    def test_venue_protection_leg_matches_base_exact_only(self):
        from scripts.trader.venue_protection import _leg_matches_base

        self.assertFalse(_leg_matches_base({"symbol": "ETHFIUSDT"}, "ETH"))
        self.assertFalse(_leg_matches_base({"symbol": "SOLUSDT"}, "S"))
        self.assertTrue(_leg_matches_base({"symbol": "ETHUSDT"}, "ETH"))
        self.assertTrue(_leg_matches_base({"contract": "ETH_USDT"}, "ETH"))

    def test_protection_watchdog_filled_entry_plan_skips_unfilled_newer_intent(self):
        from scripts.protection_watchdog import _filled_entry_plan

        now_s = 1_700_000_000.0
        pos = {"instId": "BTC-USDT-SWAP", "cTime": str(int(now_s * 1000)), "avgPx": "50000", "pos": "2"}
        intents = [
            {
                "instId": "BTC-USDT-SWAP", "side": "buy", "ts": int(now_s * 1000),
                "entry_plan": {"account": "acc1", "order_id": "ord_filled", "stop_loss": 49000.0},
            },
            {
                "instId": "BTC-USDT-SWAP", "side": "buy", "ts": int((now_s + 5) * 1000),
                "entry_plan": {"account": "acc1", "order_id": "ord_canceled", "stop_loss": 49500.0},
            },
        ]

        class _FakeRest:
            def order_details(self, inst_id, oid):
                if oid == "ord_canceled":
                    return {"ordId": "ord_canceled", "side": "buy", "uTime": str(int(now_s * 1000)), "avgPx": "0", "accFillSz": "0"}
                return {"ordId": "ord_filled", "side": "buy", "uTime": str(int(now_s * 1000)), "avgPx": "50000", "accFillSz": "2"}

        plan = _filled_entry_plan(intents, pos, "long", "acc1", _FakeRest(), now_s=now_s + 10)
        self.assertEqual(plan.get("order_id"), "ord_filled")

    def test_adapters_do_not_cross_execute_demo_vs_live(self):
        from astra_backend.exchanges.binance import BinanceAdapter
        from astra_backend.exchanges.gate import GateAdapter

        live_binance = types.SimpleNamespace(venue="binance", mode="live", api_key="L", secret_key="LS")
        live_gate = types.SimpleNamespace(venue="gate", mode="live", api_key="GL", secret_key="GLS")
        with mock.patch("scripts.okx_runtime.current_environment", return_value=live_binance), \
             mock.patch("astra_backend.exchanges.registry.venue_credentials", return_value=("D", "DS")):
            ad = BinanceAdapter(environment="demo")
            resolved = ad._resolve_runtime_env()
            self.assertEqual(resolved.mode, "demo")
            self.assertEqual(resolved.api_key, "D")
        with mock.patch("scripts.okx_runtime.current_environment", return_value=live_gate), \
             mock.patch("astra_backend.exchanges.registry.venue_credentials", return_value=("GD", "GDS")):
            gad = GateAdapter(environment="demo")
            resolved_g = gad._resolve_runtime_env()
            self.assertEqual(resolved_g.mode, "demo")
            self.assertEqual(resolved_g.api_key, "GD")

    def test_trace_store_singleton_and_upsert_preserves_fill_state(self):
        from astra_backend.trace_store import get_trace_store

        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "trace.db"
            s1 = get_trace_store(db)
            s2 = get_trace_store(db)
            self.assertIs(s1, s2)
            s1.upsert_order_intent(
                client_order_id="aq1", intent_id="int1", cycle_id="cyc1", account_key="acc",
                venue="okx", environment="demo", inst_id="BTC-USDT-SWAP", side="buy", order_type="limit",
                state="submitting",
            )
            s1.apply_order_execution("aq1", venue_order_id="v123", state="filled", filled_sz=2.0, fill_px=50000.0)
            # Duplicate retry upsert with submitting must NOT erase filled state or venue_order_id
            s1.upsert_order_intent(
                client_order_id="aq1", intent_id="int1", cycle_id="cyc1", account_key="acc",
                venue="okx", environment="demo", inst_id="BTC-USDT-SWAP", side="buy", order_type="limit",
                state="submitting",
            )
            rows = s1.find_order_executions(account_key="acc", venue="okx", environment="demo", client_order_ids=["aq1"])
            self.assertEqual(rows[0]["state"], "filled")
            self.assertEqual(rows[0]["venue_order_id"], "v123")
            self.assertEqual(rows[0]["filled_sz"], 2.0)

    def test_close_intent_small_size_and_ledger_sub_cent_prices(self):
        import datetime as _dt
        from astra_backend.close_intent import create, peek
        from astra_backend.time_utils import get_business_timezone
        from scripts.ledger.gate_history import build_gate_trade

        token, conf = create(
            venue="binance", environment="demo", display_inst="BTCUSDT",
            symbol="BTCUSDT", pos_side="long", expected_size=0.00005,
        )
        self.assertNotIn("e-", conf)
        self.assertEqual(conf, conf.upper())
        self.assertEqual(peek(token)["confirmation"], conf)

        env = types.SimpleNamespace(mode="demo", simulated=True)
        row = build_gate_trade(
            h={
                "instId": "PEPE_USDT", "posSide": "long",
                "openAvgPx": "0.00001234", "closeAvgPx": "0.00001350",
                "closeTotalPos": "10", "realizedPnl": "8.5", "fee": "-1.0", "fundingFee": "-0.5",
                "cTime": "1700000000000", "uTime": "1700003600000",
            },
            reset_time="2020-01-01 00:00:00",
            allowed={"PEPE_USDT"},
            close_orders=[],
            env=env,
            tz_bj=get_business_timezone(),
            id_suffix="",
            datetime=_dt,
            get_ct_val=lambda _: 1.0,
        )
        self.assertGreater(row["open_px"], 0.0)
        self.assertGreater(row["close_px"], 0.0)
        self.assertEqual(row["net_pnl"], 8.5)
        self.assertAlmostEqual(row["gross_pnl"], 10.0, places=2)

    def test_calibration_matches_binance_symbol_and_ignores_empty_symbol(self):
        from scripts.brain.calibration import _match_row

        self.assertTrue(_match_row({"status": "closed", "inst": "BTC"}, setup_type=None, symbol="BTCUSDT", regime=None))
        self.assertFalse(_match_row({"status": "closed", "inst": ""}, setup_type=None, symbol="BTCUSDT", regime=None))

    def test_managed_exit_kernel_tier2_hysteresis_suppresses_tiny_bump(self):
        from scripts.trader.managed_exit_kernel import evaluate_managed_exit_step

        dec = evaluate_managed_exit_step(
            is_long=True, entry_px=100.0, cur_px=105.0, peak_price=105.0,
            peak_profit_px=5.0, atr=2.0, old_sl=102.98, prec=2,
            tier2_lock_atr_mult=1.0,
        )
        # 105 - 2.0 = 103.00; delta from 102.98 is 0.02 < 0.05 * 2.0 (=0.10) -> suppressed!
        self.assertFalse(dec.sl_tightened)

    def test_gateway_store_prefix_query_and_no_chmod_on_connect(self):
        from astra_gateway.store import GatewayStore

        with tempfile.TemporaryDirectory() as td:
            st = GatewayStore(Path(td) / "gw.db")
            st.set_state("job.last.trader", "2026-12-20T00:00:00+08:00")
            st.set_state("job.last.ledger", "2026-12-20T00:05:00+08:00")
            with mock.patch.object(st, "_secure_files") as mock_sec:
                states = st.get_states_by_prefix("job.last.")
                with st.connect():
                    pass
                mock_sec.assert_not_called()
            self.assertEqual(len(states), 2)


if __name__ == "__main__":
    unittest.main()
