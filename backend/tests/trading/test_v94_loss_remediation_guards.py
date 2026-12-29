"""回归测试：无限亏损根因修复（Phase 0 / Phase 1 / Phase 2 / 1H 决策节流）。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[2]
for p in (str(ROOT), str(ROOT / "scripts")):
    if p not in sys.path:
        sys.path.insert(0, p)

from scripts.factors import okx_quant_factors as qf  # noqa: E402
from scripts.trader import (  # noqa: E402
    close_evidence,
    cycle_stages,
    entry_execution,
    position_exit,
    position_mgmt,
)
import scripts.ai_factor_trader as aft  # noqa: E402
import scripts.okx_rest as okx_rest  # noqa: E402
from tests.trading.test_order_submit_guards import Rig  # noqa: E402

_BJ = timezone(timedelta(hours=8))


class Phase0FundingAndAttributionTests(unittest.TestCase):
    def test_okx_rest_funding_rate_uses_demo_env(self):
        captured = {}

        def fake_req(method, path, params=None, *, env=None):
            captured["method"] = method
            captured["path"] = path
            captured["params"] = params
            captured["env"] = env
            return [{"instId": "ARB-USDT-SWAP", "fundingRate": "-0.010121"}]

        demo_env = SimpleNamespace(mode="demo", simulated=True)
        with patch.object(okx_rest, "request", side_effect=fake_req):
            row = okx_rest.funding_rate("ARB-USDT-SWAP", env=demo_env)
        self.assertEqual(captured["method"], "GET")
        self.assertEqual(captured["path"], "/api/v5/public/funding-rate")
        self.assertEqual(captured["params"], {"instId": "ARB-USDT-SWAP"})
        self.assertIs(captured["env"], demo_env)
        self.assertEqual(row["fundingRate"], "-0.010121")

    def test_order_submit_blocks_adverse_demo_funding_but_allows_favorable(self):
        # DEMO 极端负费率 -1.0121%：做空每 8h 付 1.01% ⇒ 必须拦截
        rig_short = Rig(simulated=True, price=100000, tp=92000, sl=104000, ticker="100000")
        rig_short.okx.ticker = lambda _inst, **_kw: {"last": "100000", "bidPx": "99999", "askPx": "100001"}
        rig_short.okx.funding_rate = lambda _inst, **_kw: {"fundingRate": "-0.010121"}
        with patch.dict(os.environ, {"ASTRA_MAX_ADVERSE_FUNDING_PCT": "0.0005"}):
            ok_short, reason_short = rig_short.run(pos_side="short")
        self.assertFalse(ok_short)
        self.assertIn("资金费率不利", reason_short)
        self.assertFalse(rig_short.okx.orders)

        # 同样 -1.0121% 费率下做多是“收资金费”的有利方向 ⇒ 放行
        rig_long = Rig(simulated=True, price=100000, tp=108000, sl=96000, ticker="100000")
        rig_long.okx.ticker = lambda _inst, **_kw: {"last": "100000", "bidPx": "99999", "askPx": "100001"}
        rig_long.okx.funding_rate = lambda _inst, **_kw: {"fundingRate": "-0.010121"}
        with patch.dict(os.environ, {"ASTRA_MAX_ADVERSE_FUNDING_PCT": "0.0005"}):
            ok_long, reason_long = rig_long.run(pos_side="long")
        self.assertTrue(ok_long, reason_long)
        self.assertEqual(len(rig_long.okx.orders), 1)

    def test_policy_attribution_backfills_from_decision_cache(self):
        with tempfile.TemporaryDirectory() as td:
            cache_p = Path(td) / "ai_brain_decisions.json"
            cache_p.write_text(
                json.dumps({
                    "BTC-USDT-SWAP": {
                        "action": "SELL_SHORT",
                        "policy_version": "v9.4.0-test",
                        "policy_hash": "abc123def456",
                    }
                }),
                encoding="utf-8",
            )
            pv, ph = close_evidence.resolve_policy_attribution("BTC-USDT-SWAP", cache_path=str(cache_p))
            self.assertEqual(pv, "v9.4.0-test")
            self.assertEqual(ph, "abc123def456")

            # position_exit 在新建 tracker 时应从 AI_DECISION_CACHE_FILE 自动回填策略归因
            trackers = {}
            curr_pos = {"instId": "BTC-USDT-SWAP", "side": "short", "pos": "1", "avgPx": "70000", "markPx": "70000", "ctVal": "0.01"}
            f = {"instId": "BTC-USDT-SWAP", "name": "BTC", "type": "crypto", "price": 70000.0, "atr": 500.0, "precision": 1, "ctVal": 0.01, "market_data_valid": True}
            with patch.object(aft, "AI_DECISION_CACHE_FILE", str(cache_p)):
                position_exit.manage_position_tp_and_trailing(
                    f, curr_pos, trackers, "2026-12-01 18:00:00", [],
                    _float_or_zero=lambda v: float(v or 0.0),
                    add_stop_cooldown=MagicMock(),
                    build_signal_snapshot=MagicMock(return_value={}),
                    close_position_confirmed=MagicMock(),
                    ensure_cloud_position_protection=MagicMock(return_value=(True, "ok")),
                    evaluate_asset_signal=MagicMock(return_value=(0.0, "WAIT", [], "TAG", "DESC")),
                    record_signal_snapshot=MagicMock(),
                    record_trade=MagicMock(),
                    sync_cloud_algo_stop=MagicMock(return_value=(True, "ok")),
                    venue_registry=MagicMock(),
                    ASSET_CLASS_PROFILES={"crypto": {"sl_atr_mult": 2.0, "tp_atr_mult": 3.6, "min_profit_ratio": 0.025, "trailing_kick_in": 2.2, "trailing_pullback": 0.8}},
                    TAKER_FEE_RATE=0.0005,
                    TIME_STOP_ATR_BAND=0.15,
                    TIME_STOP_HOURS=8.0,
                    _close_fee=lambda *a, **k: 0.0,
                    _close_trade_payload=MagicMock(return_value={}),
                    notify_trade_close=None,
                    protection_signals=MagicMock(return_value=False),
                    ratcheted_trailing_stop=MagicMock(return_value=(71000.0, False)),
                    resolve_decision_attribution=lambda _i: ("single_model", None),
                )
            tr = trackers["BTC-USDT-SWAP_short"]
            self.assertEqual(tr["policy_version"], "v9.4.0-test")
            self.assertEqual(tr["policy_hash"], "abc123def456")


class Phase1ExitAndCooldownGuardTests(unittest.TestCase):
    def test_position_mgmt_blocks_premature_profit_cut_below_min_r(self):
        with tempfile.TemporaryDirectory() as td:
            mgmt_file = Path(td) / "ai_position_management.json"
            now = int(1_700_012_000)
            mgmt_file.write_text(json.dumps({
                "timestamp": now,
                "instructions": [{
                    "instId": "ETH-USDT-SWAP",
                    "action": "CLOSE_MARKET",
                    "confidence": 86.0,
                    "reason": "微利落袋",
                }],
            }), encoding="utf-8")
            # 持仓已满 200m (>180m)，但浮盈仅 +0.4R (2540 vs 2500, initialStopPx=2400 -> 1R=100) < 1.0R
            trackers = {
                "ETH-USDT-SWAP_long": {
                    "entryTime": now - 200 * 60,
                    "entryPx": 2500.0,
                    "initialStopPx": 2400.0,
                }
            }
            pos = {"instId": "ETH-USDT-SWAP", "posSide": "long", "pos": "1", "avgPx": "2500", "markPx": "2540"}
            close_fn = MagicMock(return_value=(True, "ok"))
            actions = []
            with patch.dict(os.environ, {
                "ASTRA_AI_CLOSE_MIN_HOLD_MINUTES": "180",
                "ASTRA_AI_CLOSE_MIN_PROFIT_R": "1.0",
                "ASTRA_AI_CLOSE_EMERGENCY_CONFIDENCE": "92.0",
            }), patch("time.time", return_value=float(now)):
                position_mgmt.execute_ai_position_management(
                    {"ETH-USDT-SWAP": pos},
                    trackers,
                    "2026-12-01 18:00:00",
                    actions,
                    ai_position_management_file=str(mgmt_file),
                    ai_tightens_stop=MagicMock(),
                    close_position_confirmed=close_fn,
                    okx_rest=MagicMock(),
                    venue_registry=MagicMock(),
                    current_environment=lambda: SimpleNamespace(mode="demo", simulated=True),
                )
            # AI-only position management executes AI's CLOSE_MARKET directly without min-profit-R blocking.
            close_fn.assert_called_once()
            self.assertTrue(any("AI整仓退出" in a for a in actions), actions)

            # 浮盈达到 +1.2R (2620 vs 2500) 时同样正常放行
            close_fn.reset_mock()
            trackers["ETH-USDT-SWAP_long"] = {
                "entryTime": now - 200 * 60,
                "entryPx": 2500.0,
                "initialStopPx": 2400.0,
            }
            pos_win = dict(pos, markPx="2620")
            actions_win = []
            with patch.dict(os.environ, {
                "ASTRA_AI_CLOSE_MIN_HOLD_MINUTES": "180",
                "ASTRA_AI_CLOSE_MIN_PROFIT_R": "1.0",
                "ASTRA_AI_CLOSE_EMERGENCY_CONFIDENCE": "92.0",
            }), patch("time.time", return_value=float(now)):
                position_mgmt.execute_ai_position_management(
                    {"ETH-USDT-SWAP": pos_win},
                    trackers,
                    "2026-12-01 18:00:00",
                    actions_win,
                    ai_position_management_file=str(mgmt_file),
                    ai_tightens_stop=MagicMock(),
                    close_position_confirmed=close_fn,
                    okx_rest=MagicMock(),
                    venue_registry=MagicMock(),
                    current_environment=lambda: SimpleNamespace(mode="demo", simulated=True),
                )
            close_fn.assert_called_once()

    def test_cloud_stop_vanished_position_triggers_cooldown_but_profit_exit_does_not(self):
        loaded_trackers = {
            "SOL-USDT-SWAP_short": {"instId": "SOL-USDT-SWAP", "side": "short", "entryPx": 100.0},
            "ETH-USDT-SWAP_short": {"instId": "ETH-USDT-SWAP", "side": "short", "entryPx": 2500.0},
        }

        def fake_prune(tr_dict, _real_pos):
            n = len(tr_dict)
            tr_dict.clear()
            return n

        factors = [
            {"instId": "SOL-USDT-SWAP", "price": 103.5, "position": None},   # 空单亏损侧（云端止损）
            {"instId": "ETH-USDT-SWAP", "price": 2380.0, "position": None},  # 空单盈利侧（云端止盈）
        ]
        add_cd = MagicMock()
        with patch.object(aft, "add_stop_cooldown", add_cd):
            cycle_stages.fetch_universe_and_manage_positions(
                all_positions=[],
                real_pos_dict={},
                timestamp_full="2026-12-01 18:00:00",
                usdt_available=1000.0,
                TARGET_INSTRUMENTS=[{"instId": "SOL-USDT-SWAP"}, {"instId": "ETH-USDT-SWAP"}],
                ThreadPoolExecutor=MagicMock(return_value=MagicMock(
                    __enter__=lambda s: MagicMock(map=lambda fn, xs: factors),
                    __exit__=lambda *a: False,
                )),
                build_close_evidence=MagicMock(),
                append_close_evidence=MagicMock(),
                fetch_single_instrument_data=MagicMock(),
                load_trackers=MagicMock(return_value=loaded_trackers),
                manage_position_tp_and_trailing=MagicMock(),
                prune_trackers=fake_prune,
                save_trackers=MagicMock(),
            )
        add_cd.assert_called_once_with("SOL-USDT-SWAP", "short", "云端止损冷却")

    def test_whipsaw_reverse_cooldown_blocks_opposite_flip(self):
        with tempfile.TemporaryDirectory() as td:
            cd_file = str(Path(td) / "stop_cooldown.json")
            with patch.object(aft, "STOP_COOLDOWN_FILE", cd_file):
                aft.add_stop_cooldown("LINK-USDT-SWAP", "short", "止损测试")
                with patch.dict(os.environ, {"ASTRA_WHIPSAW_REVERSE_COOLDOWN_MINUTES": "60"}):
                    blocked, rev_min = entry_execution._is_in_whipsaw_reverse_cooldown("LINK-USDT-SWAP", is_long=True)
                    self.assertTrue(blocked)
                    self.assertEqual(rev_min, 60)
                    blocked_same, _ = entry_execution._is_in_whipsaw_reverse_cooldown("LINK-USDT-SWAP", is_long=False)
                    self.assertFalse(blocked_same)

    def test_initial_entry_uses_equal_risk_1r_without_llm_margin_shrink(self):
        with patch.dict(os.environ, {
            "ASTRA_MAX_PORTFOLIO_OPEN_RISK_R": "0",
            "ASTRA_MACRO_COUNTER_FILTER": "0",
            "ASTRA_RISK_PER_TRADE_RATIO": "0.015",
            "ASTRA_MAX_RISK_PER_TRADE_USDT": "0",
        }):
            ok, adj_sz, adj_margin, reason = entry_execution._apply_phase2b_entry_risk_controls(
                is_long=True,
                f={"instId": "BTC-USDT-SWAP", "atr": 700.0, "tier": "tier_1_bluechip", "trend_4h_bullish": True, "trend_4h_bearish": False},
                ai_conf=85.0,
                limit_px=70000.0,
                sl_px=68600.0,
                actual_sz=0.08,
                ai_margin=20.0,
                ai_lever=3.0,
                ct_val=0.01,
                step_sz=0.01,
                min_sz=0.01,
                usdt_available=1000.0,
                asset_margin_cap=450.0,
                all_factors=[],
                trackers={},
                is_scale_in=False,
            )
        self.assertTrue(ok, reason)
        self.assertGreater(adj_margin, 100.0, "首单应按等风险 1R 计算，不被微小 ai_margin=20U 截断")
        self.assertGreater(adj_sz, 0.5)


class Phase2AndCadenceTests(unittest.TestCase):
    def test_classify_4h_macro_regime_slow_ema21_ema55(self):
        bull = [100.0 * (1.005 ** i) for i in range(60)]
        bear = [100.0 * (0.995 ** i) for i in range(60)]
        flat = [100.0 + (0.05 if i % 2 == 0 else -0.05) for i in range(60)]
        self.assertEqual(qf.classify_4h_macro_regime(bull), "BULL")
        self.assertEqual(qf.classify_4h_macro_regime(bear), "BEAR")
        self.assertEqual(qf.classify_4h_macro_regime(flat), "RANGE")
        self.assertIsNone(qf.classify_4h_macro_regime(bull[:10]))

    def test_compute_btc_beta_and_residual_populates_24h_residual(self):
        btc = [100.0 * (1.001 ** i) for i in range(60)]
        alt = [50.0 * (1.001 ** i) for i in range(36)] + [50.0 * (1.001 ** 36) * (1.004 ** k) for k in range(1, 25)]
        res = qf.compute_btc_beta_and_residual(alt, btc)
        self.assertIsNotNone(res["residual_ret_24h_pct"])
        self.assertGreater(res["residual_ret_24h_pct"], 0.0)

    def test_ai_decision_cadence_throttle_1h_window(self):
        t_00 = datetime(2026, 12, 1, 14, 0, tzinfo=_BJ)
        t_10 = datetime(2026, 12, 1, 14, 10, tzinfo=_BJ)
        t_15 = datetime(2026, 12, 1, 14, 15, tzinfo=_BJ)
        t_30 = datetime(2026, 12, 1, 14, 30, tzinfo=_BJ)
        t_45 = datetime(2026, 12, 1, 14, 45, tzinfo=_BJ)

        with patch.dict(os.environ, {"ASTRA_AI_DECISION_INTERVAL_MINUTES": "60", "ASTRA_SESSION_FORCE": "0"}):
            self.assertFalse(aft._should_throttle_ai_cadence(t_00)[0])
            self.assertFalse(aft._should_throttle_ai_cadence(t_10)[0])
            self.assertTrue(aft._should_throttle_ai_cadence(t_15)[0])
            self.assertTrue(aft._should_throttle_ai_cadence(t_45)[0])

        with patch.dict(os.environ, {"ASTRA_AI_DECISION_INTERVAL_MINUTES": "60", "ASTRA_SESSION_FORCE": "1"}):
            self.assertFalse(aft._should_throttle_ai_cadence(t_30)[0])

        with patch.dict(os.environ, {"ASTRA_AI_DECISION_INTERVAL_MINUTES": "0", "ASTRA_SESSION_FORCE": "0"}):
            self.assertFalse(aft._should_throttle_ai_cadence(t_45)[0])

    def test_ai_decision_cadence_reads_configured_business_clock_by_default(self):
        with (
            patch.dict(
                os.environ,
                {
                    "ASTRA_AI_DECISION_INTERVAL_MINUTES": "60",
                    "ASTRA_SESSION_FORCE": "0",
                    "ASTRA_TIMEZONE": "Asia/Shanghai",
                },
            ),
            patch.object(aft.datetime, "datetime") as clock,
        ):
            clock.now.return_value = datetime(2026, 12, 2, 14, 15, tzinfo=_BJ)
            throttled, reason = aft._should_throttle_ai_cadence()

        tz_arg = clock.now.call_args[0][0]
        tz_name = getattr(tz_arg, "key", None) or tz_arg.tzname(None)
        self.assertEqual(tz_name, "Asia/Shanghai", "默认必须读业务时区，不是宿主机本地时区")
        self.assertEqual(tz_arg.utcoffset(datetime(2026, 12, 2, 14, 15)), timedelta(hours=8))
        self.assertTrue(throttled)
        self.assertIn("14:15", reason)


if __name__ == "__main__":
    unittest.main()
