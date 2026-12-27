"""Recovery uses real SQLite stores and stops at the read-only exchange boundary."""

import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from astra_backend.insights import monitoring, recovery, reports
from astra_backend.insights.repository import Records
from astra_backend.trace_store import TraceStore
from scripts import okx_rest, okx_runtime
from tests.ops.test_insights import BASE, NOW, SCOPE, VENUE, _execution_fixture, admin  # noqa: F401


@pytest.fixture
def rig(tmp_path, monkeypatch):
    state = SimpleNamespace(now=NOW)
    state.store = TraceStore(tmp_path / "trace.db")
    state.records = Records(SCOPE, tmp_path / "ops.db")
    env = SimpleNamespace(identity=SCOPE, venue=VENUE, mode="demo")
    monkeypatch.setattr(okx_runtime, "current_environment", lambda: env)
    monkeypatch.setattr(recovery, "get_trace_store", lambda: state.store)
    monkeypatch.setattr(reports, "now_ms", lambda: state.now)
    state.row = _execution_fixture(state.store)
    state.store.update_order_intent_state("cl", updated_ms=NOW - 60_000)
    state.fills = Mock(return_value=[dict(state.row, fillPx="102")])
    state.positions = Mock(return_value=[])
    monkeypatch.setattr(okx_rest, "fills", state.fills)
    monkeypatch.setattr(okx_rest, "positions", state.positions)
    return state


def test_durable_lifecycle_outage_ack_recovery_and_recurrence(rig):
    records = rig.records
    assert recovery.run(records, automatic=True) is None
    rig.fills.assert_not_called()
    with records.transaction() as db:
        db.put("settings", "enabled", NOW, True)
    recovery.configure(records, True)
    assert recovery.run(records, automatic=True)["status"] == "different"
    assert recovery.run(records, automatic=True) is None
    assert rig.fills.call_count == 1
    item, = recovery.overview(records)["items"]
    assert item["problem"]["checks"]["average"]["delta"] == "1"
    assert item["attempts"] == 1 and item["next"] == NOW + 300_000
    with pytest.raises(ValueError, match="event_changed"):
        recovery.acknowledge(records, "cl", item["at"] - 1)
    recovery.acknowledge(records, "cl", item["at"])
    records = Records(SCOPE, records.path)
    for _ in range(9):
        rig.now += 1
        assert recovery.run(records, "cl")["status"] == "different"
    assert recovery.overview(records)["items"][0]["ack"] == NOW
    with records.transaction() as db:
        assert len(db.listing("delivery")) == 1
    rig.fills.side_effect = TimeoutError("private credential")
    rig.now += reports.DAY + 1
    recovery.run(records, automatic=True)
    active = recovery.overview(records)
    assert "private credential" not in str(active)
    item, = active["items"]
    assert item["level"] == 2 and item["ack"] == NOW
    assert item["evidence"]["reasons"] == ["exchange_unavailable"]
    assert item["problem"]["checks"]["average"]["delta"] == "1"
    rig.fills.side_effect = None
    rig.fills.return_value = [rig.row]
    rig.now = item["next"]
    assert recovery.run(records, automatic=True)["status"] == "equal"
    assert recovery.overview(records)["active"] == 0
    closed, = recovery.overview(records, True)["items"]
    assert closed["first"] == NOW and closed["last"] == rig.now
    assert closed["evidence"]["checks"]["average"]["delta"] == "0"
    assert closed["problem"]["checks"]["average"]["delta"] == "1"
    assert closed["ack"] == NOW
    recovery.run(records, "cl")
    with records.transaction() as db:
        assert len(db.listing("delivery")) == 2
        assert SCOPE not in str(db.listing("delivery"))
    rig.fills.return_value = [dict(rig.row, fillSz="1")]
    rig.now += 10
    recovery.run(records, "cl")
    assert recovery.overview(records)["items"][0]["ack"] is None
    with pytest.raises(ValueError, match="event_changed"):
        recovery.acknowledge(records, "cl", NOW)


def test_position_gap_requires_positive_position_evidence(rig):
    rig.fills.return_value = [rig.row]
    rig.positions.return_value = [dict(instId=rig.row["instId"], posSide="net", pos="2")]
    assert recovery.run(rig.records, "cl")["status"] == "different"
    rig.positions.side_effect = TimeoutError()
    assert recovery.run(rig.records, "cl")["status"] == "unknown"
    item, = recovery.overview(rig.records)["items"]
    assert item["position_gap"] and item["level"] == 2
    rig.positions.side_effect = None
    rig.positions.return_value = []
    assert recovery.run(rig.records, "cl")["status"] == "equal"
    assert recovery.overview(rig.records)["resolved"] == 1
    with rig.records.transaction() as db:
        assert db.listing("delivery") == []


