"""Global timezone architecture and legacy Beijing fallback regression tests."""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


class GlobalTimezoneContractTests(unittest.TestCase):
    def test_default_timezone_is_utc_and_env_overrides(self):
        from astra_backend.time_utils import (
            business_day,
            get_business_timezone_name,
            validate_timezone_name,
        )

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ASTRA_TIMEZONE", None)
            self.assertEqual(get_business_timezone_name(), "UTC")
            self.assertEqual(business_day("2026-09-09T23:30:00Z"), "2026-09-09")

        with patch.dict(os.environ, {"ASTRA_TIMEZONE": "Asia/Shanghai"}):
            self.assertEqual(get_business_timezone_name(), "Asia/Shanghai")
            self.assertEqual(business_day("2026-09-09T16:30:00Z"), "2026-09-10")

        with patch.dict(os.environ, {"ASTRA_TIMEZONE": "America/New_York"}):
            self.assertEqual(get_business_timezone_name(), "America/New_York")
            # 2026-07-01 03:30 UTC == 2026-06-30 23:30 EDT
            self.assertEqual(business_day("2026-07-01T03:30:00Z"), "2026-06-30")
            # 2026-01-15 04:30 UTC == 2026-01-14 23:30 EST
            self.assertEqual(business_day("2026-01-15T04:30:00Z"), "2026-01-14")

        self.assertEqual(validate_timezone_name("ny"), "America/New_York")
        self.assertEqual(validate_timezone_name("bjt"), "Asia/Shanghai")
        with self.assertRaises(ValueError):
            validate_timezone_name("Invalid/Place")

    def test_legacy_unoffset_ledger_strings_do_not_drift(self):
        from astra_backend.execution.circuit_breaker import ledger_daily_closed_pnl
        from astra_backend.time_utils import business_day

        # Legacy naive string written before globalization means 2026-09-10 01:00 +08:00 == 2026-09-09 17:00 UTC
        rows = [{"status": "closed", "close_time": "2026-09-10 01:00:00", "pnl": -125.0}]
        with patch.dict(os.environ, {"ASTRA_TIMEZONE": "UTC"}):
            self.assertEqual(business_day(rows[0]["close_time"]), "2026-09-09")
            self.assertEqual(ledger_daily_closed_pnl(rows, "", "2026-09-09"), -125.0)
            self.assertEqual(ledger_daily_closed_pnl(rows, "", "2026-09-10"), 0.0)
        with patch.dict(os.environ, {"ASTRA_TIMEZONE": "Asia/Shanghai"}):
            self.assertEqual(ledger_daily_closed_pnl(rows, "", "2026-09-10"), -125.0)

    def test_bare_calendar_dates_are_not_shifted_across_timezones(self):
        from astra_backend.time_utils import business_day

        for zone in ("UTC", "Asia/Shanghai", "America/New_York"):
            with patch.dict(os.environ, {"ASTRA_TIMEZONE": zone}):
                self.assertEqual(business_day("2026-12-12"), "2026-12-12")
                self.assertEqual(business_day(dt.date(2026, 12, 12)), "2026-12-12")

    def test_tools_read_leak1_uses_parse_instant_not_naive_local_clock(self):
        from astra_backend.agent import tools_read

        now_utc = dt.datetime.now(dt.timezone.utc)
        two_hours_ago_ny = (now_utc - dt.timedelta(hours=2)).astimezone(
            dt.timezone(dt.timedelta(hours=-4))
        ).isoformat(timespec="seconds")
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            (data_dir / "trading_ledger.json").write_text(
                json.dumps([{"status": "closed", "close_time": two_hours_ago_ny}]),
                encoding="utf-8",
            )
            (data_dir / "ai_brain_history.json").write_text("[]", encoding="utf-8")
            with patch.dict(os.environ, {"ASTRA_DATA_DIR": tmp}):
                out = tools_read._tool_diagnose_order_funnel({"cycles": 5})
        self.assertIsNotNone(out["hours_since_last_trade"])
        self.assertGreaterEqual(out["hours_since_last_trade"], 1.9)
        self.assertLessEqual(out["hours_since_last_trade"], 2.1)

    def test_self_improvement_engine_does_not_use_time_localtime(self):
        src = (
            Path(__file__).resolve().parents[2]
            / "scripts"
            / "self_improvement_engine.py"
        ).read_text(encoding="utf-8")
        self.assertNotIn("time.localtime(", src)
        self.assertIn("get_business_timezone", src)

    def test_tradfi_market_liquid_is_dst_aware(self):
        from scripts.trader import gates

        class _Fixed:
            def __init__(self, instant):
                self._instant = instant

            def now(self, tz=None):
                return self._instant.astimezone(tz) if tz else self._instant

        # Winter EST (-05:00): 09:30 EST == 14:30 UTC (Monday 2026-01-12)
        with patch.object(gates.datetime, "datetime", _Fixed(dt.datetime(2026, 1, 12, 14, 29, tzinfo=dt.timezone.utc))):
            self.assertFalse(gates.is_tradfi_market_liquid("stock"))
        with patch.object(gates.datetime, "datetime", _Fixed(dt.datetime(2026, 1, 12, 14, 30, tzinfo=dt.timezone.utc))):
            self.assertTrue(gates.is_tradfi_market_liquid("stock"))
        # Summer EDT (-04:00): 09:30 EDT == 13:30 UTC (Monday 2026-07-06)
        with patch.object(gates.datetime, "datetime", _Fixed(dt.datetime(2026, 7, 6, 13, 30, tzinfo=dt.timezone.utc))):
            self.assertTrue(gates.is_tradfi_market_liquid("stock"))


if __name__ == "__main__":
    unittest.main()
