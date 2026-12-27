"""Integrated account, ordering, notification and recovery invariants."""

import io
import tarfile
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from astra_backend.editions import get_edition
from astra_backend.insights import checks, evaluation, monitoring, reports
from astra_backend.insights.repository import Records
from astra_backend.trace_store import TraceStore
from tests.ops import test_admin_api

VENUE = get_edition().venue
SCOPE = f"{VENUE}:demo:test"
NOW = 1750000000000
BASE = "/api/v1/admin/insights"


def add_cycle(store, scope=SCOPE, stamp=NOW - 100, name="case", version="a"):
    store.record_cycle(
        account_key=scope,
        venue=VENUE,
        environment="demo",
        cycle_id=name,
        as_of_ms=stamp,
        trigger_type="scheduled",
        strategy_version_id=version,
        snapshot={
            "secret": "not-exported",
            "instruments": [
                {"instId": "BTC-USDT-SWAP", "price": 98, "account": "hidden"}
            ],
        },
    )
    store.upsert_decision_items(
        name,
        [
            dict(
                inst_id="BTC-USDT-SWAP",
                item_kind="entry",
                action="LONG",
                status="blocked",
                reject_code="risk",
            )
        ],
    )


def test_report_windows_and_scope(tmp_path):
    from datetime import datetime, timezone

    store = TraceStore(tmp_path / "trace.db")
    add_cycle(store)
    add_cycle(store, "other", name="another")
    add_cycle(store, stamp=NOW - 500, name="first")
    store.upsert_order_intent(
        client_order_id="c",
        cycle_id="case",
        account_key=SCOPE,
        venue=VENUE,
        environment="demo",
        intent_id="i",
        inst_id="BTC-USDT-SWAP",
        side="sell",
        order_type="limit",
        state="canceled",
        venue_order_id="v",
        planned_px=100,
        fill_px=99,
        requested_sz=2,
        filled_sz=1,
        created_ms=NOW - 70,
        strategy_version_id="a",
    )
    history = [
        dict(
            to_version=v,
            at=datetime.fromtimestamp((NOW - n) / 1000, timezone.utc).isoformat(),
        )
        for v, n in [("a", 200), ("b", 400), ("a", 600)]
    ]
    with patch.object(
        reports, "list_versions", return_value={"activation_history": history}
    ):
        data = reports.report(SCOPE, 24, NOW - 200, now=NOW, store=store)
        assert data["prior"]["version"] == "b"
        assert data["prior"]["cycles"] == 0
        assert data["metrics"]["cycles"] == 1
        assert data["metrics"]["blocks"] == {"risk": 1}
        assert data["orders"][0]["adverse_bps"] == "100.000"
        assert "partial_fill" in data["orders"][0]["issues"]
        assert (
            reports.report(SCOPE, 24, NOW - 600, now=NOW, store=store)["metrics"][
                "recent"
            ][0]["id"]
            == "first"
        )
        with pytest.raises(ValueError):
            reports.report(SCOPE, 24, NOW - 300, now=NOW, store=store)


def test_case_isolation_and_concurrent_confirmation(tmp_path, monkeypatch):
    store = TraceStore(tmp_path / "trace.db")
    records = Records(SCOPE, tmp_path / "state.db")
    add_cycle(store)
    case = evaluation.capture(records, store, "case")
    assert case["features"] == {"BTC-USDT-SWAP": {"price": "98"}}
    assert "not-exported" not in str(case)
    with pytest.raises(ValueError):
        evaluation.capture(Records("other", records.path), store, "case")
    monkeypatch.setattr(evaluation, "runtime", lambda m: dict(model=m))
    entered, release = threading.Event(), threading.Event()

    def provider(spec, features):
        entered.set()
        assert release.wait(3)
        return {"BTC-USDT-SWAP": "LONG"}, 30

    monkeypatch.setattr(evaluation, "invoke", provider)
    with pytest.raises(ValueError, match="over_budget"):
        evaluation.prepare(records, ["case"], ["a", "b"], 1, "1000", "0.001")
    job = evaluation.prepare(records, ["case"], ["a", "b"], 1, "1", "1")
    with ThreadPoolExecutor(2) as pool:
        task = pool.submit(evaluation.step, records, job["id"], 0)
        assert entered.wait(3)
        with pytest.raises(ValueError, match="stale_run"):
            evaluation.step(records, job["id"], 0)
        release.set()
        assert task.result()["results"][0]["conflicts"] == ["BTC-USDT-SWAP"]
    assert evaluation.step(records, job["id"], 1)["state"] == "complete"
    with pytest.raises(ValueError):
        evaluation.step(records, job["id"], 1)


