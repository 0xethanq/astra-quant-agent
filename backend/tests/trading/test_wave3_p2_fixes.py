"""Wave 3 (P2) regression tests: OKX retries/failover, db_manager connection closing, HTTP headers."""
from __future__ import annotations

import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from fastapi.testclient import TestClient

import astra_backend.app as app_module
from astra_backend.exchanges import okx as okx_mod
from scripts import db_manager


class _RespCtx:
    def __init__(self, payload: object):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class OkxPublicRetryTests(unittest.TestCase):
    def test_retries_429_then_fails_over_across_hosts(self):
        adapter = okx_mod.OKXPublicAdapter()
        seen_urls: list[str] = []
        sleeps: list[float] = []

        def fake_open(req, timeout=4.0):
            seen_urls.append(req.full_url)
            if len(seen_urls) == 1:
                raise HTTPError(req.full_url, 429, "Too Many", {"Retry-After": "1.5"}, io.BytesIO(b""))
            if len(seen_urls) == 2:
                raise HTTPError(req.full_url, 503, "Unavailable", {}, io.BytesIO(b""))
            return _RespCtx({"code": "0", "data": [{"last": "95000"}]})

        with (
            patch.object(okx_mod, "_open_url", side_effect=fake_open),
            patch.object(okx_mod, "_retry_sleep", side_effect=sleeps.append),
        ):
            data = adapter._get("/api/v5/market/ticker", {"instId": "BTC-USDT-SWAP"})

        self.assertEqual(data, [{"last": "95000"}])
        self.assertEqual(len(seen_urls), 3)
        self.assertTrue(seen_urls[0].startswith(okx_mod.OKX_HOSTS[0]))
        self.assertTrue(seen_urls[1].startswith(okx_mod.OKX_HOSTS[0]))
        self.assertTrue(seen_urls[2].startswith(okx_mod.OKX_HOSTS[1]))
        self.assertEqual(sleeps, [1.5])


class DbManagerConnectionCloseTests(unittest.TestCase):
    def test_closes_connection_on_exception_in_init_and_record(self):
        events: list[str] = []

        class _FakeConn:
            def cursor(self):
                raise RuntimeError("boom cursor")

            def close(self):
                events.append("closed")

        with (
            patch.object(db_manager.os, "makedirs"),
            patch.object(db_manager, "get_db", return_value=_FakeConn()),
        ):
            with self.assertRaises(RuntimeError):
                db_manager.init_database()
        self.assertEqual(events, ["closed"])

        events.clear()
        with (
            patch.object(db_manager, "init_database"),
            patch.object(db_manager, "get_db", return_value=_FakeConn()),
        ):
            with self.assertRaises(RuntimeError):
                db_manager.record_trade_sqlite({"time": "2026-12-08", "inst": "BTC-USDT-SWAP"})
        self.assertEqual(events, ["closed"])


class AppSecurityHeadersTests(unittest.TestCase):
    def test_health_includes_defensive_security_headers(self):
        with TestClient(app_module.app) as client:
            resp = client.get("/api/v1/health")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(resp.headers.get("Referrer-Policy"), "strict-origin-when-cross-origin")
        self.assertEqual(resp.headers.get("X-Frame-Options"), "SAMEORIGIN")
        self.assertEqual(
            resp.headers.get("Permissions-Policy"),
            "camera=(), microphone=(), geolocation=()",
        )


if __name__ == "__main__":
    unittest.main()
