"""Unit tests for v9.5 E9: Proposal auto-precheck and strictly read-only daily Copilot patrol."""
from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from astra_backend.agent.tools_write import _propose_risk_update
from scripts.copilot_patrol import load_latest_patrol, run_copilot_patrol


def test_copilot_patrol_ast_forbids_write_or_proposal_imports():
    src = (ROOT / "scripts" / "copilot_patrol.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden = {"tools_write", "proposals", "okx_rest", "ai_factor_trader"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not any(f in alias.name for f in forbidden), f"forbidden import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not any(f in mod for f in forbidden), f"forbidden from-import: {mod}"


def test_propose_risk_update_attaches_precheck_without_mutating():
    item = _propose_risk_update({
        "values": {"ASTRA_SHADOW_EVAL_ENABLED": 1},
        "reason": "开启影子评估轨迹记录",
    })
    assert "precheck" in item
    pc = item["precheck"]
    assert pc["kind"] == "risk_audit"
    assert pc["status"] in ("pass", "warn", "block_advised")
    assert isinstance(pc["new_issues"], list)
    assert isinstance(pc["resolved_issues"], list)


def test_propose_risk_update_flags_high_risk_in_precheck():
    item = _propose_risk_update({
        "values": {"ASTRA_MAX_LEVERAGE": 20},
        "reason": "测试极端杠杆预检",
    })
    assert item["high_risk"] is True
    assert item["precheck"]["high_risk_count"] >= 1
    assert item["precheck"]["status"] in ("warn", "block_advised")


def test_run_copilot_patrol_persists_digest_and_optional_notify(tmp_path: Path):
    published: list[dict] = []

    def fake_publish(**kw):
        published.append(kw)
        return "ev-patrol-1"

    collectors = {
        "ops_alerts": lambda: {
            "firing_count": 1,
            "critical_count": 0,
            "rules": [{"rule_id": "parity_drift_or_stale", "severity": "warning", "firing": True, "title": "对账漂移", "detail": "一致率下降"}],
        },
        "conflicts": lambda: {"ok": True, "critical_count": 0, "warning_count": 0, "conflicts": []},
        "parity": lambda: {"has_report": True, "checked_cycles": 10, "intent_match_rate_pct": 85.0, "drift_alerts_count": 1},
        "llm_cost": lambda: {"ok": True, "cost_breakdown": {"totals": {"total_calls": 20, "failed_calls": 1, "estimated_cost_usd": 0.42}}},
        "funnel": lambda: {"cycles_analyzed": 24, "opened_signals": 3},
        "graduation": lambda: {
            "summary": {"ready_count": 1, "enabled_count": 0, "needs_data_count": 3, "not_recommended_count": 0},
            "features": [{"key": "ASTRA_SHADOW_EVAL_ENABLED", "status": "ready"}],
        },
    }

    rep = run_copilot_patrol(
        data_dir=tmp_path,
        now_ts=1_700_000_000.0,
        notify=False,
        collectors=collectors,
    )
    assert rep["read_only"] is True
    assert rep["status"] == "warning"
    assert rep["health_score"] < 100
    assert "每日只读巡检简报" in rep["digest_md"]
    assert len(published) == 0

    loaded = load_latest_patrol(data_dir=tmp_path)
    assert loaded is not None and loaded["health_score"] == rep["health_score"]
    assert (tmp_path / "copilot_patrol_history.json").is_file()

    # With notify=True: sends patrol.daily_digest
    rep2 = run_copilot_patrol(
        data_dir=tmp_path,
        now_ts=1_700_000_100.0,
        notify=True,
        publish_fn=fake_publish,
        collectors=collectors,
    )
    assert rep2.get("notified_event_id") == "ev-patrol-1"
    assert len(published) == 1
    assert published[0]["event_type"] == "patrol.daily_digest"
