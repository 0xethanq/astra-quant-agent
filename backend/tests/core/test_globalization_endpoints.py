"""Globalization: venue endpoint overrides and Global-First factory defaults."""
from __future__ import annotations

import os
import unittest
from datetime import datetime, timezone
from unittest import mock

from astra_backend import backup_store
from astra_backend.exchanges.base import ExchangeCapabilityError
from astra_backend.exchanges.env_profiles import base_url_override, resolve_base_url


class VenueBaseUrlOverrideTests(unittest.TestCase):
    def test_binance_live_uses_env_override_and_strips_trailing_slash(self):
        with mock.patch.dict(
            os.environ,
            {"ASTRA_EDITION": "binance", "BINANCE_BASE_URL": "https://bn-mirror.example.com/"},
            clear=False,
        ):
            self.assertEqual(
                resolve_base_url("binance", "live", persist=False),
                "https://bn-mirror.example.com",
            )

    def test_gate_live_uses_env_override(self):
        with mock.patch.dict(
            os.environ,
            {"ASTRA_EDITION": "gate", "GATE_BASE_URL": "https://gate-mirror.example.com"},
            clear=False,
        ):
            self.assertEqual(
                resolve_base_url("gate", "live", persist=False),
                "https://gate-mirror.example.com",
            )

    def test_sandbox_environments_never_follow_the_override(self):
        with mock.patch.dict(
            os.environ,
            {
                "ASTRA_EDITION": "binance",
                "BINANCE_BASE_URL": "https://bn-mirror.example.com",
                "GATE_BASE_URL": "https://gate-mirror.example.com",
            },
            clear=False,
        ):
            self.assertIsNone(base_url_override("binance", "demo"))
            self.assertIsNone(base_url_override("gate", "sandbox"))
            self.assertEqual(
                resolve_base_url("binance", "demo", persist=False),
                "https://demo-fapi.binance.com",
            )

    def test_absent_override_keeps_official_hosts(self):
        with mock.patch.dict(
            os.environ,
            {"ASTRA_EDITION": "binance", "BINANCE_BASE_URL": ""},
            clear=False,
        ):
            self.assertEqual(
                resolve_base_url("binance", "live", persist=False),
                "https://fapi.binance.com",
            )
        with mock.patch.dict(
            os.environ,
            {"ASTRA_EDITION": "gate", "GATE_BASE_URL": ""},
            clear=False,
        ):
            self.assertEqual(
                resolve_base_url("gate", "live", persist=False),
                "https://api.gateio.ws",
            )

    def test_invalid_override_fails_closed_with_actionable_message(self):
        with mock.patch.dict(
            os.environ,
            {"ASTRA_EDITION": "binance", "BINANCE_BASE_URL": "fapi.binance.com"},
            clear=False,
        ):
            with self.assertRaises(ExchangeCapabilityError) as ctx:
                resolve_base_url("binance", "live", persist=False)
            self.assertIn("BINANCE_BASE_URL", str(ctx.exception))


class MixedTimestampCompatibilityTests(unittest.TestCase):
    def test_ledger_duration_accepts_iso_offset_and_legacy_text(self):
        from scripts.ledger.binance_history import _format_duration
        import datetime as dt

        self.assertEqual(
            _format_duration("2026-09-14T12:00:00+00:00", "2026-09-14T13:30:00+00:00", dt),
            "1时30分",
        )
        self.assertEqual(
            _format_duration("2026-09-14 12:00:00", "2026-09-14 12:30:00", dt),
            "30分钟",
        )

    def test_ledger_merge_sort_key_accepts_iso_offset(self):
        from scripts.ledger.merge import _parse_ts_sec

        self.assertEqual(
            _parse_ts_sec("2026-09-14T12:00:00+00:00"),
            int(datetime(2026, 9, 14, 12, 0, tzinfo=timezone.utc).timestamp()),
        )

    def test_evidence_join_parses_iso_offset_as_beijing_wall_time(self):
        from scripts.ledger.evidence_join import _parse_bj

        parsed = _parse_bj("2026-09-14T04:00:00+00:00")
        self.assertEqual(parsed.strftime("%Y-%m-%d %H:%M:%S"), "2026-09-14 12:00:00")


class DefaultBackupJobTests(unittest.TestCase):
    def test_factory_defaults_are_local_only(self):
        job = backup_store._default_job()
        targets = job["targets"]
        self.assertEqual([t["type"] for t in targets], ["local"])
        self.assertEqual(targets[0]["id"], "local-default")
        self.assertFalse(any(t["type"] == "baidu" for t in targets))

    def test_factory_default_follows_business_timezone(self):
        with mock.patch.dict(os.environ, {"ASTRA_TIMEZONE": "America/New_York"}, clear=False):
            self.assertEqual(backup_store._default_job()["timezone"], "America/New_York")


if __name__ == "__main__":
    unittest.main()