def test_cursor_scope_ties_retry_fairness_and_history_bounds(rig):
    for cid, account, stamp in [
        ("foreign", "other", NOW-90_000), ("a", SCOPE, NOW-60_000),
        ("b", SCOPE, NOW-60_000), ("too-old", SCOPE, NOW-reports.DAY-1),
    ]:
        _execution_fixture(rig.store, account_key=account, client_order_id=cid, venue_order_id=cid)
        rig.store.update_order_intent_state(cid, updated_ms=stamp)
    recovery.configure(rig.records, True)
    for delay in (0, 300_000, 30_000, 30_000):
        rig.now += delay
        recovery.run(rig.records, automatic=True)
    assert [call.kwargs["order_id"] for call in rig.fills.call_args_list] == ["a", "a", "b", "42"]
    other = Records("other:demo:account", rig.records.path)
    assert not recovery.overview(other)["enabled"]
    assert recovery.overview(other)["active"] == 0
    with pytest.raises(ValueError, match="order_missing"):
        recovery.run(other, "cl")
    with pytest.raises(ValueError, match="event_changed"):
        recovery.acknowledge(other, "cl", NOW)


def test_worker_crash_lease_and_slow_result_cannot_overwrite_newer_check(rig):
    entered, release = threading.Event(), threading.Event()

    def slow(**kwargs):
        entered.set()
        assert release.wait(5)
        return [dict(rig.row, fillPx="102")]

    rig.fills.side_effect = slow
    recovery.configure(rig.records, True)
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(recovery.run, rig.records, automatic=True)
        assert entered.wait(3)
        try:
            restarted = Records(SCOPE, rig.records.path)
            assert recovery.overview(restarted)["running"]
            assert recovery.run(restarted, automatic=True) is None
            with pytest.raises(ValueError, match="recovery_busy"):
                recovery.run(restarted, "cl")
            rig.now += 300_001
            rig.fills.side_effect = None
            rig.fills.return_value = [rig.row]
            assert recovery.run(restarted, automatic=True)["status"] == "equal"
        finally:
            release.set()
        with pytest.raises(ValueError, match="event_changed"):
            task.result()
    assert recovery.overview(rig.records)["checked"] == 1
    assert recovery.overview(rig.records)["active"] == 0


def test_notification_failure_rolls_back_case_and_cursor(rig, monkeypatch):
    recovery.configure(rig.records, True)
    with rig.records.transaction() as db:
        db.put("settings", "enabled", NOW, True)
    with monkeypatch.context() as ctx:
        ctx.setattr(monitoring, "enqueue", Mock(side_effect=RuntimeError("rollback")))
        with pytest.raises(RuntimeError, match="rollback"):
            recovery.run(rig.records, automatic=True)
    page = recovery.overview(rig.records)
    assert page["checked"] == page["active"] == 0 and not page["running"]
    assert recovery.run(rig.records, automatic=True)["status"] == "different"


def test_recovery_api_rbac_conflict_and_unknown_fields(admin, rig, monkeypatch):
    from astra_backend.routers.strategy import insights

    monkeypatch.setattr(insights, "account_key", lambda: SCOPE)
    monkeypatch.setattr(insights, "Records", lambda scope: Records(scope, rig.records.path))
    url = BASE + "/recovery"
    client = admin.client
    assert client.get(url).status_code == 401
    root = admin.login("admin", "InitialAdmin123456")
    assert client.post("/api/v1/admin/users", headers=root, json={
        "username": "reviewer", "password": "OperatorPassword123", "role": "admin",
    }).status_code == 200
    op = admin.login("reviewer", "OperatorPassword123")
    assert client.get(url, headers=op).status_code == 200
    for method, path, body in [
        ("PUT", "", {"enabled": True}), ("POST", "/run", {}), ("POST", "/ack", {"key": "cl", "at": NOW})
    ]:
        assert client.request(method, url + path, headers=op, json=body).status_code == 403
        assert client.request(method, url + path, headers=root, json={**body, "account_key": "other"}).status_code == 422
    assert client.put(url, headers=root, json={"enabled": True}).status_code == 200
    assert client.post(url + "/run", headers=root, json={"order": "missing"}).status_code == 409
    rig.fills.assert_not_called()
    assert client.post(url + "/run", headers=root, json={}).json()["status"] == "different"
    item, = client.get(url, headers=op).json()["items"]
    assert client.post(url + "/ack", headers=root, json={"key": "cl", "at": 0}).status_code == 409
    assert client.post(url + "/ack", headers=root, json={"key": "cl", "at": item["at"]}).status_code == 200
    assert client.get(url, headers=root).json()["active"] == 1


