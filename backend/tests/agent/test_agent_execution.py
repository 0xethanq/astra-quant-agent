"""Crash boundaries in the SQLite approval journal."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
import sqlite3

import pytest

from astra_backend.agent import change_control, execution, proposals, store_schema
from astra_backend.agent.store import AgentStore
from astra_backend.agent.tools_write import build_proposal_item


def test_execution_plan_migrates_existing_database_once(tmp_path):
    db = tmp_path / "legacy.sqlite"
    with sqlite3.connect(db) as con:
        con.executescript(store_schema.SCHEMA)
        con.execute(
            "INSERT INTO agent_sessions(id,title,actor,created_at,updated_at) VALUES ('old','old','admin','a','a')"
        )
        con.execute(
            "INSERT INTO agent_proposals(id,session_id,title,status,items_json,created_at) VALUES ('p','old','test','pending','[]','a')"
        )
    with ThreadPoolExecutor(4) as pool:
        records = list(pool.map(lambda _: AgentStore(db).get_proposal("p"), range(4)))
    assert all(
        record["execution"] == {} and record["status"] == "pending"
        for record in records
    )
    with sqlite3.connect(db) as con:
        assert (
            con.execute(
                "SELECT COUNT(1) FROM schema_migrations WHERE version='agent_002_execution_plan'"
            ).fetchone()[0]
            == 1
        )


def test_stale_selection_and_checkpoint_rollback(tmp_path):
    store = AgentStore(tmp_path / "agent.db")
    sid = store.create_session("owner")["id"]
    pid = store.create_proposal(sid, "review", [{"id": "old"}])["id"]
    store.update_proposal(pid, "pending", items=[{"id": "new"}])
    assert store.claim_proposal(pid, expected_items=[{"id": "old"}]) is None
    token = store.claim_proposal(pid, expected_items=[{"id": "new"}])
    assert token and token not in str(store.get_proposal(pid))
    with pytest.raises(ValueError):
        store.begin_step(pid, token, 0, "write")
    store.checkpoint(pid, token, "snapshot", {}, [])
    store.begin_step(pid, token, 0, "write")
    with pytest.raises(ValueError):
        store.checkpoint(pid, token, "snapshot", {}, [{"ok": True}], step=1)
    assert store.get_proposal(pid)["applied_result"]["results"] == []
    assert store.recent_steps(sid)[0]["state"] == "running"


@pytest.fixture
def journal(tmp_path, monkeypatch):
    from astra_backend import policy_snapshot

    monkeypatch.setattr(policy_snapshot, "ARCHIVE_DIR", tmp_path / "archive")
    monkeypatch.setenv("ASTRA_AUDIT_FILE", str(tmp_path / "audit.log"))
    store = AgentStore(tmp_path / "agent.db")
    sid = store.create_session("owner")["id"]
    items = [
        build_proposal_item("propose_ops_action", {"action": name})
        for name in (
            "run_dry_run",
            "trigger_evolution_review",
            "cancel_stale_limit_orders",
        )
    ]
    pid = store.create_proposal(sid, "review", items)["id"]
    return store, pid, items


def test_live_operation_cannot_be_reconciled_or_duplicated(journal, monkeypatch):
    store, pid, items = journal
    entered, release = Event(), Event()
    calls = []

    def operation(item, actor):
        calls.append(item["id"])
        entered.set()
        assert release.wait(10)
        return {"ok": True, "detail": "completed"}

    monkeypatch.setattr(proposals, "_apply_single_item", operation)
    with ThreadPoolExecutor(1) as pool:
        work = pool.submit(
            proposals.apply_proposal, store, pid, "admin", [items[0]["id"]]
        )
        try:
            assert entered.wait(10)
            other = AgentStore(store.resolved_path())
            with pytest.raises(change_control.Conflict):
                execution.reconcile(other, pid, "admin", close_unknown=True)
            with pytest.raises(change_control.Conflict):
                proposals.apply_proposal(other, pid, "admin", [items[0]["id"]])
            # No SQLite write transaction spans the external call.
            assert other.create_session("owner")["id"]
        finally:
            release.set()
        assert work.result()["status"] == "applied"
    assert calls == [items[0]["id"]]


def test_partial_failure_stops_remaining_operations(journal, monkeypatch):
    store, pid, items = journal
    calls = []

    def dispatch(item, actor):
        calls.append(item["id"])
        if len(calls) == 2:
            raise OSError("private details")
        return {"ok": True}

    monkeypatch.setattr(proposals, "_apply_single_item", dispatch)
    response = proposals.apply_proposal(
        store, pid, "admin", confirmations={"_global": "CANCEL STALE ORDERS"}
    )
    assert response["status"] == "review_required"
    assert execution.reconcile(store, pid, "admin")["observation"] == "unknown"
    archived = execution.reconcile(store, pid, "admin", close_unknown=True)
    assert archived["status"] == "partially_applied"
    assert archived["results"][-1]["verification"] == "not_started"
    assert [r["verification"] for r in response["results"]] == ["receipt", "unknown"]
    assert calls == [i["id"] for i in items[:2]]
    assert "private details" not in str(response)
    assert not response["proposal"]["execution"]["steps"][0]["reversible"]


def test_missing_receipt_is_not_replayed_after_restart(journal, monkeypatch):
    store, pid, items = journal
    calls = []

    def interrupt(item, actor):
        calls.append(item["id"])
        raise SystemExit("simulated interruption")

    monkeypatch.setattr(proposals, "_apply_single_item", interrupt)
    with pytest.raises(SystemExit):
        proposals.apply_proposal(store, pid, "admin", [i["id"] for i in items[:2]])
    reopened = AgentStore(store.resolved_path())
    pending = reopened.get_proposal(pid)
    assert [s["item_id"] for s in pending["execution"]["steps"]] == [
        i["id"] for i in items[:2]
    ]
    with monkeypatch.context() as changed:
        changed.setattr(change_control, "scope", lambda: "different account")
        with pytest.raises(change_control.Conflict):
            execution.reconcile(reopened, pid, "admin", close_unknown=True)
    inspection = execution.reconcile(reopened, pid, "admin")
    assert inspection["observation"] == "unknown"
    assert reopened.get_proposal(pid)["status"] == "pending"
    archived = execution.reconcile(reopened, pid, "admin", close_unknown=True)
    assert archived["status"] == "failed"
    assert [r["verification"] for r in archived["results"]] == [
        "unknown",
        "not_started",
    ]
    assert reopened.recent_steps(pending["session_id"])[0]["state"] == "error"
    with pytest.raises(change_control.Conflict):
        execution.reconcile(reopened, pid, "admin", close_unknown=True)
    assert calls == [items[0]["id"]]


def test_recover_completed_checkpoint_without_another_call(journal, monkeypatch):
    store, pid, items = journal
    done = []

    def execute(item, actor):
        done.append(item["id"])
        return {"ok": True}

    monkeypatch.setattr(proposals, "_apply_single_item", execute)

    def stop(*args, **kwargs):
        raise SystemExit("before finalization")

    with monkeypatch.context() as crash:
        crash.setattr(execution, "finish", stop)
        with pytest.raises(SystemExit):
            proposals.apply_proposal(store, pid, "admin", [items[1]["id"]])
    reopened = AgentStore(store.resolved_path())
    recovered = execution.reconcile(reopened, pid, "supervisor")
    assert recovered["status"] == "applied"
    assert recovered["proposal"]["execution"]["actor"] == "admin"
    assert recovered["proposal"]["applied_result"]["reconciled_by"] == "supervisor"
    assert done == [items[1]["id"]]
