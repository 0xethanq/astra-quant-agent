"""Tests for astra_backend.trace_store unified attribution spine."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from astra_backend.trace_store import TraceStore, default_trace_db_path, get_trace_store


class TraceStorePathResolutionTests(unittest.TestCase):
    def test_sandbox_sets_astra_trace_db(self):
        path = default_trace_db_path()
        self.assertTrue(os.environ.get("ASTRA_TRACE_DB"))
        self.assertEqual(path, Path(os.environ["ASTRA_TRACE_DB"]))

    def test_fallback_to_astra_data_dir_when_explicit_unset(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"ASTRA_TRACE_DB": "", "ASTRA_DATA_DIR": td}):
                self.assertEqual(default_trace_db_path(), Path(td) / "astra_trace.db")


class TraceStoreLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "trace.db"
        self.store = TraceStore(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_wal_mode_and_tables_initialized(self):
        conn = sqlite3.connect(str(self.db_path))
        try:
            mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
        finally:
            conn.close()
        self.assertEqual(str(mode).lower(), "wal")
        self.assertTrue(
            {"decision_cycles", "decision_items", "order_intents", "position_lifecycle"}.issubset(tables)
        )

    def test_end_to_end_cycle_to_position_attribution(self):
        snapshot = {"regime": "TREND_EXPANSION", "instruments": [{"instId": "BTC-USDT-SWAP", "price": 90000.0}]}
        plan = {"selected": [{"instId": "BTC-USDT-SWAP", "action": "BUY_LONG"}]}
        cycle_id = self.store.record_cycle(
            account_key="okx_live_main",
            venue="okx",
            environment="live",
            strategy_version_id="ver_v2_001",
            strategy_schema="llm_portfolio_v2",
            trigger_type="scheduled",
            as_of_ms=1_700_000_000_000,
            snapshot=snapshot,
            plan=plan,
            macro_assessment="RISK_ON",
            tokens_in=1200,
            tokens_out=300,
        )
        got_cycle = self.store.get_cycle(cycle_id, include_snapshot=True)
        self.assertIsNotNone(got_cycle)
        self.assertEqual(got_cycle["snapshot"], snapshot)
        self.assertEqual(got_cycle["plan"], plan)
        self.assertEqual(len(self.store.list_cycles(venue="okx", environment="live")), 1)

        intent_ids = self.store.upsert_decision_items(
            cycle_id,
            [
                {
                    "item_kind": "entry",
                    "inst_id": "BTC-USDT-SWAP",
                    "action": "BUY_LONG",
                    "rank": 1,
                    "setup_type": "trend_pullback",
                    "regime_label": "TREND_EXPANSION",
                    "confidence": 82.0,
                    "calibrated_confidence": 79.5,
                    "planned_entry_px": 89900.0,
                    "planned_sl_px": 88500.0,
                    "planned_tp_px": 93500.0,
                    "thesis_card": {"setup_type": "trend_pullback", "thesis": "4H EMA21 support"},
                    "status": "selected",
                }
            ],
        )
        intent_id = intent_ids[0]
        self.store.update_decision_item_status(
            intent_id, "submitted", reject_stage=None, reject_code=None
        )

        cl_id = self.store.upsert_order_intent(
            client_order_id="aq_btc_001",
            intent_id=intent_id,
            cycle_id=cycle_id,
            account_key="okx_live_main",
            venue="okx",
            environment="live",
            inst_id="BTC-USDT-SWAP",
            side="buy",
            pos_side="long",
            order_type="limit",
            planned_px=89900.0,
            requested_sz=1.0,
            state="submitting",
        )
        self.assertEqual(len(self.store.list_ambiguous_or_live_intents(venue="okx")), 1)
        self.store.update_order_intent_state(
            cl_id,
            state="filled",
            fill_px=89880.0,
            filled_sz=1.0,
            protection_state="protected",
            protection_algo_ids={"sl": "algo_1", "tp": "algo_2"},
        )
        self.assertEqual(self.store.list_ambiguous_or_live_intents(venue="okx"), [])

        pos_uid = self.store.open_or_resolve_position(
            account_key="okx_live_main",
            venue="okx",
            environment="live",
            inst_id="BTC-USDT-SWAP",
            pos_side="long",
            open_ts_ms=1_700_000_001_000,
            open_px=89880.0,
            initial_sz=1.0,
            open_cycle_id=cycle_id,
            open_intent_id=intent_id,
            open_client_order_id=cl_id,
            strategy_version_id="ver_v2_001",
            exit_policy="chandelier",
            thesis_card={"setup_type": "trend_pullback"},
        )
        # Idempotent resolution while still open returns the exact same position_uid
        same_uid = self.store.open_or_resolve_position(
            account_key="okx_live_main",
            venue="okx",
            environment="live",
            inst_id="BTC-USDT-SWAP",
            pos_side="long",
            open_ts_ms=1_700_000_005_000,
            open_px=89880.0,
            initial_sz=1.0,
            hwm=91200.0,
        )
        self.assertEqual(same_uid, pos_uid)

        by_cycle = self.store.trace_by_cycle(cycle_id)
        self.assertEqual(len(by_cycle["items"]), 1)
        self.assertEqual(by_cycle["orders"][0]["protection_algo_ids"], {"sl": "algo_1", "tp": "algo_2"})
        self.assertEqual(by_cycle["positions"][0]["position_uid"], pos_uid)

        self.store.close_position_lifecycle(
            pos_uid,
            close_cause="chandelier_trail",
            close_px=92100.0,
            net_pnl=218.5,
            mfe_r=2.1,
        )
        self.assertIsNone(
            self.store.get_open_position(
                account_key="okx_live_main",
                venue="okx",
                environment="live",
                inst_id="BTC-USDT-SWAP",
                pos_side="long",
            )
        )
        closed = self.store.query_closed_positions(strategy_version_id="ver_v2_001")
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["close_cause"], "chandelier_trail")

        full_pos = self.store.trace_by_position(pos_uid)
        self.assertEqual(full_pos["open_item"]["intent_id"], intent_id)
        self.assertEqual(full_pos["open_cycle"]["cycle_id"], cycle_id)
        self.assertEqual(full_pos["orders"][0]["client_order_id"], cl_id)

        # Next trade in same instrument gets a fresh position_uid after close
        next_uid = self.store.open_or_resolve_position(
            account_key="okx_live_main",
            venue="okx",
            environment="live",
            inst_id="BTC-USDT-SWAP",
            pos_side="long",
            open_ts_ms=1_700_010_000_000,
            open_px=91000.0,
            initial_sz=1.0,
        )
        self.assertNotEqual(next_uid, pos_uid)
        self.assertEqual(get_trace_store(self.db_path).db_path, self.db_path)

    def test_trace_subpackage_repositories_are_importable(self):
        from astra_backend.trace import decision_repo, order_intent_repo, query_repo, schema

        self.assertIn("decision_cycles", schema.DDL)
        self.assertTrue(callable(decision_repo.record_cycle))
        self.assertTrue(callable(order_intent_repo.upsert_order_intent))
        self.assertTrue(callable(query_repo.trace_by_cycle))


if __name__ == "__main__":
    unittest.main()
