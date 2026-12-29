"""Phase 2B end-to-end offline tests: atomic execution chain, clOrdId idempotency,
Stage 5 re-eval, MTM circuit breaker, watchdogs, and gateway scheduling."""
from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
import time
import types
import unittest
import urllib.error
from pathlib import Path
from typing import Any, Dict
from unittest import mock

import pytest

from astra_backend.execution import circuit_breaker as cb_backend
from astra_backend.execution.cooldowns import add_stop_cooldown, is_in_stop_cooldown
from astra_backend.risk_reservation import RiskReservationManager
from astra_backend.strategy_workbench import StrategyDraft, freeze_draft
from astra_backend.trace_store import TraceStore
from astra_gateway.scheduler import JOBS, GatewayScheduler
from astra_gateway.store import GatewayStore
from scripts import event_sentinel, okx_rest, protection_watchdog
from scripts.brain import dispatch as brain_dispatch
from scripts.brain.stage5_reeval import (
    load_fresh_reversal_watches,
    run_stage5_reversal_reeval,
)
from scripts.trader import (
    circuit_guard,
    cloud_protection,
    entry_execution,
    order_lifecycle,
    order_submit,
    position_mgmt,
    reservation_reconcile,
    tp_sync,
)
from scripts.venues import binance_rest, gate_rest


def _dummy_env(mode: str = "demo", simulated: bool | None = None):
    if simulated is None:
        simulated = mode == "demo"
    return types.SimpleNamespace(
        mode=mode,
        simulated=simulated,
        base_url="https://www.okx.com",
        api_key="k",
        secret_key="s",
        passphrase="p",
    )


class WorkbenchAndDispatchTests(unittest.TestCase):
    def test_strategy_draft_phase2b_fields_and_non_discretionary_guard(self):
        with pytest.raises(ValueError):
            StrategyDraft(
                name="Rules Invalid",
                mode="rules",
                counter_4h_policy="llm_decides",
            )
        with pytest.raises(ValueError):
            StrategyDraft(
                name="Rules Wakeup Invalid",
                mode="rules",
                wakeup_policy={"enabled": True},
            )
        draft = StrategyDraft(
            name="V2 Strategy",
            mode="llm_portfolio_v2",
            position_handoff="adopt_existing",
            wakeup_policy={"cooldown_seconds": 300, "max_per_hour": 3},
        )
        fake_rt = {
            "id": "m1", "model": "mock", "provider": "openai",
            "api_format": "openai_chat", "base_url": "http://localhost",
            "api_key": "test-key", "reasoning_effort": "low",
        }
        with mock.patch("astra_backend.llm_manager.get_active_llm_runtime", return_value=fake_rt):
            frozen = freeze_draft(draft)
        self.assertEqual(frozen["position_handoff"], "adopt_existing")
        self.assertEqual(frozen["counter_4h_policy"], "llm_decides")
        self.assertEqual(frozen["schema_version"], "llm_portfolio_v2")
        self.assertEqual(frozen["wakeup_policy"]["max_per_hour"], 3)

    def test_dispatch_propagates_handoff_and_event_wakeup_trace(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db_path = Path(tmp) / "trace.db"
            trace_store = TraceStore(db_path)
            pm_file = os.path.join(tmp, "pm.json")
            cache_file = os.path.join(tmp, "cache.json")
            hist_file = os.path.join(tmp, "history.json")
            decisions = {
                "BTC-USDT-SWAP": {
                    "action": "BUY_LONG",
                    "confidence": 82,
                    "calibrated_confidence": 80,
                    "portfolio_rank": 1,
                    "execution_style": "post_only_maker",
                    "risk_weight_r": 0.9,
                    "entry_price": 65000.0,
                    "stop_loss_price": 63500.0,
                    "take_profit_price": 69000.0,
                    "net_rr_after_cost": 2.4,
                    "edge_cost_multiple": 4.0,
                    "playbook": "squeeze_breakout",
                    "thesis": "Breakout",
                    "thesis_card": {
                        "thesis_summary": "Breakout",
                        "invalidation_condition": "close below 60000",
                    },
                }
            }
            strat = {
                "id": "v2-test",
                "mode": "llm_portfolio_v2",
                "schema_version": "llm_portfolio_v2",
                "position_handoff": "adopt_existing",
                "counter_4h_policy": "llm_decides",
                "exit_policy": "managed",
            }
            wrote_files = {}

            def _write_json(path, payload):
                wrote_files[path] = payload
                with open(path, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh)

            telemetry = types.SimpleNamespace(finish=lambda *a, **kw: None)
            with (
                mock.patch.dict(os.environ, {"ASTRA_EVENT_WAKEUP_REASON": "BTC-USDT-SWAP:squeeze_breakout"}),
                mock.patch("astra_backend.trace_store.get_trace_store", return_value=trace_store),
                mock.patch("astra_backend.council_manager.load_council_config", return_value={"enabled": False}),
            ):
                std_cache = brain_dispatch.dispatch_llm_and_persist_decisions(
                    AI_DECISION_CACHE_FILE=cache_file,
                    AI_DECISION_HISTORY_FILE=hist_file,
                    AI_POSITION_MANAGEMENT_FILE=pm_file,
                    Any=Any,
                    Dict=Dict,
                    _build_effective_prompt_text=lambda **kw: kw["prompt"],
                    _build_history_record=lambda **kw: {"ok": True},
                    _normalize_position_management=lambda items, active_ids, **kw: list(items),
                    _record_cycle_health=lambda *a, **kw: None,
                    active_inst_ids=[],
                    active_position_sides={},
                    api_format="openai_chat",
                    api_key="test-key",
                    assemble_decision_cache=lambda **kw: {
                        k: {"decision": dict(v), "timestamp": int(time.time())}
                        for k, v in kw["decisions_dict"].items()
                    },
                    atomic_write_json=_write_json,
                    base_url="http://localhost",
                    effective_system_prompt="sys",
                    effort="low",
                    execute_brain_pending_cancels=lambda items: None,
                    execute_llm_request=lambda **kw: (
                        json.dumps({
                            "schema_version": "llm_portfolio_v2",
                            "decisions": decisions,
                            "position_management": [],
                            "regime_conflicts": [],
                            "macro_assessment": "bullish",
                        }),
                        None,
                        {"total_tokens": 100},
                        None,
                    ),
                    json=json,
                    model_name="mock-model",
                    os=os,
                    packages=[{"instId": "BTC-USDT-SWAP", "price": 65000, "market_regime": "SQUEEZE_BREAKOUT"}],
                    policy_hash="hash1",
                    policy_snapshot={},
                    policy_summary="sum",
                    policy_version="v2",
                    prompt="user",
                    repair_json_object=lambda content: (json.loads(content), {}),
                    runtime_context={"usdt_available": 10000.0},
                    safe_float=lambda v, d=0.0: float(v) if v is not None else d,
                    telemetry=telemetry,
                    thinking_timeout=30,
                    time=time,
                    time_str="2026-12-06 12:00:00",
                    urllib=None,
                    strategy=strat,
                )
            dec = std_cache["BTC-USDT-SWAP"]["decision"]
            self.assertEqual(dec["schema_version"], "llm_portfolio_v2")
            self.assertEqual(dec["position_handoff"], "adopt_existing")
            self.assertEqual(dec["counter_4h_policy"], "llm_decides")
            self.assertEqual(dec["execution_style"], "post_only_maker")
            self.assertEqual(wrote_files[pm_file]["position_handoff"], "adopt_existing")
            self.assertEqual(wrote_files[pm_file]["strategy_exit_policy"], strat["exit_policy"])
            row = trace_store._connect().execute(  # noqa: SLF001
                "SELECT trigger_type FROM decision_cycles WHERE cycle_id = ?",
                (dec["cycle_id"],),
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], "event_wakeup")
            trace_store.close() if hasattr(trace_store, "close") else None


