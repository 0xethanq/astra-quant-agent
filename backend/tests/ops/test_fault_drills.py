"""Tests for isolated offline fault-injection drills, RBAC API, concurrency guard, and Agent tool."""
from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from astra_backend import fault_drills
from astra_backend.admin_auth import AdminAuthStore
from astra_backend.agent.tools_read import execute_read_tool

STATUS_URL = "/api/v1/admin/system/fault-drills"
RUN_URL = "/api/v1/admin/system/fault-drills/run"


def test_all_eight_fault_drills_pass_in_isolation(tmp_path: Path):
    report = fault_drills.run_fault_drills(data_dir=tmp_path, persist=True)
    assert report["offline_isolated"] is True
    assert report["live_state_touched"] is False
    assert report["total"] == 8
    assert report["passed"] == 8
    assert report["failed"] == 0
    assert report["status"] == "passed"
    assert (tmp_path / fault_drills.DRILL_LATEST_FILENAME).is_file()
    loaded = fault_drills.load_latest_report(data_dir=tmp_path)
    assert loaded is not None and loaded["passed"] == 8

    # Subset run and unknown scenario validation
    sub = fault_drills.run_fault_drills(
        scenario_ids=["stale_market_data_halt", "corrupt_database_fail_closed"],
        persist=False,
    )
    assert sub["total"] == 2 and sub["passed"] == 2
    with pytest.raises(ValueError, match="unknown_scenario"):
        fault_drills.run_fault_drills(scenario_ids=["does_not_exist"], persist=False)


def test_fault_drill_busy_lock_rejects_concurrent_run():
    assert fault_drills._DRILL_LOCK.acquire(False) is True
    try:
        with pytest.raises(RuntimeError, match="drill_busy"):
            fault_drills.run_fault_drills(persist=False)
    finally:
        fault_drills._DRILL_LOCK.release()


def test_fault_drill_http_routes_rbac_validation_and_agent_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from astra_backend import app as app_module

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    auth_store = AdminAuthStore(tmp_path / "admin.db")
    auth_store.initialize_from_legacy("InitialAdmin123456")
    auth_store.create_user("ops-viewer", "OperatorPass123456", role="admin")
    monkeypatch.setattr(app_module, "admin_auth", auth_store)
    client = TestClient(app_module.app)
    try:
        # Unauthenticated blocked
        assert client.get(STATUS_URL).status_code in (401, 403)
        assert client.post(RUN_URL, json={}).status_code in (401, 403)

        # Operator can read status, cannot execute drills
        op_token = auth_store.login("ops-viewer", "OperatorPass123456")["session_token"]
        op_headers = {"X-Astra-Session": op_token}
        st_res = client.get(STATUS_URL, headers=op_headers)
        assert st_res.status_code == 200
        assert "no-store" in st_res.headers["cache-control"]
        assert len(st_res.json()["scenarios"]) == 8
        assert st_res.json()["latest"] is None
        assert client.post(RUN_URL, headers=op_headers, json={}).status_code == 403

        # Superadmin validation & execution
        sa_token = auth_store.login("admin", "InitialAdmin123456")["session_token"]
        sa_headers = {"X-Astra-Session": sa_token}
        assert client.post(RUN_URL, headers=sa_headers, json={"extra": True}).status_code == 422
        assert client.post(RUN_URL, headers=sa_headers, json={"scenarios": ["unknown_case"]}).status_code == 422

        run_res = client.post(RUN_URL, headers=sa_headers, json={})
        assert run_res.status_code == 200
        assert "no-store" in run_res.headers["cache-control"]
        body = run_res.json()
        assert body["status"] == "passed" and body["passed"] == 8 and body["failed"] == 0

        # Agent read tool reflects persisted report
        tool_res = execute_read_tool("inspect_fault_drills", {})
        assert tool_res["ok"] is True
        assert len(tool_res["scenarios"]) == 8
        assert tool_res["latest"]["passed"] == 8
    finally:
        client.close()