def test_escalation_reopens_ack_and_resolved_retention_is_bounded(rig):
    with rig.records.transaction() as db:
        db.put("settings", "enabled", NOW, True)
    rig.fills.return_value = []
    assert recovery.run(rig.records, "cl")["status"] == "unknown"
    recovery.acknowledge(rig.records, "cl", NOW)
    rig.now += 1
    rig.fills.return_value = [dict(rig.row, fee="-0.04")]
    recovery.run(rig.records, "cl")
    item, = recovery.overview(rig.records)["items"]
    assert item["level"] == 2 and item["ack"] is None
    assert item["problem"]["checks"]["fee"]["delta"] == "-0.01"
    with pytest.raises(ValueError, match="event_changed"):
        recovery.acknowledge(rig.records, "cl", NOW)
    rig.now = item["next"]
    assert recovery.overview(rig.records)["due"] == 1
    rig.fills.return_value = [rig.row]
    recovery.run(rig.records, "cl")
    with rig.records.transaction() as db:
        assert len(db.listing("delivery")) == 3
    assert recovery.overview(rig.records, True)["resolved"] == 1
    rig.now += 30 * reports.DAY + 1
    assert recovery.overview(rig.records, True)["resolved"] == 0
    assert not recovery.overview(rig.records, True)["items"]


def test_disabling_during_fetch_discards_result_and_does_not_skip_order(rig):
    recovery.configure(rig.records, True)

    def disable(**kwargs):
        recovery.configure(Records(SCOPE, rig.records.path), False)
        return [rig.row]

    rig.fills.side_effect = disable
    with pytest.raises(ValueError, match="event_changed"):
        recovery.run(rig.records, automatic=True)
    page = recovery.overview(rig.records)
    assert not page["enabled"] and not page["running"] and page["checked"] == 0
    assert recovery.run(rig.records, automatic=True) is None
    rig.fills.side_effect = None
    recovery.configure(rig.records, True)
    assert recovery.run(rig.records, automatic=True)["status"] == "different"
    assert recovery.overview(rig.records)["tick"] == NOW


def test_open_queue_pagination_excludes_other_accounts_and_prioritizes_due(rig):
    with rig.records.transaction() as db:
        for index in range(22):
            db.put("fill_active", str(index), NOW + index, {"key": str(index)})
    with Records("another", rig.records.path).transaction() as db:
        db.put("fill_active", "foreign", NOW - 1, {"key": "foreign"})
    first = recovery.overview(rig.records)
    second = recovery.overview(rig.records, offset=20)
    assert first["due"] == 1 and first["active"] == 22
    assert len(first["items"]) == 20 and first["items"][0]["key"] == "0"
    assert [item["key"] for item in second["items"]] == ["20", "21"]


def test_worker_tick_is_independent_of_notifications_and_honors_stop(rig, monkeypatch, tmp_path):
    workers = {}
    stop = Mock()
    stop.wait.side_effect = [False, True]

    def spawn(*, target, daemon, name):
        assert daemon
        workers[name] = target
        return Mock()

    monkeypatch.setattr(monitoring, "threading", SimpleNamespace(Event=lambda: stop, Thread=spawn))
    monkeypatch.setattr(monitoring, "Records", lambda scope: Records(scope, rig.records.path))
    monkeypatch.setattr(monitoring, "account_key", lambda: SCOPE)
    recovery.configure(rig.records, True)
    assert monitoring.start_worker(tmp_path) is stop
    workers["fill-review"]()
    assert stop.wait.call_count == 2
    assert rig.fills.call_count == 1
    page = recovery.overview(rig.records)
    assert not page["notify"] and page["tick"] == NOW and page["active"] == 1


def test_backlog_survives_lookback_and_restart_with_same_timestamp(rig):
    _execution_fixture(rig.store, client_order_id="later", venue_order_id="43")
    rig.store.update_order_intent_state("later", updated_ms=NOW - 60_000)
    recovery.configure(rig.records, True)
    rig.fills.return_value = [rig.row]
    recovery.run(rig.records, automatic=True)
    assert rig.fills.call_args.kwargs["order_id"] == "42"
    rig.now += reports.DAY + 1
    restarted = Records(SCOPE, rig.records.path)
    assert recovery.overview(restarted)["health"] == "stalled"
    recovery.run(restarted, automatic=True)
    assert rig.fills.call_args.kwargs["order_id"] == "43"
    assert recovery.overview(restarted)["health"] == "healthy"


def test_manual_check_cannot_postpone_or_mask_automatic_failure(rig, monkeypatch):
    assert recovery.overview(rig.records)["health"] == "off"
    recovery.configure(rig.records, True)
    assert recovery.overview(rig.records)["health"] == "starting"
    with monkeypatch.context() as ctx:
        ctx.setattr(recovery, "next_fill_order", Mock(side_effect=RuntimeError("private diagnostic")))
        with pytest.raises(RuntimeError):
            recovery.run(rig.records, automatic=True)
    recovery.run(rig.records, "cl")
    page = recovery.overview(rig.records)
    assert page["health"] == "failed" and "private diagnostic" not in str(page)
    assert recovery.run(rig.records, automatic=True)["status"] == "different"
    assert recovery.overview(rig.records)["health"] == "healthy"
    rig.now += 90_000
    assert recovery.overview(rig.records)["health"] == "stalled"
    recovery.configure(rig.records, False)
    assert recovery.overview(rig.records)["health"] == "off"


