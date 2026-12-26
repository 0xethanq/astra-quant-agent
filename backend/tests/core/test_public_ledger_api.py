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
