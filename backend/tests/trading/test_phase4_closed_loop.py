"""Phase 4 闭环进化验证：自学习投委会、结构化进化记忆、混合乘数、Walk-Forward 与 Ops Agent 工具链。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from astra_backend.agent import proposals, tools_read, tools_verify
from astra_backend.council import attribution, consensus, debate
from astra_gateway import scheduler
from scripts import evolution_shield as es
from scripts.evolution import lesson_health, review_context
from scripts.evolution_shield import audit_proposed_lesson


class Phase4ClosedLoopTests(unittest.TestCase):
    def test_council_json_quotes_signed_net_consensus_and_dynamic_weights(self):
        json_proposal = json.dumps({
            "quotes": [
                {"symbol": "BTC-USDT-SWAP", "action": "BUY_LONG", "entry_price": 80000, "stop_loss": 78000, "take_profit": 84000, "margin": 100, "confidence": 80, "reason": "结构突破"},
                {"symbol": "ETH-USDT-SWAP", "action": "SELL_SHORT", "entry_price": 3000, "stop_loss": 3100, "take_profit": 2800, "margin": 100, "confidence": 60, "reason": "受阻回落"},
            ]
        })
        parsed = consensus.parse_trader_quote_table(json_proposal)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["action"], "BUY_LONG")

        roles = {"trader_trend": {"name": "A", "weight": 0.5}, "trader_momentum": {"name": "B", "weight": 0.5}}
        sym_cons = consensus.calculate_symbol_consensus(
            "BTC-USDT-SWAP",
            {
                "trader_trend": {"action": "BUY_LONG", "confidence": 80},
                "trader_momentum": {"action": "SELL_SHORT", "confidence": 40},
            },
            roles,
        )
        # (0.5 * +0.8 + 0.5 * -0.4) / 1.0 = +0.20
        self.assertAlmostEqual(sym_cons["net_consensus_score"], 0.2, places=3)

        # 席位归因 + 动态权重 + 反事实命中率
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            ledger = [
                {"adopted_role": "trader_trend", "net_pnl": 50.0, "market_regime": "TREND_EXPANSION"}
                for _ in range(12)
            ] + [
                {"adopted_role": "trader_momentum", "net_pnl": -30.0, "market_regime": "CHOP_MEAN_REVERSION"}
                for _ in range(12)
            ]
            (tdir / "trading_ledger.json").write_text(json.dumps(ledger), encoding="utf-8")
            hist = [
                {
                    "top_opportunities": [{"instId": "BTC-USDT-SWAP", "price": 70000.0, "council_adopted": "trader_trend"}],
                    "council_transcript": {
                        "consensus_metrics": {
                            "by_symbol": {
                                "BTC-USDT-SWAP": {
                                    "seat_details": [
                                        {"role_id": "trader_quant", "action": "BUY_LONG"}
                                    ]
                                }
                            }
                        }
                    },
                },
                {
                    "top_opportunities": [{"instId": "BTC-USDT-SWAP", "price": 71400.0, "council_adopted": "trader_trend"}],
                },
            ]
            (tdir / "ai_brain_history.json").write_text(json.dumps(hist), encoding="utf-8")
            perf = attribution.compute_council_seat_performance(tdir)
            self.assertGreater(perf["recommended_weights"]["trader_trend"], perf["recommended_weights"]["trader_momentum"])
            self.assertEqual(perf["roles"]["trader_quant"]["counterfactual"]["hit_rate_pct"], 100.0)
            self.assertIn("trader_trend", attribution.format_seat_scorecard(perf))

    def test_council_disputed_slice_and_cio_fallback_enabled(self):
        import inspect

        src = inspect.getsource(debate.execute_council_debate)
        self.assertIn("allow_fallback=True", src)
        self.assertIn("dispute_bases", src)

    def test_evolution_probation_elastic_ttl_context_memory_and_hybrid_mults(self):
        # 试用期(probation)规则最多占 2 个注入名额；情境匹配优先；健康度高延寿 21d、低缩 4d
        lessons = [
            es._new_lesson("【BTC】BTC 趋势多头回踩 VWAP 价值区缩量企稳再考虑做多，禁止放宽止损", 12, initial_status="active", health_score=80.0),
            es._new_lesson("【试用1】SOL 震荡区间均值回归低吸规则条目示例文本", 5, initial_status="probation", health_score=95.0),
            es._new_lesson("【试用2】ETH 震荡区间均值回归高空规则条目示例文本", 5, initial_status="probation", health_score=94.0),
            es._new_lesson("【试用3】DOGE 震荡区间均值回归规则条目示例文本占位", 5, initial_status="probation", health_score=93.0),
        ]
        # 校验结构化元数据提取与审核
        self.assertIn("BTC", lessons[0]["symbols"])
        self.assertIn("TREND_EXPANSION", lessons[0]["regimes"])
        ok_aud, _ = audit_proposed_lesson(lessons[0]["rule_text"], sample_size=5)
        self.assertTrue(ok_aud)

        rendered = es.render_lessons(lessons, context={"symbols": ["BTC"], "regimes": ["TREND_EXPANSION"]})
        self.assertIn("BTC 趋势多头", rendered)
        # 第 3 条试用期规则被试用配额(2)上限挡在外面
        self.assertEqual(rendered.count("试用"), 2)

        # 弹性 TTL 与 probation 晋升（24 笔稳健盈利使收缩后健康分 >= 75，延寿至 21d 并转正）
        trades = [{"inst": "BTC", "side": "long", "net_pnl": 25.0, "status": "closed"} for _ in range(24)]
        prob_item = es._new_lesson("【BTC】BTC 多头回踩吸筹测试晋升规则条目", 24, initial_status="probation", health_score=60.0)
        updated, _ = lesson_health.refresh_lesson_health([prob_item], closed_trades=trades, min_sample=10)
        self.assertEqual(updated[0]["ttl_days"], 21)
        self.assertEqual(updated[0]["status"], "active")

        # 混合定量乘数：即使 LLM 给 1.0，正期望高胜率样本仍驱动上调 > 1.0
        obs_trades = [
            {"inst": "BTC-USDT-SWAP", "side": "long", "snapshot_observability": "DYNAMICS_OBSERVED", "position_id": f"p{i}", "pnl": 30.0}
            for i in range(12)
        ]
        mults = review_context.normalize_asset_multipliers(
            TARGET_INSTRUMENTS=["BTC-USDT-SWAP"],
            clamp=lambda v, lo, hi, d=1.0: max(lo, min(hi, float(v or d))),
            llm_review={"asset_multipliers": {"BTC-USDT-SWAP": 1.0}},
            closed_trades=obs_trades,
        )
        self.assertGreater(mults["BTC-USDT-SWAP"], 1.05)

    def test_scheduler_history_ingest_and_ops_agent_tools(self):
        job_names = {j.name: j for j in scheduler.current_jobs()}
        self.assertIn("history_ingest", job_names)
        self.assertIn("--incremental", job_names["history_ingest"].args)

        # Agent Read tool: inspect_evolution_and_shadow + Agent Verify: PointInTimeReplayEngine
        with patch("astra_backend.agent.tools_read._read_data_json", side_effect=[
            {"change_status": "APPEND", "exit_quality": {"sample_size": 10}, "shadow_eval": {"delta_expectancy_r": 0.12}},
            {"multipliers": {"BTC-USDT-SWAP": 1.15}},
            {"recommendation": {"delta_expectancy_r": 0.12}},
        ]):
            ev_res = tools_read.execute_read_tool("inspect_evolution_and_shadow", {})
        self.assertEqual(ev_res["change_status"], "APPEND")
        self.assertEqual(ev_res["asset_multipliers"]["BTC-USDT-SWAP"], 1.15)

        # Verify backtest_risk_comparison uses PointInTimeReplayEngine+WalkForward when >=60 bars provided
        candles = [
            [1700000000000 + i * 3600_000, 100.0 + (i % 7) - 3, 102.0 + (i % 7) - 3, 98.0 + (i % 7) - 3, 100.5 + (i % 7) - 2, 1000.0]
            for i in range(90)
        ]
        res_var = tools_verify._run_portfolio_variant({"BTC-USDT-SWAP": candles}, {"ASTRA_RISK_PER_TRADE_RATIO": 0.02, "ASTRA_MIN_ENTRY_CONFIDENCE": 68.0, "ASTRA_MIN_RISK_REWARD": 2.0})
        self.assertEqual(res_var["engine"], "PointInTimeReplayEngine+WalkForward")

        # Verify rollback_proposal restores instruments_full & timeout=240
        import inspect
        self.assertIn("timeout=240", inspect.getsource(proposals._apply_single_item))
        with patch("scripts.instrument_pool.save_instruments") as mock_save:
            fake_store = type("_S", (), {
                "get_proposal": lambda _s, _pid: {
                    "id": _pid,
                    "session_id": "s1",
                    "status": "applied",
                    "snapshot_hash": "",
                    "pre_state": {"instruments_full": [{"instId": "BTC-USDT-SWAP"}]},
                    "applied_result": {},
                },
                "update_proposal": lambda _s, pid, st, applied_result=None, actor=None: {"id": pid, "status": st, "applied_result": applied_result},
            })()
            with patch("astra_backend.agent.proposals.build_state_summary", return_value={}):
                with patch("astra_backend.agent.proposals.audit_record"):
                    rb = proposals.rollback_proposal(fake_store, "prop-1", "tester")
        self.assertTrue(rb["ok"])
        mock_save.assert_called_once_with([{"instId": "BTC-USDT-SWAP"}])


if __name__ == "__main__":
    unittest.main()
