"""Regression tests for the 15-item multi-venue ledger & lifecycle deep-audit fixes."""
from __future__ import annotations

import datetime
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

BJ_TZ = datetime.timezone(datetime.timedelta(hours=8))


def _dummy_env(mode: str = "demo"):
    return SimpleNamespace(mode=mode, simulated=(mode == "demo"), configured=True, identity=f"test:{mode}")


class TestGateAndBinanceRestFixes(unittest.TestCase):
    def test_gate_positions_history_uses_first_open_time_and_leverage(self):
        from scripts.venues import gate_rest

        fake_adapter = MagicMock()
        fake_adapter.fetch_position_close.return_value = [
            {
                "contract": "ETH_USDT",
                "side": "short",
                "time": 1796752991,
                "first_open_time": 1796720569,
                "pnl": "2.4735",
                "pnl_pnl": "2.573",
                "pnl_fee": "-0.1102",
                "pnl_fund": "0.0107",
                "long_price": "1424.51",
                "short_price": "1447.90",
                "max_size": "-11",
                "accum_size": "11",
                "leverage": "2",
                "text": "ao-2130346784755548160",
            }
        ]
        with patch.object(gate_rest, "_adapter_for", return_value=fake_adapter):
            rows = gate_rest.positions_history(env=_dummy_env())
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["cTime"], str(1796720569 * 1000))
        self.assertEqual(r["uTime"], str(1796752991 * 1000))
        self.assertEqual(r["lever"], "2")
        self.assertEqual(r["fee"], "-0.1102")
        self.assertEqual(r["fundingFee"], "0.0107")
        self.assertEqual(r["text"], "ao-2130346784755548160")

    def test_gate_orders_history_respects_after_cursor_via_offset(self):
        from scripts.venues import gate_rest

        page0 = [
            {"id": "2", "contract": "ETH_USDT", "size": 5, "is_reduce_only": True, "status": "finished", "finish_time": 2000},
            {"id": "1", "contract": "ETH_USDT", "size": 5, "is_reduce_only": True, "status": "finished", "finish_time": 1500},
        ]
        page1 = [
            {"id": "0", "contract": "ETH_USDT", "size": 5, "is_reduce_only": True, "status": "finished", "finish_time": 1000},
        ]
        fake_adapter = MagicMock()
        fake_adapter.fetch_orders_history.side_effect = lambda **kw: page0 if kw.get("offset", 0) == 0 else page1
        with patch.object(gate_rest, "_adapter_for", return_value=fake_adapter):
            rows = gate_rest.orders_history(limit=2, after="1500000", env=_dummy_env())
        self.assertEqual([r["ordId"] for r in rows], ["0"])

    def test_binance_normalize_order_marks_close_position_and_hedge_as_reduce_only(self):
        from scripts.venues import binance_rest

        cp_row = binance_rest._normalize_order_row({
            "symbol": "SOLUSDT", "orderId": 1, "side": "BUY", "positionSide": "BOTH",
            "reduceOnly": False, "closePosition": True, "status": "FILLED",
            "origQty": "5", "executedQty": "5", "updateTime": 1000,
        })
        self.assertEqual(cp_row["reduceOnly"], "true")

        hedge_close = binance_rest._normalize_order_row({
            "symbol": "SOLUSDT", "orderId": 2, "side": "BUY", "positionSide": "SHORT",
            "reduceOnly": False, "closePosition": False, "status": "FILLED",
            "origQty": "5", "executedQty": "5", "updateTime": 1000,
        })
        self.assertEqual(hedge_close["reduceOnly"], "true")

        hedge_open = binance_rest._normalize_order_row({
            "symbol": "SOLUSDT", "orderId": 3, "side": "SELL", "positionSide": "SHORT",
            "reduceOnly": False, "closePosition": False, "status": "FILLED",
            "origQty": "5", "executedQty": "5", "updateTime": 1000,
        })
        self.assertEqual(hedge_open["reduceOnly"], "false")

    def test_binance_positions_history_fifo_open_time_fees_leverage_and_simultaneous_merge(self):
        from scripts.venues import binance_rest

        # Reproduces exact live SOLUSDT scenario: 14.06 opened at 19:30, 4.92 TP1 at 00:52, 3 SL fills at 01:34:15.061
        trades = [
            {"id": 1, "orderId": 4258388721, "symbol": "SOLUSDT", "side": "SELL", "positionSide": "BOTH",
             "qty": "14.06", "price": "60.42", "realizedPnl": "0", "commission": "0.170", "time": 1796729402785},
            {"id": 2, "orderId": 4258635367, "symbol": "SOLUSDT", "side": "BUY", "positionSide": "BOTH",
             "qty": "4.92", "price": "59.05", "realizedPnl": "6.7404", "commission": "0.1162", "time": 1796748745069},
            {"id": 3, "orderId": 4258656997, "symbol": "SOLUSDT", "side": "BUY", "positionSide": "BOTH",
             "qty": "4.92", "price": "59.67", "realizedPnl": "3.69", "commission": "0.1174", "time": 1796751255061},
            {"id": 4, "orderId": 4258656998, "symbol": "SOLUSDT", "side": "BUY", "positionSide": "BOTH",
             "qty": "3.19", "price": "59.67", "realizedPnl": "2.3925", "commission": "0.0761", "time": 1796751255061},
            {"id": 5, "orderId": 4258656999, "symbol": "SOLUSDT", "side": "BUY", "positionSide": "BOTH",
             "qty": "1.03", "price": "59.67", "realizedPnl": "0.7725", "commission": "0.0246", "time": 1796751255061},
        ]
        fake_adapter = MagicMock()
        fake_adapter.fetch_user_trades.return_value = trades
        fake_adapter.fetch_income.return_value = []
        fake_adapter.signed_request.return_value = [{"symbol": "SOLUSDT", "leverage": "2", "positionAmt": "0"}]

        with patch.object(binance_rest, "_adapter_for", return_value=fake_adapter):
            rows = binance_rest.positions_history(inst_id="SOLUSDT", env=_dummy_env())

        # 3 simultaneous SL fills must collapse into 1 row -> total 2 rows (final SL + TP1 scale-out)
        self.assertEqual(len(rows), 2)
        final_sl, tp1 = rows[0], rows[1]
        self.assertEqual(final_sl["cTime"], "1796729402785")
        self.assertEqual(final_sl["uTime"], "1796751255061")
        self.assertEqual(final_sl["lever"], "2")
        self.assertFalse(final_sl["isPartialClose"])
        self.assertEqual(final_sl["_raw"]["orderIds"], ["4258656997", "4258656998", "4258656999"])
        self.assertAlmostEqual(float(final_sl["closeTotalPos"]), 9.14, places=2)
        self.assertGreater(float(final_sl["openFee"]), 0.05)

        self.assertEqual(tp1["cTime"], "1796729402785")
        self.assertTrue(tp1["isPartialClose"])
        self.assertAlmostEqual(float(tp1["closeTotalPos"]), 4.92, places=2)


