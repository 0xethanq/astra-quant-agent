"""v10 4H 双引擎量化核心 (`S4 + S5b`)、纯 4H ATR 吊灯追踪退出、AI 风险否决官与自进化样本门槛测试。"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[2]
for _p in (str(ROOT), str(ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import scripts.ai_factor_trader as aft  # noqa: E402
from scripts import self_improvement_engine as sie  # noqa: E402
from scripts.brain import calibration, decisions, dispatch, veto  # noqa: E402
from scripts.factors.dual_engine import (  # noqa: E402
    SETUP_S4_BREAKOUT,
    SETUP_S5_PULLBACK,
    TREND_GUARD_V1,
    compute_4h_features,
    evaluate_dual_engine_pool,
    evaluate_dual_engine_signal,
)
from scripts.trader import brackets, entry_execution, position_exit, position_mgmt, trigger_scanner  # noqa: E402


def _make_4h_candles_chronological(closes, spreads=None):
    """构造 OKX 新->旧 `[ts, o, h, l, c, vol, ..., confirm="1"]` 序列。"""
    n = len(closes)
    base_ts = 1_700_000_000_000
    rows_chron = []
    for i, c in enumerate(closes):
        sp = spreads[i] if spreads else max(0.5, abs(c) * 0.01)
        prev = closes[i - 1] if i > 0 else c
        rows_chron.append([
            str(base_ts + i * 4 * 3600 * 1000),
            f"{prev:.4f}",
            f"{c + sp:.4f}",
            f"{c - sp:.4f}",
            f"{c:.4f}",
            "1000",
            "1000",
            "100000",
            "1",
        ])
    # newest-first + prepend 1 forming confirm="0" bar
    forming = [
        str(base_ts + n * 4 * 3600 * 1000),
        f"{closes[-1]:.4f}",
        f"{closes[-1] + 50.0:.4f}",
        f"{closes[-1] - 50.0:.4f}",
        f"{closes[-1]:.4f}",
        "10",
        "10",
        "1000",
        "0",
    ]
    return [forming] + list(reversed(rows_chron))


class DualEngineFeaturesAndSignalsTests(unittest.TestCase):
    def test_compute_4h_features_excludes_live_bar_and_computes_windows(self):
        # 99 closed bars rising linearly from 100 -> 198
        closes = [100.0 + i for i in range(99)]
        raw = _make_4h_candles_chronological(closes, spreads=[2.0] * 99)
        feats = compute_4h_features(raw, exclude_live_bar=True)
        self.assertEqual(feats["bars_4h"], 99)
        self.assertAlmostEqual(feats["close_4h"], 198.0)
        # forming bar had +50/-50 spike and confirm="0"; must NOT contaminate Donchian or ATR
        # prior 60 closed bars before idx 98 are idx 38..97 -> closes 138..197, high=197+2=199
        self.assertAlmostEqual(feats["donchian_high_60_4h"], 199.0)
        self.assertAlmostEqual(feats["donchian_low_60_4h"], 136.0)
        self.assertGreater(feats["ret_14d_pct"], 50.0)
        self.assertGreater(feats["ret_3d_pct"], 8.0)
        self.assertIsNotNone(feats["atr_4h"])
        self.assertIsNotNone(feats["ema21_4h"])
        self.assertIsNotNone(feats["ema55_4h"])
        self.assertEqual(feats["trend_guard_4h"],
                         {"previous_close": 197.0, "efficiency": 1.0, "true_range_atr": 1.0})

    def test_enhanced_breakout_rejects_missing_btc_and_failed_quotes(self):
        features = {
            "close_4h": 112, "atr_4h": 2, "ret_14d_pct": 8,
            "donchian_high_60_4h": 111, "donchian_low_60_4h": 98,
            "ema21_4h": 108, "ema55_4h": 105, "adx_4h": 25, "vol_ratio_4h": 1.5,
            "trend_guard_4h": {"true_range_atr": 1.5},
        }

        def evaluate(price=112, btc=3):
            return evaluate_dual_engine_signal(
                features, price=price, btc_ret_14d_pct=btc, entry_policy="dual_enhanced_v1",
            )

        self.assertEqual(evaluate()["confidence"], 87)
        self.assertFalse(evaluate(btc=None)["triggered"])
        self.assertFalse(evaluate(btc=-5)["triggered"])
        self.assertFalse(evaluate(price=111)["triggered"])
        self.assertFalse(evaluate(price=113)["triggered"])
        features["vol_ratio_4h"] = 1.1
        self.assertFalse(evaluate()["triggered"])
        self.assertTrue(evaluate_dual_engine_signal(features, price=112)["triggered"])

    def test_enhanced_retest_uses_prior_breakout_and_closed_bar(self):
        for sign, key, action in [(1, "retest_long", "BUY_LONG"), (-1, "retest_short", "SELL_SHORT")]:
            closes = [100.0] * 97 + [100 + sign * 2, 100 + sign * 1.5]
            raw = _make_4h_candles_chronological(closes, spreads=[1.0] * 99)
            features = compute_4h_features(raw)
            self.assertEqual(features["trend_guard_4h"][key], 100 + sign)
            features.update(ret_14d_pct=sign * 8, adx_4h=23, vol_ratio_4h=1.2)
            args = {"price": closes[-1], "btc_ret_14d_pct": 0, "entry_policy": "dual_enhanced_v1"}
            result = evaluate_dual_engine_signal(features, **args)
            self.assertEqual(result["action"], action)
            self.assertEqual(result["setup_type"], SETUP_S5_PULLBACK)
            del features["trend_guard_4h"][key]
            self.assertFalse(evaluate_dual_engine_signal(features, **args)["triggered"])

    def test_guard_requires_breakout_to_hold_on_both_sides(self):
        features = {
            "close_4h": 112, "atr_4h": 2, "ret_14d_pct": 8,
            "donchian_high_60_4h": 111, "donchian_low_60_4h": 98,
            "trend_guard_4h": {"previous_close": 110, "efficiency": 0.1, "true_range_atr": 1.8},
        }
        for is_long in (True, False):
            if not is_long:
                features = {**features, "close_4h": 97, "ret_14d_pct": -8}
            failed_price = 110.9 if is_long else 98.1
            self.assertTrue(evaluate_dual_engine_signal(features, price=failed_price)["triggered"])
            blocked = evaluate_dual_engine_signal(features, price=failed_price, entry_policy=TREND_GUARD_V1)
            self.assertEqual(blocked["entry_guard_block"], "breakout_failed")
            confirmed = evaluate_dual_engine_signal(features, price=features["close_4h"], entry_policy=TREND_GUARD_V1)
            self.assertTrue(confirmed["triggered"])
            weak_close = 111.2 if is_long else 97.8
            weak = evaluate_dual_engine_signal(
                {**features, "close_4h": weak_close}, price=weak_close, entry_policy=TREND_GUARD_V1,
            )
            self.assertEqual(weak["entry_guard_block"], "weak_range_breakout")

    def test_guard_waits_for_pullback_recovery(self):
        features = {
            "close_4h": 104, "atr_4h": 2, "ret_14d_pct": 8, "ret_3d_pct": -3,
            "ema21_4h": 105, "ema55_4h": 101, "rsi_4h": 39,
            "donchian_high_60_4h": 112, "donchian_low_60_4h": 92,
            "trend_guard_4h": {"previous_close": 105, "efficiency": 0.4, "true_range_atr": 1.1},
        }
        blocked = evaluate_dual_engine_signal(features, price=104, entry_policy=TREND_GUARD_V1)
        self.assertEqual(blocked["entry_guard_block"], "pullback_unconfirmed")
        features["trend_guard_4h"]["previous_close"] = 103
        self.assertTrue(evaluate_dual_engine_signal(features, price=104, entry_policy=TREND_GUARD_V1)["triggered"])
        features["trend_guard_4h"]["efficiency"] = 0.1
        blocked = evaluate_dual_engine_signal(features, price=104, entry_policy=TREND_GUARD_V1)
        self.assertEqual(blocked["entry_guard_block"], "range_pullback")

    def test_s4_donchian_breakout_long_and_short_geometry(self):
        feats_long = {
            "bars_4h": 95,
            "close_4h": 112.0,
            "atr_4h": 2.0,
            "atr_4h_pct": 1.8,
            "rsi_4h": 65.0,
            "ema21_4h": 105.0,
            "ema55_4h": 100.0,
            "ret_3d_pct": 4.0,
            "ret_14d_pct": 8.5,
            "donchian_high_60_4h": 110.0,
            "donchian_low_60_4h": 95.0,
        }
        sig_l = evaluate_dual_engine_signal(
            feats_long, price=112.5, precision=2, btc_ret_14d_pct=-8.0,
            inst_id="SOL-USDT-SWAP", name="SOL",
        )
        self.assertTrue(sig_l["triggered"])
        self.assertEqual(sig_l["setup_type"], SETUP_S4_BREAKOUT)
        self.assertEqual(sig_l["action"], "BUY_LONG")
        self.assertEqual(sig_l["sl_atr_mult"], 3.0)
        self.assertEqual(sig_l["trail_atr_mult"], 3.5)
        self.assertAlmostEqual(sig_l["stop_loss_price"], 106.5)   # 112.5 - 3*2
        self.assertAlmostEqual(sig_l["take_profit_price"], 124.5) # 112.5 + 6×ATR4H
        self.assertEqual(sig_l["initial_tp"]["source"], "4H波动投影")

        feats_short = {
            "bars_4h": 95,
            "close_4h": 92.0,
            "atr_4h": 2.0,
            "atr_4h_pct": 2.1,
            "rsi_4h": 34.0,
            "ema21_4h": 97.0,
            "ema55_4h": 102.0,
            "ret_3d_pct": -5.0,
            "ret_14d_pct": -7.5,
            "donchian_high_60_4h": 110.0,
            "donchian_low_60_4h": 95.0,
        }
        sig_s = evaluate_dual_engine_signal(
            feats_short, price=91.5, precision=2, btc_ret_14d_pct=8.0,
            inst_id="DOGE-USDT-SWAP", name="DOGE",
        )
        self.assertTrue(sig_s["triggered"])
        self.assertEqual(sig_s["setup_type"], SETUP_S4_BREAKOUT)
        self.assertEqual(sig_s["action"], "SELL_SHORT")
        self.assertAlmostEqual(sig_s["stop_loss_price"], 97.5)
        self.assertAlmostEqual(sig_s["take_profit_price"], 79.5)

    def test_s5b_pullback_and_btc_macro_filter(self):
        feats = {
            "bars_4h": 95,
            "close_4h": 104.0,
            "atr_4h": 2.0,
            "atr_4h_pct": 1.9,
            "rsi_4h": 39.5,
            "ema21_4h": 105.0,
            "ema55_4h": 101.0,
            "ret_3d_pct": -2.4,
            "ret_14d_pct": 9.2,
            "donchian_high_60_4h": 112.0,
            "donchian_low_60_4h": 92.0,
        }
        # Healthy BTC -> S5b triggers LONG
        sig_ok = evaluate_dual_engine_signal(
            feats, price=104.0, precision=2, btc_ret_14d_pct=1.0,
            inst_id="ETH-USDT-SWAP", name="ETH",
        )
        self.assertTrue(sig_ok["triggered"])
        self.assertEqual(sig_ok["setup_type"], SETUP_S5_PULLBACK)
        self.assertEqual(sig_ok["action"], "BUY_LONG")
        self.assertEqual(sig_ok["sl_atr_mult"], 2.5)
        self.assertEqual(sig_ok["trail_atr_mult"], 3.0)
        self.assertAlmostEqual(sig_ok["stop_loss_price"], 99.0)    # 104 - 2.5*2
        self.assertAlmostEqual(sig_ok["take_profit_price"], 116.0) # 104 + 6×ATR4H

        # BTC 14D <= -5.0% -> macro filter blocks S5b LONG
        sig_blocked = evaluate_dual_engine_signal(
            feats, price=104.0, precision=2, btc_ret_14d_pct=-5.5,
            inst_id="ETH-USDT-SWAP", name="ETH",
        )
        self.assertFalse(sig_blocked["triggered"])
        self.assertEqual(sig_blocked["action"], "WAIT")
        self.assertIn("BTC 14D", sig_blocked["summary_reason"])

        # BTC package auto-extracted by evaluate_dual_engine_pool across symbol formats
        pkgs = [
            {
                "instId": "BTC_USDT",
                "name": "BTC",
                "price": 70000.0,
                "precision": 1,
                "features_4h": {
                    "bars_4h": 95, "close_4h": 70000.0, "atr_4h": 1400.0, "atr_4h_pct": 2.0,
                    "rsi_4h": 35.0, "ema21_4h": 71000.0, "ema55_4h": 72000.0,
                    "ret_3d_pct": -3.0, "ret_14d_pct": -6.2,
                    "donchian_high_60_4h": 75000.0, "donchian_low_60_4h": 65000.0,
                },
            },
            {
                "instId": "SOL_USDT",
                "name": "SOL",
                "price": 104.0,
                "precision": 2,
                "features_4h": feats,
            },
        ]
        sigs, cands, btc_14d = evaluate_dual_engine_pool(pkgs)
        self.assertAlmostEqual(btc_14d, -6.2)
        self.assertEqual(cands, [])
        self.assertEqual(sigs["SOL_USDT"]["action"], "WAIT")


class ChandelierExitAndMgmtTests(unittest.TestCase):
    def test_pure_4h_chandelier_disables_scale_out_and_ratchet_but_applies_time_stop(self):
        ensure_calls = []
        sync_calls = []
        close_calls = []
        trade_records = []

        def fake_ensure(*a, **kw):
            ensure_calls.append(kw)
            return True, "ok"

        trackers = {
            "BTC-USDT-SWAP_long": {
                "instId": "BTC-USDT-SWAP",
                "name": "BTC",
                "side": "long",
                "dual_engine_setup": "S5_TREND_PULLBACK",
                "trail_atr_mult": 3.0,
                "atr_4h": 10.0,
                "entryPx": 100.0,
                "entryTs": int(time.time()) - 10 * 3600,  # held 10h (> default 8h time stop!)
                "initialStopPx": 75.0,   # 2.5 * 10
                "trailingStopPx": 75.0,
                "takeProfitPx": 250.0,
                "scale_out_tp": 115.0,
                "highWaterMark": 100.0,
                "lowWaterMark": 100.0,
                "waterMarkSource": "mark",
                "market_regime": "CHOP",
            }
        }
        # Price rose +16 (above +0.6R 1H Tier 0.5 / +0.8R Tier 1!), 1H ATR=10 -> must NOT cut to -0.35R or move to BE!
        f = {
            "instId": "BTC-USDT-SWAP", "name": "BTC", "type": "crypto",
            "price": 116.0, "atr": 10.0, "atr_1h": 10.0, "atr_4h": 10.0,
            "precision": 2, "ctVal": 0.01, "market_data_valid": True,
        }
        pos = {"instId": "BTC-USDT-SWAP", "side": "long", "pos": "2.0", "avgPx": "100.0", "markPx": "116.0", "upl": 32.0}
        actions = []
        with patch.dict(os.environ, {"ASTRA_CHANDELIER_4H_EXIT": "1"}):
            closed, status = position_exit.manage_position_tp_and_trailing(
                f, pos, trackers, "2026-12-04 12:00:00", actions,
                _float_or_zero=lambda v: float(v or 0.0),
                add_stop_cooldown=MagicMock(),
                build_signal_snapshot=MagicMock(return_value={}),
                close_position_confirmed=lambda *a, **k: (close_calls.append(a), (True, "ok"))[1],
                ensure_cloud_position_protection=fake_ensure,
                evaluate_asset_signal=MagicMock(return_value=(0.0, "WAIT", [], "TAG", "DESC")),
                record_signal_snapshot=MagicMock(),
                record_trade=lambda p: trade_records.append(p),
                sync_cloud_algo_stop=lambda *a, **k: (sync_calls.append((a, k)), (True, "ok"))[1],
                venue_registry=MagicMock(),
                ASSET_CLASS_PROFILES={"crypto": {"sl_atr_mult": 1.5, "tp_atr_mult": 3.4, "min_profit_ratio": 0.02, "trailing_kick_in": 2.0, "trailing_pullback": 0.8}},
                TAKER_FEE_RATE=0.0005,
                TIME_STOP_ATR_BAND=0.5,
                TIME_STOP_HOURS=4.0,
                _close_fee=lambda *a, **k: 0.0,
                _close_trade_payload=MagicMock(return_value={}),
                notify_trade_close=None,
                protection_signals=lambda **k: False,
                ratcheted_trailing_stop=MagicMock(side_effect=AssertionError("4H Chandelier mode must bypass 1H ratchet")),
                resolve_decision_attribution=lambda _i: ("single_model", None),
            )
        # AI-only position_exit does not run mechanical 4H chandelier trailing or time-stop exits.
        self.assertFalse(closed)
        self.assertEqual(status, "持仓监控中")
        self.assertFalse(ensure_calls[-1]["split_enabled"], "4H吊灯模式不启用TP1分批")
        self.assertAlmostEqual(trackers["BTC-USDT-SWAP_long"]["trailingStopPx"], 75.0)
        self.assertEqual(sync_calls, [])
        self.assertEqual(close_calls, [])

        # Even after price rises and pulls back above hard stop, monitoring stays passive until AI or hard stop acts.
        cd_mock = MagicMock()
        trackers["BTC-USDT-SWAP_long"]["highWaterMark"] = 135.0
        pos_pullback = dict(pos, markPx="104.0", upl=8.0)
        f_pb = dict(f, price=104.0)
        with patch.dict(os.environ, {"ASTRA_CHANDELIER_4H_EXIT": "1"}):
            closed2, status2 = position_exit.manage_position_tp_and_trailing(
                f_pb, pos_pullback, trackers, "2026-12-04 16:00:00", actions,
                _float_or_zero=lambda v: float(v or 0.0),
                add_stop_cooldown=cd_mock,
                build_signal_snapshot=MagicMock(return_value={}),
                close_position_confirmed=lambda *a, **k: (close_calls.append(a), (True, "ok"))[1],
                ensure_cloud_position_protection=fake_ensure,
                evaluate_asset_signal=MagicMock(return_value=(0.0, "WAIT", [], "TAG", "DESC")),
                record_signal_snapshot=MagicMock(),
                record_trade=lambda p: trade_records.append(p),
                sync_cloud_algo_stop=lambda *a, **k: (True, "ok"),
                venue_registry=MagicMock(),
                ASSET_CLASS_PROFILES={"crypto": {"sl_atr_mult": 1.5, "tp_atr_mult": 3.4, "min_profit_ratio": 0.02, "trailing_kick_in": 2.0, "trailing_pullback": 0.8}},
                TAKER_FEE_RATE=0.0005,
                TIME_STOP_ATR_BAND=0.5,
                TIME_STOP_HOURS=4.0,
                _close_fee=lambda *a, **k: 0.0,
                _close_trade_payload=MagicMock(return_value={}),
                notify_trade_close=None,
                protection_signals=lambda **k: False,
                ratcheted_trailing_stop=MagicMock(side_effect=AssertionError("4H Chandelier mode must bypass 1H ratchet")),
                resolve_decision_attribution=lambda _i: ("single_model", None),
            )
        self.assertFalse(closed2)
        self.assertEqual(status2, "持仓监控中")
        self.assertEqual(close_calls, [])
        cd_mock.assert_not_called()

    def test_position_mgmt_blocks_non_emergency_ai_close_under_chandelier_4h(self):
        # AI-only position_mgmt no longer blocks UPDATE_TP under ASTRA_CHANDELIER_4H_EXIT.
        with tempfile.TemporaryDirectory() as td:
            mgmt_file = Path(td) / "ai_position_management.json"
            now = int(time.time())
            mgmt_file.write_text(json.dumps({
                "timestamp": now,
                "instructions": [{
                    "instId": "BTC-USDT-SWAP",
                    "action": "UPDATE_TP",
                    "suggested_tp2_price": 75000.0,
                    "confidence": 85.0,
                    "reason": "主观止盈",
                }],
            }), encoding="utf-8")
            actions = []
            close_fn = MagicMock(return_value=(True, "ok"))
            pos = {"instId": "BTC-USDT-SWAP", "posSide": "long", "pos": "1", "avgPx": "70000", "markPx": "72000"}
            with patch.dict(os.environ, {"ASTRA_CHANDELIER_4H_EXIT": "1"}):
                position_mgmt.execute_ai_position_management(
                    {"BTC-USDT-SWAP": pos},
                    {"BTC-USDT-SWAP_long": {"entryPx": 70000.0, "trailingStopPx": 65000.0}},
                    "2026-12-04 12:00:00",
                    actions,
                    ai_position_management_file=str(mgmt_file),
                    ai_tightens_stop=MagicMock(return_value=False),
                    close_position_confirmed=close_fn,
                    okx_rest=MagicMock(),
                    venue_registry=MagicMock(),
                    current_environment=lambda: types.SimpleNamespace(mode="demo", simulated=True),
                )
            close_fn.assert_not_called()
            self.assertFalse(any("4H吊灯追踪模式已启用" in a for a in actions), actions)

    def test_brackets_clamp_preserves_wide_tp_under_chandelier_4h(self):
        with patch.dict(os.environ, {"ASTRA_CHANDELIER_4H_EXIT": "1", "ASTRA_MAX_TAKE_PROFIT_ATR": "3.4", "ASTRA_MAX_RISK_REWARD": "2.8"}):
            # sl dist = 60, tp = 100 + 360 = 460 (6R), atr_1h = 10 -> must NOT be clipped to 134!
            tp_out = brackets.clamp_take_profit_width(
                is_long=True, limit_px=100.0, sl_px=40.0, tp_px=460.0, atr=10.0, prec=2
            )
            self.assertAlmostEqual(tp_out, 460.0)


class QuantVetoDispatchAndGuardsTests(unittest.TestCase):
    def _sample_packages(self, *, trigger_sol=False):
        btc_f = {
            "bars_4h": 95, "close_4h": 90000.0, "atr_4h": 1500.0, "atr_4h_pct": 1.67,
            "rsi_4h": 55.0, "ema21_4h": 89000.0, "ema55_4h": 87000.0,
            "ret_3d_pct": 0.5, "ret_14d_pct": 2.0,
            "donchian_high_60_4h": 95000.0, "donchian_low_60_4h": 80000.0,
        }
        sol_f = {
            "bars_4h": 95, "close_4h": 155.0 if trigger_sol else 140.0,
            "atr_4h": 3.0, "atr_4h_pct": 2.0,
            "rsi_4h": 62.0, "ema21_4h": 145.0, "ema55_4h": 135.0,
            "ret_3d_pct": 4.0, "ret_14d_pct": 12.0 if trigger_sol else 2.0,
            "donchian_high_60_4h": 150.0, "donchian_low_60_4h": 120.0,
        }
        return [
            {
                "instId": "BTC-USDT-SWAP", "name": "BTC", "price": 90000.0, "precision": 1,
                "data_quality": "valid", "bidPx": 89999.0, "askPx": 90001.0, "chg24h": 1.0,
                "features_4h": btc_f,
            },
            {
                "instId": "SOL-USDT-SWAP", "name": "SOL", "price": 155.0 if trigger_sol else 140.0, "precision": 2,
                "data_quality": "valid", "bidPx": 154.9 if trigger_sol else 139.9, "askPx": 155.1 if trigger_sol else 140.1, "chg24h": 3.0,
                "features_4h": sol_f,
            },
        ]

    def _run_dispatch(self, td, packages, llm_fn, telemetry_obj=None, strategy=None,
                      active_inst_ids=None, normalize_pm=None):
        cache_p = str(Path(td) / "ai_brain_decisions.json")
        hist_p = str(Path(td) / "ai_brain_history.json")
        mgmt_p = str(Path(td) / "ai_position_management.json")

        def _validate(p, d_item, a_ids, a_sides):
            return decisions.validate_and_filter_decision(p, d_item, a_ids, a_sides, safe_float=lambda v, df=0.0: float(v or df))

        def _assemble(**kw):
            return decisions.assemble_decision_cache(
                **kw,
                data_dir=td,
                max_leverage=3.0,
                min_leverage=2.0,
                safe_float=lambda v, df=0.0: float(v or df),
                get_system_version_tag=lambda: "v10.0.0",
                validate=_validate,
            )

        return dispatch.dispatch_llm_and_persist_decisions(
            AI_DECISION_CACHE_FILE=cache_p,
            AI_DECISION_HISTORY_FILE=hist_p,
            AI_POSITION_MANAGEMENT_FILE=mgmt_p,
            Any=object,
            Dict=dict,
            _build_effective_prompt_text=lambda **k: "p",
            _build_history_record=lambda **k: k,
            _normalize_position_management=normalize_pm or (lambda l, s, **k: []),
            _record_cycle_health=lambda *a, **k: None,
            active_inst_ids=set(active_inst_ids or ()),
            active_position_sides={},
            api_format="openai_chat",
            api_key="k",
            assemble_decision_cache=_assemble,
            atomic_write_json=lambda path, data: Path(path).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8"),
            base_url="https://example.invalid/v1",
            effective_system_prompt="sys",
            effort="low",
            execute_brain_pending_cancels=lambda *a, **k: None,
            execute_llm_request=llm_fn,
            json=json,
            model_name="gemini-test",
            os=os,
            packages=packages,
            policy_hash="h1",
            policy_snapshot={},
            policy_summary="s1",
            policy_version="v10",
            prompt="market snapshot",
            repair_json_object=lambda content: (json.loads(content), {}),
            runtime_context={},
            safe_float=lambda v, df=0.0: float(v or df),
            telemetry=telemetry_obj or types.SimpleNamespace(finish=lambda *a, **k: None),
            thinking_timeout=30.0,
            time=time,
            time_str="2026-12-04 12:00:00",
            urllib=__import__("urllib"),
            strategy=strategy,
        )

    def test_all_legacy_modes_are_rejected_before_decision_dispatch(self):
        for mode in ("quant", "hybrid", "llm"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as td:
                model = MagicMock(side_effect=AssertionError("historical mode cannot call a model online"))
                result = self._run_dispatch(td, self._sample_packages(trigger_sol=True), model, strategy={
                    "id": "historical", "mode": mode, "exit_policy": "chandelier",
                })
                self.assertIsNone(result)
                model.assert_not_called()
                self.assertFalse((Path(td) / "ai_brain_decisions.json").exists())

    def test_portfolio_v2_can_open_without_the_quant_signal(self):
        with tempfile.TemporaryDirectory() as td:
            model_response = json.dumps({"schema_version": "llm_portfolio_v2", "decisions": {"SOL-USDT-SWAP": {
                "action": "BUY_LONG", "entry_price": 140, "stop_loss_price": 136, "take_profit_price": 150,
                "confidence": 90, "playbook": "wide_range_repricing", "dual_engine_setup": "S4_DONCHIAN_BREAKOUT",
            }}})
            model = MagicMock(return_value=(model_response, "", {}, 1))
            result = self._run_dispatch(td, self._sample_packages(), model, strategy={
                "id": "v2", "mode": "llm_portfolio_v2", "exit_policy": "managed",
            })
            decision = result["SOL-USDT-SWAP"]["decision"]
            self.assertEqual(decision["action"], "BUY_LONG")
            self.assertEqual(decision["strategy_exit_policy"], "managed")
            self.assertEqual(decision["schema_version"], "llm_portfolio_v2")
            self.assertNotIn("dual_engine_setup", decision)
            self.assertIs(model.call_args.kwargs["allow_fallback"], False)

    def test_legacy_veto_flag_cannot_change_online_default(self):
        from astra_backend import council_manager

        response = json.dumps({
            "schema_version": "llm_portfolio_v2",
            "decisions": {
                "BTC-USDT-SWAP": {
                    "action": "WAIT", "confidence": 50,
                    "entry_price": 0, "stop_loss_price": 0, "take_profit_price": 0,
                    "summary_reason": "震荡等待确认",
                },
                "SOL-USDT-SWAP": {
                    "action": "WAIT", "confidence": 50,
                    "entry_price": 0, "stop_loss_price": 0, "take_profit_price": 0,
                    "summary_reason": "震荡等待确认",
                },
            },
        })
        model = MagicMock(return_value=(response, None, {}, None))
        with (
            tempfile.TemporaryDirectory() as td,
            patch.dict(os.environ, {"ASTRA_QUANT_VETO_ENABLED": "1"}),
            patch.object(council_manager, "load_council_config", return_value={"enabled": False}),
        ):
            out = self._run_dispatch(td, self._sample_packages(), model)
        model.assert_called_once()
        schema_arg = model.call_args.kwargs["response_format"]["json_schema"]
        self.assertEqual(schema_arg["name"], "portfolio_plan_v2")
        self.assertEqual(
            sorted(schema_arg["schema"]["properties"]["decisions"]["required"]),
            ["BTC-USDT-SWAP", "SOL-USDT-SWAP"],
        )
        self.assertEqual(out["SOL-USDT-SWAP"]["decision"]["schema_version"], "llm_portfolio_v2")

    def test_omitted_decisions_trigger_repair_and_fail_soft_preserves_position_management(self):
        from astra_backend import council_manager

        first_empty = json.dumps({
            "schema_version": "llm_portfolio_v2",
            "macro_assessment": "震荡",
            "position_management": [{"instId": "SOL-USDT-SWAP", "action": "CLOSE_MARKET", "confidence": 90, "reason": "结构失效"}],
            "decisions": {},
        })
        repaired_full = json.dumps({
            "schema_version": "llm_portfolio_v2",
            "macro_assessment": "震荡",
            "position_management": [{"instId": "SOL-USDT-SWAP", "action": "CLOSE_MARKET", "confidence": 90, "reason": "结构失效"}],
            "decisions": {
                "BTC-USDT-SWAP": {"action": "WAIT", "confidence": 55, "entry_price": 0, "stop_loss_price": 0, "take_profit_price": 0, "summary_reason": "无明确结构位"},
                "SOL-USDT-SWAP": {"action": "WAIT", "confidence": 55, "entry_price": 0, "stop_loss_price": 0, "take_profit_price": 0, "summary_reason": "持仓失效离场观察"},
            },
        })
        model = MagicMock(side_effect=[(first_empty, None, {}, None), (repaired_full, None, {}, None)])
        with (
            tempfile.TemporaryDirectory() as td,
            patch.object(council_manager, "load_council_config", return_value={"enabled": False}),
        ):
            out = self._run_dispatch(td, self._sample_packages(), model)
        self.assertEqual(model.call_count, 2)
        self.assertEqual(out["BTC-USDT-SWAP"]["decision"]["decision_source"], "model")
        self.assertEqual(out["BTC-USDT-SWAP"]["decision"]["summary_reason"], "无明确结构位")

        # When repair retry raises, fail-soft preserves original position_management rather than aborting cycle
        from scripts.brain.cycle_parts import normalize_position_management

        model_fail = MagicMock(side_effect=[(first_empty, None, {}, None), TimeoutError("repair timeout")])
        with (
            tempfile.TemporaryDirectory() as td,
            patch.object(council_manager, "load_council_config", return_value={"enabled": False}),
        ):
            out_fb = self._run_dispatch(
                td, self._sample_packages(), model_fail,
                active_inst_ids={"SOL-USDT-SWAP"},
                normalize_pm=normalize_position_management,
            )
            pm_saved = json.loads((Path(td) / "ai_position_management.json").read_text(encoding="utf-8"))
        self.assertEqual(model_fail.call_count, 2)
        self.assertIsNotNone(out_fb)
        self.assertEqual(out_fb["BTC-USDT-SWAP"]["decision"]["decision_source"], "omitted")
        self.assertEqual(pm_saved["instructions"][0]["action"], "CLOSE_MARKET")

    def test_historical_veto_preserves_candidate_and_side_order_semantics(self):
        from scripts.brain.veto import merge_veto_results
        from scripts.factors.strategy_rules import evaluate_rule_pool

        packages = self._sample_packages(trigger_sol=True)
        signals, _, _ = evaluate_rule_pool(packages, None, min_net_rr=1.2, max_gross_rr=5)
        reduced = merge_veto_results(signals, {
            "veto_reviews": {
                "SOL-USDT-SWAP": {"verdict": "REDUCE"},
                "BTC-USDT-SWAP": {"verdict": "APPROVE"},
            },
        }, packages)["decisions"]
        sol = reduced["SOL-USDT-SWAP"]
        self.assertEqual(sol["action"], "BUY_LONG")
        self.assertEqual(sol["dual_engine_setup"], SETUP_S4_BREAKOUT)
        self.assertEqual(sol["veto_risk_scale"], 0.5)
        self.assertEqual(sol["initial_tp"]["price"], sol["take_profit_price"])
        self.assertEqual(reduced["BTC-USDT-SWAP"]["action"], "WAIT")

        vetoed = merge_veto_results(signals, {
            "veto_reviews": {"SOL-USDT-SWAP": {"verdict": "VETO"}},
        }, packages)["decisions"]["SOL-USDT-SWAP"]
        self.assertEqual(vetoed["action"], "WAIT")
        self.assertEqual(vetoed["veto_verdict"], "VETO")

    def test_decisions_skip_legacy_shrinkage_and_calibration_deducts_full_cost_on_loss(self):
        # Cost fix: cost_r=0.2 on p_win=0.5, rr_gross=2.0 -> rr_net=1.8, loss_r=1.2 -> EV = 0.5*1.8 - 0.5*1.2 = +0.3
        rr_net, ev = calibration.net_expected_value_r(0.5, 2.0, fee_slip_r=0.2)
        self.assertAlmostEqual(rr_net, 1.8)
        self.assertAlmostEqual(ev, 0.3)

        # Dual engine skips shrinkage even with many losing historical trades in wrong 1H regime
        with tempfile.TemporaryDirectory() as td:
            Path(td, "trading_ledger.json").write_text(
                json.dumps([{"status": "closed", "inst": "SOL", "pnl": -15.0} for _ in range(15)]),
                encoding="utf-8",
            )
            pkg = self._sample_packages(trigger_sol=True)[1]
            cache = decisions.assemble_decision_cache(
                [pkg],
                {
                    "SOL-USDT-SWAP": {
                        "action": "BUY_LONG",
                        "confidence": 82.0,
                        "leverage": 3,
                        "entry_price": 155.0,
                        "take_profit_price": 209.0,
                        "stop_loss_price": 146.0,
                        "dual_engine_setup": SETUP_S4_BREAKOUT,
                        "trail_atr_mult": 3.5,
                        "atr_4h": 3.0,
                        "veto_verdict": "APPROVE",
                        "veto_risk_scale": 1.0,
                    }
                },
                set(),
                {},
                "2026-12-04 12:00:00",
                "ok",
                data_dir=td,
                max_leverage=3.0,
                min_leverage=2.0,
                safe_float=lambda v, df=0.0: float(v or df),
                get_system_version_tag=lambda: "v10",
                validate=lambda p, d, a, s: decisions.validate_and_filter_decision(p, d, a, s, safe_float=lambda v, df=0.0: float(v or df)),
            )
        self.assertEqual(cache["SOL-USDT-SWAP"]["decision"]["calibrated_confidence"], 82.0)
        self.assertEqual(cache["SOL-USDT-SWAP"]["decision"]["veto_risk_scale"], 1.0)

    def test_entry_risk_controls_use_btc_beta_and_veto_half_scale(self):
        base_f = {
            "instId": "SOL-USDT-SWAP", "atr": 1.0, "atr_1h": 1.0, "tier": "tier_2_momentum",
            "trend_4h_bullish": True, "trend_4h_bearish": False, "_dual_engine_setup": "S4_DONCHIAN_BREAKOUT",
            "relative_strength": {"btc_beta": 1.8}, "ctVal": 1.0,
            "position": {"avgPx": 100.0, "pos": "1.0", "side": "long"},
        }
        # AI-only entry controls use AI's risk_weight_r rather than legacy _veto_risk_scale.
        with patch.dict(os.environ, {
            "ASTRA_MAX_PORTFOLIO_OPEN_RISK_R": "5.0",
            "ASTRA_RISK_PER_TRADE_RATIO": "0.015",
            "ASTRA_MAX_RISK_PER_TRADE_USDT": "0",
            "ASTRA_MACRO_COUNTER_FILTER": "0",
        }):
            ok1, sz1, _m1, _ = entry_execution._apply_phase2b_entry_risk_controls(
                is_long=True, f=base_f, ai_conf=82.0,
                limit_px=150.0, sl_px=141.0, actual_sz=1.0, ai_margin=0.0, ai_lever=3.0,
                ct_val=1.0, step_sz=0.01, min_sz=0.01, usdt_available=10000.0, asset_margin_cap=2000.0,
                all_factors=[base_f], trackers={"SOL-USDT-SWAP_long": {"trailingStopPx": 90.0}}, is_scale_in=False,
                ai_decision={"risk_weight_r": 1.0},
            )
            ok2, sz2, _m2, _ = entry_execution._apply_phase2b_entry_risk_controls(
                is_long=True, f=base_f, ai_conf=82.0,
                limit_px=150.0, sl_px=141.0, actual_sz=1.0, ai_margin=0.0, ai_lever=3.0,
                ct_val=1.0, step_sz=0.01, min_sz=0.01, usdt_available=10000.0, asset_margin_cap=2000.0,
                all_factors=[base_f], trackers={"SOL-USDT-SWAP_long": {"trailingStopPx": 90.0}}, is_scale_in=False,
                ai_decision={"risk_weight_r": 0.5},
            )
        self.assertTrue(ok1 and ok2)
        self.assertAlmostEqual(sz2 / sz1, 0.5, delta=0.05)

    def test_240m_cadence_and_black_swan_trigger_filter(self):
        bj = dt.timezone(dt.timedelta(hours=8))
        with patch.dict(os.environ, {"ASTRA_AI_DECISION_INTERVAL_MINUTES": "240", "ASTRA_SESSION_FORCE": "0"}):
            self.assertFalse(aft._should_throttle_ai_cadence(dt.datetime(2026, 12, 4, 8, 5, tzinfo=bj))[0])
            self.assertTrue(aft._should_throttle_ai_cadence(dt.datetime(2026, 12, 4, 9, 0, tzinfo=bj))[0])
            self.assertTrue(aft._should_throttle_ai_cadence(dt.datetime(2026, 12, 4, 8, 30, tzinfo=bj))[0])

        snap = {
            "instruments": [
                {
                    "instId": "BTC-USDT-SWAP",
                    "market_regime": "VOL_SHOCK_CHAOS",
                    "composite_alpha_score": 55.0,
                    "trend_momentum": {"macro_4h_regime": "BULL", "rsi_zone": "BULL_PULLBACK_BUY"},
                    "volatility_channel": {"atr_1h_pct": 4.5},
                    "volume_profile": {"vwap_24h": 100.0},
                    "price": 100.0, "atr_1h": 2.0,
                }
            ]
        }
        with patch.dict(os.environ, {"ASTRA_AI_DECISION_INTERVAL_MINUTES": "240"}):
            res = trigger_scanner.scan_factor_triggers(
                snap, prev_state={"last_regimes": {"BTC-USDT-SWAP": "TREND_EXPANSION"}}, now_ts=1000.0
            )
        ttypes = {t["type"] for t in res["triggers"]}
        self.assertEqual(ttypes, {"btc_volatility_spike"})

    def test_self_evolution_min_trades_sample_gate(self):
        with tempfile.TemporaryDirectory() as td:
            rep = Path(td) / "report.json"
            mem_json = Path(td) / "mem.json"
            mem_md = Path(td) / "MEM.md"
            sample_trades = [
                {"inst": "BTC", "side": "long", "pnl": 10.0, "net_pnl": 9.0, "fee": 1.0, "status": "closed"}
                for _ in range(5)
            ]
            with patch.dict(os.environ, {"ASTRA_EVOLUTION_MIN_TRADES": "30"}), \
                 patch.object(sie, "DATA_DIR", td), \
                 patch.object(sie, "REPORT_JSON_FILE", str(rep)), \
                 patch.object(sie, "AI_MEMORY_FILE", str(mem_json)), \
                 patch.object(sie, "AI_MEMORY_MD_FILE", str(mem_md)), \
                 patch.object(sie, "EVOLUTION_LOCK_FILE", str(Path(td) / ".evo.lock")), \
                 patch.object(sie, "load_closed_trades", return_value=sample_trades), \
                 patch.object(sie, "call_llm_evolution_review", return_value={
                     "change_status": "REVISE",
                     "diagnosis_insights": ["5 trades look risky"],
                     "evolution_actions": ["wait"],
                     "asset_multipliers": {"BTC": 1.0},
                     "ai_long_term_memory": ["overfitted rule"],
                 }), \
                 patch("scripts.evolution_shield.read_trading_context", return_value=({"lessons": []}, "", [])), \
                 patch("scripts.evolution_shield.sync_markdown_mirror", return_value=True):
                result = sie.run_self_evolution(force=True)
        self.assertEqual(result["change_status"], "NO_CHANGE")
        self.assertTrue(any("样本门槛保护" in s for s in result["diagnosis_insights"]))

    def test_compute_4h_features_includes_adx_bb_width_vol_ratio_and_ema_spread(self):
        closes = [100.0 + (i * 0.4) + (1.5 if i % 2 == 0 else -0.5) for i in range(95)]
        raw = _make_4h_candles_chronological(closes, spreads=[1.2] * 95)
        feats = compute_4h_features(raw, exclude_live_bar=True)
        self.assertIsNotNone(feats["adx_4h"])
        self.assertGreater(feats["adx_4h"], 0.0)
        self.assertIsNotNone(feats["bb_width_4h_pct"])
        self.assertGreater(feats["bb_width_4h_pct"], 0.0)
        self.assertAlmostEqual(feats["vol_ratio_4h"], 1.0, places=2)
        self.assertIsNotNone(feats["ema_spread_4h_pct"])
        self.assertGreater(feats["ema_spread_4h_pct"], 0.0)

        # High ATR4H% (>= 6%) suppresses S5 falling-knife pullback
        s5_chaos = evaluate_dual_engine_signal(
            {
                "bars_4h": 95, "close_4h": 100.0, "atr_4h": 6.5, "atr_4h_pct": 6.5,
                "rsi_4h": 35.0, "ema21_4h": 105.0, "ema55_4h": 100.0,
                "ret_3d_pct": -3.0, "ret_14d_pct": 6.0,
                "donchian_high_60_4h": 120.0, "donchian_low_60_4h": 80.0,
            },
            price=100.0, precision=2,
        )
        self.assertFalse(s5_chaos["triggered"])
        self.assertIn("波动率过高", s5_chaos["summary_reason"])


if __name__ == "__main__":
    unittest.main()
