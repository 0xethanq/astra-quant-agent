"""Direct unit tests for extracted agent and replay helper modules."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import json
import sqlite3
from unittest.mock import patch

import pytest

from astra_backend.agent import (
    message_formats,
    policy_inspection,
    preview_context,
    proposal_rollback,
    store_schema,
)
from astra_backend.agent.store import AgentStore
from astra_backend.replay import legacy_allocation
from astra_backend.replay.loader import BAR_MS


def test_message_formats_normalize_and_convert_all_provider_formats():
    tools = [
        {
            "name": "inspect_positions",
            "description": "Read active positions",
            "parameters": {"type": "object", "properties": {"symbol": {"type": "string"}}},
        }
    ]

    assert message_formats._normalize_tools_for_format("claude_messages", []) == []

    claude_tools = message_formats._normalize_tools_for_format("claude_messages", tools)
    assert claude_tools == [
        {
            "name": "inspect_positions",
            "description": "Read active positions",
            "input_schema": {"type": "object", "properties": {"symbol": {"type": "string"}}},
        }
    ]

    responses_tools = message_formats._normalize_tools_for_format("openai_responses", tools)
    assert responses_tools[0]["type"] == "function"
    assert responses_tools[0]["name"] == "inspect_positions"

    chat_tools = message_formats._normalize_tools_for_format("openai_chat", tools)
    assert chat_tools[0]["function"]["name"] == "inspect_positions"

    msgs = [
        {"role": "system", "content": "Rule A"},
        {"role": "system", "content": "Rule B"},
        {"role": "user", "content": "Check BTC"},
        {
            "role": "assistant",
            "content": "Calling tool",
            "tool_calls": [
                {"id": "call_1", "name": "inspect_positions", "arguments": '{"symbol":"BTC"}'},
                {"id": "call_2", "name": "inspect_positions", "arguments": "{bad-json"},
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": '{"ok": true}'},
        {"role": "tool", "tool_call_id": "call_2", "content": '{"ok": false}'},
    ]

    system_text, claude_msgs = message_formats._convert_messages_for_claude(msgs)
    assert system_text == "Rule A\n\nRule B"
    assert claude_msgs[0] == {"role": "user", "content": "Check BTC"}
    assert claude_msgs[1]["role"] == "assistant"
    assert claude_msgs[1]["content"][1]["input"] == {"symbol": "BTC"}
    assert claude_msgs[1]["content"][2]["input"] == {}
    assert claude_msgs[2]["role"] == "user"
    assert len(claude_msgs[2]["content"]) == 2
    assert claude_msgs[2]["content"][0]["tool_use_id"] == "call_1"

    resp_items = message_formats._convert_messages_for_responses(msgs)
    assert any(item.get("type") == "function_call" and item.get("call_id") == "call_1" for item in resp_items)
    assert any(item.get("type") == "function_call_output" and item.get("call_id") == "call_2" for item in resp_items)

    chat_msgs = message_formats._convert_messages_for_openai_chat(
        [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "c1", "name": "inspect_positions", "arguments": {"symbol": "ETH"}}],
            },
            {"role": "tool", "tool_call_id": "c1", "content": '{"ok": true}'},
        ]
    )
    assert chat_msgs[0]["content"] is None
    assert chat_msgs[0]["tool_calls"][0]["function"]["name"] == "inspect_positions"
    assert chat_msgs[1]["role"] == "tool"


def test_policy_inspection_list_and_diff(tmp_path):
    archive_file = tmp_path / "snap_abc.json"
    archive_file.write_text(
        json.dumps(
            {
                "metadata": {"created_at": "2026-01-01T00:00:00Z"},
                "package": {
                    "risk_config": {"ASTRA_MAX_LEVERAGE": 5, "ASTRA_MIN_RISK_REWARD": 2.0},
                    "prompt_config": {"active_profile_id": "old_prof"},
                    "council_config": {"enabled": False, "consensus_mode": "majority"},
                    "evolution_memory": {"lessons": [{"id": 1}]},
                },
            }
        ),
        encoding="utf-8",
    )
    current_pkg = {
        "package": {
            "risk_config": {"ASTRA_MAX_LEVERAGE": 8, "ASTRA_MIN_RISK_REWARD": 2.0},
            "prompt_config": {"active_profile_id": "new_prof"},
            "council_config": {"enabled": True, "consensus_mode": "unanimous"},
            "evolution_memory": {"lessons": [{"id": 1}, {"id": 2}]},
        }
    }

    with (
        patch("astra_backend.policy_snapshot.generate_policy_snapshot", return_value={"policy_version": "v2", "policy_hash": "h1", "summary": "ok"}),
        patch("astra_backend.policy_snapshot.capture_full_strategy_package", return_value=current_pkg),
        patch("astra_backend.policy_snapshot.package_identity", return_value="pkg_hash_1"),
        patch("astra_backend.policy_snapshot.load_archive_index", return_value=[{"hash": "a"}, {"hash": "b"}, {"hash": "c"}]),
    ):
        listed = policy_inspection._tool_list_policy_snapshots({"limit": 2})
        assert listed["current"]["package_hash"] == "pkg_hash_1"
        assert len(listed["archives"]) == 2

    assert "error" in policy_inspection._tool_diff_policy_snapshot({})

    with (
        patch("astra_backend.policy_snapshot._resolve_archive_file", return_value=tmp_path / "missing.json"),
        patch("astra_backend.policy_snapshot.capture_full_strategy_package", return_value=current_pkg),
    ):
        missing_res = policy_inspection._tool_diff_policy_snapshot({"target_hash": "nope"})
        assert "error" in missing_res

    with (
        patch("astra_backend.policy_snapshot._resolve_archive_file", return_value=archive_file),
        patch("astra_backend.policy_snapshot.capture_full_strategy_package", return_value=current_pkg),
    ):
        diff = policy_inspection._tool_diff_policy_snapshot({"target_hash": "snap_abc"})
        assert diff["risk_diffs"] == [{"key": "ASTRA_MAX_LEVERAGE", "current": 8, "snapshot": 5}]
        assert diff["prompt_diff"] == {"current_active_profile": "new_prof", "snapshot_active_profile": "old_prof"}
        assert diff["council_diff"]["current"]["enabled"] is True
        assert diff["memory_diff"] == {"current_count": 2, "snapshot_count": 1}


def test_preview_context_reports_missing_and_formats_live_cache():
    with (
        patch.object(preview_context, "_read_data_json", return_value={}),
        patch("astra_backend.dashboard_cache.CACHE_DATA", None),
    ):
        text, meta = preview_context._build_live_snapshot_market_context()
        assert meta["source"] == "live"
        assert "dashboard 缓存不可用" in meta["missing"]
        assert "账户快照" in meta["missing"]
        assert "因子快照" in meta["missing"]
        assert "禁止臆造行情" in text

    sample_factor = {
        "time_str": "2026-04-01 12:00:00",
        "instruments": [
            {
                "instId": "BTC-USDT-SWAP",
                "price": 85000.0,
                "chg24h": 1.5,
                "trend_momentum": {"adx_1h": 26, "rsi_14": 54, "trend_regime": "BULL"},
                "volatility_channel": {"atr_1h": 420},
                "volume_money_flow": {"cmf_1h": 0.12},
                "smart_money_derivatives": {"weighted_long_pct": 61},
            }
        ],
    }
    sample_cache = {
        "account": {"avail_eq": "1234.5", "total_eq": "2000.0"},
        "positions": [{"instId": "BTC-USDT-SWAP", "posSide": "long", "pos": "1", "upl": "12.3"}],
        "pending_orders": [],
    }
    with (
        patch.object(preview_context, "_read_data_json", return_value=sample_factor),
        patch("astra_backend.dashboard_cache.CACHE_DATA", sample_cache),
        patch("scripts.brain.prompt.construct_full_market_prompt", side_effect=RuntimeError("fallback")),
    ):
        text, meta = preview_context._build_live_snapshot_market_context()
        assert meta["missing"] == []
        assert meta["available_usdt"] == "1234.5"
        assert meta["instruments"] == 1
        assert "BTC-USDT-SWAP" in text
        assert "1234.5 USDT" in text


def test_store_schema_and_additive_migrations():
    conn = sqlite3.connect(":memory:")
    conn.executescript(store_schema.SCHEMA)
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    assert {"agent_sessions", "agent_messages", "agent_proposals", "agent_preferences"} <= tables
    conn.close()

    legacy = sqlite3.connect(":memory:")
    legacy.executescript(
        """
        CREATE TABLE agent_sessions (id TEXT PRIMARY KEY, title TEXT NOT NULL);
        CREATE TABLE agent_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL);
        """
    )
    store_schema._ensure_migrations(legacy)
    store_schema._ensure_migrations(legacy)
    sess_cols = {row[1] for row in legacy.execute("PRAGMA table_info(agent_sessions)").fetchall()}
    msg_cols = {row[1] for row in legacy.execute("PRAGMA table_info(agent_messages)").fetchall()}
    assert {"pinned", "summary_text", "summary_upto_msg_id"} <= sess_cols
    assert {"cards_json", "followups_json", "model_meta_json"} <= msg_cols
    legacy.close()


def test_proposal_rollback_guards_and_execution(tmp_path):
    store = AgentStore(path=tmp_path / "agent.db")
    sess = store.create_session(title="Rollback test", actor="admin")

    with pytest.raises(KeyError):
        proposal_rollback.rollback_proposal(store, "missing_id", actor="admin")

    pending = store.create_proposal(
        session_id=sess["id"],
        title="Pending change",
        summary="not applied",
        items=[{"id": "i1", "domain": "risk", "action": "update"}],
    )
    with pytest.raises(ValueError, match="仅支持回滚已应用提案"):
        proposal_rollback.rollback_proposal(store, pending["id"], actor="admin")

    draft_only = store.create_proposal(
        session_id=sess["id"],
        title="Draft only",
        summary="create version",
        items=[{"id": "i1", "domain": "strategy", "action": "create_version"}],
    )
    store.update_proposal(
        draft_only["id"],
        "applied",
        applied_result={"results": [{"item_id": "i1", "ok": True}]},
        actor="admin",
    )
    with pytest.raises(ValueError, match="策略草案没有修改运行配置"):
        proposal_rollback.rollback_proposal(store, draft_only["id"], actor="admin")

    applied = store.create_proposal(
        session_id=sess["id"],
        title="Order mode change",
        summary="switch to market",
        items=[{"id": "i1", "domain": "execution", "action": "set_order_mode"}],
    )
    store.update_proposal(
        applied["id"],
        "applied",
        pre_state={"order_mode": "limit"},
        applied_result={"results": [{"item_id": "i1", "ok": True}]},
        actor="admin",
    )

    with (
        patch("astra_backend.settings_store.update_env") as mock_update_env,
        patch("astra_backend.config.refresh_settings") as mock_refresh,
        patch.object(proposal_rollback, "audit_record") as mock_audit,
        patch.object(proposal_rollback, "build_state_summary", return_value={"ok": True}),
    ):
        res = proposal_rollback.rollback_proposal(store, applied["id"], actor="admin")
        assert res["ok"] is True
        assert any("limit" in line for line in res["details"])
        mock_update_env.assert_called_once_with({"ASTRA_ORDER_MODE": "limit"})
        mock_refresh.assert_called_once()
        mock_audit.assert_called_once()

    with pytest.raises(ValueError, match="不可重复回滚"):
        proposal_rollback.rollback_proposal(store, applied["id"], actor="admin")


def test_legacy_allocation_builds_packages_and_allocates_orders():
    start_day = datetime(2026, 3, 1, 0, 0, tzinfo=timezone.utc).date()
    start_ms = int(datetime(2026, 3, 1, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)

    minutes = {
        "BTC-USDT-SWAP": [
            [start_ms + idx * BAR_MS, 100.0 + idx * 0.1, 101.0 + idx * 0.1, 99.5 + idx * 0.1, 100.5 + idx * 0.1, 10.0]
            for idx in range(20)
        ]
    }
    four_hours = {
        "BTC-USDT-SWAP": (
            [start_ms + i * 16 * BAR_MS for i in range(5)],
            [[start_ms + i * 16 * BAR_MS, 100.0, 105.0, 95.0, 102.0, 100.0] for i in range(5)],
        )
    }

    class _StubAdapter:
        equity = 10_000.0

        def fetch_funding_rate(self, _symbol: str) -> float:
            return 0.0001

        def list_protective_orders(self) -> list[dict]:
            return []

    adapter = _StubAdapter()
    as_of = start_ms + 12 * BAR_MS
    with patch("astra_backend.replay.legacy_allocation.replay_attr", return_value=lambda *_a, **_kw: {"atr_4h": 2.0, "close_4h": 101.7}):
        pkgs = legacy_allocation.build_bar_packages(
            adapter=adapter,
            timestamp=as_of,
            as_of=as_of,
            start_day=start_day,
            minutes=minutes,
            four_hours=four_hours,
            oi_data={"BTC-USDT-SWAP": [{"ts_ms": as_of - BAR_MS, "oi_usd": 5_000_000.0}, {"ts_ms": as_of + BAR_MS, "oi_usd": 9_999_999.0}]},
            is_v2=False,
            is_v3=False,
        )
    assert len(pkgs) == 1
    assert pkgs[0]["instId"] == "BTC-USDT-SWAP"
    assert pkgs[0]["smart_money"] == {"oi_usd": 5_000_000.0}
    assert pkgs[0]["fundingRate"] == pytest.approx(0.0001)

    decisions: Counter[str] = Counter()
    owned: dict[str, dict] = {}
    decision_trace: list[dict] = []
    risk = {
        "min_rr": 2.0,
        "max_rr": 10.0,
        "max_positions": 3,
        "max_direction": 2,
        "max_portfolio_open_r": 4.0,
        "max_initial_entry_r": 1.0,
        "margin_ratio": 0.5,
        "leverage": 5.0,
        "risk_usdt": 200.0,
    }
    price = pkgs[0]["price"]
    orders = legacy_allocation.allocate_legacy_bar_orders(
        mode="llm",
        version={},
        packages=pkgs,
        adapter=adapter,
        live={},
        owned=owned,
        minutes=minutes,
        row_idx=12,
        as_of=as_of,
        entry_policy="original",
        prompt="sys",
        risk=risk,
        eff_risk_ratio=0.01,
        specs={"BTC": {"ctVal": 1.0, "lotSz": 1.0, "minSz": 1.0}},
        decisions=decisions,
        trace_row={"ts": as_of, "actions": {}},
        decide=lambda _sys, _usr: {
            "decisions": {
                "BTC-USDT-SWAP": {
                    "action": "BUY_LONG",
                    "entry_price": price,
                    "stop_loss_price": price - 2.0,
                    "take_profit_price": price + 6.0,
                    "confidence": 82,
                    "trail_atr_mult": 3.0,
                }
            }
        },
        decision_trace=decision_trace,
    )
    assert len(orders) == 1
    assert orders[0]["symbol"] == "BTC-USDT-SWAP"
    assert orders[0]["pos_side"] == "long"
    assert orders[0]["contracts"] > 0
    assert "BTC" in owned
    assert decisions["BUY_LONG"] == 1
    assert len(decision_trace) == 1