class TestHistoryBuildersAndEvidenceJoin(unittest.TestCase):
    def test_gate_history_recognizes_ao_and_t_o_prefixes_and_honest_fees(self):
        from scripts.ledger.gate_history import build_gate_trade

        row = build_gate_trade(
            h={
                "posId": "G1", "instId": "ETH_USDT", "direction": "short",
                "cTime": str(1796720569 * 1000), "uTime": str(1796752991 * 1000),
                "openAvgPx": "1447.9", "closeAvgPx": "1424.51", "lever": "2",
                "_raw": {"pnl": "2.47", "pnl_pnl": "2.57", "pnl_fee": "-0.11", "pnl_fund": "0.01",
                         "max_size": "-11", "leverage": "2", "text": "ao-2130346784755548160"},
            },
            reset_time="2026-01-01 00:00:00",
            allowed={"ETH_USDT"},
            close_orders=[],
            env=_dummy_env(),
            tz_bj=BJ_TZ,
            id_suffix="_1796720569",
            datetime=datetime,
            get_ct_val=lambda _: 0.01,
        )
        self.assertEqual(row["duration"], "9时0分")
        self.assertIsNone(row["open_fee"])
        self.assertIsNone(row["close_fee"])
        self.assertFalse(row["fee_split_verified"])
        self.assertIn("移动止损保本", row["exit_reason"])

        xrp_row = build_gate_trade(
            h={
                "posId": "G2", "instId": "XRP_USDT", "direction": "short",
                "cTime": str(1796750119 * 1000), "uTime": str(1796750133 * 1000),
                "openAvgPx": "0.7949", "closeAvgPx": "0.7860", "lever": "3",
                "_raw": {"pnl": "2.81", "pnl_pnl": "3.01", "pnl_fee": "-0.19", "pnl_fund": "-0.01",
                         "max_size": "-34", "leverage": "3", "text": "t-O1796750126162"},
            },
            reset_time="2026-01-01 00:00:00",
            allowed={"XRP_USDT"},
            close_orders=[],
            env=_dummy_env(),
            tz_bj=BJ_TZ,
            id_suffix="_1796750119",
            datetime=datetime,
            get_ct_val=lambda _: 10.0,
        )
        self.assertEqual(xrp_row["duration"], "14秒")
        self.assertIn("AI 主动止盈", xrp_row["exit_reason"])

    def test_binance_history_classifies_astrasl_and_astratp_without_hardcoded_3x(self):
        from scripts.ledger.binance_history import build_binance_trade

        close_orders = [
            {"ordId": "4258656997", "instId": "SOLUSDT", "posSide": "short",
             "clOrdId": "astrasl48328486", "uTime": "1796751255061"},
            {"ordId": "4258635367", "instId": "SOLUSDT", "posSide": "short",
             "clOrdId": "astratp48315431", "uTime": "1796748745069"},
        ]
        sl_row = build_binance_trade(
            h={
                "posId": "SOLUSDT_4258656997_1796751255061", "instId": "SOLUSDT", "direction": "short",
                "cTime": "1796729402785", "uTime": "1796751255061",
                "openAvgPx": "60.42", "closeAvgPx": "59.67", "closeTotalPos": "9.14",
                "realizedPnl": "6.855", "fee": "-0.328", "openFee": "0.110", "closeFee": "0.218",
                "fundingFee": "0", "lever": "", "isPartialClose": False,
                "_raw": {"orderId": "4258656997", "orderIds": ["4258656997", "4258656998", "4258656999"],
                         "openFee": 0.110, "closeFee": 0.218, "isPartialClose": False},
            },
            reset_time="2026-01-01 00:00:00",
            allowed={"SOLUSDT"},
            close_orders=close_orders,
            env=_dummy_env(),
            tz_bj=BJ_TZ,
            id_suffix="_1796729402",
            datetime=datetime,
            get_ct_val=lambda _: 1.0,
        )
        self.assertEqual(sl_row["lever"], "")
        self.assertTrue(sl_row["fee_split_verified"])
        self.assertEqual(sl_row["open_fee"], -0.11)
        self.assertEqual(sl_row["close_fee"], -0.218)
        self.assertFalse(sl_row["is_scale_out_leg"])
        self.assertIn("移动止损保本", sl_row["exit_reason"])

        tp1_row = build_binance_trade(
            h={
                "posId": "SOLUSDT_4258635367_1796748745069", "instId": "SOLUSDT", "direction": "short",
                "cTime": "1796729402785", "uTime": "1796748745069",
                "openAvgPx": "60.42", "closeAvgPx": "59.05", "closeTotalPos": "4.92",
                "realizedPnl": "6.74", "fee": "-0.175", "openFee": "0.059", "closeFee": "0.116",
                "fundingFee": "0.08", "lever": "2", "isPartialClose": True,
                "_raw": {"orderId": "4258635367", "orderIds": ["4258635367"],
                         "openFee": 0.059, "closeFee": 0.116, "isPartialClose": True},
            },
            reset_time="2026-01-01 00:00:00",
            allowed={"SOLUSDT"},
            close_orders=close_orders,
            env=_dummy_env(),
            tz_bj=BJ_TZ,
            id_suffix="_1796729402",
            datetime=datetime,
            get_ct_val=lambda _: 1.0,
        )
        self.assertTrue(tp1_row["is_scale_out_leg"])
        self.assertEqual(tp1_row["exit_reason"], "🎯 首批分批止盈")

    def test_evidence_join_shares_entry_metadata_with_scale_out_without_polluting_final_sl(self):
        from scripts.ledger.evidence_join import enrich_closed_rows_with_evidence

        trades = [
            {
                "id": "final", "inst": "SOL", "side": "空", "venue": "binance", "status": "closed",
                "open_time": "2026-12-08 19:30:02", "close_time": "2026-12-09 01:34:15",
                "lever": "", "margin": 552.24, "net_pnl": 6.53, "pnl": 6.53,
                "exit_reason": "🛡️ 移动止损保本出场", "is_scale_out_leg": False,
            },
            {
                "id": "tp1", "inst": "SOL", "side": "空", "venue": "binance", "status": "closed",
                "open_time": "2026-12-08 19:30:02", "close_time": "2026-12-09 00:52:25",
                "lever": "2x", "margin": 148.63, "net_pnl": 6.64, "pnl": 6.64,
                "exit_reason": "🎯 首批分批止盈", "is_scale_out_leg": True,
            },
        ]
        evidence = [
            {
                "inst": "SOL", "inst_id": "SOLUSDT", "side": "short", "venue": "binance",
                "open_time": "2026-12-08 19:30:05", "closed_at": "2026-12-09 01:35:00",
                "exit_cause": "exchange_closed", "scale_out_phase": 1, "leverage": 2.0,
                "position_uid": "pos_abc", "open_cycle_id": "cyc_123",
                "entry_snapshot": {"rsi_1h": 42.1},
            }
        ]
        rows, stats = enrich_closed_rows_with_evidence(trades=trades, evidence=evidence)
        self.assertEqual(stats["matched"], 2)
        final_row, tp1_row = rows[0], rows[1]
        self.assertEqual(final_row["position_uid"], "pos_abc")
        self.assertEqual(final_row["lever"], "2x")
        self.assertAlmostEqual(final_row["margin"], 276.12, places=2)
        self.assertFalse(final_row["is_scale_out_leg"])

        self.assertEqual(tp1_row["position_uid"], "pos_abc")
        self.assertEqual(tp1_row["open_cycle_id"], "cyc_123")
        self.assertEqual(tp1_row["entry_snapshot"], {"rsi_1h": 42.1})
        self.assertEqual(tp1_row["exit_cause"], "scale_out")
        self.assertTrue(tp1_row["is_scale_out_leg"])


