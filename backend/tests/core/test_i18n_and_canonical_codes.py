"""Tests for backend i18n locale negotiation, router error localization, and ledger canonical codes."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = BACKEND_DIR / "scripts"
for p in (BACKEND_DIR, SCRIPTS_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))


class I18nResolverTests(unittest.TestCase):
    def test_default_locale_is_en_us_and_respects_env(self):
        from astra_backend import i18n

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ASTRA_LOCALE", None)
            self.assertEqual(i18n.default_locale(), "en-US")
            self.assertEqual(i18n.resolve_locale(), "en-US")

        with mock.patch.dict(os.environ, {"ASTRA_LOCALE": "zh_TW"}):
            self.assertEqual(i18n.default_locale(), "zh-CN")
            self.assertEqual(i18n.resolve_locale(), "zh-CN")

    def test_accept_language_q_weights_and_explicit_override(self):
        from astra_backend import i18n

        with mock.patch.dict(os.environ, {"ASTRA_LOCALE": "en-US"}):
            self.assertEqual(i18n.resolve_locale("fr-FR,zh-CN;q=0.9,en-US;q=0.5"), "zh-CN")
            self.assertEqual(i18n.resolve_locale("zh-CN;q=0.6,en-US;q=0.9"), "en-US")
            self.assertEqual(i18n.resolve_locale("zh-CN", explicit="en"), "en-US")

    def test_request_locale_handles_non_string_header_fieldinfo_and_mocks(self):
        from fastapi import Header
        from astra_backend import i18n

        fake_req = mock.Mock()
        with mock.patch.dict(os.environ, {"ASTRA_LOCALE": "en-US"}):
            self.assertEqual(
                i18n.request_locale(fake_req, accept_language=Header(default=None)),
                "en-US",
            )
            fake_req.query_params = {"lang": "zh-CN"}
            self.assertEqual(i18n.request_locale(fake_req), "zh-CN")

    def test_http_error_sets_machine_error_code_and_localized_detail(self):
        from astra_backend.i18n import http_error

        exc_en = http_error(400, "risk.unsupported_venue", locale="en-US", venue="ftx")
        self.assertEqual(exc_en.status_code, 400)
        self.assertIn("Unsupported close venue: ftx", exc_en.detail)
        self.assertEqual((exc_en.headers or {}).get("X-Astra-Error-Code"), "risk.unsupported_venue")

        exc_zh = http_error(400, "risk.unsupported_venue", locale="zh-CN", venue="ftx")
        self.assertIn("不支持的平仓场所", exc_zh.detail)
        self.assertEqual((exc_zh.headers or {}).get("X-Astra-Error-Code"), "risk.unsupported_venue")


class CanonicalLedgerCodesTests(unittest.TestCase):
    def test_canonicalizes_legacy_chinese_and_english_ledger_rows(self):
        from scripts.ledger.canonical import canonicalize_ledger_rows

        rows = [
            {
                "inst": "BTC-USDT-SWAP",
                "side": "做多",
                "status": "平仓",
                "strategy": "顺势做多 (Momentum Alpha)",
                "exit_cause": "阶梯锁利触发",
                "open_time": "2026-10-01 08:00:00+00:00",
                "close_time": "2026-10-01 09:30:00+00:00",
            },
            {
                "inst": "ETH-USDT-SWAP",
                "side": "做空",
                "status": "holding",
                "strategy": "阻力高空",
                "open_time": "2026-10-01 08:00:00",
            },
            {
                "inst": "SOL-USDT-SWAP",
                "side": "SHORT",
                "status": "平仓",
                "strategy": "阻力高空",
                "exit_reason": "止盈推定 (+4.2R)",
                "open_time": "2026-10-01 08:00:00+00:00",
                "close_time": "2026-10-01 08:15:00+00:00",
            },
        ]
        out = canonicalize_ledger_rows(rows)
        self.assertEqual(out[0]["side_code"], "long")
        self.assertEqual(out[0]["status_code"], "closed")
        self.assertEqual(out[0]["strategy_code"], "trend_long")
        self.assertEqual(out[0]["exit_reason_code"], "ratchet_lock")
        self.assertEqual(out[0]["duration_seconds"], 5400)

        self.assertEqual(out[1]["side_code"], "short")
        self.assertEqual(out[1]["status_code"], "holding")
        self.assertEqual(out[1]["strategy_code"], "resistance_short")
        self.assertNotIn("exit_reason_code", out[1])

        self.assertEqual(out[2]["side_code"], "short")
        self.assertEqual(out[2]["status_code"], "closed")
        self.assertEqual(out[2]["exit_reason_code"], "inferred_tp")
        self.assertEqual(out[2]["duration_seconds"], 900)

    def test_canonicalizes_short_codes_custom_strategy_and_heals_durations(self):
        from datetime import datetime, timedelta, timezone
        from scripts.ledger.canonical import canonicalize_ledger_rows

        recent_open = (datetime.now(timezone.utc) - timedelta(seconds=120)).isoformat(timespec="seconds")
        rows = [
            {
                "inst": "BTC-USDT-SWAP",
                "side": "b",
                "status": "holding",
                "strategy": "Breakout Grid v2",
                "open_time": recent_open,
                "duration_seconds": 5,
            },
            {
                "inst": "ETH-USDT-SWAP",
                "side": "s",
                "status": "closed",
                "strategy_code": "trend_short",
                "open_time": "2026-10-01T08:00:00Z",
                "close_time": "2026-10-01T08:45:00Z",
                "duration_seconds": -99,
            },
        ]
        out = canonicalize_ledger_rows(rows)
        self.assertEqual(out[0]["side_code"], "long")
        self.assertNotIn("strategy_code", out[0])
        self.assertEqual(out[0]["strategy"], "Breakout Grid v2")
        self.assertGreaterEqual(out[0]["duration_seconds"], 115)
        self.assertLessEqual(out[0]["duration_seconds"], 130)

        self.assertEqual(out[1]["side_code"], "short")
        self.assertEqual(out[1]["strategy_code"], "trend_short")
        self.assertEqual(out[1]["duration_seconds"], 2700)


if __name__ == "__main__":
    unittest.main()
