"""Regression tests for AstraQuant v1.6.3 frontend perf, ETag/304, and SPA shell cache."""
from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from astra_backend import dashboard_cache as dc, version as backend_version, web_shell


class V163PerfAndEtagTests(unittest.TestCase):
    def setUp(self) -> None:
        self.orig_cache = dc.CACHE_DATA
        self.orig_time = dc.LAST_CACHE_TIME
        dc.CACHE_DATA = {
            "timestamp": "2026-12-28T02:00:00Z",
            "account": {"total_eq": 1234.5},
            "factors": [],
            "ai_brain_history": [],
            "logs": ["line-1"],
            "trades": [],
        }
        dc.LAST_CACHE_TIME = time.time()

    def tearDown(self) -> None:
        dc.CACHE_DATA = self.orig_cache
        dc.LAST_CACHE_TIME = self.orig_time

    def test_v200_version_is_synchronized(self) -> None:
        self.assertEqual(backend_version.__version__, "2.0.0")
        self.assertEqual(backend_version.get_version(), "2.0.0")

    def test_get_all_data_emits_etag_and_returns_304_on_match(self) -> None:
        resp_200 = asyncio.run(dc.get_all_data(full=False))
        self.assertEqual(resp_200.status_code, 200)
        etag = resp_200.headers.get("etag")
        self.assertIsNotNone(etag)
        assert etag is not None
        self.assertTrue(etag.startswith('W/"'))

        resp_304 = asyncio.run(dc.get_all_data(full=False, if_none_match=etag))
        self.assertEqual(resp_304.status_code, 304)
        self.assertEqual(resp_304.headers.get("etag"), etag)
        self.assertEqual(resp_304.body, b"")

        # full=True produces a different payload & ETag than slim mode
        resp_full = asyncio.run(dc.get_all_data(full=True, if_none_match=etag))
        self.assertEqual(resp_full.status_code, 200)
        self.assertNotEqual(resp_full.headers.get("etag"), etag)
        body = json.loads(resp_full.body.decode("utf-8"))
        self.assertNotIn("_meta", body)

        # Updating snapshot invalidates ETag immediately
        dc.CACHE_DATA = {**dc.CACHE_DATA, "timestamp": "2026-12-28T02:00:03Z"}
        resp_updated = asyncio.run(dc.get_all_data(full=False, if_none_match=etag))
        self.assertEqual(resp_updated.status_code, 200)
        self.assertNotEqual(resp_updated.headers.get("etag"), etag)

    def test_serve_vue_spa_refreshes_cache_when_file_changes(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="astra-v163-spa-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        html_file = tmp / "index.html"
        html_file.write_text("<html>v1</html>", encoding="utf-8")

        r1 = web_shell.serve_vue_spa(str(html_file))
        self.assertEqual(r1.body.decode("utf-8"), "<html>v1</html>")

        html_file.write_text("<html>v2-updated</html>", encoding="utf-8")
        r2 = web_shell.serve_vue_spa(str(html_file))
        self.assertEqual(r2.body.decode("utf-8"), "<html>v2-updated</html>")


if __name__ == "__main__":
    unittest.main()