class TestMergeSqliteLedgerViewAndGateFactors(unittest.TestCase):
    def test_merge_supersedes_broken_zero_min_and_split_rows_but_keeps_out_of_window(self):
        from scripts.ledger.merge import merge_lifecycle_trades

        old_trades = [
            {"id": "pos_hist_SOLUSDT_4258656997_1796751255061_SOL_1796751255", "venue": "binance",
             "inst": "SOL", "side": "空", "status": "closed",
             "open_time": "2026-12-09 01:34:15", "close_time": "2026-12-09 01:34:15",
             "entry_snapshot": {"preserved": True}},
            {"id": "pos_hist_SOLUSDT_4258656998_1796751255061_SOL_1796751255", "venue": "binance",
             "inst": "SOL", "side": "空", "status": "closed",
             "open_time": "2026-12-09 01:34:15", "close_time": "2026-12-09 01:34:15"},
            {"id": "pos_hist_OUT_OF_WINDOW_BTC_1700000000", "venue": "binance",
             "inst": "BTC", "side": "多", "status": "closed",
             "open_time": "2026-11-01 10:00:00", "close_time": "2026-11-01 12:00:00"},
        ]
        new_trades = [
            {"id": "pos_hist_SOLUSDT_4258656997_1796751255061_SOL_1796729402", "venue": "binance",
             "inst": "SOL", "side": "空", "status": "closed",
             "open_time": "2026-12-08 19:30:02", "close_time": "2026-12-09 01:34:15",
             "order_ids": ["4258656997", "4258656998"]},
        ]
        merged = merge_lifecycle_trades(old_trades=old_trades, trades_lifecycle=new_trades)
        self.assertIn("pos_hist_SOLUSDT_4258656997_1796751255061_SOL_1796729402", merged)
        self.assertNotIn("pos_hist_SOLUSDT_4258656997_1796751255061_SOL_1796751255", merged)
        self.assertNotIn("pos_hist_SOLUSDT_4258656998_1796751255061_SOL_1796751255", merged)
        self.assertIn("pos_hist_OUT_OF_WINDOW_BTC_1700000000", merged)
        self.assertEqual(
            merged["pos_hist_SOLUSDT_4258656997_1796751255061_SOL_1796729402"]["entry_snapshot"],
            {"preserved": True},
        )

    def test_db_manager_purges_zombie_holding_rows_and_stale_pos_hist(self):
        from scripts import db_manager

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test.db"
            ledger_path = Path(tmp) / "trading_ledger.json"
            ledger_path.write_text(json.dumps([
                {"id": "holding_gate_ETH_空", "inst": "ETH", "side": "空", "venue": "gate",
                 "status": "holding", "open_time": "2026-12-09 10:00:00", "pnl": 1.2, "environment": "demo"},
                {"id": "pos_hist_G_NEW_ETH_100", "inst": "ETH", "side": "空", "venue": "gate",
                 "status": "closed", "close_time": "2026-12-09 11:00:00", "pnl": 5.0, "environment": "demo"},
            ]), encoding="utf-8")

            with patch.object(db_manager, "DB_PATH", str(db_path)), \
                 patch.object(db_manager, "LEDGER_JSON_FILE", str(ledger_path)):
                db_manager.init_database()
                con = sqlite3.connect(str(db_path))
                try:
                    con.execute(
                        "INSERT INTO trades (bill_id, time, inst, action, direction, size, price, fee, gross_pnl, pnl, comment, venue, environment, account_id, source_bill_id) "
                        "VALUES ('holding_gate_ETH_空', '2026-12-08 10:00:00', 'ETH', 'holding', '空', 1, 100, 0, 0, 0, '', 'gate', 'demo', '', 'holding_gate_ETH_空')"
                    )
                    con.execute(
                        "INSERT INTO trades (bill_id, time, inst, action, direction, size, price, fee, gross_pnl, pnl, comment, venue, environment, account_id, source_bill_id) "
                        "VALUES ('pos_hist_G_OLD_BROKEN_ETH_100', '2026-12-09 11:00:00', 'ETH', 'closed', '空', 1, 100, 0, 5, 5, '', 'gate', 'demo', '', 'pos_hist_G_OLD_BROKEN_ETH_100')"
                    )
                    con.commit()
                finally:
                    con.close()

                db_manager.sync_json_to_sqlite(default_environment="demo")

                con = sqlite3.connect(str(db_path))
                rows = con.execute("SELECT action, source_bill_id FROM trades").fetchall()
                con.close()
                self.assertEqual(rows, [("closed", "pos_hist_G_NEW_ETH_100")])

    def test_ledger_view_matches_gate_and_binance_factor_snapshots(self):
        from astra_backend.dashboard_payload.ledger_view import _factor_snapshot_for

        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "factor_library_snapshot.json").write_text(json.dumps({
                "instruments": [
                    {"instId": "ETH_USDT", "name": "ETH", "trend_momentum": {"rsi_1h": 45.0}},
                    {"instId": "SOLUSDT", "name": "SOL", "trend_momentum": {"rsi_1h": 55.0}},
                ]
            }), encoding="utf-8")
            self.assertEqual(_factor_snapshot_for(tmp, "ETH_USDT")["trend_momentum"]["rsi_1h"], 45.0)
            self.assertEqual(_factor_snapshot_for(tmp, "SOLUSDT")["trend_momentum"]["rsi_1h"], 55.0)
            self.assertEqual(_factor_snapshot_for(tmp, "SOL")["trend_momentum"]["rsi_1h"], 55.0)

    def test_fetch_gate_taker_volume_normalizes_contract_stats(self):
        from scripts.factors import venue_derivatives as vd

        fake_stats = [
            {"time": 1796750000, "long_taker_size": 120000.0, "short_taker_size": 80000.0, "lsr_taker": 1.5},
            {"time": 1796750300, "long_taker_size": 150000.0, "short_taker_size": 50000.0, "lsr_taker": 3.0},
        ]
        with patch.object(vd._mds, "_gate_public_get", return_value=fake_stats):
            rows = vd.fetch_gate_taker_volume("ETH_USDT", "5m", 12)
        self.assertIsNotNone(rows)
        self.assertEqual(len(rows), 2)
        # Newest first: [ts_ms, sellVol, buyVol]
        self.assertEqual(rows[0], ["1796750300000", "50000.00", "150000.00"])
        self.assertEqual(rows[1], ["1796750000000", "80000.00", "120000.00"])

    def test_record_signal_snapshot_deduplicates_same_entry_ts(self):
        from scripts import ai_factor_trader as aft

        with tempfile.TemporaryDirectory() as tmp:
            jpath = Path(tmp) / "signal_journal.json"
            with patch.object(aft, "_signal_journal_file", return_value=str(jpath)):
                snap = {"instId": "BNB-USDT-SWAP", "side": "short", "entryTs": 1796800822.079, "entryPx": 450.4}
                aft.record_signal_snapshot(snap)
                aft.record_signal_snapshot(dict(snap, entryTime="2026-12-09 16:15:02"))
                aft.record_signal_snapshot(dict(snap, entryTime="2026-12-09 16:30:01"))
                rows = json.loads(jpath.read_text(encoding="utf-8"))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["entryTime"], "2026-12-09 16:30:01")


if __name__ == "__main__":
    unittest.main()