def test_incidents_are_durable_and_recover_once(tmp_path):
    records = Records(SCOPE, tmp_path / "ops.db")
    with records.transaction() as tx:
        for n in range(10):
            monitoring.transition(tx, "market", 1, n, True)
    with Records(SCOPE, records.path).transaction() as tx:
        monitoring.transition(tx, "market", 2, 20, True)
        monitoring.transition(tx, "market", 0, 21, True)
        monitoring.transition(tx, "market", 0, 22, True)
        assert len(tx.listing("delivery")) == 3
        assert tx.get("incident", "market")["level"] == 0
    with pytest.raises(RuntimeError), records.transaction() as tx:
        tx.put("settings", "enabled", 123, True)
        raise RuntimeError("rollback")
    with records.transaction() as tx:
        assert not tx.get("settings", "enabled")


def test_replay_check_detects_leak():
    rows = [[i * 900000, 1, 1, 1, i + 1] for i in range(24)]
    assert checks.prefix_check(rows, checks.indicators)["status"] == "consistent"

    def leaks(values):
        return [
            {"next": values[min(i + 1, len(values) - 1)][4]} for i in range(len(values))
        ]

    assert checks.prefix_check(rows, leaks)["field"] == "next"
    assert checks.prefix_check(rows[:4], leaks)["status"] == "insufficient"


def test_restore_rehearsal_rejects_unsafe_invalid_and_foreign(tmp_path):
    root = tmp_path / "backups"
    root.mkdir()
    db = tmp_path / "source.db"
    TraceStore(db)
    before = db.read_bytes()

    def make(name, content, venue=None):
        headers = checks.archive_headers()
        if venue:
            headers["astra.venue"] = venue
        with tarfile.open(root / "test.tar.gz", "w:gz", pax_headers=headers) as archive:
            member = tarfile.TarInfo(name)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))

    make("data/db.db", before)
    result = checks.drill(tmp_path, "test.tar.gz")
    assert result["status"] == "verified"
    assert result["databases"][0]["decision_cycles"] == 0
    for path, raw, venue in [
        ("../evil", before, None),
        ("data/db.db", b"bad", None),
        ("data/db.db", before, "other"),
    ]:
        make(path, raw, venue)
        with pytest.raises(ValueError):
            checks.drill(tmp_path, "test.tar.gz")
    assert db.read_bytes() == before
    assert not (tmp_path / "evil").exists()


@pytest.fixture
def admin():
    case = test_admin_api.AdminApiTests()
    case.setUp()
    try:
        yield case
    finally:
        case.tearDown()
        case.doCleanups()


def test_api_permissions_validation_and_scope(admin, tmp_path):
    from astra_backend.routers.strategy import insights

    c = admin.client
    assert c.get(BASE + "/report").status_code == 401
    root = admin.login("admin", "InitialAdmin123456")
    assert (
        c.post(
            "/api/v1/admin/users",
            headers=root,
            json={
                "username": "operator",
                "password": "OperatorPassword123",
                "role": "admin",
            },
        ).status_code
        == 200
    )
    operator = admin.login("operator", "OperatorPassword123")
    assert (
        c.post(
            BASE + "/drill", headers=operator, json={"name": "test.tar.gz"}
        ).status_code
        == 403
    )
    assert (
        c.post(BASE + "/cases", headers=operator, json={"cycle": "x"}).status_code
        == 403
    )
    assert (
        c.post(
            BASE + "/cases", headers=root, json={"cycle": "x", "scope": "other"}
        ).status_code
        == 422
    )
    assert c.get(BASE + "/report?hours=0", headers=root).status_code == 422
    assert c.get(BASE + "/report", headers=operator).status_code == 200
    assert c.get(BASE + "/daily", headers=root).status_code == 200
    assert (
        c.post(BASE + "/runs/abc", json={"index": 0}, headers=root).status_code == 400
    )
    store = TraceStore(tmp_path / "case.db")
    add_cycle(store)
    with (
        patch.object(insights, "get_trace_store", return_value=store),
        patch.object(insights, "account_key", return_value=SCOPE),
    ):
        assert (
            c.post(BASE + "/cases", headers=root, json={"cycle": "case"}).status_code
            == 200
        )
        assert c.get(BASE + "/lab", headers=root).json()["cases"]
    with patch.object(insights, "account_key", return_value="unknown"):
        assert c.get(BASE + "/lab", headers=root).json()["cases"] == []
        assert c.get(BASE + "/compare?a=case&b=case", headers=root).status_code == 404


