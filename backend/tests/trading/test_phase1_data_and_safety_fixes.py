"""Targeted unit tests for Phase 1 P0 data, safety, and attribution fixes."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock


class ClosedBarsAndPackagesTests(unittest.TestCase):
    def test_strip_live_forming_bars_filters_unclosed_and_keeps_synthetic(self):
        from scripts.factors.closed_bars import strip_live_forming_bars

        raw = [
            ["1700003600000", "100", "200", "90", "195", "999", "0", "0", "0"],
            ["1700000000000", "100", "105", "99", "102", "10", "0", "0", "1"],
            ["1699996400000", "98", "101", "97", "100", "8", "0", "0", "1"],
        ]
        closed, stripped = strip_live_forming_bars(raw, interval_ms=3600_000)
        self.assertTrue(stripped)
        self.assertEqual(len(closed), 2)
        self.assertEqual(closed[-1][0], "1700000000000")

        # Synthetic 6-col zero-timestamp rows must not collapse to a single key
        synth = [[0, 100, 102, 99, 101, 5], [0, 99, 100, 98, 99.5, 4]]
        closed_s, stripped_s = strip_live_forming_bars(synth, interval_ms=900_000)
        self.assertFalse(stripped_s)
        self.assertEqual(len(closed_s), 2)

    def test_recompute_closed_fallback_metrics_uses_chronological_closed_bars(self):
        from scripts.brain.packages import _recompute_closed_fallback_metrics

        # 16 newest-first rows; index 0 is confirm=="0" spike that must be ignored
        base_ts = 1_700_000_000_000
        raw_1h = [
            [str(base_ts + 15 * 3600_000), "114", "99999", "113", "99999", "5000", "0", "0", "0"]
        ]
        for idx in range(14, -1, -1):
            px = 100 + idx
            raw_1h.append([
                str(base_ts + idx * 3600_000),
                str(px - 0.5), str(px + 1.0), str(px - 1.0), str(px), "10", "0", "0", "1",
            ])
        pkg = {"price": 115.0, "bidPx": 114.9, "askPx": 115.1, "recent_15m": [[1]*5]*12, "recent_4h": [[1]*5]*8}
        _recompute_closed_fallback_metrics(pkg, raw_1h=raw_1h)
        # Newest bar in recent_1h must be closed bar idx=14 (close=114.0), NOT spike 99999
        self.assertEqual(pkg["recent_1h"][0][3], 114.0)
        self.assertLess(pkg["atr_1h"], 5.0)
        self.assertEqual(pkg["structure_1h"], "1H_SWING_BULL")

    def test_four_state_regime_and_funding_available_flag(self):
        from scripts.brain.decisions import assemble_decision_cache, validate_and_filter_decision
        from scripts.brain.packages import build_package_from_cached_sources

        snapshot = {
            "composite_alpha_score": 71.0,
            "market_regime": "CHOP_MEAN_REVERSION",
            "macro_overlay": {"btc_4h_regime": "RANGE", "pool_bull_pct": 50.0, "macro_risk_tone": "BALANCED"},
            "microstructure": {},
            "smart_money_derivatives": {"available": True, "funding_rate_pct": 0.0},
            "trend_momentum": {"trend_1h": "1H_SWING_CHOP", "adx_1h": 14.0},
        }
        pkg = build_package_from_cached_sources(
            item={"instId": "BTC-USDT-SWAP", "name": "BTC", "type": "crypto", "precision": 1},
            prefetched_factor={
                "instId": "BTC-USDT-SWAP",
                "name": "BTC",
                "price": 90000.0,
                "bidPx": 89999.0,
                "askPx": 90001.0,
                "market_data_valid": True,
                "trend_1h_bullish": False,
                "trend_1h_bearish": False,
                "trend_4h_bullish": False,
                "trend_4h_bearish": False,
            },
            snapshot_entry=snapshot,
        )
        self.assertIsNotNone(pkg)
        self.assertEqual(pkg["market_regime"], "CHOP_MEAN_REVERSION")
        self.assertTrue(pkg["funding_rate_available"])
        self.assertIn("macro_overlay", pkg)

        # Genuine 0.0% funding when funding_rate_available=True renders "0.0%"
        # while legacy zero without flag stays "--"
        legacy_pkg = dict(pkg)
        legacy_pkg["fundingRate"] = 0.0
        legacy_pkg.pop("funding_rate_available", None)
        _sf = lambda v, d=0.0: float(v) if v not in (None, "") else d
        with tempfile.TemporaryDirectory() as td:
            cache = assemble_decision_cache(
                packages=[pkg, {**legacy_pkg, "instId": "ETH-USDT-SWAP", "name": "ETH"}],
                decisions_dict={},
                active_inst_ids=set(),
                active_position_sides={},
                time_str="2026-10-01 12:00:00",
                macro_summary="NEUTRAL",
                data_dir=td,
                max_leverage=5,
                min_leverage=2,
                safe_float=_sf,
                get_system_version_tag=lambda: "vtest",
                validate=lambda *a: validate_and_filter_decision(*a, safe_float=_sf),
            )
        self.assertEqual(cache["BTC-USDT-SWAP"]["raw_funding_rate"], "0.0%")
        self.assertEqual(cache["ETH-USDT-SWAP"]["raw_funding_rate"], "--")


class PromptAndIntentTests(unittest.TestCase):
    def test_net_short_btc_beta_nested_multipliers_and_entry_plan_px(self):
        from scripts.brain.prompt import construct_full_market_prompt
        from scripts.trader.ledger_writer import record_open_intent

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            intents_file = td_p / "open_order_intents.json"
            record_open_intent(
                "ETH-USDT-SWAP",
                "sell",
                ts_ms=4_102_444_800_000,
                OPEN_INTENT_FILE=str(intents_file),
                OPEN_INTENT_TTL_MS=3600_000,
                _atomic_write_json=lambda p, d: Path(p).write_text(json.dumps(d), encoding="utf-8"),
                entry_plan={"entry_price": 3250.5, "stop_loss": 3350.0},
            )
            saved = json.loads(intents_file.read_text(encoding="utf-8"))
            self.assertEqual(saved[0]["px"], 3250.5)

            (td_p / "asset_multipliers.json").write_text(
                json.dumps({"multipliers": {"ETH-USDT-SWAP": 1.35}}), encoding="utf-8"
            )
            news_file = td_p / "news_sentiment.json"
            news_file.write_text(json.dumps({"macro_sentiment": "中性"}), encoding="utf-8")
            mem_file = td_p / "ai_memory.json"
            mem_file.write_text("{}", encoding="utf-8")
            md_file = td_p / "ai_memory.md"
            md_file.write_text("", encoding="utf-8")

            import scripts.evolution_shield as es
            with mock.patch.object(es, "render_trading_memory", return_value="lessons"):
                prompt = construct_full_market_prompt(
                    [
                        {
                            "instId": "ETH-USDT-SWAP",
                            "name": "ETH",
                            "price": 3200.0,
                            "chg24h": 0.0,
                            "bidPx": 3199.5,
                            "askPx": 3200.5,
                            "data_quality": "valid",
                            "relative_strength": {"btc_beta": 1.5},
                            "smart_money": {"available": False},
                            "quant_factors": {},
                        }
                    ],
                    "desc",
                    active_positions_detail=[
                        {
                            "instId": "ETH-USDT-SWAP",
                            "name": "ETH",
                            "side": "net",
                            "posSide": "net",
                            "pos": "-10",
                            "ctVal": "0.1",
                            "markPx": "3200",
                            "avgPx": "3250",
                            "upl": "50",
                            "uplRatio": "0.05",
                        }
                    ],
                    pending_orders_detail=[],
                    news_sentiment_file=str(news_file),
                    ai_memory_file=str(mem_file),
                    ai_memory_md_file=str(md_file),
                    safe_float=lambda v, d=0.0: float(v) if v not in (None, "") else d,
                    sl_atr_mult_for=lambda p: 1.5,
                    build_risk_budget_text=lambda u: "budget",
                    active_profile=lambda: {"min_entry_confidence": 55},
                    apply_module_layout=lambda s, profile, key, title, context=None: (context or {}).get("market_matrix", s),
                    system_version="vtest",
                    max_leverage=lambda: 5,
                    min_leverage=lambda: 2,
                    max_scale_in_count=2,
                    min_scale_in_confidence=60,
                    max_margin_equity_ratio=0.5,
                )
            # Net short notional = 10 * 0.1 * 3200 = 3200U * beta 1.5 = -4,800 USDT
            self.assertIn("在途组合净BTC-Beta敞口=-4,800 USDT", prompt)
            self.assertIn("进化乘数=ETH-USDT-SWAP:1.35x", prompt)


class SafetyExecutionAndJoinTests(unittest.TestCase):
    def test_scale_out_blocked_under_chandelier_policy(self):
        from scripts.trader.scale_out import execute_scale_out_if_eligible

        trackers = {
            "BTC-USDT-SWAP_long": {
                "entryPx": 100.0,
                "strategy_exit_policy": "chandelier",
                "scale_out_phase": 0,
            }
        }
        did, msg = execute_scale_out_if_eligible(
            {
                "instId": "BTC-USDT-SWAP",
                "name": "BTC",
                "price": 120.0,
                "ctVal": 0.01,
                "atr": 2.0,
                "precision": 2,
                "market_data_valid": True,
            },
            {"pos": "1.0", "side": "long", "avgPx": "100.0"},
            trackers,
            "2026-10-01 12:00:00",
            [],
            record_trade=lambda *a, **k: None,
            notify_trade_close=lambda *a, **k: None,
            close_fee=lambda *a, **k: 0.0,
            close_trade_payload=lambda **k: k,
            TAKER_FEE_RATE=0.0005,
            ensure_cloud_position_protection=lambda *a, **k: (True, "ok"),
            okx_rest=mock.MagicMock(),
        )
        self.assertFalse(did)
        self.assertIn("吊灯", msg)

    def test_net_mode_negative_short_and_refresh_account_state(self):
        from scripts.trader.cycle_stages import (
            _build_refreshed_pos_dict,
            fetch_positions_and_reconcile,
            refresh_cycle_account_state,
        )

        raw_pos = [{"instId": "BTC-USDT-SWAP", "pos": "-3", "posSide": "net", "avgPx": "90000"}]
        res = fetch_positions_and_reconcile(
            entries_blocked=False,
            current_environment=lambda: mock.MagicMock(mode="demo"),
            okx_rest=mock.MagicMock(
                pending_orders=lambda: [],
                balances=lambda: [{"details": [{"ccy": "USDT", "availBal": "1000.0"}]}],
            ),
            query_positions=lambda: (True, raw_pos, None),
            reconcile_reservation_ledger=lambda *a, **k: None,
        )
        self.assertIsNotNone(res)
        active_cnt, _all, _eb, long_cnt, _pi, rpd, _rl, _rs, _rsl, short_cnt, avail = res
        self.assertEqual(active_cnt, 1)
        self.assertEqual(long_cnt, 0)
        self.assertEqual(short_cnt, 1)
        self.assertIn("BTC-USDT-SWAP", rpd)
        self.assertEqual(avail, 1000.0)

        refreshed_dict = _build_refreshed_pos_dict(raw_pos, [{"instId": "BTC-USDT-SWAP", "atr": 500.0}], {})
        self.assertIn("BTC-USDT-SWAP", refreshed_dict)

        factors = [{"instId": "BTC-USDT-SWAP", "position": {"pos": 3.0}}]
        st = refresh_cycle_account_state(
            query_balance=lambda: [{"details": [{"ccy": "USDT", "availBal": "1850.5"}]}],
            query_positions=lambda: (True, [], None),
            pending_orders_fn=lambda: [],
            all_factors=factors,
        )
        self.assertTrue(st["ok"])
        self.assertEqual(st["usdt_available"], 1850.5)
        self.assertEqual(st["active_pos_count"], 0)
        self.assertIsNone(factors[0]["position"])

    def test_risk_gate_uses_ct_val_and_notional(self):
        from astra_backend.execution.risk_gates import check_total_exposure

        reason = check_total_exposure(
            venue="okx",
            asset="XRP",
            action="buy",
            margin=100.0,
            leverage=2.0,
            total_exposure_cap=500.0,
            all_positions=[
                {"base": "XRP", "side": "long", "venue": "okx", "size_signed": 10.0, "ct_val": 100.0, "mark_price": 0.5}
            ],
            positions_reader=lambda: [],
            fail_factory=lambda kind, msg, **kw: f"{kind}:{msg}",
        )
        # 10 contracts * 100 ct_val * 0.5 = 500 notional + 200 new = 700 > 500 cap
        self.assertIsNotNone(reason)
        self.assertIn("700U", reason)

    def test_refresh_actionable_bbo_updates_bid_and_ask(self):
        from scripts.trader.entry_execution import _refresh_actionable_bbo

        factors = [
            {
                "instId": "BTC-USDT-SWAP",
                "price": 90000.0,
                "bidPx": 90000.0,
                "askPx": 90000.0,
                "microstructure": {},
            }
        ]
        cache = {"BTC-USDT-SWAP": {"decision": {"action": "BUY_LONG"}}}
        fake_bulk = mock.Mock(
            return_value={"BTC-USDT-SWAP": {"last": "90100", "bidPx": "90098", "askPx": "90102"}}
        )
        fake_bulk.__module__ = "tests.mock_bulk"
        with mock.patch("scripts.market_data_service.fetch_tickers_bulk", fake_bulk):
            _refresh_actionable_bbo(factors, cache)
        fake_bulk.assert_called_once_with("SWAP", timeout=2.5)
        self.assertEqual(factors[0]["price"], 90100.0)
        self.assertEqual(factors[0]["bidPx"], 90098.0)
        self.assertEqual(factors[0]["askPx"], 90102.0)

    def test_instrument_pool_edition_mismatch_check(self):
        import scripts.instrument_pool as ip

        with tempfile.TemporaryDirectory() as td:
            pf = Path(td) / "instrument_pool.json"
            pf.write_text(
                json.dumps(
                    {
                        "instruments": [
                            {"instId": "BTC-USDT-SWAP", "name": "BTC", "ctVal": 0.01, "tier": "tier_1_bluechip"}
                        ]
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(ip, "POOL_FILE", pf), mock.patch(
                "astra_backend.editions.active_venue", return_value="gate"
            ):
                pool = ip.load_instruments()
                self.assertEqual(ip.pool_state()["status"], "edition_mismatch")
                self.assertFalse(ip.pool_is_trustworthy())
                self.assertTrue(all("_" in row["instId"] for row in pool))

    def test_chandelier_evidence_label_and_ledger_view_no_live_fabrication(self):
        from astra_backend.dashboard_payload.ledger_view import load_ledger_lifecycle_trades
        from scripts.trader.close_evidence import build_close_evidence, exit_cause_label

        self.assertEqual(exit_cause_label("已4H吊灯追踪平仓"), "chandelier_trail")
        ev = build_close_evidence(
            tracker={
                "instId": "BTC-USDT-SWAP",
                "side": "long",
                "entryTs": 1700000000,
                "entryTime": "2026-10-01 10:00:00",
                "entryPx": 100.0,
                "trailingStopPx": 105.0,
                "position_uid": "pos_123",
                "thesis_card": {"setup_type": "s4"},
            },
            position_key="BTC-USDT-SWAP_long",
            exit_cause="已4H吊灯追踪平仓",
            closed_at="2026-10-01 12:00:00",
            exit_px=104.5,
            venue="okx",
        )
        self.assertEqual(ev["exit_cause"], "chandelier_trail")
        self.assertEqual(ev["position_uid"], "pos_123")
        self.assertGreater(ev["exit_slippage_bps"], 0.0)

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            snap_file = td_p / "factor_library_snapshot.json"
            snap_file.write_text(
                json.dumps(
                    {
                        "instruments": [
                            {
                                "instId": "BTC-USDT-SWAP",
                                "name": "BTC",
                                "composite_alpha_score": 88.0,
                                "trend_momentum": {"rsi_14": 60.0},
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            ledger_file = td_p / "trading_ledger.json"
            ledger_file.write_text(
                json.dumps(
                    [
                        {
                            "id": "pos_hist_1",
                            "inst": "BTC",
                            "side": "多",
                            "status": "closed",
                            "open_time": "2026-10-01 10:00:00",
                            "close_time": "2026-10-01 12:00:00",
                            "open_px": 90000.0,
                            "close_px": 91000.0,
                            "venue": "okx",
                        }
                    ]
                ),
                encoding="utf-8",
            )
            out_rows, _table = load_ledger_lifecycle_trades(
                str(ledger_file), str(td_p), False, "2026-01-01 00:00:00"
            )
            self.assertEqual(len(out_rows), 1)
            self.assertNotIn("entry_snapshot", out_rows[0])

    def test_db_manager_dedups_synthetic_close_against_authoritative_pos_hist(self):
        import scripts.db_manager as dm

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            db_file = td_p / "astra_quant.db"
            ledger_file = td_p / "trading_ledger.json"
            ledger_file.write_text(
                json.dumps(
                    [
                        {
                            "is_trade": True,
                            "time": "2026-10-01 12:00:30",
                            "inst": "BTC",
                            "action": "平仓",
                            "direction": "平多",
                            "size": 1.0,
                            "price": 91000.0,
                            "pnl": 99.0,
                            "venue": "okx",
                            "environment": "demo",
                        },
                        {
                            "id": "pos_hist_btc_999",
                            "source_bill_id": "pos_hist_btc_999",
                            "status": "closed",
                            "close_time": "2026-10-01 12:00:45",
                            "inst": "BTC",
                            "side": "多",
                            "sz": 1.0,
                            "close_px": 91010.0,
                            "pnl": 100.0,
                            "venue": "okx",
                            "environment": "demo",
                        },
                    ]
                ),
                encoding="utf-8",
            )
            with mock.patch.object(dm, "DB_PATH", str(db_file)), mock.patch.object(
                dm, "LEDGER_JSON_FILE", str(ledger_file)
            ):
                dm.sync_json_to_sqlite(default_environment="demo")
                conn = sqlite3.connect(str(db_file))
                try:
                    rows = conn.execute("SELECT source_bill_id, action FROM trades").fetchall()
                finally:
                    conn.close()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][0], "pos_hist_btc_999")


if __name__ == "__main__":
    unittest.main()
