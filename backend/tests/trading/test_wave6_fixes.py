"""Wave 6 regression tests: OKX public market_data_service proxy parity and backup_secrets locking."""
from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from astra_backend import backup_secrets
from scripts import market_data_service as mds


class _FakeResp:
    def __init__(self, status_code: int, payload: dict) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict:
        return self._payload


class MarketDataProxyTests(unittest.TestCase):
    def test_public_get_and_post_pass_proxies_when_configured(self) -> None:
        calls: list[tuple[str, dict]] = []

        class _Sess:
            def get(self, url, **kwargs):
                calls.append(("get", {"url": url, **kwargs}))
                return _FakeResp(200, {"code": "0", "data": [{"instId": "BTC-USDT-SWAP"}]})

            def post(self, url, **kwargs):
                calls.append(("post", {"url": url, **kwargs}))
                return _FakeResp(200, {"code": "0", "data": [{"ok": True}]})

        with patch("astra_backend.editions.exchange_http_proxy", return_value="http://127.0.0.1:7890"), \
             patch.object(mds, "get_market_session", return_value=_Sess()):
            out_get = mds._public_get("/api/v5/market/ticker", params={"instId": "BTC-USDT-SWAP"})
            out_post = mds._public_post("/api/v5/public/batch", payload={"a": 1})

        self.assertEqual(out_get, {"code": "0", "data": [{"instId": "BTC-USDT-SWAP"}]})
        self.assertEqual(out_post, {"code": "0", "data": [{"ok": True}]})
        want_proxy = {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"}
        self.assertEqual(calls[0][1]["proxies"], want_proxy)
        self.assertEqual(calls[1][1]["proxies"], want_proxy)

    def test_public_get_and_post_omit_proxies_when_unset(self) -> None:
        class _StrictSess:
            def get(self, url, params=None, timeout=3.5):
                return _FakeResp(200, {"code": "0", "data": []})

            def post(self, url, json=None, headers=None, timeout=4.0):
                return _FakeResp(200, {"code": "0", "data": []})

        with patch("astra_backend.editions.exchange_http_proxy", return_value=""), \
             patch.object(mds, "get_market_session", return_value=_StrictSess()):
            out_get = mds._public_get("/api/v5/market/ticker", params={"instId": "BTC-USDT-SWAP"})
            out_post = mds._public_post("/api/v5/public/batch", payload={"a": 1})

        self.assertEqual(out_get, {"code": "0", "data": []})
        self.assertEqual(out_post, {"code": "0", "data": []})


class BackupSecretsLockingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="astra-wave6-sec-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_save_and_delete_acquire_file_lock_and_preserve_other_refs(self) -> None:
        key_file = self.tmp / "data" / ".astra_backup_secret_key"
        store_file = self.tmp / "data" / "astra_backup_secrets.enc"
        seen_locks: list[Path] = []

        @contextmanager
        def _tracking_lock(target: Path):
            seen_locks.append(target)
            yield

        with patch.object(backup_secrets, "KEY_FILE", key_file), \
             patch.object(backup_secrets, "STORE_FILE", store_file), \
             patch.object(backup_secrets, "file_lock", side_effect=_tracking_lock):
            st1 = backup_secrets.save_credentials("target-a", {"access_key_id": "AK_A", "secret_access_key": "SK_A"})
            st2 = backup_secrets.save_credentials("target-b", {"access_key_id": "AK_B", "secret_access_key": "SK_B"})
            backup_secrets.delete_credentials("target-a")

            self.assertEqual(st1["count"], 2)
            self.assertEqual(st2["count"], 2)
            self.assertEqual(backup_secrets.load_credentials("target-a"), {})
            self.assertEqual(backup_secrets.load_credentials("target-b"), {"access_key_id": "AK_B", "secret_access_key": "SK_B"})
            self.assertEqual(seen_locks, [store_file, store_file, store_file])


if __name__ == "__main__":
    unittest.main()
