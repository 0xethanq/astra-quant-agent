"""Versioned source, permission boundaries and durable proposal checks."""

import asyncio
import sqlite3
from types import SimpleNamespace

import pytest

from astra_backend.agent import (
    capabilities,
    change_control,
    diagnostics,
    engine,
    project,
    proposals,
)
from astra_backend.agent.store import AgentStore, AppliedProposalConflictError
from astra_backend.agent.tools_write import build_proposal_item


def test_toolbox_filters_before_execution_and_counts_reported_usage():
    with pytest.raises(PermissionError):
        capabilities.Toolbox("develop", False, "test")
    for mode, privileged in (("analysis", True), ("manage", False), ("manage", True)):
        box = capabilities.Toolbox(mode, privileged, "复盘亏损")
        assert "inspect_exit_losses" in [t["name"] for t in box.tools]
        assert len(box.tools) <= 10
        for group in capabilities.GROUPS:
            names = box.load(group)["loaded"]
            assert not {
                "start_shadow_comparison",
                "start_strategy_replay",
                "dry_run_decision_preview",
                "inspect_source",
            }.intersection(names)
            if mode == "analysis" or not privileged:
                assert not any(
                    n.startswith("propose_") or n == "save_agent_preference"
                    for n in names
                )
    total = {}
    capabilities.count_usage(
        total, {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14}
    )
    capabilities.count_usage(total, {"input_tokens": 9, "output_tokens": 6})
    assert total["total_tokens"] == 29


def test_ledger_uses_position_net_and_excludes_unrelated_accounts(monkeypatch):
    monkeypatch.setattr(
        "scripts.okx_runtime.current_environment",
        lambda: SimpleNamespace(mode="demo", identity="acct"),
    )
    monkeypatch.setattr(diagnostics, "active_venue", lambda: "okx")
    base = dict(
        inst="BTC-USDT-SWAP",
        status="closed",
        environment="demo",
        position_uid="p",
        account_key="acct",
        net_pnl="0.20",
        id="first",
    )
    last = dict(
        base,
        id="last",
        net_pnl="-0.31",
        profit_guard={"peak_r": "0.93", "idle_s": 300, "observed_s": 555},
    )
    rows = [
        base,
        last,
        last,
        dict(last, position_uid="other", account_key="other"),
        dict(last, position_uid="live", environment="live"),
        dict(last, position_uid="untagged", account_key=None),
        dict(last, position_uid="wrong", venue="other"),
        dict(base, position_uid=None),
        dict(base, position_uid="missing", net_pnl="NaN"),
        dict(base, position_uid="no-peak", net_pnl="-1"),
    ]
    monkeypatch.setattr(diagnostics, "_read_data_json", lambda *_: rows)

    def query(**filters):
        assert filters["account_key"] == "acct"
        return [{"position_uid": "p"}]

    monkeypatch.setattr(
        "astra_backend.trace_store.get_trace_store",
        lambda: SimpleNamespace(query_closed_positions=query),
    )
    base.pop("account_key")
    result = diagnostics.exit_losses(symbol="BTC")
    assert result["excluded_unverified_account_rows"] == 1
    assert result["sampled"] == 3
    assert result["counts"] == {
        "favorable_then_loss": 1,
        "missing_net": 1,
        "missing_peak": 1,
    }
    assert result["excluded_rows_without_uid"] == 1
    case = next(c for c in result["cases"] if c["position_uid"] == "p")
    assert (case["legs"], case["net_pnl"], case["idle_s"]) == (2, "-0.11", 300)