def test_prompt_pair_budget_and_unknown_usage(tmp_path, monkeypatch):
    store = TraceStore(tmp_path / "trace.db")
    records = Records(SCOPE, tmp_path / "state.db")
    add_cycle(store)
    evaluation.capture(records, store, "case")
    monkeypatch.setattr(evaluation, "runtime", lambda m: dict(model=m))
    args = records, ["case"], ["a", "a"], 2, "1"
    with pytest.raises(ValueError, match="over_budget"):
        evaluation.prepare(*args, "0.000001", True)
    with pytest.raises(ValueError, match="invalid_comparison"):
        evaluation.prepare(*args, "1")
    run = evaluation.prepare(*args, "1", True)
    assert run["versions"] == ["a"]
    seen = []

    def invoke(spec, features, prompt=evaluation.PROMPT):
        seen.append(prompt)
        return {
            "BTC-USDT-SWAP": "WAIT" if prompt == evaluation.CAUTIOUS else "LONG"
        }, 5 if len(seen) < 3 else None

    monkeypatch.setattr(evaluation, "invoke", invoke)
    evaluation.step(records, run["id"], 0)
    second = evaluation.step(records, run["id"], 1)
    assert second["results"][1]["changed"] == ["BTC-USDT-SWAP"]
    assert not second["results"][1]["unstable"]
    last = evaluation.step(records, run["id"], 2)
    assert last["state"] == "stopped"
    assert last["results"][2]["changed"] == []
    with pytest.raises(ValueError):
        evaluation.step(records, run["id"], 3)
    assert seen == [evaluation.PROMPT, evaluation.CAUTIOUS, evaluation.PROMPT]


def test_drill_wrong_key_and_legacy_archive(tmp_path, monkeypatch):
    from scripts import backup_runtime

    folder = tmp_path / "backups"
    folder.mkdir()
    path = folder / "legacy.tar.gz"
    with tarfile.open(path, "w:gz") as tar:
        entry = tarfile.TarInfo("config.json")
        entry.size = 2
        tar.addfile(entry, io.BytesIO(b"{}"))
    assert checks.drill(tmp_path, path.name)["status"] == "partial"
    key = "ASTRA_BACKUP_ENCRYPTION_KEY"
    monkeypatch.setenv(key, "test-only-encryption-key-for-temporary-archive")
    encrypted = backup_runtime.encrypt_archive(path, key)
    assert checks.drill(tmp_path, encrypted.name)["status"] == "partial"
    monkeypatch.setenv(key, "unrelated-temp-key-for-incorrect-password-test")
    with pytest.raises(ValueError, match="decryption_failed"):
        checks.drill(tmp_path, encrypted.name)


def test_snapshot_mark_and_cross_day_funding_are_scoped(tmp_path):
    store = TraceStore(tmp_path / "trace.db")
    start = NOW - reports.DAY
    add_cycle(store, stamp=start + 100)

    def position(uid, ts, symbol):
        return store.open_or_resolve_position(
            account_key=SCOPE,
            venue=VENUE,
            environment="demo",
            inst_id=symbol,
            pos_side="long",
            open_ts_ms=ts,
            open_px=100,
            initial_sz=1,
            position_uid=uid,
            strategy_version_id="a",
            open_cycle_id="case",
            open_client_order_id=uid,
        )

    position("older", start - 200, "ETH")
    position("open", start + 200, "BTC")
    position("closed", start + 300, "SOL")
    store.close_position_lifecycle(
        "closed", close_ts_ms=NOW - 2000, close_px=105, net_pnl=4, funding_fee=-1
    )

    store.upsert_order_intent(
        client_order_id="closed",
        cycle_id="case",
        account_key=SCOPE,
        venue=VENUE,
        environment="demo",
        intent_id="entry",
        inst_id="SOL",
        side="buy",
        order_type="market",
        state="filled",
        venue_order_id="venue-id",
        fill_px=100,
        filled_sz=1,
        requested_sz=1,
        created_ms=start + 250,
        strategy_version_id="a",
    )
    before = reports.report(SCOPE, 24, now=NOW - 3000, store=store)["orders"][0]
    assert before["funding"] is None and before["net"] is None
    after = reports.report(SCOPE, 24, now=NOW, store=store)["orders"][0]
    assert after["funding"] == "-1.0" and after["net"] == "4.0"
    assert "missing_plan" in after["issues"] and after["adverse_bps"] is None

    def mark(name, stamp, values, scope=SCOPE):
        store.record_cycle(
            account_key=scope,
            venue=VENUE,
            environment="demo",
            cycle_id=name,
            strategy_version_id="a",
            as_of_ms=stamp,
            trigger_type="scheduled",
            snapshot={"positions": values},
        )

    btc = {"instId": "BTC", "position_uid": "open", "upl": "1.27"}
    mark(
        "latest",
        NOW - 500,
        [btc, {"instId": "ETH", "position_uid": "older", "upl": "70"}],
    )
    mark("foreign", NOW - 400, [dict(btc, upl="800")], "other")

    def metrics():
        return reports.report(SCOPE, 24, now=NOW, store=store)["metrics"]

    result = metrics()
    assert (result["carried"], result["closed"], result["open"]) == (1, 1, 1)
    assert result["floating"] == "1.27" and result["marked_at"] == NOW - 500
    assert result["net"] == "4.0"
    mark("duplicate", NOW - 300, [btc, btc])
    assert metrics()["floating"] is None
    mark("missing", NOW - 100, [dict(btc, upl=None)])
    assert metrics()["floating"] is None


