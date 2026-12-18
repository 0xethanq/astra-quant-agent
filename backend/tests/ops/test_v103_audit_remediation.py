"""Regression tests for v1.0.3 live audit fixes across lock decoupling, editions, parity, Binance FIFO, and logging."""
from __future__ import annotations

import json
import logging
import os
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


class V103AuditRemediationTests(unittest.TestCase):
    def test_watchdog_runs_during_trader_cycle_lock_and_retries_transient_error(self):
        from astra_backend.file_locks import NonBlockingFileLock
        from scripts import protection_watchdog as pw

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wd_lock = root / ".wd.lock"
            tr_lock = root / ".trader.lock"
            ex_lock = root / ".exec.lock"
            st_file = root / "wd_state.json"

            # Simulate trader holding outer TRADER_LOCK_FILE (during LLM wait) while exec lock is free
            outer = NonBlockingFileLock(tr_lock, mode=0o644)
            self.assertTrue(outer.try_acquire())
            calls = []

            class _FakeRest:
                def __init__(self):
                    self.attempts = 0

                def positions(self, inst_type="SWAP"):
                    self.attempts += 1
                    calls.append(self.attempts)
                    if self.attempts == 1:
                        raise OSError("temporary network reset")
                    return []

                def pending_algo_orders(self, *a, **kw):
                    return []

            fake_rest = _FakeRest()
            try:
                with (
                    patch.object(pw, "WATCHDOG_LOCK_FILE", wd_lock),
                    patch.object(pw, "TRADER_LOCK_FILE", tr_lock),
                    patch.object(pw, "TRADER_EXEC_LOCK_FILE", ex_lock),
                    patch.object(pw, "WATCHDOG_STATE_FILE", st_file),
                    patch.object(pw.time, "sleep", lambda _s: None),
                    patch.object(
                        pw,
                        "run_protection_watchdog",
                        wraps=lambda: pw.run_protection_watchdog.__wrapped__(fake_rest)
                        if hasattr(pw.run_protection_watchdog, "__wrapped__")
                        else pw.run_protection_watchdog(okx_rest_mod=fake_rest, state_path=st_file, tracker_path=root / "tr.json"),
                    ) if False else patch("scripts.okx_rest.positions", fake_rest.positions),
                    patch("scripts.okx_rest.pending_algo_orders", fake_rest.pending_algo_orders),
                ):
                    rc = pw.main()
                    self.assertEqual(rc, 0)
                    self.assertEqual(calls, [1, 2])
                    self.assertTrue(st_file.exists())
            finally:
                outer.release()

            # When exec lock is held, watchdog skips gracefully without crashing
            exec_holder = NonBlockingFileLock(ex_lock, mode=0o644)
            self.assertTrue(exec_holder.try_acquire())
            try:
                with (
                    patch.object(pw, "WATCHDOG_LOCK_FILE", wd_lock),
                    patch.object(pw, "TRADER_EXEC_LOCK_FILE", ex_lock),
                    patch.object(pw, "WATCHDOG_STATE_FILE", st_file),
                    patch.object(pw.time, "sleep", lambda _s: None),
                    patch.object(pw, "run_protection_watchdog", side_effect=AssertionError("must not run while exec lock held")),
                ):
                    self.assertEqual(pw.main(), 0)
            finally:
                exec_holder.release()

    def test_self_improvement_filters_by_active_edition_and_populates_hold_minutes(self):
        from scripts import self_improvement_engine as sie

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = root / "trading_ledger.json"
            journal = root / "signal_journal.json"
            journal.write_text("[]", encoding="utf-8")
            ledger.write_text(
                json.dumps([
                    {
                        "id": "g1",
                        "venue": "gate",
                        "inst": "BTC",
                        "side": "空",
                        "status": "closed",
                        "open_time": "2026-12-18 01:00:00",
                        "close_time": "2026-12-18 02:30:00",
                        "duration_seconds": 5400,
                        "pnl": 12.5,
                        "gross_pnl": 14.0,
                        "fee": -1.5,
                    },
                    {
                        "id": "b1",
                        "venue": "binance",
                        "inst": "BTC",
                        "side": "空",
                        "status": "closed",
                        "open_time": "2026-12-18 03:00:00",
                        "close_time": "2026-12-18 03:45:00",
                        "pnl": -5.0,
                        "gross_pnl": -4.0,
                        "fee": -1.0,
                    },
                ]),
                encoding="utf-8",
            )
            with (
                patch.object(sie, "LEDGER_JSON_FILE", str(ledger)),
                patch.object(sie, "load_signal_journal", return_value={}),
                patch.object(sie, "TARGET_INSTRUMENTS", ["BTC"]),
                patch.dict(os.environ, {"ASTRA_EDITION": "gate"}),
            ):
                gate_rows = sie.load_closed_trades(start_time_override="2026-12-01 00:00:00")
            self.assertEqual(len(gate_rows), 1)
            self.assertEqual(gate_rows[0]["venue"], "gate")
            self.assertEqual(gate_rows[0]["hold_minutes"], 90.0)

            with (
                patch.object(sie, "LEDGER_JSON_FILE", str(ledger)),
                patch.object(sie, "load_signal_journal", return_value={}),
                patch.object(sie, "TARGET_INSTRUMENTS", ["BTC"]),
                patch.dict(os.environ, {"ASTRA_EDITION": "binance"}),
            ):
                bn_rows = sie.load_closed_trades(start_time_override="2026-12-01 00:00:00")
            self.assertEqual(len(bn_rows), 1)
            self.assertEqual(bn_rows[0]["venue"], "binance")
            self.assertEqual(bn_rows[0]["hold_minutes"], 45.0)

    def test_ingest_history_defaults_venue_to_active_edition(self):
        from scripts.backtest import ingest_history as ih

        with patch.dict(os.environ, {"ASTRA_EDITION": "gate"}):
            self.assertEqual(ih._default_ingest_venue(), "gate")
        with patch.dict(os.environ, {"ASTRA_EDITION": "binance"}):
            self.assertEqual(ih._default_ingest_venue(), "binance")
        with patch.dict(os.environ, {"ASTRA_EDITION": "okx"}):
            self.assertEqual(ih._default_ingest_venue(), "okx")

    def test_parity_audit_handles_normalized_v2_plan_with_decisions_and_position_management(self):
        from astra_backend.parity_audit import run_parity_audit
        from astra_backend.trace_store import TraceStore

        with tempfile.TemporaryDirectory() as tmp:
            store = TraceStore(db_path=Path(tmp) / "trace.db")
            now_ms = int(time.time() * 1000)
            snapshot = {
                "usdt_available": 4000.0,
                "packages": [
                    {
                        "instId": "BTC-USDT-SWAP",
                        "name": "BTC",
                        "price": 50000.0,
                        "atr_1h": 400.0,
                        "macro_4h": "4H_MACRO_BEAR",
                    },
                    {
                        "instId": "ETH-USDT-SWAP",
                        "name": "ETH",
                        "price": 3000.0,
                        "atr_1h": 30.0,
                        "macro_4h": "4H_MACRO_BEAR",
                    },
                ],
                "positions": [{"instId": "ETH-USDT-SWAP", "side": "short", "pos": 1.0}],
            }
            # Real TraceStore format produced by dispatch.py after validate_and_normalize_portfolio_plan_v2
            normalized_v2_plan = {
                "schema_version": "llm_portfolio_v2",
                "macro_assessment": "bearish",
                "regime_conflicts": [],
                "position_management": [
                    {
                        "instId": "ETH-USDT-SWAP",
                        "action": "UPDATE_SL",
                        "suggested_sl_price": 3020.0,
                        "confidence": 85,
                        "reason": "tighten",
                    }
                ],
                "decisions": {
                    "BTC-USDT-SWAP": {
                        "action": "SELL_SHORT",
                        "playbook": "trend_continuation",
                        "portfolio_rank": 1,
                        "risk_weight_r": 0.75,
                        "execution_style": "pullback_limit",
                        "entry_price": 50200.0,
                        "stop_loss_price": 50900.0,
                        "take_profit_price": 48800.0,
                        "confidence": 78,
                        "leverage": 3,
                    }
                },
            }
            cid = store.record_cycle(
                account_key="okx:live:main",
                venue="okx",
                environment="live",
                strategy_version_id="v2_prod",
                strategy_schema="llm_portfolio_v2",
                trigger_type="scheduled",
                as_of_ms=now_ms - 30_000,
                snapshot=snapshot,
                plan=normalized_v2_plan,
                created_ms=now_ms - 30_000,
            )
            store.upsert_decision_items(
                cid,
                [
                    {
                        "item_kind": "position_mgmt",
                        "inst_id": "ETH-USDT-SWAP",
                        "action": "UPDATE_SL",
                        "planned_sl_px": 3020.0,
                        "status": "selected",
                    },
                    {
                        "item_kind": "entry",
                        "inst_id": "BTC-USDT-SWAP",
                        "action": "SELL_SHORT",
                        "planned_entry_px": 50200.0,
                        "planned_sl_px": 50900.0,
                        "planned_tp_px": 48800.0,
                        "status": "selected",
                    },
                ],
            )
            report = run_parity_audit(store, lookback_hours=24, now_ms=now_ms)
            self.assertEqual(report["checked_cycles"], 1)
            self.assertEqual(report["intent_total"], 2)
            self.assertEqual(report["intent_matches"], 2)
            self.assertEqual(report["intent_match_rate_pct"], 100.0)
            self.assertEqual(report["drift_alerts_count"], 0)

    def test_binance_positions_history_merges_split_entry_multileg_close_and_breakeven_fill(self):
        from scripts.venues import binance_rest

        fake_env = types.SimpleNamespace(mode="live", identity="bn-main")
        fake_bn = Mock()
        fake_bn.fetch_income.side_effect = [
            [{"symbol": "SOLUSDT", "incomeType": "REALIZED_PNL", "income": "-10", "time": 500_000}],
            [],
        ]
        fake_bn.fetch_positions.return_value = []
        # Two opening fills 5s apart + two close fills 100ms apart consuming different lots + one breakeven close
        fake_bn.fetch_user_trades.return_value = [
            {"id": 1, "orderId": 101, "symbol": "SOLUSDT", "side": "SELL", "positionSide": "SHORT", "qty": "5", "price": "100", "realizedPnl": "0", "commission": "0.1", "time": 10_000},
            {"id": 2, "orderId": 102, "symbol": "SOLUSDT", "side": "SELL", "positionSide": "SHORT", "qty": "5", "price": "100", "realizedPnl": "0", "commission": "0.1", "time": 15_000},
            {"id": 3, "orderId": 201, "symbol": "SOLUSDT", "side": "BUY", "positionSide": "SHORT", "qty": "7", "price": "102", "realizedPnl": "-14", "commission": "0.2", "time": 200_000},
            {"id": 4, "orderId": 202, "symbol": "SOLUSDT", "side": "BUY", "positionSide": "SHORT", "qty": "3", "price": "102", "realizedPnl": "-6", "commission": "0.1", "time": 200_100},
            # Breakeven LONG trade (realizedPnl == 0 on close) should close the long lot, not open a phantom short lot
            {"id": 5, "orderId": 301, "symbol": "SOLUSDT", "side": "BUY", "positionSide": "LONG", "qty": "4", "price": "100", "realizedPnl": "0", "commission": "0.1", "time": 300_000},
            {"id": 6, "orderId": 302, "symbol": "SOLUSDT", "side": "SELL", "positionSide": "LONG", "qty": "4", "price": "100", "realizedPnl": "0", "commission": "0.1", "time": 400_000},
        ]
        with (
            patch.object(binance_rest, "_adapter_for", return_value=fake_bn),
            patch.object(binance_rest, "_resolve_env", return_value=fake_env),
        ):
            hist = binance_rest.positions_history(inst_id="SOLUSDT", env=fake_env)

        self.assertEqual(len(hist), 2)
        short_row = next(r for r in hist if r["direction"] == "short")
        long_row = next(r for r in hist if r["direction"] == "long")
        self.assertEqual(float(short_row["closeTotalPos"]), 10.0)
        self.assertEqual(float(short_row["realizedPnl"]), -20.0)
        self.assertEqual(sorted(short_row["_raw"]["orderIds"]), ["201", "202"])
        self.assertEqual(float(long_row["closeTotalPos"]), 4.0)
        self.assertEqual(float(long_row["realizedPnl"]), 0.0)

    def test_direction_stop_streak_cooldown_blocks_only_after_three_stops(self):
        from astra_backend.execution.cooldowns import add_stop_cooldown, is_direction_in_streak_cooldown

        with tempfile.TemporaryDirectory() as tmp:
            cd_file = Path(tmp) / "stop_cooldown.json"
            writes = []

            def _write(p, d):
                writes.append(d)
                Path(p).write_text(json.dumps(d), encoding="utf-8")

            add_stop_cooldown("BTC-USDT-SWAP", "short", cd_file, atomic_write_json=_write, environment="live")
            add_stop_cooldown("ETH-USDT-SWAP", "short", cd_file, atomic_write_json=_write, environment="live")
            blocked, cnt = is_direction_in_streak_cooldown("short", cd_file, environment="live")
            self.assertFalse(blocked)
            self.assertEqual(cnt, 2)

            add_stop_cooldown("SOL-USDT-SWAP", "short", cd_file, atomic_write_json=_write, environment="live")
            blocked_short, cnt_short = is_direction_in_streak_cooldown("short", cd_file, environment="live")
            self.assertTrue(blocked_short)
            self.assertEqual(cnt_short, 3)

            blocked_long, _ = is_direction_in_streak_cooldown("long", cd_file, environment="live")
            self.assertFalse(blocked_long)

            # After 4h cooldown passes, directional streak block clears
            future_now = time.time() + 4 * 3600 + 5
            blocked_later, _ = is_direction_in_streak_cooldown("short", cd_file, environment="live", now_s=future_now)
            self.assertFalse(blocked_later)

    def test_uvicorn_health_log_filter(self):
        from astra_backend.logging_filters import UvicornHealthAccessFilter

        flt = UvicornHealthAccessFilter()
        rec_200 = logging.LogRecord(
            "uvicorn.access", logging.INFO, "", 0,
            '%s - "%s %s HTTP/%s" %d', ("127.0.0.1:1234", "GET", "/api/v1/health", "1.1", 200), None,
        )
        rec_500 = logging.LogRecord(
            "uvicorn.access", logging.INFO, "", 0,
            '%s - "%s %s HTTP/%s" %d', ("127.0.0.1:1234", "GET", "/api/v1/health", "1.1", 500), None,
        )
        rec_other = logging.LogRecord(
            "uvicorn.access", logging.INFO, "", 0,
            '%s - "%s %s HTTP/%s" %d', ("127.0.0.1:1234", "GET", "/api/v1/dashboard", "1.1", 200), None,
        )
        self.assertFalse(flt.filter(rec_200))
        self.assertTrue(flt.filter(rec_500))
        self.assertTrue(flt.filter(rec_other))

    def test_merge_collapses_legacy_pos_hist_duplicates_with_same_order_id(self):
        from scripts.ledger.merge import merge_lifecycle_trades

        old_trades = [
            {
                "id": "pos_hist_BTCUSDT_28718342135_1796745879077_BTC_1796745879",
                "venue": "binance",
                "inst": "BTC",
                "side": "空",
                "status": "closed",
                "open_time": "2026-12-08 17:30:02",
                "close_time": "2026-12-09 00:04:39",
                "order_ids": ["28718342135"],
                "pnl": 32.45,
            },
            {
                "id": "pos_hist_BTCUSDT_28718342135_1796745879077_BTC_1796721489",
                "venue": "binance",
                "inst": "BTC",
                "side": "空",
                "status": "closed",
                "open_time": "2026-12-08 17:18:09",
                "close_time": "2026-12-09 00:04:39",
                "order_ids": ["28718342135"],
                "pnl": 32.35,
                "entry_snapshot": {"rsi_1h": 62.0},
            },
        ]
        merged = merge_lifecycle_trades(old_trades=old_trades, trades_lifecycle=[])
        self.assertEqual(len(merged), 1)
        self.assertIn("pos_hist_BTCUSDT_28718342135_1796745879077_BTC_1796721489", merged)


if __name__ == "__main__":
    unittest.main()