@pytest.fixture
def discrepancy(rig, monkeypatch):
    rig.detail = dict(ordId="42", clOrdId="cl", instId=rig.row["instId"],
                      side="buy", state="canceled", accFillSz="2")
    monkeypatch.setattr(okx_rest, "order_details", Mock(return_value=rig.detail))
    recovery.run(rig.records, "cl")
    return rig


def test_repair_api(admin, discrepancy, monkeypatch):
    from astra_backend.routers.strategy import insights

    rig = discrepancy
    monkeypatch.setattr(insights, "account_key", lambda: SCOPE)
    monkeypatch.setattr(insights, "Records", lambda scope: Records(scope, rig.records.path))
    monkeypatch.setattr(insights, "get_trace_store", lambda: rig.store)
    url = BASE + "/repairs"
    client = admin.client
    assert client.get(url).status_code == 401
    root = admin.login("admin", "InitialAdmin123456")
    assert client.post("/api/v1/admin/users", headers=root, json={
        "username": "reviewer", "password": "OperatorPassword123", "role": "admin",
    }).status_code == 200
    op = admin.login("reviewer", "OperatorPassword123")
    body = {"key": "cl", "at": NOW}
    assert client.get(url, headers=op).json() == []
    assert client.post(url, headers=op, json=body).status_code == 403
    assert client.post(url, headers=root, json=dict(body, price="1")).status_code == 422
    proposal = client.post(url, headers=root, json=body).json()
    assert proposal["changes"] == {"fill_px": {"before": "101", "after": "102", "delta": "1"}}
    assert client.post(url, headers=root, json=body).json() == proposal
    assert client.get(url, headers=op).json() == [proposal]
    link = url + "/" + proposal["id"]
    decision = dict(approve=True, admin_password="InitialAdmin123456")
    malformed = client.post(link, headers=root, json={"admin_password": decision["admin_password"]})
    assert malformed.status_code == 422
    assert decision["admin_password"] not in malformed.text
    assert client.post(link, headers=op, json=decision).status_code == 403
    assert client.post(link, headers=root, json=dict(approve=True, admin_password="bad")).status_code == 403
    assert client.post(link, headers=root, json=dict(decision, amount="1")).status_code == 422
    assert client.post(link, headers=root, json=decision).json()["state"] == "applied"
    count = rig.fills.call_count
    assert client.post(link, headers=root, json=decision).json()["state"] == "applied"
    assert rig.fills.call_count == count
    assert client.post(link, headers=root, json=dict(approve=False)).status_code == 409
    assert recovery.overview(rig.records)["active"] == 1
    assert recovery.run(rig.records, "cl")["status"] == "equal"


def test_repair_stale_rejected_expired_and_scope(discrepancy):
    from astra_backend.insights import repairs, repair_repo

    rig = discrepancy
    args = (rig.records, rig.store)
    key = repairs.propose(*args, "cl", NOW, 1)["id"]
    with pytest.raises(ValueError, match="repair_missing"):
        repair_repo.load(rig.store, SCOPE + "other", key)
    rig.fills.return_value[0]["tradeId"] = "changed"
    with pytest.raises(ValueError, match="event_changed"):
        repairs.decide(*args, key, 2, True)
    assert repairs.decide(*args, key, 2, False)["state"] == "rejected"
    key = repairs.propose(*args, "cl", NOW, 1)["id"]
    rig.now += 600_000
    with pytest.raises(ValueError, match="repair_closed"):
        repairs.decide(*args, key, 2, True)
    assert repair_repo.history(rig.store, SCOPE, rig.now, 0)[0]["state"] == "expired"
    rig.detail["accFillSz"] = "3"
    with pytest.raises(ValueError, match="fill_conflict"):
        repairs.propose(*args, "cl", NOW, 1)


