"""Tests for v2.2.1 proactive Agent diagnostics, recurring issue tracking, and read-only tools."""
from __future__ import annotations

import ast
from pathlib import Path
import time

import pytest

from astra_backend import risk_incidents
from astra_backend.agent import capabilities, proactive_diagnostics
from astra_backend.agent.tools_read import execute_read_tool
from astra_backend.execution.risk_tiers import cycle_policy
from astra_backend.trace_store import TraceStore
from scripts import okx_runtime
from scripts.copilot_patrol import load_latest_patrol, run_copilot_patrol

ROOT = Path(__file__).resolve().parents[2]


def test_proactive_diagnostics_ast_forbids_write_or_trading_imports():
    src = (ROOT / "astra_backend" / "agent" / "proactive_diagnostics.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden = {"tools_write", "proposals", "okx_rest", "ai_factor_trader", "order_submit"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not any(f in alias.name for f in forbidden), f"forbidden import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not any(f in mod for f in forbidden), f"forbidden from-import: {mod}"


def test_collect_proactive_diagnostics_produces_evidence_backed_findings():
    now_ts = 1_770_000_000.0
    now_ms = int(now_ts * 1000)

    def fake_health():
        return {
            "state": "critical",
            "venue": "okx",
            "environment": "demo",
            "checks": [
                {"area": "protection", "state": "critical", "reason": "check_stops", "metrics": {"gaps": 1, "errors": 0}},
                {"area": "execution", "state": "degraded", "reason": "high_slippage", "metrics": {"avg_slippage_bps": "31.20"}},
                {"area": "risk", "state": "blocked", "reason": "paused", "metrics": {"paused": True}},
                {"area": "ai", "state": "unknown", "reason": "no_calls", "metrics": {}},
                {"area": "market", "state": "healthy", "reason": "market_fresh", "metrics": {}},
            ],
        }

    def fake_incidents(limit=20):
        del limit
        return {
            "stale": False,
            "items": [
                {
                    "id": now_ms - 600_000,
                    "started_ms": now_ms - 600_000,
                    "last_ms": now_ms - 60_000,
                    "recovered_ms": None,
                    "initial_reason": "health_protection",
                    "last_reason": "health_protection",
                    "peak": "severe",
                    "cycles": 4,
                    "blocked_count": 3,
                }
            ],
        }

    def fake_archive(window="24h", limit=20):
        del window, limit
        return {
            "quality": {
                "orders": {"total": 8, "filled": 3, "canceled": 4, "rejected": 1, "fill_rate_pct": "37.50"},
                "slippage": {"samples": 3, "avg_bps": "31.20", "p95_bps": "40.00", "worst_bps": "40.00"},
                "fill_wait": {"samples": 3, "avg_ms": 75_000, "p95_ms": 95_000, "max_ms": 95_000},
                "costs": {
                    "closed_positions": 4,
                    "gross_pnl_usd": "20.0000",
                    "net_pnl_usd": "12.0000",
                    "total_fee_usd": "8.0000",
                    "funding_fee_usd": "0.0000",
                    "cost_drag_usd": "8.0000",
                    "cost_to_gross_pct": "40.00",
                },
            },
            "non_filled": [
                {"outcome": "blocked", "reject_stage": "gate", "reject_code": "health_protection"} for _ in range(5)
            ],
        }

    res = proactive_diagnostics.collect_proactive_diagnostics(
        now_ts=now_ts,
        health_fn=fake_health,
        incidents_fn=fake_incidents,
        archive_fn=fake_archive,
    )
    keys = {f["issue_key"] for f in res["findings"]}
    assert "health:protection:check_stops" in keys
    assert "health:execution:high_slippage" in keys
    assert "incident:open:health_protection" in keys
    assert "execution:low_fill_rate_24h" in keys
    assert "execution:slow_fill_wait_24h" in keys
    assert "execution:high_cost_drag_24h" in keys
    assert "execution:blocked_entries_spike_24h" in keys
    # Manual pause and idle no_calls should not create noisy patrol alerts.
    assert "health:risk:paused" not in keys
    assert "health:ai:no_calls" not in keys

    for finding in res["findings"]:
        assert finding["evidence"]
        assert finding["impact"]
        assert finding["recommendation"]
        assert finding["verification"]
        assert finding["action_path"].startswith("/admin/")


def test_patrol_tracks_consecutive_recurrence_and_resolution(tmp_path: Path):
    base_collectors = {
        "ops_alerts": lambda: {"firing_count": 0, "critical_count": 0, "rules": []},
        "conflicts": lambda: {"ok": True, "critical_count": 0, "warning_count": 0, "conflicts": []},
        "llm_cost": lambda: {"ok": True, "cost_breakdown": {"totals": {"total_calls": 5, "failed_calls": 0, "estimated_cost_usd": 0.05}}},
        "funnel": lambda: {"cycles_analyzed": 10, "opened_signals": 1},
        "graduation": lambda: {"summary": {"ready_count": 0}, "features": []},
        "execution_quality": lambda: {"alerts": []},
    }
    recurring_proactive = {
        "findings": [
            {
                "issue_key": "health:execution:high_slippage",
                "severity": "warning",
                "category": "health_center",
                "title": "健康检查异常：execution (high_slippage)",
                "detail": "avg_slippage_bps=30.00",
                "evidence": "avg_slippage_bps=30.00",
                "impact": "侵蚀净收益",
                "recommendation": "检查挂单路由",
                "verification": "滑点降至 25 bps 以内",
                "action_path": "/admin/logs/trades",
                "penalty": 8,
            }
        ],
        "sections": {
            "health_center": {"state": "degraded", "non_healthy_count": 1},
            "risk_incidents": {"open_count": 0, "incidents_24h": 0, "blocked_intents_24h": 0, "stale": False},
            "execution_archive": {"orders_24h": 4, "filled_24h": 4, "avg_slippage_bps": "30.00", "total_fee_usd": "1.2000", "non_filled_blocked_24h": 0},
        },
    }

    r1 = run_copilot_patrol(
        data_dir=tmp_path,
        now_ts=1_770_000_000.0,
        notify=False,
        collectors={**base_collectors, "proactive": lambda: recurring_proactive},
    )
    assert r1["issue_tracker"]["recurring_count"] == 0
    assert r1["findings"][0]["recurrence"] == {"consecutive_runs": 1, "recent_runs": 1, "status": "new"}

    r2 = run_copilot_patrol(
        data_dir=tmp_path,
        now_ts=1_770_086_400.0,
        notify=False,
        collectors={**base_collectors, "proactive": lambda: recurring_proactive},
    )
    assert r2["issue_tracker"]["recurring_count"] == 1
    assert r2["issue_tracker"]["consecutive_max"] == 2
    assert r2["findings"][0]["recurrence"] == {"consecutive_runs": 2, "recent_runs": 2, "status": "recurring"}
    assert "连续 2 轮" in r2["digest_md"]

    r3 = run_copilot_patrol(
        data_dir=tmp_path,
        now_ts=1_770_172_800.0,
        notify=False,
        collectors={**base_collectors, "proactive": lambda: {"findings": [], "sections": {}}},
    )
    assert r3["status"] == "healthy"
    assert r3["issue_tracker"]["recurring_count"] == 0
    assert r3["issue_tracker"]["resolved_since_last"] == ["health:execution:high_slippage"]
    assert "较上轮已解除" in r3["digest_md"]
    assert load_latest_patrol(data_dir=tmp_path)["issue_tracker"]["resolved_since_last"] == ["health:execution:high_slippage"]


def test_agent_read_tools_and_capability_routing_preserve_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env = okx_runtime.OKXEnvironment("demo", "acct-patrol-1", "secret", "passphrase")
    trace_db = tmp_path / "astra_trace.db"
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ASTRA_TRACE_DB", str(trace_db))
    monkeypatch.setattr(okx_runtime, "current_environment", lambda: env)

    now_ms = time.time_ns() // 1_000_000
    store = TraceStore(trace_db)
    uid = store.open_or_resolve_position(
        account_key=env.identity,
        venue=env.venue,
        environment=env.mode,
        inst_id="BTC-USDT-SWAP",
        pos_side="long",
        open_ts_ms=now_ms - 10_000,
        open_px=100.0,
        initial_sz=1.0,
        position_uid="pos-agent-1",
    )
    policy = cycle_policy("health_quote", False, False)
    risk_incidents.record_cycle(env, dict(policy, clean=False), at_ms=now_ms - 5_000)

    health_res = execute_read_tool("inspect_system_health", {})
    assert health_res["ok"] is True
    assert len(health_res["checks"]) == 8

    inc_res = execute_read_tool("inspect_risk_incidents", {"status": "open"})
    assert inc_res["ok"] is True
    assert len(inc_res["items"]) == 1

    arch_res = execute_read_tool("inspect_trade_archive", {"window": "24h"})
    assert arch_res["ok"] is True
    assert arch_res["items"][0]["position_uid"] == uid

    dossier_res = execute_read_tool("inspect_trade_archive", {"position_uid": uid})
    assert dossier_res["ok"] is True
    assert dossier_res["position"]["position_uid"] == uid
    assert len(dossier_res["stages"]) == 7

    # Cross-account isolation on dossier lookup.
    other = okx_runtime.OKXEnvironment("demo", "acct-other", "s", "p")
    monkeypatch.setattr(okx_runtime, "current_environment", lambda: other)
    missing = execute_read_tool("inspect_trade_archive", {"position_uid": uid})
    assert missing == {"ok": False, "error": "position_not_found", "position_uid": uid}

    # Capability routing exposes read-only tools in analysis mode without write tools.
    tb = capabilities.Toolbox("analysis", False, "请巡检系统健康、风控事故和最近滑点损耗")
    tool_names = {s["name"] for s in tb.tools}
    assert {"inspect_system_health", "inspect_risk_incidents"} <= tool_names
    tb_orders = capabilities.Toolbox("analysis", False, "请分析最近成交滑点和交易档案损耗")
    assert "inspect_trade_archive" in {s["name"] for s in tb_orders.tools}
    assert not any(name.startswith("propose_") for name in tool_names)
