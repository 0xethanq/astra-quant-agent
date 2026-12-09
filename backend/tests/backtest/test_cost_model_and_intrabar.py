"""Tests for v9.4 E1: calibrated execution cost model and 1m intrabar SL/TP disambiguation."""
from __future__ import annotations

import unittest

from astra_backend.sandbox.adapter import SandboxExchangeAdapter
from astra_backend.sandbox.cost_model import (
    DEFAULT_MAKER_FEE,
    DEFAULT_SLIPPAGE,
    DEFAULT_STOP_SLIPPAGE,
    DEFAULT_TAKER_FEE,
    ExecutionCostModel,
    ExecutionCostProfile,
    calibrate_cost_model_from_records,
)
from astra_backend.sandbox.replay import PointInTimeReplayEngine


class CostModelCalibrationTest(unittest.TestCase):
    def test_defaults_when_samples_below_threshold(self):
        orders = [
            {"inst_id": "BTC-USDT-SWAP", "order_type": "market", "fill_px": 50000.0, "filled_sz": 1.0,
             "fee_usdt": 30.0, "slippage_bps": 4.0, "state": "filled"},
        ]
        model = calibrate_cost_model_from_records(orders, min_samples_per_symbol=5)
        self.assertEqual(model.source, "default")
        self.assertEqual(model.per_symbol, {})
        prof = model.for_symbol("BTC-USDT-SWAP")
        self.assertEqual(prof.source, "default")
        self.assertAlmostEqual(prof.taker_fee, DEFAULT_TAKER_FEE, places=6)
        self.assertAlmostEqual(prof.maker_fee, DEFAULT_MAKER_FEE, places=6)
        self.assertAlmostEqual(prof.slippage, DEFAULT_SLIPPAGE, places=6)
        self.assertAlmostEqual(prof.stop_slippage, DEFAULT_STOP_SLIPPAGE, places=6)

    def test_calibrates_per_symbol_maker_taker_and_stop_slippage(self):
        orders = []
        for i in range(6):
            orders.append({
                "inst_id": "SOL-USDT-SWAP",
                "order_type": "market",
                "fill_px": 100.0,
                "filled_sz": 10.0,
                "fee_usdt": 0.65,  # 6.5 bps taker fee on 1000 notional
                "slippage_bps": 4.0 + i * 0.5,
                "state": "filled",
            })
        for _ in range(4):
            orders.append({
                "inst_id": "SOL-USDT-SWAP",
                "order_type": "post_only",
                "fill_px": 100.0,
                "filled_sz": 10.0,
                "fee_usdt": 0.25,  # 2.5 bps maker fee
                "slippage_bps": 0.5,
                "state": "filled",
            })
        positions = [
            {"inst_id": "SOL-USDT-SWAP", "close_cause": "STOP_LOSS", "exit_slippage_bps": 8.0},
            {"inst_id": "SOL-USDT-SWAP", "close_cause": "STOP_LOSS", "exit_slippage_bps": 10.0},
            {"inst_id": "SOL-USDT-SWAP", "close_cause": "STOP_LOSS", "exit_slippage_bps": 12.0},
        ]
        model = calibrate_cost_model_from_records(orders, positions, min_samples_per_symbol=5)
        self.assertEqual(model.source, "calibrated")
        sol = model.for_symbol("SOL-USDT-SWAP")
        self.assertEqual(sol.source, "calibrated")
        self.assertAlmostEqual(sol.maker_fee, 0.00025, places=5)
        self.assertAlmostEqual(sol.taker_fee, 0.00065, places=5)
        self.assertGreater(sol.stop_slippage, sol.slippage)
        self.assertGreaterEqual(sol.stop_slippage, 0.0009)
        # Uncalibrated symbol falls back cleanly to defaults
        btc = model.for_symbol("BTC-USDT-SWAP")
        self.assertEqual(btc.source, "default")
        self.assertAlmostEqual(btc.taker_fee, DEFAULT_TAKER_FEE, places=6)

    def test_calibrates_negative_okx_fees_and_preserves_favorable_negative_slippage(self):
        orders = [
            # Negative fee_usdt (OKX V5 convention) and negative slippage_bps (price improvement)
            {"inst_id": "ETH-USDT-SWAP", "order_type": "market", "fill_px": 2000.0, "filled_sz": 1.0,
             "fee_usdt": -1.2, "slippage_bps": -2.0, "state": "filled"},
            {"inst_id": "ETH-USDT-SWAP", "order_type": "market", "fill_px": 2000.0, "filled_sz": 1.0,
             "fee_usdt": -1.2, "slippage_bps": -1.0, "state": "filled"},
            {"inst_id": "ETH-USDT-SWAP", "order_type": "market", "fill_px": 2000.0, "filled_sz": 1.0,
             "fee_usdt": -1.2, "slippage_bps": 0.5, "state": "filled"},
            {"inst_id": "ETH-USDT-SWAP", "order_type": "market", "fill_px": 2000.0, "filled_sz": 1.0,
             "fee_usdt": -1.2, "slippage_bps": 2.0, "state": "filled"},
            {"inst_id": "ETH-USDT-SWAP", "order_type": "market", "fill_px": 2000.0, "filled_sz": 1.0,
             "fee_usdt": -1.2, "slippage_bps": 4.0, "state": "filled"},
        ]
        model = calibrate_cost_model_from_records(orders, min_samples_per_symbol=5)
        self.assertEqual(model.source, "calibrated")
        eth = model.for_symbol("ETH-USDT-SWAP")
        self.assertEqual(eth.source, "calibrated")
        # abs(-1.2) / 2000 = 0.0006 (6 bps)
        self.assertAlmostEqual(eth.taker_fee, 0.0006, places=6)
        self.assertEqual(eth.favorable_fill_count, 2)
        self.assertAlmostEqual(eth.raw_median_slippage_bps, 0.5, places=2)
        # Because favorable fills are kept as 0.0 instead of dropped, p65 is modest (1.4 bps), not biased high
        self.assertLess(eth.slippage, 0.00025)

    def test_watermark_incremental_ingest_fetches_only_tail_delta(self):
        from pathlib import Path
        import tempfile
        import time
        from astra_backend.sandbox.data_warehouse import MarketReplayWarehouse
        from scripts.backtest.ingest_history import ingest_universe_history

        with tempfile.TemporaryDirectory() as td:
            wh = MarketReplayWarehouse(Path(td) / "wh.db")
            now_ms = int(time.time() * 1000)
            recent_ts = now_ms - 5 * 60_000
            # Seed warehouse with recent watermark 5 minutes ago
            wh.ingest_candles("okx", "BTC-USDT-SWAP", "1m", [[recent_ts, 50000, 50100, 49900, 50050, 10]])
            pages_called = {"count": 0}

            def fake_okx(path, params):
                pages_called["count"] += 1
                # Return a bar slightly older than recent_ts - 2m so pagination immediately stops on page 1
                return [
                    [str(now_ms - 60_000), "50050", "50120", "50010", "50100", "5", "0", "0", "1"],
                    [str(recent_ts - 3 * 60_000), "49900", "50000", "49800", "49950", "5", "0", "0", "1"],
                ]

            ingest_universe_history(
                wh,
                symbols=["BTC-USDT-SWAP"],
                bars=("1m",),
                days=7,
                include_funding=False,
                include_mark=False,
                include_oi=False,
                venue="okx",
                incremental=True,
                request_fn=fake_okx,
            )
            self.assertEqual(pages_called["count"], 1)
            self.assertEqual(wh.latest_candle_ts("okx", "BTC-USDT-SWAP", "1m"), now_ms - 60_000)

    def test_sandbox_applies_per_symbol_cost_model(self):
        cost_model = ExecutionCostModel(
            default_profile=ExecutionCostProfile(maker_fee=0.0002, taker_fee=0.0005, slippage=0.0002, stop_slippage=0.0003),
            per_symbol={
                "SOL": ExecutionCostProfile(
                    maker_fee=0.0001, taker_fee=0.0010, slippage=0.0005, stop_slippage=0.0012,
                    sample_count=10, source="calibrated",
                ),
            },
            source="calibrated",
            total_samples=10,
        )
        adapter = SandboxExchangeAdapter(initial_balance=10000.0, cost_model=cost_model)
        adapter.step({"SOL-USDT-SWAP": {"ts_ms": 1_000_000, "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 10.0}})
        adapter.place_order(
            symbol="SOL-USDT-SWAP", side="buy", contracts=1.0, order_type="market", pos_side="long",
            attached_sl_px=95.0, attached_tp_px=110.0, entry_regime="BULL_TREND",
        )
        # Entry slippage 5 bps -> fill 100.05; entry taker fee 10 bps -> 0.10005
        pos = adapter.positions()[0]
        self.assertAlmostEqual(pos["entry_price"], 100.05, places=4)
        self.assertAlmostEqual(pos["entry_fee"], 100.05 * 0.0010, places=5)
        self.assertEqual(pos["entry_regime"], "BULL_TREND")
        # Trigger SL -> stop slippage 12 bps -> fill 95 * (1 - 0.0012) = 94.886
        adapter.step({"SOL-USDT-SWAP": {"ts_ms": 1_900_000, "open": 99.0, "high": 99.5, "low": 94.0, "close": 96.0, "volume": 10.0}})
        closed = [t for t in adapter._trades if "net_pnl" in t]
        self.assertEqual(len(closed), 1)
        self.assertAlmostEqual(closed[0]["exit_price"], 95.0 * (1.0 - 0.0012), places=5)
        self.assertEqual(closed[0]["entry_regime"], "BULL_TREND")


class Intrabar1mDisambiguationTest(unittest.TestCase):
    def _run_conflict_case(self, sub_bars_1m):
        t0 = 1_700_000_000_000
        t1 = t0 + 15 * 60_000
        candles_15m = {
            "BTC-USDT-SWAP": [
                [t0, 100.0, 100.5, 99.5, 100.0, 10.0],
                # Bar t1 spans BOTH SL=95 and TP=106
                [t1, 100.0, 108.0, 93.0, 101.0, 20.0],
            ],
        }
        entered = {"done": False}

        def step_fn(adapter, ts):
            if ts == t0 and not entered["done"]:
                entered["done"] = True
                return [{
                    "symbol": "BTC-USDT-SWAP",
                    "action": "BUY_LONG",
                    "contracts": 1.0,
                    "order_type": "market",
                    "pos_side": "long",
                    "stop_loss_price": 95.0,
                    "take_profit_price": 106.0,
                    "entry_regime": "BULL_TREND",
                }]
            return []

        engine = PointInTimeReplayEngine(initial_balance=10_000.0)
        return engine.run_replay(candles_15m, step_fn, bar="15m", sub_bars_1m=sub_bars_1m)

    def test_without_1m_sub_bars_fails_closed_to_stop_loss(self):
        res = self._run_conflict_case(sub_bars_1m=None)
        self.assertEqual(res.intrabar_conflicts, 1)
        self.assertEqual(res.intrabar_1m_resolved, 0)
        self.assertEqual(res.trades[0]["exit_reason"], "STOP_LOSS")

    def test_with_1m_sub_bars_tp_first_resolves_to_take_profit(self):
        t1 = 1_700_000_000_000 + 15 * 60_000
        sub_bars = {
            "BTC-USDT-SWAP": [
                [t1 + 0 * 60_000, 100.0, 102.0, 99.0, 101.5, 1.0],
                [t1 + 1 * 60_000, 101.5, 107.0, 101.0, 106.5, 1.0],  # Hits TP=106 first!
                [t1 + 2 * 60_000, 106.5, 106.5, 93.0, 94.0, 1.0],    # Drops to SL later
            ],
        }
        res = self._run_conflict_case(sub_bars_1m=sub_bars)
        self.assertEqual(res.intrabar_conflicts, 1)
        self.assertEqual(res.intrabar_1m_resolved, 1)
        self.assertEqual(res.trades[0]["exit_reason"], "TAKE_PROFIT")

    def test_with_1m_sub_bars_sl_first_resolves_to_stop_loss(self):
        t1 = 1_700_000_000_000 + 15 * 60_000
        sub_bars = {
            "BTC-USDT-SWAP": [
                [t1 + 0 * 60_000, 100.0, 100.5, 94.0, 94.5, 1.0],    # Hits SL=95 first!
                [t1 + 1 * 60_000, 94.5, 108.0, 94.0, 107.0, 1.0],
            ],
        }
        res = self._run_conflict_case(sub_bars_1m=sub_bars)
        self.assertEqual(res.intrabar_conflicts, 1)
        self.assertEqual(res.intrabar_1m_resolved, 1)
        self.assertEqual(res.trades[0]["exit_reason"], "STOP_LOSS")

    def test_same_1m_bar_still_conflicts_fails_closed_to_stop_loss(self):
        t1 = 1_700_000_000_000 + 15 * 60_000
        sub_bars = {
            "BTC-USDT-SWAP": [
                [t1 + 0 * 60_000, 100.0, 108.0, 93.0, 101.0, 1.0],   # Both inside same 1m bar -> SL wins
            ],
        }
        res = self._run_conflict_case(sub_bars_1m=sub_bars)
        self.assertEqual(res.intrabar_conflicts, 1)
        self.assertEqual(res.intrabar_1m_resolved, 1)
        self.assertEqual(res.trades[0]["exit_reason"], "STOP_LOSS")


if __name__ == "__main__":
    unittest.main()