def test_model_timeout_notification_survives_restart_and_recovers_once(
    tmp_path, monkeypatch
):
    from astra_backend import llm_manager

    path = tmp_path / "model.db"
    records = Records(SCOPE, path)
    with records.transaction() as db:
        db.put("settings", "enabled", NOW, True)
    monkeypatch.setattr(monitoring, "Records", lambda scope: Records(scope, path))
    monkeypatch.setattr(monitoring, "account_key", lambda: SCOPE)
    sent = []

    def deliver(text):
        sent.append(text)
        return {"test": "accepted: local"}

    monkeypatch.setattr(monitoring, "notify", deliver)
    with patch.object(
        llm_manager,
        "_core_execute_llm_request",
        side_effect=TimeoutError("private detail"),
    ):
        for i in range(10):
            with pytest.raises(TimeoutError):
                llm_manager.execute_llm_request([])
            monitoring.deliver(Records(SCOPE, path))
            assert len(sent) == int(i >= 2)
    with patch.object(
        llm_manager,
        "_core_execute_llm_request",
        side_effect=RuntimeError("unavailable"),
    ):
        with pytest.raises(RuntimeError):
            llm_manager.execute_llm_request([])
    monitoring.deliver(records)
    assert len(sent) == 1
    with patch.object(
        llm_manager, "_core_execute_llm_request", return_value=("ok", "", {}, 3)
    ):
        for _ in range(2):
            assert llm_manager.execute_llm_request([])[0] == "ok"
            monitoring.deliver(Records(SCOPE, path))
    assert len(sent) == 2 and "已恢复" in sent[-1]
    assert all("private detail" not in s and SCOPE not in s for s in sent)
    with Records("other", path).transaction() as db:
        assert db.listing("incident") == []


@pytest.mark.parametrize(
    "version,allowed",
    [
        ("1.1.3", True),
        ("1.5.0-rc.1", True),
        ("1.5.0-rc.2", False),
        ("1.5.0", False),
        ("1.6.0", False),
        ("1.5.0-rc.x", False),
    ],
)
def test_rehearsal_version_boundary(tmp_path, monkeypatch, version, allowed):
    monkeypatch.setattr(checks, "__version__", "1.5.0-rc.1")
    folder = tmp_path / "backups"
    folder.mkdir()
    path = folder / "version.tar.gz"
    headers = checks.archive_headers()
    headers["astra.version"] = version
    with tarfile.open(path, "w:gz", pax_headers=headers) as tar:
        entry = tarfile.TarInfo("data/config.json")
        entry.size = 2
        tar.addfile(entry, io.BytesIO(b"{}"))
    if allowed:
        assert checks.drill(tmp_path, path.name)["version"] == version
    else:
        with pytest.raises(ValueError, match="incompatible_version"):
            checks.drill(tmp_path, path.name)


def test_edition_release_identity_matches_frontend():
    from pathlib import Path
    from astra_backend import version

    root = Path(__file__).resolve().parents[3]
    config = (root / "frontend/src/config/version.ts").read_text(encoding="utf-8")
    assert f"export const APP_VERSION_RAW = '{version.__version__}'" in config
    assert f"export const APP_RELEASE_STAGE = '{version.APP_RELEASE_STAGE}'" in config
    assert version.get_version() == version.__version__
    for name in ("README.md", "README.zh-CN.md", "README.en.md"):
        path = root / name
        if path.exists():
            assert f"Version-v{version.__version__}" in path.read_text(encoding="utf-8")


def test_clean_process_archives_and_rehearses_real_records(tmp_path):
    """Exercise the deployment import path without pytest's scripts/ path injection."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    data = tmp_path / "data"
    data.mkdir()
    store = TraceStore(data / "trace.db")
    add_cycle(store)
    evaluation.capture(Records(SCOPE, data / "operational.db"), store, "case")
    backend = Path(__file__).resolve().parents[2]
    probe = """