def test_repair_atomic_rollback(discrepancy):
    import sqlite3
    from astra_backend.insights import repairs, repair_repo
    from astra_backend.insights.repository import order_by_client_id

    rig = discrepancy
    rig.fills.return_value[0]["fillPx"] = "102.000000000000000001"
    with pytest.raises(ValueError, match="repair_precision"):
        repairs.propose(rig.records, rig.store, "cl", NOW, 1)
    rig.fills.return_value[0]["fillPx"] = "102"
    key = repairs.propose(rig.records, rig.store, "cl", NOW, 1)["id"]
    with rig.store._open() as db:
        db.execute("""CREATE TRIGGER fail_decision BEFORE UPDATE ON fill_repairs
                    BEGIN SELECT RAISE(ABORT,'audit_failed'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="audit_failed"):
        repairs.decide(rig.records, rig.store, key, 2, True)
    assert repair_repo.load(rig.store, SCOPE, key)["state"] == "pending"
    assert order_by_client_id(rig.store, SCOPE, "cl")["fill_px"] == 101


def test_concurrent_repair_proposals_and_decisions(discrepancy):
    from astra_backend.insights import repairs, repair_repo

    args = (discrepancy.records, discrepancy.store)
    with ThreadPoolExecutor(2) as pool:
        proposals = list(pool.map(lambda actor: repairs.propose(*args, "cl", NOW, actor), [1, 2]))
        assert proposals[0] == proposals[1]
        key = proposals[0]["id"]

        def decide(approve):
            try:
                return repairs.decide(*args, key, 3, approve)["state"]
            except ValueError as exc:
                assert str(exc) == "repair_closed"
                return "conflict"

        states = list(pool.map(decide, [True, False]))
    assert states.count("conflict") == 1
    assert repair_repo.load(discrepancy.store, SCOPE, key)["state"] in states


def test_repair_quantity_fee_and_local_race(discrepancy):
    from astra_backend.insights import repairs, repair_repo
    from astra_backend.insights.repository import order_by_client_id

    rig = discrepancy
    args = rig.records, rig.store
    rig.fills.return_value = [dict(rig.row, fillSz="3", fee="-0.041")]
    rig.detail["accFillSz"] = "3"
    proposal = repairs.propose(*args, "cl", NOW, 1)
    assert proposal["changes"]["filled_sz"]["delta"] == "1"
    assert proposal["changes"]["fee_usdt"]["delta"] == "-0.011"

    def order_changed(*args, **kwargs):
        rig.store.update_order_intent_state("cl", updated_ms=NOW + 1)
        return rig.detail

    okx_rest.order_details.side_effect = order_changed
    with pytest.raises(ValueError, match="order_changed"):
        repairs.decide(*args, proposal["id"], 2, True)
    assert repair_repo.load(rig.store, SCOPE, proposal["id"])["state"] == "pending"
    repairs.decide(*args, proposal["id"], 2, False)
    okx_rest.order_details.side_effect = None
    rig.now += 2
    key = repairs.propose(*args, "cl", NOW, 1)["id"]
    assert repairs.decide(*args, key, 2, True)["reviewer"] == 2
    row = order_by_client_id(rig.store, SCOPE, "cl")
    assert row["state"] == "canceled" and row["filled_sz"] == 3
    assert str(row["fee_usdt"]) == "-0.041"


def test_repair_blocks_position_conflicts_and_unknown_fee(discrepancy):
    from astra_backend.insights import repairs

    rig = discrepancy
    rig.positions.return_value = [dict(instId=rig.row["instId"], pos="2", posSide="long")]
    with pytest.raises(ValueError, match="repair_unsafe"):
        repairs.propose(rig.records, rig.store, "cl", NOW, 1)
    rig.positions.return_value = []
    rig.fills.return_value[0]["feeCcy"] = "BTC"
    with pytest.raises(ValueError, match="repair_unsafe"):
        repairs.propose(rig.records, rig.store, "cl", NOW, 1)


def test_applied_review_restart_failure_alert_and_verified_history(discrepancy):
    from astra_backend.insights import repairs

    rig = discrepancy
    args = rig.records, rig.store
    recovery.configure(rig.records, True)
    with rig.records.transaction() as db:
        db.put("settings", "enabled", NOW, True)
    key = repairs.propose(*args, "cl", NOW, 1)["id"]
    repairs.decide(*args, key, 2, True)
    restarted = Records(SCOPE, rig.records.path)
    assert recovery.overview(restarted)["due"] == 1
    rig.positions.side_effect = TimeoutError()
    assert recovery.run(restarted, automatic=True)["status"] == "unknown"
    assert recovery.overview(restarted)["active"] == 1
    rig.now += 300_000
    rig.positions.side_effect = None
    rig.fills.return_value[0]["tradeId"] = "changed"
    assert recovery.run(restarted, automatic=True)["status"] == "different"
    with restarted.transaction() as db:
        alerts = db.listing("delivery")
        assert len(alerts) == 1 and alerts[0]["id"] == "repair:" + key
        assert SCOPE not in alerts[0]["text"]
    rig.fills.return_value[0]["tradeId"] = "t1"
    assert recovery.run(restarted, "cl")["status"] == "equal"
    assert recovery.overview(restarted)["active"] == 0
    assert recovery.overview(restarted, True)["items"][0]["repair_id"] == key
    review = repairs.history(restarted, rig.store, 0)[0]["review"]
    assert review["attempts"] == 3
    assert [r["status"] for r in review["recent"]] == ["equal", "different", "unknown"]
    assert [r["automatic"] for r in review["recent"]] == [False, True, True]
    assert review["recent"][1]["reasons"] == ["repairTradesChanged"]
    assert review["recent"][2]["reasons"] == ["positionUnavailable"]
    other = Records(SCOPE + "-other", rig.records.path)
    with other.transaction() as db:
        assert not db.repair_reviews([key])


def test_committed_repair_survives_lost_queue_update(discrepancy, monkeypatch):
    from astra_backend.insights import repairs
    from astra_backend.insights.repository import Session

    rig = discrepancy
    args = rig.records, rig.store
    key = repairs.propose(*args, "cl", NOW, 1)["id"]
    with monkeypatch.context() as patch:
        patch.setattr(Session, "put", Mock(side_effect=RuntimeError("power loss")))
        with pytest.raises(RuntimeError, match="power loss"):
            repairs.decide(*args, key, 2, True)
    restarted = Records(SCOPE, rig.records.path)
    assert repairs.history(restarted, rig.store, 0)[0]["state"] == "applied"
    assert recovery.run(restarted, automatic=True) is None
    rig.now += 300_000
    recovery.configure(restarted, True)
    assert recovery.run(restarted, automatic=True)["status"] == "equal"
    assert repairs.history(restarted, rig.store, 0)[0]["review"]["attempts"] == 1


def test_failed_review_is_atomic_bounded_and_respects_silent_mode(discrepancy):
    from astra_backend.insights import repairs

    rig = discrepancy
    args = rig.records, rig.store
    key = repairs.propose(*args, "cl", NOW, 1)["id"]
    repairs.decide(*args, key, 2, True)
    rig.fills.side_effect = TimeoutError()
    for _ in range(11):
        rig.now += 1
        assert recovery.run(rig.records, "cl")["status"] == "unknown"
    review = repairs.history(*args, 0)[0]["review"]
    assert len(review["recent"]) == 10 and review["attempts"] == 11
    assert review["recent"][0]["reasons"] == ["exchange_unavailable"]
    with rig.records.transaction() as db:
        assert not db.listing("delivery")


def test_repair_cannot_race_a_check_or_mutate_verified_history(discrepancy):
    from astra_backend.insights import repairs

    rig = discrepancy
    args = rig.records, rig.store
    key = repairs.propose(*args, "cl", NOW, 1)["id"]
    recovery._claim(rig.records, False)
    with pytest.raises(ValueError, match="recovery_busy"):
        repairs.decide(*args, key, 2, True)
    rig.now += 300_001
    repairs.decide(*args, key, 2, True)
    assert repairs.history(*args, 0)[0]["tracking"]
    assert recovery.run(rig.records, "cl")["status"] == "equal"
    verified = repairs.history(*args, 0)[0]
    assert not verified["tracking"]
    rig.fills.return_value = [dict(rig.row, fillPx="103")]
    for _ in range(2):
        assert recovery.run(rig.records, "cl")["status"] == "different"
    assert repairs.history(*args, 0)[0] == verified


@pytest.mark.parametrize("price,fee,size,level,reason", [
    ("102.01", "-0.03", "2", "warning", "price"),
    ("106.05", "-0.03", "2", "warning", "price"),
    ("106.0501", "-0.03", "2", "blocked", "price"),
    ("101", "-1.03", "2", "warning", "fee"),
    ("101", "-10.03", "2", "warning", "fee"),
    ("101", "-10.031", "2", "blocked", "fee"),
    ("101", "-0.03", "3.25", "warning", "quantity"),
    ("101", "-0.03", "3.251", "blocked", "quantity"),
])
def test_repair_limit_boundaries(discrepancy, price, fee, size, level, reason):
    from astra_backend.insights import repairs
    from astra_backend.insights.repository import order_by_client_id

    rig = discrepancy
    args = rig.records, rig.store
    rig.fills.return_value = [dict(rig.row, fillPx=price, fee=fee, fillSz=size)]
    rig.detail["accFillSz"] = size
    proposal = repairs.propose(*args, "cl", NOW, 1)
    assert proposal["policy"]["level"] == level
    assert proposal == repairs.propose(*args, "cl", NOW, 1)
    key = proposal["id"]
    if level == "blocked":
        assert proposal["state"] == "blocked" and reason in proposal["policy"]["blocked"]
        with pytest.raises(ValueError, match="repair_closed"):
            repairs.decide(*args, key, 2, True)
    else:
        assert reason in proposal["policy"]["elevated"]
        assert repairs.decide(*args, key, 1, True)["state"] == "applied"
        return
    assert order_by_client_id(rig.store, SCOPE, "cl")["fill_px"] == 101


def test_repair_single_superadmin_warning(admin, discrepancy, monkeypatch):
    from astra_backend.routers.strategy import insights

    rig = discrepancy
    monkeypatch.setattr(insights, "account_key", lambda: SCOPE)
    monkeypatch.setattr(insights, "Records", lambda scope: Records(scope, rig.records.path))
    monkeypatch.setattr(insights, "get_trace_store", lambda: rig.store)
    rig.fills.return_value = [dict(rig.row, fillPx="104")]
    client = admin.client
    url = BASE + "/repairs"
    root = admin.login("admin", "InitialAdmin123456")
    proposal = client.post(url, headers=root, json={"key": "cl", "at": NOW}).json()
    assert proposal["policy"]["level"] == "warning"
    link = url + "/" + proposal["id"]
    decision = dict(approve=True, admin_password="InitialAdmin123456")
    count = rig.fills.call_count
    assert client.post(link, headers=root, json=dict(approve=True)).status_code == 403
    assert client.post(link, headers=root, json=dict(decision, policy={})).status_code == 422
    assert rig.fills.call_count == count
    applied = client.post(link, headers=root, json=decision).json()
    assert applied["state"] == "applied" and applied["requester"] == applied["reviewer"]
    assert applied["policy"] == proposal["policy"]


def test_repair_policy_legacy_and_negative_deltas():
    from astra_backend.insights import repair_policy

    row = {"requested_sz": "10"}
    changes = {"fill_px": {"before": "100", "delta": "-5.000000000000000001"},
               "fee_usdt": {"delta": "-10.01"}, "filled_sz": {"delta": "-2.51"}}
    policy = repair_policy.assess(row, changes)
    assert policy["level"] == "blocked"
    assert set(policy["blocked"]) == {"quantity", "price", "fee"}
    proof = dict(row=row, changes=changes)
    for legacy in [proof, dict(proof, policy=dict(policy, level="standard"))]:
        with pytest.raises(ValueError, match="repair_policy_changed"):
            repair_policy.authorize({"proof": legacy, "requester": 1}, None)
    assert repair_policy.assess(row, {"fill_px": {"before": None, "delta": None}})["blocked"] == ["baseline"]


def test_repair_risk_settings_api_and_stale_proposal(admin, discrepancy, monkeypatch):
    from astra_backend.routers.strategy import insights
    from astra_backend.insights import repairs

    rig = discrepancy
    monkeypatch.setattr(insights, "account_key", lambda: SCOPE)
    monkeypatch.setattr(insights, "Records", lambda scope: Records(scope, rig.records.path))
    monkeypatch.setattr(insights, "get_trace_store", lambda: rig.store)
    url = BASE + "/repair-risk"
    client = admin.client
    assert client.get(url).status_code == 401
    root = admin.login("admin", "InitialAdmin123456")
    assert client.post("/api/v1/admin/users", headers=root, json={
        "username": "reader", "password": "ReaderPassword123", "role": "admin",
    }).status_code == 200
    reader = admin.login("reader", "ReaderPassword123")
    cfg = client.get(url, headers=reader).json()
    limits = dict(cfg["limits"], price_bps=50)
    payload = dict(revision=cfg["revision"], limits=limits, admin_password="InitialAdmin123456")
    assert client.put(url, headers=reader, json=payload).status_code == 403
    assert client.put(url, headers=root, json=dict(payload, admin_password="wrong")).status_code == 403
    for invalid in [dict(limits, price_bps=501), dict(limits, daily_fee=True), dict(limits, scope="other")]:
        assert client.put(url, headers=root, json=dict(payload, limits=invalid)).status_code == 422
    args = rig.records, rig.store
    key = repairs.propose(*args, "cl", NOW, 1)["id"]
    assert client.put(url, headers=root, json=payload).json()["version"] == 2
    assert client.put(url, headers=root, json=payload).status_code == 409
    with pytest.raises(ValueError, match="repair_policy_changed"):
        repairs.decide(*args, key, 1, True)
    repairs.decide(*args, key, 1, False)
    assert repairs.propose(*args, "cl", NOW, 1)["state"] == "blocked"
    dashboard = client.get(url, headers=root).json()
    assert dashboard["usage"]["days"][-1]["blocked"] == 1
    assert dashboard["events"][0]["action"] == "save"
    assert dashboard["events"][0]["previous"]["price_bps"] == 500
    assert dashboard["events"][0]["limits"]["price_bps"] == 50
    assert repairs.dashboard(Records(SCOPE + "other", rig.records.path), rig.store)["version"] == 1


def test_repair_circuit_latches_and_tracks_manual_reset(discrepancy):
    from astra_backend.insights import repairs, repair_policy

    rig = discrepancy
    args = rig.records, rig.store
    key = repairs.propose(*args, "cl", NOW, 1)["id"]
    repairs.decide(*args, key, 1, True)
    rig.fills.return_value[0]["fillPx"] = "103"
    for _ in range(3):
        assert recovery.run(rig.records, "cl")["status"] == "different"
    state = repairs.dashboard(*args)
    assert state["stopped"] == NOW and state["streak"] == 3
    second = repairs.propose(*args, "cl", NOW, 1)["id"]
    assert repairs.history(*args, 0)[0]["hold"] == "risk_stopped"
    with pytest.raises(ValueError, match="risk_stopped"):
        repairs.decide(*args, second, 1, True)
    repair_policy.update(rig.records, state["revision"], None, 1, NOW)
    assert repairs.decide(*args, second, 1, True)["state"] == "applied"
    assert repairs.dashboard(*args)["usage"]["count"] == 2


@pytest.mark.parametrize("limits", [{"daily_count": 1}, {"daily_fee": 1}])
def test_repair_daily_limit_and_utc_rollover(discrepancy, limits):
    from astra_backend.insights import repairs, repair_policy

    rig = discrepancy
    rig.now = (NOW // reports.DAY + 1) * reports.DAY - 1000
    args = rig.records, rig.store
    repair_policy.update(rig.records, 1, dict(repair_policy.DEFAULTS, **limits), 1, rig.now)
    rig.fills.return_value[0]["fee"] = "-0.63"
    key = repairs.propose(*args, "cl", NOW, 1)["id"]
    repairs.decide(*args, key, 1, True)
    assert repairs.dashboard(*args)["usage"]["fee"] == "0.6"
    rig.fills.return_value[0]["fee"] = "-0.03"
    second = repairs.propose(*args, "cl", NOW, 1)["id"]
    expected = "riskCountFull" if "daily_count" in limits else "riskFeeFull"
    assert repairs.history(*args, 0)[0]["hold"] == expected
    snapshot = repairs.dashboard(*args)
    assert snapshot["reset"] == rig.now + 1000
    assert snapshot["remaining"]["fee"] == ("24.4" if "daily_count" in limits else "0.4")
    calls = rig.fills.call_count
    with pytest.raises(ValueError, match="risk_daily"):
        repairs.decide(*args, second, 1, True)
    assert rig.fills.call_count == calls
    rig.now += 1000
    assert "hold" not in repairs.history(*args, 0)[0]
    assert repairs.dashboard(*args)["usage"]["count"] == 0
    assert repairs.decide(*args, second, 1, True)["state"] == "applied"
    assert [d["applied"] for d in repairs.dashboard(*args)["usage"]["days"]][-2:] == [1, 1]


def test_old_pending_warning_can_be_approved_by_requester(discrepancy):
    from astra_backend.insights import repairs

    rig = discrepancy
    rig.fills.return_value[0]["fillPx"] = "104"
    args = rig.records, rig.store
    key = repairs.propose(*args, "cl", NOW, 1)["id"]
    with rig.store._open() as db:
        db.execute("UPDATE fill_repairs SET proof=json_set(proof,'$.policy.level','dual') WHERE id=?", (key,))
        db.commit()
    assert repairs.history(*args, 0)[0]["policy"]["level"] == "warning"
    assert repairs.decide(*args, key, 1, True)["state"] == "applied"


def test_concurrent_repair_last_daily_slot(discrepancy):
    from astra_backend.insights import repairs, repair_policy, repair_repo

    rig = discrepancy
    state = repair_policy.update(rig.records, 1, dict(repair_policy.DEFAULTS, daily_count=1), 1, NOW)
    args = rig.records, rig.store
    first = repairs.propose(*args, "cl", NOW, 1)
    _execution_fixture(rig.store, client_order_id="other", venue_order_id="43")
    rig.fills.return_value = [dict(rig.row, ordId="43", fillPx="102")]
    rig.detail.update(ordId="43", clOrdId="other")
    recovery.run(rig.records, "other")
    second = repairs.propose(*args, "other", NOW, 1)

    def approve(proposal):
        try:
            return repair_repo.decide(rig.store, SCOPE, proposal["id"], 1, True, reports.now_ms, state)["state"]
        except ValueError as exc:
            return str(exc)

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(approve, [first, second])) == ["applied", "risk_daily"]
    assert repairs.dashboard(*args)["usage"]["count"] == 1


def test_risk_headroom_and_fee_boundary():
    from decimal import Decimal
    from astra_backend.insights import repair_policy

    limits = repair_policy.DEFAULTS
    state = dict(limits=limits, streak=2)
    snapshot = repair_policy.headroom(state, dict(count=19, fee="24.999999999999999999"))
    assert snapshot["fee"] == "0.000000000000000001"
    assert snapshot["count"] == snapshot["failures"] == 1
    assert snapshot["fee_percent"] == 99
    assert repair_policy.quota_reason(limits, 19, Decimal("25"), {}) is None
    assert repair_policy.quota_reason(limits, 19, Decimal("25"), {"fee_usdt": {"delta": "-0.000000000000000001"}}) == "riskFeeFull"


def test_tightening_limits_logs_pause_and_invalidates_pending(discrepancy):
    from astra_backend.insights import repairs, repair_policy

    rig = discrepancy
    args = rig.records, rig.store
    repairs.propose(*args, "cl", NOW, 1)
    with rig.records.transaction() as db:
        repair_policy.observe(db, "unknown", NOW)
    repair_policy.update(rig.records, 1, repair_policy.DEFAULTS, 1, NOW)
    assert repairs.dashboard(*args)["events"] == []
    repair_policy.update(rig.records, 1, dict(repair_policy.DEFAULTS, failures=1), 1, NOW)
    snapshot = repairs.dashboard(*args)
    assert snapshot["events"][0]["triggered"] and snapshot["stopped"] == NOW
    assert repairs.history(*args, 0)[0]["hold"] == "repair_policy_changed"
