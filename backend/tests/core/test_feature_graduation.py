"""Unit tests for v9.5 E6: Evidence-based Feature Graduation Advisor."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from astra_backend.agent.tools_read import execute_read_tool
from astra_backend.feature_graduation import evaluate_feature_graduation


def _by_key(report: dict) -> dict[str, dict]:
    return {row["key"]: row for row in report["features"]}


def test_empty_history_only_shadow_eval_is_ready(tmp_path: Path):
    rep = evaluate_feature_graduation(
        data_dir=tmp_path,
        effective_config={
            "ASTRA_SHADOW_EVAL_ENABLED": 0,
            "ASTRA_CONFIDENCE_TIER_SIZING_ENABLED": 0,
            "ASTRA_TIME_STOP_HOURS": 0.0,
            "ASTRA_MAX_SCALE_IN_COUNT": 0,
        },
        closed_trades=[],
        shadow_report={},
        latest_replay_report={},
        golden_stress=None,
    )
    rows = _by_key(rep)
    assert rows["ASTRA_SHADOW_EVAL_ENABLED"]["status"] == "ready"
    assert rows["ASTRA_CONFIDENCE_TIER_SIZING_ENABLED"]["status"] == "needs_more_data"
    assert rows["ASTRA_TIME_STOP_HOURS"]["status"] == "needs_more_data"
    assert rows["ASTRA_MAX_SCALE_IN_COUNT"]["status"] == "needs_more_data"
    assert rep["suggested_risk_updates"] == {"ASTRA_SHADOW_EVAL_ENABLED": 1}


def test_positive_evidence_graduates_all_four_flags(tmp_path: Path):
    trades = []
    # 18 high-confidence winning short-held trades
    for i in range(18):
        trades.append({"confidence": 0.84, "hold_hours": 2.5, "net_pnl": 18.0})
    # 12 lower-confidence trades, 8 of which are long-held losers
    for i in range(8):
        trades.append({"confidence": 0.65, "hold_hours": 9.0, "net_pnl": -7.5})
    for i in range(4):
        trades.append({"confidence": 0.68, "hold_hours": 3.0, "net_pnl": 4.0})

    rep = evaluate_feature_graduation(
        data_dir=tmp_path,
        effective_config={
            "ASTRA_SHADOW_EVAL_ENABLED": 0,
            "ASTRA_CONFIDENCE_TIER_SIZING_ENABLED": 0,
            "ASTRA_TIME_STOP_HOURS": 0.0,
            "ASTRA_MAX_SCALE_IN_COUNT": 0,
        },
        closed_trades=trades,
        shadow_report={"cycles_evaluated": 40},
        latest_replay_report={"symbols": ["BTC-USDT-SWAP"]},
        golden_stress={"passed": True, "v2_max_drawdown_pct": 3.2, "legacy_max_drawdown_pct": 6.5, "mdd_delta_pct": -3.3},
    )
    rows = _by_key(rep)
    assert rows["ASTRA_SHADOW_EVAL_ENABLED"]["status"] == "ready"
    assert rows["ASTRA_CONFIDENCE_TIER_SIZING_ENABLED"]["status"] == "ready"
    assert rows["ASTRA_TIME_STOP_HOURS"]["status"] == "ready"
    assert rows["ASTRA_MAX_SCALE_IN_COUNT"]["status"] == "ready"
    assert rep["suggested_risk_updates"] == {
        "ASTRA_SHADOW_EVAL_ENABLED": 1,
        "ASTRA_CONFIDENCE_TIER_SIZING_ENABLED": 1,
        "ASTRA_TIME_STOP_HOURS": 6.0,
        "ASTRA_MAX_SCALE_IN_COUNT": 1,
    }


def test_negative_evidence_marks_not_recommended(tmp_path: Path):
    trades = []
    # High confidence underperforms low confidence; long-held trades are profitable; overall negative baseline
    for _ in range(15):
        trades.append({"confidence": 0.85, "hold_hours": 2.0, "net_pnl": -15.0})
    for _ in range(15):
        trades.append({"confidence": 0.62, "hold_hours": 8.0, "net_pnl": 6.0})

    rep = evaluate_feature_graduation(
        data_dir=tmp_path,
        effective_config={
            "ASTRA_SHADOW_EVAL_ENABLED": 1,
            "ASTRA_CONFIDENCE_TIER_SIZING_ENABLED": 0,
            "ASTRA_TIME_STOP_HOURS": 0.0,
            "ASTRA_MAX_SCALE_IN_COUNT": 0,
        },
        closed_trades=trades,
        golden_stress={"passed": False, "v2_max_drawdown_pct": 9.0, "legacy_max_drawdown_pct": 5.0, "mdd_delta_pct": 4.0},
    )
    rows = _by_key(rep)
    assert rows["ASTRA_SHADOW_EVAL_ENABLED"]["status"] == "already_enabled"
    assert rows["ASTRA_CONFIDENCE_TIER_SIZING_ENABLED"]["status"] == "not_recommended"
    assert rows["ASTRA_TIME_STOP_HOURS"]["status"] == "not_recommended"
    assert rows["ASTRA_MAX_SCALE_IN_COUNT"]["status"] == "not_recommended"
    assert rep["suggested_risk_updates"] == {}


def test_copilot_read_tool_inspect_feature_graduation():
    res = execute_read_tool("inspect_feature_graduation", {"run_golden": False})
    assert res["ok"] is True
    assert len(res["features"]) == 4