class PositionMgmtAndAlgoRemapTests(unittest.TestCase):
    def test_adopt_existing_reduce_partial_close_market_and_update_sl_remap(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            pm_file = os.path.join(tmp, "pm.json")
            watch_file = os.path.join(tmp, "reversal_watch.json")
            db_path = Path(tmp) / "trace.db"
            trace_store = TraceStore(db_path)

            with open(pm_file, "w", encoding="utf-8") as fh:
                json.dump({
                    "timestamp": int(dt.datetime.now(dt.timezone.utc).timestamp()),
                    "strategy_version": "v2-new",
                    "schema_version": "llm_portfolio_v2",
                    "position_handoff": "adopt_existing",
                    "cycle_id": "cyc-pm-1",
                    "instructions": [
                        {
                            "instId": "BTC-USDT-SWAP",
                            "action": "REDUCE_PARTIAL",
                            "reduce_pct": 0.5,
                            "confidence": 90,
                            "reason": "Trim at resistance",
                        },
                        {
                            "instId": "ETH-USDT-SWAP",
                            "action": "CLOSE_MARKET",
                            "confidence": 92,
                            "invalidation_triggered": True,
                            "reason": "4H thesis invalidated",
                        },
                        {
                            "instId": "SOL-USDT-SWAP",
                            "action": "UPDATE_SL",
                            "suggested_sl_price": 148.0,
                            "confidence": 90,
                            "reason": "Tighten SL",
                        },
                    ],
                }, fh)

            real_pos = {
                "BTC-USDT-SWAP": {
                    "instId": "BTC-USDT-SWAP", "posSide": "long", "pos": 10.0,
                    "minSz": 1.0, "lotSz": 1.0, "markPx": 66000.0, "venue": "okx",
                },
                "ETH-USDT-SWAP": {
                    "instId": "ETH-USDT-SWAP", "posSide": "long", "pos": 4.0,
                    "minSz": 1.0, "lotSz": 1.0, "markPx": 3100.0, "venue": "okx",
                },
                "SOL-USDT-SWAP": {
                    "instId": "SOL-USDT-SWAP", "posSide": "short", "pos": 5.0,
                    "minSz": 1.0, "lotSz": 1.0, "markPx": 142.0, "venue": "okx",
                },
            }
            trackers = {
                "BTC-USDT-SWAP_long": {
                    "strategy_version": "v1-old",
                    "entryPx": 63000.0,
                    "takeProfitPx": 70000.0,
                    "initialStopPx": 61000.0,
                },
                "ETH-USDT-SWAP_long": {
                    "strategy_version": "v2-new",
                    "entryPx": 3200.0,
                    "position_uid": "pos-eth-1",
                },
                "SOL-USDT-SWAP_short": {
                    "strategy_version": "v2-new",
                    "entryPx": 155.0,
                    "trailingStopPx": 152.0,
                    "atr_1h": 2.0,
                    "leg_algo_ids": {"sl": "old-sl-sol"},
                },
            }
            place_calls = []
            ensure_calls = []
            actions = []
            closed_lifecycles = []

            class _FakeRest:
                def place_order(self, inst_id, side, sz, **kw):
                    place_calls.append((inst_id, side, sz, kw))
                    return [{"ordId": "red-1", "sCode": "0"}]

                def pending_algo_orders(self, inst_id, **kw):
                    return [{"algoId": "old-sl-sol", "posSide": "short", "slTriggerPx": "152.0", "state": "live"}]

                def amend_algo_sl(self, algo_id, new_sl, **kw):
                    return [{"algoId": "new-sl-sol", "sCode": "0"}]

            orig_close_lc = trace_store.close_position_lifecycle
            trace_store.close_position_lifecycle = lambda *a, **kw: closed_lifecycles.append((a, kw)) or orig_close_lc(*a, **kw)

            with (
                mock.patch.object(position_mgmt, "_active_venue", return_value="okx"),
                mock.patch("astra_backend.trace_store.get_trace_store", return_value=trace_store),
            ):
                position_mgmt.execute_ai_position_management(
                    real_pos,
                    trackers,
                    "2026-12-06 12:00:00",
                    actions,
                    ai_position_management_file=pm_file,
                    ai_tightens_stop=lambda *a, **kw: True,
                    close_position_confirmed=lambda *a, **kw: (True, "closed"),
                    okx_rest=_FakeRest(),
                    venue_registry=types.SimpleNamespace(native_symbol_pure=lambda b, v: b),
                    current_environment=lambda: _dummy_env("demo"),
                    ensure_cloud_position_protection=lambda *a, **kw: ensure_calls.append((a, kw)) or (True, "ok"),
                )

            self.assertEqual(trackers["BTC-USDT-SWAP_long"]["strategy_version"], "v2-new")
            self.assertEqual(trackers["BTC-USDT-SWAP_long"]["adopted_from_version"], "v1-old")
            self.assertEqual(len(place_calls), 1)
            self.assertEqual(place_calls[0][2], "5")
            self.assertTrue(place_calls[0][3]["reduce_only"])
            self.assertEqual(len(ensure_calls), 1)
            self.assertEqual(ensure_calls[0][0][2], 5.0)
            self.assertEqual(trackers["SOL-USDT-SWAP_short"]["leg_algo_ids"]["sl"], "new-sl-sol")
            self.assertEqual(len(closed_lifecycles), 1)
            # Losing CLOSE_MARKET with invalidation_triggered=True must NOT spawn blind same-cycle reversal_watch
            self.assertFalse(os.path.exists(watch_file))

            # Verify isolate_legacy rejects mismatched version when no CLOSE/SL override exists
            with open(pm_file, "w", encoding="utf-8") as fh:
                json.dump({
                    "timestamp": int(dt.datetime.now(dt.timezone.utc).timestamp()),
                    "strategy_version": "v2-new",
                    "position_handoff": "isolate_legacy",
                    "instructions": [{
                        "instId": "BTC-USDT-SWAP",
                        "action": "REDUCE_PARTIAL",
                        "reduce_pct": 0.5,
                        "confidence": 90,
                    }],
                }, fh)
            trackers["BTC-USDT-SWAP_long"]["strategy_version"] = "v1-legacy"
            iso_actions = []
            with mock.patch.object(position_mgmt, "_active_venue", return_value="okx"):
                position_mgmt.execute_ai_position_management(
                    real_pos, trackers, "2026-12-06 12:00:00", iso_actions,
                    ai_position_management_file=pm_file,
                    ai_tightens_stop=lambda *a, **kw: True,
                    close_position_confirmed=lambda *a, **kw: (True, "closed"),
                    okx_rest=_FakeRest(),
                    venue_registry=types.SimpleNamespace(),
                    current_environment=lambda: _dummy_env("demo"),
                )
            self.assertEqual(len(place_calls), 1)
            self.assertTrue(any("持仓沿用原策略" in msg for msg in iso_actions))

    def test_tp_sync_and_cloud_protection_remap_leg_algo_ids(self):
        tracker_tp = {"takeProfitPx": 70000.0, "trailingStopPx": 63000.0, "leg_algo_ids": {"tp2": "tp-old-1"}}
        fake_rest_tp = types.SimpleNamespace(
            pending_algo_orders=mock.Mock(
                side_effect=[
                    [{"algoId": "tp-old-1", "posSide": "long", "tpTriggerPx": "69000", "slTriggerPx": "63000", "state": "live"}],
                    [{"algoId": "tp-new-1", "posSide": "long", "tpAlgoId": "tp-new-1", "tpTriggerPx": "70500", "slTriggerPx": "63000", "state": "live"}],
                ]
            ),
            amend_algo_sl=lambda *a, **kw: [{"algoId": "tp-new-1", "sCode": "0"}],
        )
        ok, msg, applied = tp_sync.sync_cloud_algo_tp(
            "BTC-USDT-SWAP", "long", is_long=True, tp2_px=70500.0, sl_px=63000.0,
            leg_algo_ids=tracker_tp["leg_algo_ids"], tracker=tracker_tp,
            okx_rest=fake_rest_tp, atr=100.0, cur_px=68000.0,
        )
        self.assertTrue(ok, msg)
        self.assertEqual(applied["tp2"], 70500.0)
        self.assertEqual(tracker_tp["leg_algo_ids"]["tp2"], "tp-new-1")

        tracker_sl = {"leg_algo_ids": {"sl": "sl-old-1"}}
        fake_rest_sl = types.SimpleNamespace(
            pending_algo_orders=lambda *a, **kw: [
                {"algoId": "sl-old-1", "posSide": "long", "slTriggerPx": "62000", "state": "live"},
            ],
            amend_algo_sl=lambda *a, **kw: [{"algoId": "sl-new-1", "sCode": "0"}],
        )
        self.assertTrue(
            cloud_protection.sync_cloud_algo_stop(
                "BTC-USDT-SWAP", "long", 63000.0, okx_rest=fake_rest_sl, tracker=tracker_sl,
            )
        )
        self.assertEqual(tracker_sl["leg_algo_ids"]["sl"], "sl-new-1")


class EntryExecutionPhase2BTests(unittest.TestCase):
    def test_refresh_bbo_correlated_risk_and_rank_sorted_execution(self):
        # 1) _refresh_actionable_bbo updates both microstructure dicts
        now_ts = int(time.time())
        factors = [
            {
                "instId": "ETH-USDT-SWAP", "name": "ETH", "price": 3000.0, "tier": "major",
                "type": "crypto", "atr": 60.0, "atr_1h": 60.0, "ctVal": 0.1,
                "lotSz": 1.0, "minSz": 1.0, "stepSz": 1.0, "precision": 2, "sz": 5.0,
                "risk_per_trade_usd": 200.0, "position": None,
                "microstructure": {}, "quant_factors": {"microstructure": {}},
                "trend_momentum": {"macro_4h_regime": "BEAR"},
            },
            {
                "instId": "BTC-USDT-SWAP", "name": "BTC", "price": 65000.0, "tier": "core",
                "type": "crypto", "atr": 1000.0, "atr_1h": 1000.0, "ctVal": 0.01,
                "lotSz": 1.0, "minSz": 1.0, "stepSz": 1.0, "precision": 2, "sz": 2.0,
                "risk_per_trade_usd": 200.0, "position": None,
                "microstructure": {}, "quant_factors": {"microstructure": {}},
                "trend_momentum": {"macro_4h_regime": "BEAR"},
            },
        ]
        cache = {
            "ETH-USDT-SWAP": {
                "timestamp": now_ts,
                "decision": {
                    "action": "BUY_LONG", "confidence": 85, "calibrated_confidence": 82,
                    "portfolio_rank": 2, "execution_style": "market_ioc",
                    "schema_version": "llm_portfolio_v2", "counter_4h_policy": "llm_decides",
                    "risk_weight_r": 0.8, "leverage": 5.0, "margin_usdt": 300.0,
                    "entry_price": 2990.0, "stop_loss_price": 2900.0, "take_profit_price": 3300.0,
                },
            },
            "BTC-USDT-SWAP": {
                "timestamp": now_ts,
                "decision": {
                    "action": "BUY_LONG", "confidence": 90, "calibrated_confidence": 88,
                    "portfolio_rank": 1, "execution_style": "post_only_maker",
                    "schema_version": "llm_portfolio_v2", "counter_4h_policy": "llm_decides",
                    "risk_weight_r": 0.8, "leverage": 5.0, "margin_usdt": 300.0,
                    "entry_price": 64900.0, "stop_loss_price": 63500.0, "take_profit_price": 69000.0,
                },
            },
        }
        with mock.patch(
            "scripts.market_data_service.fetch_tickers_bulk",
            side_effect=lambda *a, **kw: {
                "BTC-USDT-SWAP": {"lastPx": "65100", "bidPx": "65090", "askPx": "65110"},
                "ETH-USDT-SWAP": {"lastPx": "3010", "bidPx": "3008", "askPx": "3012"},
            },
        ):
            entry_execution._refresh_actionable_bbo(factors, cache)
        self.assertEqual(factors[1]["microstructure"]["bid_px"], 65090.0)
        self.assertEqual(factors[1]["quant_factors"]["microstructure"]["ask_px"], 65110.0)

        # 2) Correlated risk budget scaling & rejection
        entry_execution._reset_cycle_budget(set())
        with (
            mock.patch.object(entry_execution, "RISK_PER_TRADE_EQUITY_RATIO", 0.02),
            mock.patch.object(entry_execution, "MAX_RISK_PER_TRADE_USDT", 0.0),
            mock.patch.object(entry_execution, "MAX_PORTFOLIO_OPEN_RISK_R", 3.0),
            mock.patch.dict(os.environ, {"ASTRA_MAX_CORRELATED_RISK_R": "1.2"}),
        ):
            ok_low, _sz_low, _m_low, rej_msg = entry_execution._apply_phase2b_entry_risk_controls(
                is_long=True,
                f={
                    "instId": "ETH-USDT-SWAP", "tier": "major", "atr": 60.0, "atr_1h": 60.0,
                    "volatility_channel": {"beta_vs_btc": 1.0},
                },
                ai_conf=82.0,
                limit_px=3000.0,
                sl_px=2900.0,
                actual_sz=10.0,
                ai_margin=300.0,
                ai_lever=5.0,
                ct_val=0.1,
                step_sz=1.0,
                min_sz=1.0,
                usdt_available=10000.0,
                asset_margin_cap=2000.0,
                all_factors=[
                    {
                        "instId": "BTC-USDT-SWAP", "ctVal": 0.01, "price": 65000.0,
                        "position": {"pos": 10.0, "side": "long", "avgPx": 65000.0},
                        "volatility_channel": {"beta_vs_btc": 1.0},
                    },
                    {
                        "instId": "SOL-USDT-SWAP", "ctVal": 1.0, "price": 150.0,
                        "position": {"pos": 20.0, "side": "long", "avgPx": 150.0},
                        "volatility_channel": {"beta_vs_btc": 1.0},
                    },
                ],
                trackers={
                    "BTC-USDT-SWAP_long": {"entryPx": 65000, "trailingStopPx": 63000, "entry_sz": 10, "posSide": "long"},
                    "SOL-USDT-SWAP_long": {"entryPx": 150, "trailingStopPx": 142, "entry_sz": 20, "posSide": "long"},
                },
                ai_decision=cache["ETH-USDT-SWAP"]["decision"],
            )
            self.assertFalse(ok_low, rej_msg)
            self.assertIn("相关性", rej_msg)

        # 3) execute_entry_scan processes portfolio_rank 1 (BTC) before rank 2 (ETH) and unblocks counter-4H under v2
        submitted_order = []
        with (
            mock.patch.object(entry_execution, "RISK_PER_TRADE_EQUITY_RATIO", 0.02),
            mock.patch.object(entry_execution, "MAX_RISK_PER_TRADE_USDT", 0.0),
            mock.patch.object(entry_execution, "MAX_PORTFOLIO_OPEN_RISK_R", 5.0),
            mock.patch.dict(os.environ, {"ASTRA_MAX_CORRELATED_RISK_R": "5.0"}),
            mock.patch.object(entry_execution, "_is_in_whipsaw_reverse_cooldown", return_value=(False, 0)),
            mock.patch.object(entry_execution, "_is_in_same_side_stop_cooldown", return_value=False),
        ):
            entry_execution.execute_entry_scan(
                all_factors=factors,
                brain_cache=cache,
                cb_active=False,
                entries_blocked=False,
                executed_actions=[],
                pending_inst_ids=set(),
                trackers={},
                usdt_available=50000.0,
                ASSET_MARGIN_CAP=5000.0,
                reserved_long_count=0,
                reserved_short_count=0,
                reserved_slot_count=0,
                ASSET_CLASS_PROFILES={"crypto": {"min_profit_ratio": 0.008}},
                MAX_CONCURRENT_POSITIONS=6,
                MAX_LEVERAGE=10.0,
                MAX_SAME_DIRECTION_POSITIONS=4,
                MAX_SCALE_IN_COUNT=2,
                MIN_ENTRY_CONFIDENCE=60.0,
                MIN_LEVERAGE=1.0,
                MIN_SCALE_IN_CONFIDENCE=80.0,
                MIN_SCALE_IN_PROFIT_RATIO=0.5,
                build_order_intent=lambda **kw: ("buy" if kw["is_long"] else "sell", "long" if kw["is_long"] else "short", {"inst_id": kw["inst_id"], "required_margin_usdt": 200.0}),
                clamp_ai_leverage=lambda *a, **kw: (5.0, False),
                entry_action_message=lambda *a, **kw: "ok",
                entry_failure_message=lambda *a, **kw: "fail",
                equity_margin_cap=lambda *a, **kw: 4000.0,
                evaluate_asset_signal=lambda f: (80.0, "BUY_LONG", ["ok"], "V2", "v2 desc"),
                instrument_profile=lambda f, asset_type: {"tp_atr_mult": 2.2, "sl_atr_mult": 1.3},
                is_tradfi_market_liquid=lambda *a: (True, ""),
                load_adaptive_config=lambda: {},
                max_size_within_margin=lambda **kw: 50.0,
                normalize_bracket_prices=lambda **kw: (kw["sl_px"], kw["tp_px"]),
                notify_trade_open=lambda **kw: None,
                order_margin_gate=lambda m, **kw: m,
                pyramiding_gate=lambda **kw: (True, False),
                quantize_size=lambda inst, sz: (round(float(sz), 2), ""),
                resolve_entry_prices=lambda **kw: (float(kw["f"]["price"]) * 0.99, float(kw["f"]["price"]) * 1.09, float(kw["f"]["price"]) * 0.94),
                save_trackers=lambda t: None,
                size_for_decision=lambda **kw: 5.0,
                submit_protected_limit_order=lambda inst, side, pos_side, sz, px, tp, sl, venue_ctx=None, **kw: (submitted_order.append((inst, (venue_ctx or {}).get("execution_style"), (venue_ctx or {}).get("schema_version"))) or True, f"ord-{inst}"),
                trade_open_kwargs=lambda *a, **kw: {},
                venue_executed_facts=lambda vctx: (200.0, 1000.0),
            )
        self.assertEqual([x[0] for x in submitted_order], ["BTC-USDT-SWAP", "ETH-USDT-SWAP"])
        self.assertEqual(submitted_order[0][1:], ("post_only_maker", "llm_portfolio_v2"))


class OrderIdempotencyAndVenueParityTests(unittest.TestCase):
    def test_make_client_order_id_and_three_venue_order_details_parity(self):
        cid_okx = order_submit.make_client_order_id("okx", cycle_id="c1", inst_id="BTC-USDT-SWAP", side="buy", intent_id="i1")
        cid_gate = order_submit.make_client_order_id("gate", cycle_id="c1", inst_id="BTC-USDT-SWAP", side="buy", intent_id="i1")
        self.assertEqual(
            cid_okx,
            order_submit.make_client_order_id("okx", cycle_id="c1", inst_id="BTC-USDT-SWAP", side="buy", intent_id="i1"),
        )
        self.assertTrue(cid_gate.startswith("t-aq"))

        with mock.patch.object(okx_rest, "_venue_delegate", return_value=None), mock.patch.object(okx_rest, "request", return_value=[{"ordId": "11"}]) as req_okx:
            res_okx = okx_rest.order_details("BTC-USDT-SWAP", cl_ord_id=cid_okx, env=_dummy_env())
            self.assertEqual(res_okx["ordId"], "11")
            self.assertEqual(req_okx.call_args[0][2]["clOrdId"], cid_okx)

        fake_bn = mock.Mock()
        fake_bn.fetch_order.return_value = {"orderId": 22, "clientOrderId": cid_okx, "symbol": "BTCUSDT", "status": "NEW"}
        with mock.patch.object(binance_rest, "_adapter_for", return_value=fake_bn), mock.patch.object(binance_rest, "_resolve_env", return_value=_dummy_env()):
            res_bn = binance_rest.order_details("BTC-USDT-SWAP", cl_ord_id=cid_okx, env=_dummy_env())
            self.assertEqual(res_bn["ordId"], "22")
            fake_bn.fetch_order.assert_called_once()

        fake_gt = mock.Mock()
        fake_gt.fetch_order.return_value = {"id": "33", "text": cid_gate, "contract": "BTC_USDT", "status": "open", "size": 2, "left": 2}
        with mock.patch.object(gate_rest, "_adapter_for", return_value=fake_gt), mock.patch.object(gate_rest, "_resolve_env", return_value=_dummy_env()):
            res_gt = gate_rest.order_details("BTC-USDT-SWAP", cl_ord_id=cid_gate, env=_dummy_env())
            self.assertEqual(res_gt["ordId"], "33")
            fake_gt.fetch_order.assert_called_once()

    def test_unwritable_entry_trace_blocks_submission_without_releasing_shared_reservation(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TraceStore(Path(tmp) / "trace.db")
            with store._open() as conn:
                conn.execute("""CREATE TRIGGER reject_insert BEFORE INSERT ON order_intents
                                BEGIN SELECT RAISE(ABORT, 'write failure'); END""")
            rest = mock.Mock()
            rest.ticker.return_value = {"last": "65000", "bidPx": "64995", "askPx": "65005"}
            release = mock.Mock()
            ctx = {"cycle_id": "cyc-1", "intent_id": "int-1", "execution_style": "post_only_maker"}
            with (
                mock.patch("astra_backend.trace_store.get_trace_store", return_value=store),
                mock.patch.object(order_submit, "_active_venue", return_value="okx"),
                mock.patch.object(order_submit, "_shared_venue_entry_gate", return_value=(True, "")),
                mock.patch("astra_backend.exchanges.listing.ensure_contract_listed", return_value=types.SimpleNamespace(ok=True, reason="")),
            ):
                ok, message = order_submit.submit_protected_limit_order(
                    "BTC-USDT-SWAP", "buy", "long", 2, 65000, 69000, 63000, ctx,
                    confirm_signal_reservation=mock.Mock(), record_open_intent=mock.Mock(),
                    release_signal_reservation=release,
                    route_and_reserve_signal=lambda *a, **kw: {"ok": True, "reservation": {"reservation_id": "res-1"}},
                    MAX_LEVERAGE=10, MIN_LEVERAGE=1, canonical_base=lambda x: "BTC",
                    current_environment=_dummy_env, fetch_ticker=lambda x: {"last": "65000"},
                    okx_rest=rest, quantize_size=lambda inst, sz: (sz, ""),
                    venue_registry=types.SimpleNamespace(native_symbol_pure=lambda b, v: "BTC-USDT-SWAP"),
                )
            self.assertFalse(ok)
            self.assertIn("未提交开仓请求", message)
            self.assertNotIn("observed_order_type", ctx)
            rest.place_order.assert_not_called()
            release.assert_not_called()
            self.assertEqual(store.list_ambiguous_or_live_intents(), [])

    def test_ambiguous_timeout_recovery_keeps_reservation_or_recovers_order(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            trace_store = TraceStore(Path(tmp) / "trace.db")
            released = []
            confirmed = []
            recorded = []

            class _TimeoutRecoverRest:
                def place_order(self, *a, **kw):
                    raise TimeoutError("timed out after accept")

                def order_details(self, inst_id, ord_id="", *, cl_ord_id=None, env=None):
                    return {"ordId": "rec-99", "clOrdId": cl_ord_id, "state": "live"}

                def ticker(self, *a, **kw):
                    return {"last": "65000", "bidPx": "64995", "askPx": "65005"}

            with (
                mock.patch("astra_backend.trace_store.get_trace_store", return_value=trace_store),
                mock.patch.object(order_submit, "_active_venue", return_value="okx"),
                mock.patch.object(order_submit, "_shared_venue_entry_gate", return_value=(True, "")),
                mock.patch("astra_backend.exchanges.listing.ensure_contract_listed", return_value=types.SimpleNamespace(ok=True, reason="")),
            ):
                ok_rec, oid_rec = order_submit.submit_protected_limit_order(
                    "BTC-USDT-SWAP", "buy", "long", 2.0, 65000.0, 69000.0, 63000.0,
                    {"cycle_id": "cyc-1", "intent_id": "int-1", "execution_style": "post_only_maker", "required_margin_usdt": 100.0},
                    confirm_signal_reservation=lambda *a, **kw: confirmed.append((a, kw)),
                    record_open_intent=lambda *a, **kw: recorded.append(kw),
                    release_signal_reservation=lambda *a, **kw: released.append((a, kw)),
                    route_and_reserve_signal=lambda *a, **kw: {"ok": True, "reservation": {"reservation_id": "res-1"}, "reason": "ok", "target_venue": "okx"},
                    MAX_LEVERAGE=10.0, MIN_LEVERAGE=1.0,
                    canonical_base=lambda x: "BTC",
                    current_environment=lambda: _dummy_env(),
                    fetch_ticker=lambda x: {"last": "65000"},
                    okx_rest=_TimeoutRecoverRest(),
                    quantize_size=lambda inst, sz: (sz, ""),
                    venue_registry=types.SimpleNamespace(native_symbol_pure=lambda b, v: "BTC-USDT-SWAP"),
                )
            self.assertTrue(ok_rec, oid_rec)
            self.assertEqual(oid_rec, "rec-99")
            self.assertEqual(len(confirmed), 1)
            self.assertEqual(len(released), 0)

            # Unresolved timeout must NOT release reservation and must mark intent ambiguous
            class _TimeoutMissingRest:
                def place_order(self, *a, **kw):
                    raise urllib.error.HTTPError("http://x", 504, "Gateway Timeout", {}, None)

                def order_details(self, inst_id, ord_id="", *, cl_ord_id=None, env=None):
                    return None

                def ticker(self, *a, **kw):
                    return {"last": "3000", "bidPx": "2999", "askPx": "3001"}

            with (
                mock.patch("astra_backend.trace_store.get_trace_store", return_value=trace_store),
                mock.patch.object(order_submit, "_active_venue", return_value="okx"),
                mock.patch.object(order_submit, "_shared_venue_entry_gate", return_value=(True, "")),
                mock.patch("astra_backend.exchanges.listing.ensure_contract_listed", return_value=types.SimpleNamespace(ok=True, reason="")),
            ):
                ok_miss, msg_miss = order_submit.submit_protected_limit_order(
                    "ETH-USDT-SWAP", "buy", "long", 2.0, 3000.0, 3250.0, 2900.0,
                    {"cycle_id": "cyc-1", "intent_id": "int-2", "execution_style": "market_ioc", "required_margin_usdt": 100.0},
                    confirm_signal_reservation=lambda *a, **kw: confirmed.append((a, kw)),
                    record_open_intent=lambda *a, **kw: recorded.append(kw),
                    release_signal_reservation=lambda *a, **kw: released.append((a, kw)),
                    route_and_reserve_signal=lambda *a, **kw: {"ok": True, "reservation": {"reservation_id": "res-2"}, "reason": "ok", "target_venue": "okx"},
                    MAX_LEVERAGE=10.0, MIN_LEVERAGE=1.0,
                    canonical_base=lambda x: "ETH",
                    current_environment=lambda: _dummy_env(),
                    fetch_ticker=lambda x: {"last": "3000"},
                    okx_rest=_TimeoutMissingRest(),
                    quantize_size=lambda inst, sz: (sz, ""),
                    venue_registry=types.SimpleNamespace(native_symbol_pure=lambda b, v: "ETH-USDT-SWAP"),
                )
            self.assertFalse(ok_miss)
            self.assertIn("ambiguous", msg_miss)
            self.assertEqual(len(released), 0)
            live_amb = trace_store.list_ambiguous_or_live_intents(venue="okx", environment="demo")
            self.assertTrue(any(r["intent_id"] == "int-2" and r["state"] == "ambiguous" for r in live_amb))

    def test_reconcile_pending_orders_adopts_clordid_and_reservation_recovery(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            trace_store = TraceStore(Path(tmp) / "trace.db")
            cid = "aqabcdef12345678"
            trace_store.upsert_order_intent(
                intent_id="int-adopt",
                cycle_id="cyc-adopt",
                account_key="acc-1",
                inst_id="BTC-USDT-SWAP",
                side="buy",
                order_type="limit",
                client_order_id=cid,
                venue="binance",
                environment="demo",
                state="ambiguous",
            )
            cancelled = []
            with (
                mock.patch("astra_backend.trace_store.get_trace_store", return_value=trace_store),
                mock.patch("astra_backend.editions.active_venue", return_value="binance"),
                mock.patch("scripts.okx_runtime.current_environment", return_value=types.SimpleNamespace(mode="demo", identity="acc-1")),
            ):
                ok, kept = order_lifecycle.reconcile_pending_orders(
                    trackers={},
                    now_ms=int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000),
                    pending=[{"instId": "BTC-USDT-SWAP", "ordId": "bn-55", "clOrdId": f"x-3251200001-{cid}", "side": "buy", "state": "live"}],
                    _order_pos_side=lambda s: "long",
                    load_open_intents=lambda: {},
                    load_trackers=lambda: {},
                    OPEN_INTENT_TTL_MS=900000,
                    RECONCILE_REASON_SIDE_MISMATCH="side",
                    RECONCILE_REASON_INTENT_STALE="stale",
                    RECONCILE_REASON_ORPHAN="orphan",
                    okx_rest=types.SimpleNamespace(cancel_order=lambda *a: cancelled.append(a)),
                )
            self.assertTrue(ok)
            self.assertIn("bn-55", kept)
            self.assertEqual(cancelled, [])

            mgr = RiskReservationManager(Path(tmp) / "res.db")
            mgr.reserve(("okx", "demo", "fp1"), "old-ttl-intent", 100.0, "pending")
            # Backdate old-ttl-intent so TTL releases it cleanly, and leave live-intent orphan for recovery()
            with mgr._connect() as conn:  # noqa: SLF001
                conn.execute("UPDATE risk_reservations SET updated_at = '2020-01-01 00:00:00'")
                conn.commit()
            mgr.reserve(("okx", "demo", "fp1"), "orphan-fresh", 50.0, "pending")
            released_cnt = reservation_reconcile.reconcile_reservation_ledger(
                {}, set(), "demo",
                reservation_manager=lambda: mgr,
                fetch_other_venue_positions=lambda e: (True, {}, ""),
                state_closed="closed",
                default_ttl_s=60.0,
                venue_snapshot={},
                venue_snapshot_verified=True,
            )
            self.assertEqual(released_cnt, 1)
            unrel = {r["intent_id"]: r for r in mgr.list_unreleased("demo")}
            self.assertEqual(unrel["orphan-fresh"]["state"], "pending_cleanup")


class Stage5MtmFundingTests(unittest.TestCase):
    def test_stage5_reversal_reeval_single_pass_and_mark_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            watch_path = os.path.join(tmp, "reversal_watch.json")
            now_s = 1_700_000_000.0
            with open(watch_path, "w", encoding="utf-8") as fh:
                json.dump({
                    "BTC-USDT-SWAP": {
                        "instId": "BTC-USDT-SWAP",
                        "closed_side": "long",
                        "ts": now_s - 5.0,
                        "ttl_s": 120.0,
                        "invalidation_triggered": True,
                        "reeval_done": False,
                    }
                }, fh)
            fresh = load_fresh_reversal_watches(watch_path, real_pos_dict={}, now_s=now_s)
            self.assertEqual(len(fresh), 1)
            plan_json = json.dumps({
                "schema_version": "llm_portfolio_v2",
                "macro_assessment": "bearish flip",
                "decisions": {
                    "BTC-USDT-SWAP": {
                        "action": "SELL_SHORT",
                        "playbook": "shock_continuation",
                        "confidence": 86,
                        "calibrated_confidence": 84,
                        "portfolio_rank": 1,
                        "risk_weight_r": 0.9,
                        "execution_style": "market_ioc",
                        "entry_price": 64000.0,
                        "stop_loss_price": 65500.0,
                        "take_profit_price": 61000.0,
                        "thesis": "4H breakdown confirmed",
                        "thesis_card": {"thesis_summary": "Breakdown", "invalidation_condition": "reclaim 66000"},
                    }
                },
                "position_management": [],
            })
            out = run_stage5_reversal_reeval(
                watched_items=fresh,
                all_factors=[{"instId": "BTC-USDT-SWAP", "price": 64000.0, "atr": 900.0, "atr_1h": 900.0}],
                usdt_available=5000.0,
                strategy={"id": "v2", "mode": "llm_portfolio_v2", "position_handoff": "adopt_existing", "counter_4h_policy": "llm_decides"},
                cycle_id="cyc-s5",
                watch_path=watch_path,
                llm_request_fn=lambda msgs, strat: plan_json,
            )
            self.assertIn("BTC-USDT-SWAP", out)
            self.assertTrue(out["BTC-USDT-SWAP"]["decision"]["stage5_reeval"])
            self.assertEqual(load_fresh_reversal_watches(watch_path, real_pos_dict={}, now_s=now_s), [])

    def test_mtm_circuit_breaker_twins_cooldown_isolation_and_binance_funding(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.json"
            cb_file = Path(tmp) / "cb.json"
            news_file = Path(tmp) / "news.json"
            news_file.write_text(json.dumps({"overall_score": 60}), encoding="utf-8")
            from astra_backend.time_utils import get_business_timezone

            today_str = dt.datetime.now(get_business_timezone()).strftime("%Y-%m-%d 09:00:00")
            ledger.write_text(json.dumps([
                {"status": "closed", "close_time": today_str, "pnl": -100.0, "environment": "demo"}
            ]), encoding="utf-8")

            with (
                mock.patch.object(cb_backend, "LEDGER_JSON_FILE", ledger),
                mock.patch.object(cb_backend, "CIRCUIT_BREAKER_FILE", cb_file),
                mock.patch.object(cb_backend, "NEWS_SENTIMENT_FILE", news_file),
                mock.patch.object(cb_backend, "effective_daily_loss_limit", return_value=250.0),
                mock.patch("scripts.okx_runtime.current_environment", return_value=_dummy_env("demo")),
            ):
                b_res = cb_backend.is_circuit_breaker_active(
                    usdt_available=1000.0,
                    fetch_candles_fn=lambda *a, **kw: [[0, "65000", "65100", "64900", "65050"], [0, "65050", "65150", "64950", "65080"]],
                    open_positions=[{"instId": "BTC-USDT-SWAP", "upl": -200.0}],
                )
            g_res = circuit_guard.is_circuit_breaker_active(
                usdt_available=1000.0,
                circuit_breaker_file=str(cb_file),
                ledger_json_file=str(ledger),
                current_environment=lambda: _dummy_env("demo"),
                effective_daily_loss_limit=lambda u: 250.0,
                sentinel_check=lambda: (False, ""),
                open_positions=[{"instId": "BTC-USDT-SWAP", "upl": -200.0}],
            )
            self.assertTrue(b_res[0])
            self.assertTrue(g_res[0])
            self.assertIn("MTM", b_res[1])
            self.assertIn("MTM", g_res[1])

            # Cooldown environment isolation
            cd_file = str(Path(tmp) / "cooldowns.json")

            def _write_cd(p, d):
                Path(p).write_text(json.dumps(d), encoding="utf-8")

            add_stop_cooldown(
                "BTC-USDT-SWAP", "long", cd_file,
                reason="sl", atomic_write_json=_write_cd, environment="demo",
            )
            self.assertTrue(is_in_stop_cooldown("BTC-USDT-SWAP", "long", cd_file, 3600, environment="demo"))
            self.assertFalse(is_in_stop_cooldown("BTC-USDT-SWAP", "long", cd_file, 3600, environment="live"))

            # Also verify cb_backend wrapper resolves current_environment automatically
            with (
                mock.patch.object(cb_backend, "STOP_COOLDOWN_FILE", Path(cd_file)),
                mock.patch("scripts.okx_runtime.current_environment", return_value=_dummy_env("demo")),
            ):
                cb_backend.add_stop_cooldown("ETH-USDT-SWAP", "short", reason="sl")
                self.assertTrue(cb_backend.is_in_stop_cooldown("ETH-USDT-SWAP", "short"))
            with (
                mock.patch.object(cb_backend, "STOP_COOLDOWN_FILE", Path(cd_file)),
                mock.patch("scripts.okx_runtime.current_environment", return_value=_dummy_env("live")),
            ):
                self.assertFalse(cb_backend.is_in_stop_cooldown("ETH-USDT-SWAP", "short"))

        # Binance funding fee attribution in positions_history
        fake_bn = mock.Mock()
        fake_bn.fetch_income.return_value = [
            {"symbol": "BTCUSDT", "incomeType": "REALIZED_PNL", "income": "15", "time": 2000},
            {"symbol": "BTCUSDT", "incomeType": "FUNDING_FEE", "income": "-3.5", "time": 1500},
        ]
        fake_bn.fetch_user_trades.return_value = [
            {"id": 1, "symbol": "BTCUSDT", "side": "BUY", "positionSide": "LONG", "qty": "1", "price": "50000", "realizedPnl": "0", "commission": "1", "time": 1000},
            {"id": 2, "symbol": "BTCUSDT", "side": "SELL", "positionSide": "LONG", "qty": "1", "price": "51000", "realizedPnl": "100", "commission": "1", "time": 2000},
        ]
        with mock.patch.object(binance_rest, "_adapter_for", return_value=fake_bn), mock.patch.object(binance_rest, "_resolve_env", return_value=_dummy_env()):
            hist = binance_rest.positions_history(inst_id="BTC-USDT-SWAP", env=_dummy_env())
        self.assertEqual(len(hist), 1)
        self.assertEqual(float(hist[0]["fundingFee"]), -3.5)


class WatchdogSentinelAndSchedulerTests(unittest.TestCase):
    def test_protection_watchdog_repairs_gap_and_renews_expiring_gate_leg_replace_then_cancel(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_p = Path(tmp) / "wd_state.json"
            call_seq = []

            class _FakeRest:
                def positions(self, inst_type="SWAP"):
                    return [
                        {"instId": "BTC-USDT-SWAP", "posSide": "long", "pos": "4"},
                        {"instId": "ETH_USDT", "posSide": "long", "pos": "2"},
                    ]

                def pending_algo_orders(self, inst_id=None, inst_type="SWAP"):
                    return [
                        {
                            "instId": "ETH_USDT", "algoId": "sl1|tp1", "slAlgoId": "sl1", "tpAlgoId": "tp1",
                            "posSide": "long", "side": "sell", "ordType": "oco", "sz": "2",
                            "slTriggerPx": "2900", "tpTriggerPx": "3300", "state": "live",
                            "cTime": str(1_700_000_000 * 1000), "expiration": 604800,
                        },
                    ]

                def place_algo_oco(self, inst_id, side, sz, **kw):
                    call_seq.append(("place", inst_id, kw))
                    return [{"algoId": "sl2|tp2", "slAlgoId": "sl2", "tpAlgoId": "tp2", "sCode": "0"}]

                def cancel_algo_orders(self, ids, inst_id=None):
                    call_seq.append(("cancel", inst_id, ids))
                    return [{"sCode": "0"}]

            trackers = {
                "BTC-USDT-SWAP_long": {"takeProfitPx": 70000.0, "stopLossPx": 62000.0},
                "ETH_USDT_long": {"takeProfitPx": 3300.0, "stopLossPx": 2900.0, "leg_algo_ids": {"sl": "sl1", "tp2": "tp1"}},
            }
            repaired_calls = []
            saved = []
            report = protection_watchdog.run_protection_watchdog(
                okx_rest_mod=_FakeRest(),
                load_trackers_fn=lambda: trackers,
                save_trackers_fn=lambda t: saved.append(dict(t)),
                ensure_protection_fn=lambda inst, ps, sz, tp, sl, **kw: repaired_calls.append((inst, sz)) or (True, "repaired"),
                now_s=1_700_000_000.0 + 604800.0 - 3600.0,  # 1h remaining (< 24h)
                state_path=state_p,
            )
            self.assertEqual(len(report["repaired"]), 1)
            self.assertEqual(repaired_calls, [("BTC-USDT-SWAP", 4.0)])
            self.assertEqual(len(report["renewed"]), 1)
            self.assertEqual([c[0] for c in call_seq], ["place", "cancel"])
            self.assertEqual(trackers["ETH_USDT_long"]["leg_algo_ids"]["sl"], "sl2")
            self.assertEqual(trackers["ETH_USDT_long"]["leg_algo_ids"]["tp2"], "tp2")
            self.assertTrue(state_p.exists())

            # Replace failure must NEVER cancel live expiring leg
            cancel_on_fail = []

            class _FailReplaceRest(_FakeRest):
                def positions(self, inst_type="SWAP"):
                    return [{"instId": "ETH_USDT", "posSide": "long", "pos": "2"}]

                def place_algo_oco(self, *a, **kw):
                    return [{"sCode": "51000"}]

                def cancel_algo_orders(self, ids, inst_id=None):
                    cancel_on_fail.append(ids)
                    return [{"sCode": "0"}]

            fail_rep = protection_watchdog.run_protection_watchdog(
                okx_rest_mod=_FailReplaceRest(),
                load_trackers_fn=lambda: trackers,
                save_trackers_fn=lambda t: None,
                now_s=1_700_000_000.0 + 604800.0 - 3600.0,
                state_path=state_p,
            )
            self.assertEqual(cancel_on_fail, [])
            self.assertTrue(fail_rep["errors"])

    def test_watchdog_repairs_only_the_confirmed_entry_intent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now = 1_800_000_000
            (root / "open_order_intents.json").write_text(json.dumps([
                {"instId": "BTC-USDT-SWAP", "side": "buy", "ts": (now - 10) * 1000, "entry_plan": {
                    "account": "test-account", "order_id": "765", "stop_loss": 62000,
                }},
            ]), encoding="utf-8")
            venue = mock.Mock()
            venue.positions.return_value = [{
                "instId": "BTCUSDT", "posSide": "long", "pos": "4", "avgPx": "65000", "cTime": now * 1000,
            }]
            venue.pending_algo_orders.return_value = []
            venue.order_details.return_value = {
                "ordId": "765", "side": "buy", "accFillSz": "4", "avgPx": "65000", "uTime": now * 1000,
            }
            protect = mock.Mock(return_value=(True, "stop verified"))
            kwargs = dict(
                okx_rest_mod=venue, ensure_protection_fn=protect, now_s=now,
                state_path=root / "watchdog.json", tracker_path=root / "trackers.json",
            )
            with mock.patch("scripts.okx_runtime.current_environment", return_value=types.SimpleNamespace(
                identity="other-account", mode="demo",
            )):
                self.assertFalse(protection_watchdog.run_protection_watchdog(**kwargs)["repaired"])
            protect.assert_not_called()
            with mock.patch("scripts.okx_runtime.current_environment", return_value=types.SimpleNamespace(
                identity="test-account", mode="demo",
            )):
                report = protection_watchdog.run_protection_watchdog(**kwargs)
            self.assertEqual(len(report["repaired"]), 1)
            self.assertEqual(protect.call_args.args, ("BTCUSDT", "long", 4.0, 0.0, 62000.0))

    def test_event_sentinel_reads_the_shared_pause_setting(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Path(tmp) / "trading_settings.json"
            settings.write_text('{"ASTRA_TRADING_PAUSED":"1"}', encoding="utf-8")
            with mock.patch("astra_backend.trading_settings.config_path", return_value=settings), \
                 mock.patch.dict(os.environ, {"ASTRA_TRADING_PAUSED": "0"}):
                result = event_sentinel.run_event_sentinel()
            self.assertEqual(result["skipped_reason"], "trading_paused")

    def test_event_sentinel_guards_and_scheduler_windows(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            snap_p = p / "snapshot.json"
            trk_p = p / "trackers.json"
            st_p = p / "sentinel_state.json"
            watch_p = p / "reversal_watch.json"
            tlock_p = p / ".trader.lock"

            snap_p.write_text(json.dumps({
                "BTC-USDT-SWAP": {
                    "instId": "BTC-USDT-SWAP",
                    "price": 66000.0,
                    "atr": 900.0,
                    "atr_1h": 900.0,
                    "market_regime": "SQUEEZE_BREAKOUT",
                    "composite_alpha_score": 55.0,
                }
            }), encoding="utf-8")
            trk_p.write_text(json.dumps({}), encoding="utf-8")
            watch_p.write_text(json.dumps([
                {"instId": "ETH-USDT-SWAP", "ts": 1000.0, "ttl_s": 1200.0, "reeval_done": True},
            ]), encoding="utf-8")

            spawned = []
            with mock.patch.dict(os.environ, {"ASTRA_TRADING_PAUSED": "1"}):
                r_paused = event_sentinel.run_event_sentinel(
                    snapshot_path=snap_p, trackers_path=trk_p, state_path=st_p,
                    watch_path=watch_p, trader_lock_path=tlock_p,
                    spawn_trader_fn=lambda r, e: spawned.append((r, e)),
                    now_s=1010.0,
                    session_state_fn=lambda: {"mode": "full"},
                    strategy={"wakeup_policy": {"cooldown_seconds": 300, "max_per_hour": 1}},
                )
            self.assertEqual(r_paused["skipped_reason"], "trading_paused")

            with mock.patch.dict(os.environ, {"ASTRA_TRADING_PAUSED": "0"}):
                r_sess = event_sentinel.run_event_sentinel(
                    snapshot_path=snap_p, trackers_path=trk_p, state_path=st_p,
                    watch_path=watch_p, trader_lock_path=tlock_p,
                    spawn_trader_fn=lambda r, e: spawned.append((r, e)),
                    now_s=1010.0,
                    session_state_fn=lambda: {"mode": "manage_only"},
                    strategy={"wakeup_policy": {"cooldown_seconds": 300, "max_per_hour": 1}},
                )
                self.assertEqual(r_sess["skipped_reason"], "session_manage_only")

                # Full session spawns trader once and ignores reeval_done watch
                r_ok = event_sentinel.run_event_sentinel(
                    snapshot_path=snap_p, trackers_path=trk_p, state_path=st_p,
                    watch_path=watch_p, trader_lock_path=tlock_p,
                    spawn_trader_fn=lambda r, e: spawned.append((r, e)),
                    now_s=1010.0,
                    session_state_fn=lambda: {"mode": "full"},
                    strategy={"wakeup_policy": {"cooldown_seconds": 300, "max_per_hour": 1}},
                )
                self.assertTrue(r_ok["woken"])
                self.assertNotIn("ETH-USDT-SWAP", r_ok["reason"])
                self.assertEqual(spawned[0][1]["ASTRA_SESSION_FORCE"], "1")
                self.assertIn("BTC-USDT-SWAP:squeeze_breakout", spawned[0][1]["ASTRA_EVENT_WAKEUP_REASON"])

                # Next tick inside global cooldown is skipped
                r_cd = event_sentinel.run_event_sentinel(
                    snapshot_path=snap_p, trackers_path=trk_p, state_path=st_p,
                    watch_path=watch_p, trader_lock_path=tlock_p,
                    spawn_trader_fn=lambda r, e: spawned.append((r, e)),
                    now_s=1050.0,
                    session_state_fn=lambda: {"mode": "full"},
                    strategy={"wakeup_policy": {"cooldown_seconds": 300, "max_per_hour": 1}},
                )
                self.assertFalse(r_cd["woken"])

                # After cooldown expires but still within 1h cap -> hourly_cap_reached
                snap_p.write_text(json.dumps({
                    "SOL-USDT-SWAP": {
                        "instId": "SOL-USDT-SWAP", "price": 150.0, "atr": 3.0, "atr_1h": 3.0,
                        "market_regime": "SQUEEZE_BREAKOUT", "composite_alpha_score": 60.0,
                    }
                }), encoding="utf-8")
                r_cap = event_sentinel.run_event_sentinel(
                    snapshot_path=snap_p, trackers_path=trk_p, state_path=st_p,
                    watch_path=watch_p, trader_lock_path=tlock_p,
                    spawn_trader_fn=lambda r, e: spawned.append((r, e)),
                    now_s=1500.0,
                    session_state_fn=lambda: {"mode": "full"},
                    strategy={"wakeup_policy": {"cooldown_seconds": 300, "max_per_hour": 1}},
                )
                self.assertEqual(r_cap["skipped_reason"], "hourly_cap_reached")

            # GatewayScheduler contains watchdog (30s), sentinel (60s), max_workers=5, 120s window
            names = {j.name: j for j in JOBS}
            self.assertEqual(names["protection_watchdog"].interval_seconds, 30)
            self.assertEqual(names["event_sentinel"].interval_seconds, 60)
            sched = GatewayScheduler(GatewayStore(p / "gw.db"))
            try:
                self.assertEqual(sched.executor._max_workers, 5)
            finally:
                sched.shutdown()