def test_versioned_patch_only_after_read_and_never_mutates_checkout(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(project, "ROOT", tmp_path)
    name = "frontend/src/demo.ts"
    path = tmp_path / name
    path.parent.mkdir(parents=True)
    original = "export const threshold = 1\n"
    path.write_text(original)
    link = path.with_name("linked.ts")
    link.symlink_to(path)
    index = project.build_index(
        [
            name,
            "frontend/src/linked.ts",
            "backend/data/test.py",
            "frontend/src/../src/demo.ts",
            "backend/astra_gateway/secrets.py",
        ]
    )
    assert list(index) == [name]
    monkeypatch.setattr(project, "catalog", lambda: ("a" * 40, index))
    box = capabilities.Toolbox("develop", True, "test")
    args = {
        "summary": "Adjust threshold",
        "edits": [dict(path=name, before="threshold = 1", after="threshold = 2")],
    }
    with pytest.raises(ValueError):
        box.extra("draft_source_patch", args)
    assert box.extra("inspect_source", {"query": "threshold"})["hits"][0]["line"] == 1
    assert box.extra("inspect_source", {"path": name})["lines"] == [
        "1 " + original.strip()
    ]
    task = box.extra("draft_source_patch", args)
    assert task["status"] == "draft" and "+export const threshold = 2" in task["patch"]
    assert path.read_text() == original
    path.write_text("token='sensitive_data'\n")
    with pytest.raises(ValueError):
        box.extra("inspect_source", {"path": name})
    index.update(project.build_index([name]))
    assert box.extra("inspect_source", {"path": name})["lines"] == ["1 [redacted]"]
    with pytest.raises(ValueError):
        box.extra("inspect_source", {"path": name, "shell": "ls"})


def test_invented_calls_denied_even_for_superadmin_and_budget_stops_second_turn(
    tmp_path, monkeypatch
):
    store = AgentStore(tmp_path / "tasks.sqlite")
    sid = store.create_session("operator")["id"]
    calls = []

    async def stream(runtime, messages, tools, **kwargs):
        calls.append(1)
        yield {"type": "usage", "usage": {"total_tokens": 32000}}
        yield {
            "type": "tool_calls",
            "calls": [
                dict(id=str(i), name=name, arguments={"private": "do not log"})
                for i, name in enumerate(
                    (
                        "start_shadow_comparison",
                        "propose_entry_pause",
                        "save_agent_preference",
                        "draft_source_patch",
                    )
                )
            ],
        }

    monkeypatch.setattr(engine, "stream_llm_turn", stream)
    monkeypatch.setattr(
        engine, "resolve_agent_llm_runtime", lambda *a, **kw: {"model": "test"}
    )
    monkeypatch.setattr(engine, "resolve_fallback_llm_runtime", lambda *a, **kw: None)
    monkeypatch.setattr(engine, "build_live_snapshot_block", lambda: "")
    monkeypatch.setattr(engine, "build_state_summary", lambda: {})

    async def run():
        return [
            e
            async for e in engine.run_agent_chat(
                store,
                session_id=sid,
                user_message="暂停开仓",
                actor="operator",
                is_superadmin=True,
                mode="analysis",
            )
        ]

    events = asyncio.run(run())
    assert calls == [1] and events[-1]["type"] == "done"
    assert "do not log" not in str(events)
    assert store.list_proposals(sid) == []
    steps = AgentStore(tmp_path / "tasks.sqlite").recent_steps(sid)
    assert len(steps) == 4 and all(
        s["operation"] == "denied" and s["state"] == "error" for s in steps
    )


def test_pending_edit_snapshot_failure_and_expired_approval(tmp_path, monkeypatch):
    store = AgentStore(tmp_path / "tasks.sqlite")
    sid = store.create_session("operator")["id"]
    item = build_proposal_item(
        "propose_entry_pause",
        {
            "paused": change_control.current([change_control.PAUSE])[
                change_control.PAUSE
            ]
            == "0"
        },
    )
    pid = store.create_proposal(sid, "pause", [item])["id"]
    store.update_proposal(pid, "pending", items=[item])
    confirm = {item["id"]: item["required_phrase"]}
    monkeypatch.setattr(
        "astra_backend.policy_snapshot.archive_current_policy", lambda **kw: {}
    )
    monkeypatch.setattr(
        change_control, "apply_checked", lambda *a: pytest.fail("unapproved change")
    )
    with pytest.raises(change_control.Conflict, match="快照"):
        proposals.apply_proposal(store, pid, "operator", confirmations=confirm)
    assert not store.get_proposal(pid)["resolved_at"] and not store.recent_steps(sid)
    item["approval"]["expires"] = 1
    store.update_proposal(pid, "pending", items=[item])
    with pytest.raises(change_control.Conflict, match="过期"):
        proposals.apply_proposal(store, pid, "operator", confirmations=confirm)


def test_interrupted_proposal_requires_reconciliation(tmp_path):
    path = tmp_path / "tasks.sqlite"
    store = AgentStore(path)
    sid = store.create_session("operator")["id"]
    pid = store.create_proposal(sid, "pause", [])["id"]
    token = store.claim_proposal(pid)
    store.checkpoint(pid, token, "snapshot", {}, [])
    store.record_step(sid, pid, 0, "entry_pause.update", "running")
    reopened = AgentStore(path)
    assert reopened.get_proposal(pid)["applied_result"]["needs_reconciliation"]
    assert reopened.claim_proposal(pid) is None
    with pytest.raises(AppliedProposalConflictError):
        reopened.delete_session(sid)
    with pytest.raises(AppliedProposalConflictError):
        reopened.truncate_messages_from(sid, 1)
    with pytest.raises(ValueError):
        reopened.update_proposal(pid, "applied", claim_token="invalid")
    with pytest.raises(ValueError):
        reopened.update_proposal(pid, "rejected")
    with pytest.raises(sqlite3.IntegrityError):
        reopened.record_step(sid, pid, 0, "entry_pause.update", "running")
    reopened.record_step(sid, pid, 0, "entry_pause.update", "ok")
    with pytest.raises(ValueError):
        reopened.record_step(sid, pid, 0, "entry_pause.update", "error")
    assert reopened.recent_steps(sid)[0]["state"] == "ok"
