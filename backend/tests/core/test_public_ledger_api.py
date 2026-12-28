"""Unit tests for the public full ledger API endpoint."""

import unittest
from fastapi.testclient import TestClient
from astra_backend.app import app


class TestPublicLedgerApi(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_public_ledger_returns_trades_and_counts(self):
        resp = self.client.get("/api/v1/public/ledger")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(set(data["reviews"]["periods"]), {"today", "yesterday", "week", "last_week"})
        self.assertIn("trades", data)
        self.assertIn("total", data)
        self.assertIn("closed_count", data)
        self.assertIn("holding_count", data)
        self.assertIn("db_total", data)
        self.assertIn("era_reset_time", data)
        self.assertIn("all_time_summary", data)
        self.assertIn("prior_era_summary", data)
        self.assertIsInstance(data["all_time_summary"], dict)
        self.assertIsInstance(data["prior_era_summary"], dict)
        self.assertIsInstance(data["trades"], list)
        self.assertEqual(data["total"], len(data["trades"]))
        # 不应受常规仪表盘 60 笔硬截断限制
        self.assertGreaterEqual(data["total"], 0)
        self.assertGreaterEqual(data["db_total"], 0)

    def test_public_ledger_all_time_parameter(self):
        resp_cycle = self.client.get("/api/v1/public/ledger?all_time=0")
        resp_all = self.client.get("/api/v1/public/ledger?all_time=1")
        self.assertEqual(resp_cycle.status_code, 200)
        self.assertEqual(resp_all.status_code, 200)
        data_cycle = resp_cycle.json()
        data_all = resp_all.json()
        # 全量历史数量应大于或等于当前周期
        self.assertGreaterEqual(data_all["total"], data_cycle["total"])
        self.assertGreaterEqual(data_all["closed_count"], data_cycle["closed_count"])


def test_period_reviews_preserve_precision_and_iso_week_boundaries():
    from datetime import datetime, timezone
    from astra_backend.dashboard_payload.ledger_view import period_reviews

    trade = {"status": "closed", "inst": "BTC", "account_mode": "demo", "side": "多",
             "close_time": "2026-12-28T00:00:00Z", "net_pnl": "0.1", "fee": "-0.003"}
    result = period_reviews([
        trade, {**trade, "net_pnl": "0.2"}, {**trade, "status": "holding"},
        {**trade, "account_mode": "live", "fee": None, "net_pnl": "-1"},
        {**trade, "close_time": "2026-12-28T07:59:59+08:00"},
        {**trade, "net_pnl": "NaN"}, {**trade, "close_time": "bad"},
    ], now=datetime(2026, 12, 28, 1, tzinfo=timezone.utc))
    assert result["excluded"] == 2
    periods = result["periods"]
    live, demo = periods["today"]["rows"]
    assert live["fees"] is None and live["wins"] == 0
    assert demo["net"] == "0.3" and demo["fees"] == "0.006" and demo["wins"] == 2
    assert periods["week"]["rows"] == periods["today"]["rows"]
    assert periods["last_week"]["rows"] == periods["yesterday"]["rows"]
    assert periods["yesterday"]["rows"][0]["net"] == "0.1"

def test_period_reviews_separate_same_symbol_across_historical_venues():
    from datetime import datetime, timezone
    from astra_backend.dashboard_payload.ledger_view import period_reviews

    trade = {"status": "closed", "inst": "BTC", "account_mode": "demo", "side": "long",
             "close_time": "2026-12-28T00:00:00Z", "net_pnl": "1"}
    rows = period_reviews(
        [{**trade, "venue": venue} for venue in ("OKX", "okx", "gate", None)],
        now=datetime(2026, 12, 28, 1, tzinfo=timezone.utc),
    )["periods"]["today"]["rows"]
    assert {row["venue"]: row["net"] for row in rows} == {"okx": "2", "gate": "1", "—": "1"}


def test_review_separates_regime_and_inferred_exit():
    from datetime import datetime, timezone
    from astra_backend.dashboard_payload.ledger_view import period_reviews

    trade = {"status": "closed", "inst": "BTC", "entry_snapshot": {"regime": "trend"},
             "exit_reason": "SL", "exit_reason_source": "mechanism",
             "close_time": "2026-12-28T00:00:00Z", "net_pnl": "-1.01", "fee": "-0.01"}
    rows = period_reviews([trade, {**trade, "entry_snapshot": None}, {**trade, "exit_reason_source": "inferred"}],
                          now=datetime(2026, 12, 28, 1, tzinfo=timezone.utc))["periods"]["week"]["rows"]
    assert {(r["regime"], r["source"]) for r in rows} == {
        ("trend", "mechanism"), ("—", "mechanism"), ("trend", "inferred"),
    }
    assert all(r["net"] == "-1.01" and r["fees"] == "0.01" for r in rows)


def test_peak_to_exit_uses_exchange_time_and_rejects_inconsistent_evidence(tmp_path, monkeypatch):
    import json
    from datetime import datetime, timezone
    from astra_backend.routers import dashboard
    from astra_backend.agent import diagnostics

    monkeypatch.setattr(dashboard, "ROOT", tmp_path)
    folder = tmp_path / "data"
    folder.mkdir()
    peak = int(datetime(2026, 9, 9, 11, 30, tzinfo=timezone.utc).timestamp())
    trade = dict(status="closed", open_time="2026-09-09T19:00:00+08:00",
                 close_time="2026-09-09T12:00:00Z", account_mode="LIVE",
                 inst="BTC", side="long", net_pnl="-1", peak_to_exit_s=123)
    values = [peak, peak + 1800, peak + 1801, peak - 1801, None, True, "invalid"]
    rows = [dict(trade, id=str(i), profit_guard=dict(peak_s=t, idle_s=30)) for i, t in enumerate(values)]
    rows.append(dict(rows[0], id="partial", is_scale_out_leg=True))
    rows.append(dict(trade, id="missing"))
    ledger = folder / "trading_ledger.json"
    ledger.write_text(json.dumps(rows))
    response = TestClient(app).get("/api/v1/public/ledger?mode=live&all_time=1&page=1")
    assert response.status_code == 200
    results = {r["id"]: r.get("peak_to_exit_s") for r in response.json()["trades"]}
    assert results.pop("0") == 1800
    assert results.pop("1") == 0
    assert len(results) == 7 and all(v is None for v in results.values())
    assert json.loads(ledger.read_text()) == rows
    case = diagnostics._leg_evidence([rows[0]], rows[0]["profit_guard"], -1)
    assert case["peak_to_exit_s"] == 1800


def test_ledger_page_totals_survive_paging_and_refresh(tmp_path, monkeypatch):
    import json
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from astra_backend.routers import dashboard
    from scripts import okx_runtime

    monkeypatch.setattr(dashboard, "ROOT", tmp_path)
    monkeypatch.setattr(okx_runtime, "current_environment", lambda: SimpleNamespace(mode="live"))
    folder = tmp_path / "data"
    folder.mkdir()
    ledger = folder / "trading_ledger.json"
    (folder / "account_initial_state.json").write_text(json.dumps({"reset_time": "2026-07-01T00:00:00Z"}))
    (folder / "ledger_sync_status.json").write_text(json.dumps({
        "environment": "live", "generated_at": datetime.now(timezone.utc).isoformat(),
        "venues": {"okx": {"status": "ok"}},
    }))
    trade = dict(status="closed", close_time="2026-09-09T12:00:00Z", account_mode="LIVE",
                 inst="BTC", side="long", fee="-0.005", pnl="-1")
    trades = [dict(trade, id=str(n)) for n in range(60)]
    trades += [dict(trade, pnl="100"), dict(trade, pnl="0"), dict(trade, pnl="-200", account_mode="demo"),
               dict(trade, pnl="20", status="holding"), dict(trade, pnl="-5", close_time="2026-05-09T12:00:00Z")]
    ledger.write_text(json.dumps(trades))
    client = TestClient(app)
    url = "/api/v1/public/ledger?mode=current&status=closed&page=1"
    first = client.get(url).json()
    assert first["health"] == "ok"
    assert len(first["trades"]) == 20 and first["total"] == 62
    assert first["summary"]["net_pnl"] == 40
    assert first["summary"]["scratch"] == 1 and first["summary"]["losses"] == 60
    assert first["summary"]["fees"] == 0.31
    assert first["prior_era_summary"]["net_pnl"] == -5
    assert first["all_time_summary"]["net_pnl"] == 35
    assert client.get(url.replace("page=1", "page=4")).json()["summary"] == first["summary"]
    assert client.get(url + "&result=loss").json()["total"] == 60
    assert client.get(url + "&result=scratch").json()["total"] == 1
    assert client.get(url.replace("current", "demo")).json()["summary"]["net_pnl"] == -200
    both = client.get(url.replace("closed", "all")).json()["summary"]
    assert both["net_pnl"] == 40 and both["unrealized"] == 20
    refresh = url + "&revision=" + first["revision"]
    assert client.get(refresh).json()["unchanged"]
    ledger.write_text(json.dumps([*trades, dict(trade, pnl="-30")]))
    assert client.get(refresh).json()["summary"]["net_pnl"] == 10
    assert client.get(url + "&typo=oops").status_code == 422
    assert client.get(url + "&result=unknown").status_code == 422


def test_ledger_page_distinguishes_absent_corrupt_pending_and_empty(tmp_path, monkeypatch):
    import json
    from astra_backend.routers import dashboard
    monkeypatch.setattr(dashboard, "ROOT", tmp_path)
    folder = tmp_path / "data"
    folder.mkdir()
    path = folder / "trading_ledger.json"
    client = TestClient(app)
    url = "/api/v1/public/ledger?page=1"
    assert client.get(url).status_code == 503
    trade = {"id": "a", "status": "closed", "close_time": "2026-12-25", "net_pnl": "-2"}
    for content in ("{", "[null]", json.dumps([trade, trade]), json.dumps([dict(trade, pnl="1")])):
        path.write_text(content)
        assert client.get(url).status_code == 503
    path.write_text("[]")
    data = client.get(url).json()
    assert data["total"] == 0 and data["summary"]["net_pnl"] == 0
    path.write_text(json.dumps([{"is_trade": True, "action": "平仓", "pnl": -3}]))
    assert client.get(url).status_code == 503
    path.write_text(json.dumps([trade, {"is_trade": True, "action": "平仓", "pnl": -3}]))
    assert client.get(url).json()["health"] == "pending"


def test_ledger_amounts_and_live_guard(tmp_path):
    import json
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from astra_backend.execution.ledger_amounts import reconcile
    from astra_backend.execution.circuit_breaker import ledger_daily_closed_pnl, ledger_today_stats
    from astra_backend.time_utils import business_day
    from scripts.trader.circuit_guard import is_circuit_breaker_active

    now = datetime.now(timezone.utc).isoformat()
    trade = {"id": "a", "status": "closed", "account_mode": "LIVE", "close_time": now, "net_pnl": "-150"}
    rows = [trade, dict(trade, id="b", account_mode="DEMO", net_pnl="200")]
    assert ledger_daily_closed_pnl(rows, "live", business_day(now)) == -150
    assert ledger_today_stats(rows, "live", business_day(now))["net_realized"] == -150
    assert reconcile(rows, [dict(trade, net_pnl="-1"), trade, trade])["duplicates"] == 2
    assert reconcile(rows, [dict(trade, net_pnl="-1")]) == {
        "checked": 2, "missing": 1, "duplicates": 0, "mismatches": 1,
    }
    ledger = tmp_path / "trading_ledger.json"
    status = tmp_path / "ledger_sync_status.json"

    def check():
        return is_circuit_breaker_active(
            circuit_breaker_file=str(tmp_path / "cb.json"), ledger_json_file=str(ledger),
            current_environment=lambda: SimpleNamespace(mode="live"),
            effective_daily_loss_limit=lambda _: 100, sentinel_check=lambda: (False, ""),
        )

    assert check()[0]
    ledger.write_text("[]")
    assert check()[0]
    status.write_text(json.dumps({"generated_at": now, "environment": "live", "venues": {"okx": {"status": "ok"}}}))
    assert not check()[0]
    ledger.write_text(json.dumps(rows))
    assert "今日累计回撤" in check()[1]
    ledger.write_text(json.dumps([dict(trade, net_pnl="2", pnl="3")]))
    assert check()[0]
    ledger.unlink()
    assert check()[0]