from pathlib import Path
import os
from scripts import backup_runtime as runtime
from astra_backend.insights.checks import drill
from astra_backend.version import __version__
runtime.ROOT = Path.cwd()
runtime.BACKUPS = runtime.ROOT / "backups"
archive, _ = runtime.create_archive({"scope":["data"],"id":"isolated"}, "sample")
key="ASTRA_BACKUP_ENCRYPTION_KEY"
encrypted = runtime.encrypt_archive(archive,key)
target = runtime.BACKUPS / "local" / encrypted.name
target.parent.mkdir()
encrypted.rename(target)
before = runtime.calculate_sha256(target)
report=drill(runtime.ROOT, "local/"+target.name)
assert report["status"]=="verified" and report["version"]==__version__
assert report["venue"]==os.environ["ASTRA_EDITION"]
assert any(row.get("decision_cycles")==1 for row in report["databases"])
assert any(row.get("operational_records")==1 for row in report["databases"])
assert runtime.calculate_sha256(target)==before
"""
    proc = subprocess.run(
        [sys.executable, "-P", "-c", probe],
        cwd=tmp_path,
        env={
            **os.environ,
            "PYTHONPATH": str(backend),
            "ASTRA_DATA_DIR": str(data),
            "ASTRA_EDITION": VENUE,
            "ASTRA_BACKUP_ENCRYPTION_KEY": "isolated-test-only-archive-key",
        },
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert proc.returncode == 0
    assert len(list((tmp_path / "backups" / "local").glob("*.tar.gz.aes256"))) == 1


def test_backup_incident_recovers_and_heals_legacy_per_job_keys(tmp_path, monkeypatch):
    import json
    import os

    store = TraceStore(tmp_path / "trace.db")
    ops_path = tmp_path / "ops.db"
    manifests = tmp_path / "backups" / "manifests"
    manifests.mkdir(parents=True)

    # Seed a legacy stuck backup:<job_id> incident
    with Records(SCOPE, ops_path).transaction() as db:
        monitoring.transition(db, "backup:legacy-job-1", 1, NOW - 5000, False)

    fail_manifest = manifests / "job1.json"
    fail_manifest.write_text(json.dumps({"job_id": "job1", "status": "failed"}), encoding="utf-8")
    os.utime(fail_manifest, (1700000000, 1700000000))

    monkeypatch.setattr(monitoring, "get_trace_store", lambda: store)
    monkeypatch.setattr(monitoring, "Records", lambda scope: Records(scope, ops_path))

    first = monitoring.scan(SCOPE, tmp_path)
    events_by_key = {e["key"]: e for e in first["events"]}
    assert events_by_key["backup"]["level"] == 1

    ok_manifest = manifests / "job2.json"
    ok_manifest.write_text(json.dumps({"job_id": "job2", "status": "success"}), encoding="utf-8")
    os.utime(ok_manifest, (1700000100, 1700000100))

    second = monitoring.scan(SCOPE, tmp_path)
    events_by_key = {e["key"]: e for e in second["events"]}
    assert events_by_key["backup"]["level"] == 0
    assert events_by_key["backup:legacy-job-1"]["level"] == 0


def test_delivery_records_sanitized_failure_detail(tmp_path, monkeypatch):
    path = tmp_path / "ops.db"
    records = Records(SCOPE, path)
    with records.transaction() as db:
        db.put("settings", "enabled", NOW, True)
        monitoring.enqueue(db, "k1", NOW, "hello")
    monkeypatch.setattr(
        monitoring,
        "notify",
        lambda text: {"telegram": "error: https://secret.token/hook", "qq": "accepted: ok"},
    )
    monitoring.deliver(records)
    with records.transaction() as db:
        item = db.get("delivery", "k1")
        assert item["state"] == "failed"
        assert item["detail"] == "telegram:error"
        assert "secret.token" not in item["detail"]


def test_lab_delete_case_multiformat_and_markdown_json(tmp_path, monkeypatch):
    import io
    import json

    store = TraceStore(tmp_path / "trace.db")
    records = Records(SCOPE, tmp_path / "lab.db")
    add_cycle(store, name="c1")
    evaluation.capture(records, store, "c1")
    assert evaluation.delete_case(records, "c1") == {"id": "c1", "deleted": True}
    with pytest.raises(ValueError, match="case_missing"):
        evaluation.delete_case(records, "c1")

    # Test markdown code fence + claude_messages + openai_responses parsing
    class _FakeResp:
        def __init__(self, body: dict):
            self._buf = io.BytesIO(json.dumps(body).encode("utf-8"))

        def read(self, n=-1):
            return self._buf.read(n)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    claude_body = {
        "content": [{"type": "text", "text": '```json\n{"BTC-USDT-SWAP": "LONG"}\n```'}],
        "usage": {"input_tokens": 12, "output_tokens": 8},
    }
    monkeypatch.setattr(evaluation, "safe_llm_urlopen", lambda req, timeout=12: _FakeResp(claude_body))
    res, tok = evaluation.invoke(
        {"model": "claude-sonnet", "base_url": "https://api.anthropic.com/v1", "api_key": "k", "api_format": "claude_messages"},
        {"BTC-USDT-SWAP": {"price": "98"}},
    )
    assert res == {"BTC-USDT-SWAP": "LONG"}
    assert tok == 20

    responses_body = {
        "output_text": '{"BTC-USDT-SWAP": "WAIT"}',
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }
    monkeypatch.setattr(evaluation, "safe_llm_urlopen", lambda req, timeout=12: _FakeResp(responses_body))
    res2, tok2 = evaluation.invoke(
        {"model": "gpt-5", "base_url": "https://api.openai.com/v1", "api_key": "k", "api_format": "openai_responses"},
        {"BTC-USDT-SWAP": {"price": "98"}},
    )
    assert res2 == {"BTC-USDT-SWAP": "WAIT"}
    assert tok2 == 15


def test_exchange_fill_reconciliation_and_agent_insights_tool(tmp_path, monkeypatch):
    from astra_backend.agent.tools_read import READ_TOOL_SCHEMAS, execute_read_tool

    store = TraceStore(tmp_path / "trace.db")
    add_cycle(store, name="cy1")
    store.upsert_order_intent(
        client_order_id="cl-1",
        cycle_id="cy1",
        account_key=SCOPE,
        venue=VENUE,
        environment="demo",
        intent_id="in-1",
        inst_id="BTC-USDT-SWAP",
        side="buy",
        order_type="limit",
        state="filled",
        venue_order_id="ex-99",
        planned_px=100,
        fill_px=101,
        requested_sz=0.3,
        filled_sz=0.3,
        created_ms=NOW - 50,
        strategy_version_id="a",
    )
    raw_fills = [
        {"ordId": "ex-99", "instId": "BTC-USDT-SWAP", "tradeId": "t1", "fillPx": "100", "fillSz": "0.1", "fee": "-0.02", "feeCcy": "USDT"},
        {"ordId": "ex-99", "instId": "BTC-USDT-SWAP", "tradeId": "t2", "fillPx": "103", "fillSz": "0.2", "fee": "-0.04", "feeCcy": "USDT"},
        {"ordId": "ex-99", "instId": "BTC-USDT-SWAP", "tradeId": "t1", "fillPx": "100", "fillSz": "0.1", "fee": "-0.02", "feeCcy": "USDT"},
        {"ordId": "other", "instId": "BTC-USDT-SWAP", "tradeId": "t9", "fillPx": "999", "fillSz": "9", "fee": "-1", "feeCcy": "USDT"},
    ]
    out = reports.reconcile_exchange_fills(SCOPE, "cl-1", store=store, fetch_fills=lambda sym: raw_fills)
    assert out["count"] == 2
    assert out["duplicates"] == 1
    assert out["average"] == "102"
    assert out["quantity"] == "0.3"
    assert out["matches"] is True
    assert out["fees"] == "-0.06 USDT"

    with pytest.raises(ValueError, match="order_missing"):
        reports.reconcile_exchange_fills("other-scope", "cl-1", store=store, fetch_fills=lambda sym: raw_fills)

    conflict_fills = [
        raw_fills[0],
        {**raw_fills[0], "fillPx": "105"},
    ]
    with pytest.raises(ValueError, match="fill_conflict"):
        reports.reconcile_exchange_fills(SCOPE, "cl-1", store=store, fetch_fills=lambda sym: conflict_fills)

    assert any(s["name"] == "inspect_operational_insights" for s in READ_TOOL_SCHEMAS)
    ops_path = tmp_path / "agent_ops.db"
    monkeypatch.setattr("astra_backend.strategy_workbench.account_key", lambda: SCOPE)
    monkeypatch.setattr(reports, "get_trace_store", lambda: store)
    monkeypatch.setattr(reports, "list_versions", lambda scope: {"activation_history": []})
    monkeypatch.setattr(monitoring, "Records", lambda scope: Records(scope, ops_path))
    monkeypatch.setattr("astra_backend.insights.repository.Records", lambda scope: Records(scope, ops_path))
    tool_res = execute_read_tool("inspect_operational_insights", {"hours": 24})
    assert tool_res["ok"] is True
    assert "metrics" in tool_res and "sources" in tool_res and "decision_lab" in tool_res


def test_api_case_delete_and_order_fills_auth(admin, tmp_path):
    from astra_backend.routers.strategy import insights

    c = admin.client
    root = admin.login("admin", "InitialAdmin123456")
    assert (
        c.post(
            "/api/v1/admin/users",
            headers=root,
            json={"username": "op2", "password": "OperatorPassword123", "role": "admin"},
        ).status_code
        == 200
    )
    op = admin.login("op2", "OperatorPassword123")
    assert c.delete(BASE + "/cases/c1", headers=op).status_code == 403
    assert c.get(BASE + "/orders/cl-1/fills").status_code == 401

    store = TraceStore(tmp_path / "api_case.db")
    add_cycle(store, name="c-del")
    with (
        patch.object(insights, "get_trace_store", return_value=store),
        patch.object(insights, "account_key", return_value=SCOPE),
    ):
        assert c.post(BASE + "/cases", headers=root, json={"cycle": "c-del"}).status_code == 200
        lab_res = c.get(BASE + "/lab", headers=op)
        assert lab_res.status_code == 200
        assert "available_models" in lab_res.json()
        for m in lab_res.json()["available_models"]:
            assert "api_key" not in m and "base_url" not in m
        assert c.delete(BASE + "/cases/c-del", headers=root).status_code == 200
        assert c.delete(BASE + "/cases/c-del", headers=root).status_code == 409


def _execution_fixture(store, **updates):
    fields = dict(
        client_order_id="cl", cycle_id="c1", intent_id="i1", account_key=SCOPE,
        venue=VENUE, environment="demo", inst_id="BTC-USDT-SWAP", side="buy",
        order_type="limit", state="canceled", venue_order_id="42", requested_sz=5,
        filled_sz=2, fill_px=101, fee_usdt="-0.03", created_ms=NOW - 10_000,
    )
    store.upsert_order_intent(**{**fields, **updates})
    return dict(instId="BTC-USDT-SWAP", ordId="42", tradeId="t1", side="buy",
                fillSz="2", fillPx="101", fee="-0.03", feeCcy="USDT", ts=str(NOW))


def test_fill_checks_are_independent_and_preserve_canceled_fills(tmp_path):
    store = TraceStore(tmp_path / "fills.db")
    row = _execution_fixture(store)

    def check(*rows):
        return reports.reconcile_exchange_fills(SCOPE, "cl", store=store, fetch_fills=lambda _: list(rows))

    result = check(row, row)
    assert result["status"] == "equal"
    assert result["duplicates"] == 1 and len(result["details"]) == 1
    assert result["details"][0]["at"] == NOW
    assert result["checks"]["fee"]["delta"] == "0"
    assert check()["status"] == "unknown"
    assert check(dict(row, feeCcy="BTC"))["status"] == "unknown"
    assert check(dict(row, fee=None))["status"] == "unknown"
    assert check(dict(row, feeCcy=""))["status"] == "unknown"
    changed = check(dict(row, fillPx="100.999", fee="-0.031"))
    assert changed["matches"] and changed["status"] == "different"
    assert changed["checks"]["average"]["delta"] == "-0.001"
    assert changed["checks"]["fee"]["delta"] == "-0.001"
    assert check(dict(row, fillSz="2.000000000000000001"))["checks"]["quantity"]["delta"] == "0.000000000000000001"
    mixed = check(dict(row, fillSz="1"), dict(row, tradeId="t2", fillSz="1", feeCcy="BTC", fee="0.00001"))
    assert mixed["fees"] == "0.00001 BTC / -0.03 USDT" and mixed["status"] == "unknown"
    for invalid in (dict(side="sell"), dict(clOrdId="another"), dict(fillSz="NaN"), dict(fee="1e99999")):
        with pytest.raises(ValueError, match="fill_conflict|invalid_fill_data"):
            check(dict(row, **invalid))
    assert check(dict(row, instId="BTC-USD-SWAP"))["count"] == 0

    def changing(_):
        store.update_order_intent_state("cl", filled_sz=3)
        return [row]

    with pytest.raises(ValueError, match="order_changed"):
        reports.reconcile_exchange_fills(SCOPE, "cl", store=store, fetch_fills=changing)


def test_fill_api_replays_pages_without_mutation_and_scopes_positions(admin, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from scripts import okx_rest, okx_runtime

    store = TraceStore(tmp_path / "orders.db")
    row = _execution_fixture(store)
    client = admin.client
    headers = admin.login("admin", "InitialAdmin123456")
    env = SimpleNamespace(identity=SCOPE, venue=VENUE, mode="demo")
    monkeypatch.setattr(okx_runtime, "current_environment", lambda: env)
    monkeypatch.setattr(reports, "get_trace_store", lambda: store)
    monkeypatch.setattr(reports, "now_ms", lambda: NOW)
    store.open_or_resolve_position(account_key=SCOPE, venue=VENUE, environment="demo", inst_id=row["instId"],
                                   pos_side="long", open_ts_ms=NOW, open_px=101, initial_sz=2)
    store.open_or_resolve_position(account_key="other", venue=VENUE, environment="demo", inst_id=row["instId"],
                                   pos_side="short", open_ts_ms=NOW, open_px=101, initial_sz=2)
    url = BASE + "/orders/cl/fills"
    first = [dict(row, billId=str(i + 1)) for i in range(100)]
    with patch.object(okx_rest, "fills", side_effect=[first, [row]]) as fills, \
            patch.object(okx_rest, "positions", return_value=[dict(instId=row["instId"], posSide="net", pos="-1")]):
        response = client.get(url, headers=headers)
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["status"] == "equal" and data["count"] == 1
        assert data["position"] == {"status": "different", "current": {"short": "1"}, "local": ["long"]}
        assert fills.call_args.kwargs["env"] is env and fills.call_args.kwargs["order_id"] == "42"
        if VENUE != "binance":
            assert fills.call_args.kwargs["after"] == "100"
            assert data["duplicates"] == 100
        assert SCOPE not in response.text
    with patch.object(okx_rest, "fills", return_value=[row]), patch.object(okx_rest, "positions", side_effect=TimeoutError):
        data = client.get(url, headers=headers).json()
        assert data["position"] is None and data["quantity"] == "2"
    with patch.object(okx_rest, "fills", side_effect=TimeoutError("sensitive-address")):
        response = client.get(url, headers=headers)
        assert response.status_code == 409 and "sensitive-address" not in response.text
    with patch.object(okx_rest, "fills") as fills:
        env.identity = f"{VENUE}:demo:another"
        assert client.get(url, headers=headers).status_code == 409
        fills.assert_not_called()
    snapshot = store.find_order_executions(account_key=SCOPE, venue=VENUE, environment="demo", client_order_ids=["cl"])
    assert len(snapshot) == 1 and snapshot[0]["state"] == "canceled" and snapshot[0]["filled_sz"] == 2


def test_bounded_fill_pages_never_report_truncated_data_as_equal(tmp_path):
    from types import SimpleNamespace
    from astra_backend.insights.fills import _pages, compare_fills
    from astra_backend.insights.repository import order_by_client_id

    store = TraceStore(tmp_path / "trace.db")
    row = _execution_fixture(store)
    order = order_by_client_id(store, SCOPE, "cl")
    for venue, page_size in (("binance", 1000), ("gate", 100), ("okx", 100)):
        calls = []

        def fills(**kwargs):
            calls.append(kwargs)
            return [dict(row, billId="42")] * kwargs["limit"]

        rows, complete = _pages(SimpleNamespace(fills=fills), SimpleNamespace(venue=venue), order, NOW)
        assert not complete and len(calls) <= 6 and len(rows) >= page_size
        result = compare_fills(order, rows, complete)
        assert result["status"] == "unknown" and not result["matches"]
        assert result["count"] == 1 and result["checks"]["quantity"]["delta"] is None


def test_timeout_fill_lookup_verifies_client_order_identity_without_writing(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from scripts import okx_rest, okx_runtime
    from astra_backend.insights.repository import order_by_client_id

    store = TraceStore(tmp_path / "timeout.db")
    row = _execution_fixture(store, venue_order_id=None, state="ambiguous")
    env = SimpleNamespace(identity=SCOPE, venue=VENUE, mode="demo")
    monkeypatch.setattr(okx_runtime, "current_environment", lambda: env)
    monkeypatch.setattr(reports, "now_ms", lambda: NOW)
    detail = dict(instId=row["instId"], clOrdId="cl", side="buy", ordId="42")
    before = order_by_client_id(store, SCOPE, "cl")
    with patch.object(okx_rest, "order_details", return_value=detail) as lookup, \
            patch.object(okx_rest, "fills", return_value=[row]) as fills, \
            patch.object(okx_rest, "positions", return_value=[]):
        result = reports.reconcile_exchange_fills(SCOPE, "cl", store=store)
        lookup.assert_called_once_with(row["instId"], cl_ord_id="cl", env=env)
        assert fills.call_args.kwargs["order_id"] == "42"
        assert result["exchange_id"] == "42" and result["quantity"] == "2" and result["status"] == "unknown"
        fills.reset_mock()
        for bad in (dict(clOrdId="other"), dict(side="sell"), dict(instId="ETH-USDT-SWAP")):
            lookup.return_value = dict(detail, **bad)
            with pytest.raises(ValueError, match="fill_conflict"):
                reports.reconcile_exchange_fills(SCOPE, "cl", store=store)
        lookup.return_value = None
        with pytest.raises(ValueError, match="missing_order_id"):
            reports.reconcile_exchange_fills(SCOPE, "cl", store=store)
        fills.assert_not_called()
    assert order_by_client_id(store, SCOPE, "cl") == before
