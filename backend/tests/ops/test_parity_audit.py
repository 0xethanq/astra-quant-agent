"""Tests for v9.4 E3: Live-vs-Replay Parity Audit, scheduler wiring, and Prometheus exposition."""
from __future__ import annotations

from pathlib import Path
import tempfile
import time
import unittest

from astra_backend import metrics as prom_metrics
from astra_backend.parity_audit import load_latest_parity_audit, run_parity_audit
from astra_backend.trace_store import TraceStore
from astra_gateway import scheduler


class ParityAuditTest(unittest.TestCase):
    def _make_store(self, tmpdir: Path) -> TraceStore:
        return TraceStore(db_path=tmpdir / "trace.db")

    def test_parity_audit_matches_clean_v2_cycle_and_computes_slippage_drift(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            store = self._make_store(tmp)
            now_ms = int(time.time() * 1000)

            snapshot = {
                "usdt_available": 10_000.0,
                "packages": [{
                    "instId": "BTC-USDT-SWAP",
                    "name": "BTC",
                    "price": 50_000.0,
                    "atr_1h": 500.0,
                    "macro_4h": "4H_MACRO_BULL",
                }],
                "active_positions": [],
            }
            plan = {
                "schema_version": "llm_portfolio_v2",
                "positions_management": [],
                "pending_orders_management": [],
                "new_entries": [{
                    "instId": "BTC-USDT-SWAP",
                    "action": "BUY_LONG",
                    "entry_price": 50_000.0,
                    "stop_loss_price": 49_000.0,
                    "take_profit_price": 52_500.0,
                    "confidence": 82,
                    "leverage": 3,
                }],
            }
            cid = store.record_cycle(
                account_key="okx:demo:acct1",
                venue="okx",
                environment="demo",
                strategy_version_id="v2_test",
                strategy_schema="llm_portfolio_v2",
                trigger_type="scheduled",
                as_of_ms=now_ms - 60_000,
                snapshot=snapshot,
                plan=plan,
                created_ms=now_ms - 60_000,
            )
            store.upsert_decision_items(cid, [{
                "item_kind": "entry",
                "inst_id": "BTC-USDT-SWAP",
                "action": "BUY_LONG",
                "planned_entry_px": 50_000.0,
                "planned_sl_px": 49_000.0,
                "planned_tp_px": 52_500.0,
                "status": "executed",
            }])
            store.upsert_order_intent(
                client_order_id="cl_parity_1",
                intent_id="int_1",
                cycle_id=cid,
                account_key="okx:demo:acct1",
                venue="okx",
                environment="demo",
                inst_id="BTC-USDT-SWAP",
                side="buy",
                order_type="market",
                planned_px=50_000.0,
                fill_px=50_015.0,
                slippage_bps=3.0,
                filled_sz=0.1,
                state="filled",
                protection_state="verified",
            )

            out_file = tmp / "parity_audit_latest.json"
            report = run_parity_audit(store, lookback_hours=24, now_ms=now_ms, output_path=out_file)
            self.assertEqual(report["checked_cycles"], 1)
            self.assertEqual(report["intent_total"], 1)
            self.assertEqual(report["intent_matches"], 1)
            self.assertEqual(report["intent_match_rate_pct"], 100.0)
            self.assertEqual(report["geometry_drift_bps_median"], 0.0)
            self.assertEqual(report["drift_alerts_count"], 0)
            self.assertEqual(load_latest_parity_audit(out_file)["checked_cycles"], 1)

            # Verify Prometheus metrics exposition
            snap = prom_metrics.build_snapshot(
                data_dir=tmp,
                venue_health={},
                model_stats={},
                risk_limits={},
                market_data_health={},
                parity_audit=report,
                now=now_ms / 1000.0 + 10.0,
            )
            text = prom_metrics.render_prometheus(snap)
            self.assertIn("astra_parity_intent_match_rate 100", text)
            self.assertIn("astra_parity_checked_cycles 1", text)
            self.assertIn("astra_parity_drift_alerts_count 0", text)

    def test_parity_audit_flags_intent_mismatch_and_drift_alert(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            store = self._make_store(tmp)
            now_ms = int(time.time() * 1000)

            for i in range(3):
                cid = store.record_cycle(
                    account_key="okx:live:acct1",
                    venue="okx",
                    environment="live",
                    strategy_schema="legacy",
                    trigger_type="scheduled",
                    as_of_ms=now_ms - (i + 1) * 60_000,
                    snapshot={"packages": [{"instId": "ETH-USDT-SWAP", "price": 3000.0}]},
                    plan={"decisions": {"ETH-USDT-SWAP": {
                        "action": "BUY_LONG", "entry_price": 3000.0, "stop_loss_price": 2900.0, "take_profit_price": 3250.0,
                    }}},
                    created_ms=now_ms - (i + 1) * 60_000,
                )
                # Recorded opposite direction -> mismatch
                store.upsert_decision_items(cid, [{
                    "item_kind": "entry",
                    "inst_id": "ETH-USDT-SWAP",
                    "action": "SELL_SHORT",
                    "planned_entry_px": 3000.0,
                    "status": "executed",
                }])

            report = run_parity_audit(store, lookback_hours=24, now_ms=now_ms)
            self.assertEqual(report["checked_cycles"], 3)
            self.assertEqual(report["intent_matches"], 0)
            self.assertEqual(report["intent_match_rate_pct"], 0.0)
            self.assertGreaterEqual(report["drift_alerts_count"], 1)

    def test_scheduler_registers_parity_audit_job(self):
        names = {j.name: j for j in scheduler.JOBS}
        self.assertIn("parity_audit", names)
        self.assertEqual(names["parity_audit"].script, "audit_live_replay_parity.py")

    def test_parity_audit_aligns_with_canonical_snapshot_positions_and_position_mgmt(self):
        from astra_backend import job_runner, schedule_store
        from scripts.brain.snapshot_builder import build_canonical_market_snapshot

        self.assertIn("parity_audit", job_runner.ALLOWED_JOBS)
        self.assertIn("parity_audit_times", schedule_store.DEFAULT_SCHEDULE)

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            store = self._make_store(tmp)
            now_ms = int(time.time() * 1000)

            snap = build_canonical_market_snapshot(
                account_key="okx:live:acct1",
                venue="okx",
                environment="live",
                as_of_ms=now_ms - 60_000,
                packages=[{
                    "instId": "BTC-USDT-SWAP",
                    "name": "BTC",
                    "price": 50_000.0,
                    "atr_1h": 500.0,
                    "macro_4h": "4H_MACRO_BULL",
                    "data_quality": "valid",
                }],
                active_positions=[{
                    "instId": "BTC-USDT-SWAP",
                    "side": "long",
                    "posSide": "net",
                    "pos": 1.0,
                    "avgPx": 49_000.0,
                    "markPx": 50_000.0,
                }],
                usdt_available=10_000.0,
            )
            plan = {
                "schema_version": "llm_portfolio_v2",
                "positions_management": [{
                    "instId": "BTC-USDT-SWAP",
                    "action": "CLOSE_MARKET",
                    "confidence": 85,
                    "reason": "structure broken",
                }],
                "pending_orders_management": [],
                "new_entries": [],
            }
            cid = store.record_cycle(
                account_key="okx:live:acct1",
                venue="okx",
                environment="live",
                strategy_schema="llm_portfolio_v2",
                trigger_type="scheduled",
                as_of_ms=now_ms - 60_000,
                snapshot=snap,
                plan=plan,
                created_ms=now_ms - 60_000,
            )
            # Matches real dispatch.py item_kind="position_mgmt" + one gate-blocked entry
            store.upsert_decision_items(cid, [
                {
                    "item_kind": "position_mgmt",
                    "inst_id": "BTC-USDT-SWAP",
                    "action": "CLOSE_MARKET",
                    "status": "selected",
                },
                {
                    "item_kind": "entry",
                    "inst_id": "ETH-USDT-SWAP",
                    "action": "BUY_LONG",
                    "status": "blocked",
                    "reject_code": "gate_blocked",
                },
            ])

            report = run_parity_audit(store, lookback_hours=24, now_ms=now_ms)
            self.assertEqual(report["checked_cycles"], 1)
            self.assertEqual(report["intent_total"], 1)
            self.assertEqual(report["intent_matches"], 1)
            self.assertEqual(report["intent_match_rate_pct"], 100.0)
            self.assertEqual(report["recorded_blocked_count"], 1)

    def test_parity_cli_publishes_gateway_alert_only_when_drift_detected(self):
        from unittest.mock import patch
        from scripts import audit_live_replay_parity as cli

        with patch("astra_gateway.publisher.publish") as mock_pub:
            self.assertFalse(cli._notify_drift_if_needed({"drift_alerts": []}))
            mock_pub.assert_not_called()

            self.assertTrue(cli._notify_drift_if_needed({
                "checked_cycles": 5,
                "lookback_hours": 24,
                "intent_match_rate_pct": 80.0,
                "geometry_drift_bps_median": 20.0,
                "slippage_drift_bps_median": 3.0,
                "drift_alerts": ["Intent match rate dropped to 80.0%"],
            }))
            mock_pub.assert_called_once()
            self.assertEqual(mock_pub.call_args.args[0], "parity.drift_alert")


if __name__ == "__main__":
    unittest.main()
