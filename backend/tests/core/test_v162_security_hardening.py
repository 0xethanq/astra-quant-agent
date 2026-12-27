"""Regression tests for AstraQuant v1.6.2 security audit remediation."""
from __future__ import annotations

import io
import os
import shutil
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException
from fastapi.testclient import TestClient

from astra_backend import admin_auth, app as app_mod, market_guard, net_security, notifications, version as backend_version
from astra_backend.routers import auth as auth_router, dashboard as dashboard_router
from astra_backend.routers.gateway import backups as backups_router
from astra_backend.routers.system import config_routes
from astra_backend.schemas import BackupRestoreRequest, SystemSetupRequest


class V162SecurityHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="astra-v162-sec-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        market_guard.reset_market_rate_limits()
        with dashboard_router._TICKER_CACHE_LOCK:
            dashboard_router._TICKER_CACHE.clear()
        with dashboard_router._CANDLES_CACHE_LOCK:
            dashboard_router._CANDLES_CACHE.clear()

    def test_v162_version_metadata_is_synchronized(self) -> None:
        self.assertEqual(backend_version.get_version(), backend_version.__version__)
        self.assertRegex(backend_version.__version__, r"^\d+\.\d+\.\d+$")

    def test_net_security_blocks_aws_ipv6_imds_even_with_allow_private(self) -> None:
        fake_addr = [(0, 0, 0, "", ("fd00:ec2::254", 80, 0, 0))]
        with mock.patch("socket.getaddrinfo", return_value=fake_addr):
            with self.assertRaises(ValueError):
                net_security.validate_outbound_url("http://imds6.example/latest", allow_private=True)

    def test_notifications_webhook_and_telegram_block_private_by_default(self) -> None:
        private_addr = [(0, 0, 0, "", ("172.18.0.2", 80))]
        with mock.patch("socket.getaddrinfo", return_value=private_addr), \
             mock.patch.dict(os.environ, {"ASTRA_NOTIFY_ALLOW_PRIVATE_HOSTS": ""}, clear=False):
            ok_wh, msg_wh = notifications.send_channel(
                "webhook",
                "hello",
                {"ASTRA_NOTIFICATION_WEBHOOK": "http://internal-db.local/hook"},
            )
            self.assertFalse(ok_wh)
            self.assertIn("无效", msg_wh)

            ok_tg, msg_tg = notifications.send_channel(
                "telegram",
                "hello",
                {
                    "ASTRA_TELEGRAM_BOT_TOKEN": "123456:ABCDEF",
                    "ASTRA_TELEGRAM_CHAT_ID": "99",
                    "ASTRA_TELEGRAM_API_BASE": "http://internal-tg.local",
                },
            )
            self.assertFalse(ok_tg)
            self.assertIn("无效", msg_tg)

        with mock.patch("socket.getaddrinfo", return_value=private_addr), \
             mock.patch.dict(os.environ, {"ASTRA_NOTIFY_ALLOW_PRIVATE_HOSTS": "internal-tg.local"}, clear=False), \
             mock.patch.object(notifications, "_post_json", return_value=(True, "HTTP 200", {"ok": True, "result": {"message_id": 1}})):
            ok_allowed, _ = notifications.send_channel(
                "telegram",
                "hello",
                {
                    "ASTRA_TELEGRAM_BOT_TOKEN": "123456:ABCDEF",
                    "ASTRA_TELEGRAM_CHAT_ID": "99",
                    "ASTRA_TELEGRAM_API_BASE": "http://internal-tg.local",
                },
            )
            self.assertTrue(ok_allowed)

    def test_setup_wizard_validates_llm_base_url(self) -> None:
        fake_auth = mock.Mock()
        fake_auth.has_users.return_value = False
        with mock.patch.object(config_routes, "sys_attr", side_effect=lambda name, default: {
            "admin_auth": fake_auth,
            "verify_bootstrap_access": lambda *a, **k: None,
        }.get(name, default)):
            with self.assertRaises(HTTPException) as ctx:
                config_routes.system_setup_apply(
                    SystemSetupRequest(llm_base_url="http://169.254.169.254/latest"),
                    request=mock.Mock(),
                )
            self.assertEqual(ctx.exception.status_code, 400)

    def test_backup_restore_rejects_hardlinks_symlinks_and_trusted_keys(self) -> None:
        backups_dir = self.tmp / "backups"
        backups_dir.mkdir(parents=True, exist_ok=True)

        # 1. Hardlink pointing to config/.env (no '..' in linkname)
        hardlink_arc = backups_dir / "hardlink.tar.gz"
        with tarfile.open(hardlink_arc, "w:gz") as tar:
            info = tarfile.TarInfo("data/ai_brain_decisions.json")
            info.type = tarfile.LNKTYPE
            info.linkname = "config/.env"
            tar.addfile(info)

        # 2. Relative symlink inside data/
        symlink_arc = backups_dir / "symlink.tar.gz"
        with tarfile.open(symlink_arc, "w:gz") as tar:
            info = tarfile.TarInfo("data/alias.json")
            info.type = tarfile.SYMTYPE
            info.linkname = "astra_admin.db"
            tar.addfile(info)

        # 3. Attempting to overwrite Ed25519 trust anchor strategy_trusted_keys.json
        trust_arc = backups_dir / "trust_keys.tar.gz"
        with tarfile.open(trust_arc, "w:gz") as tar:
            payload = b'{"pkg":"00"}'
            info = tarfile.TarInfo("data/strategy_trusted_keys.json")
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))

        for arc in (hardlink_arc, symlink_arc, trust_arc):
            with mock.patch.object(backups_router, "_get_root", return_value=self.tmp), \
                 mock.patch.object(backups_router, "require_superadmin", return_value={"username": "root"}), \
                 mock.patch.object(backups_router, "refresh_settings"):
                with self.assertRaises(HTTPException) as ctx:
                    backups_router.restore_backup_archive(
                        BackupRestoreRequest(archive_name=arc.name, confirmation="RESTORE ASTRA"),
                        x_astra_session="sess",
                    )
                self.assertEqual(ctx.exception.status_code, 400, f"{arc.name} must be rejected")

    def test_public_market_guard_enforces_watchlist_rate_limit_and_caching(self) -> None:
        fake_req = mock.Mock(client=mock.Mock(host="198.51.100.25"), headers={})
        with mock.patch.object(market_guard, "is_testing_env", return_value=False), \
             mock.patch.object(market_guard, "public_market_allowed_symbols", return_value={"BTC-USDT-SWAP"}), \
             mock.patch.dict(os.environ, {"ASTRA_MARKET_RATE_LIMIT_PER_MIN": "2", "ASTRA_LOGIN_RATE_LIMIT": "1"}, clear=False):
            # Non-watchlist symbol blocked for anonymous callers
            with self.assertRaises(HTTPException) as ctx_404:
                market_guard.enforce_public_market_guard(fake_req, "RAND-USDT-SWAP")
            self.assertEqual(ctx_404.exception.status_code, 404)

            # Second request within limit passes for BTC-USDT-SWAP
            market_guard.enforce_public_market_guard(fake_req, "BTC-USDT-SWAP")

            # Third request in same minute hits 429 with Retry-After
            with self.assertRaises(HTTPException) as ctx_429:
                market_guard.enforce_public_market_guard(fake_req, "BTC-USDT-SWAP")
            self.assertEqual(ctx_429.exception.status_code, 429)
            self.assertIn("Retry-After", ctx_429.exception.headers)

        # Ticker cache prevents repeated upstream REST calls within TTL
        with mock.patch.object(dashboard_router.okx, "ticker", return_value=[{"last": "99000"}]) as ticker_mock:
            first = dashboard_router.market("BTC-USDT-SWAP")
            second = dashboard_router.market("BTC-USDT-SWAP")
            self.assertEqual(first["source"], "OKX REST")
            self.assertEqual(second["source"], "cache")
            ticker_mock.assert_called_once()

        # Candle limit bucketing reuses cache across varying limits
        rows = [[str(1700000000000 + i * 3600000), "100", "101", "99", "100.5", "10"] for i in range(60)]
        with mock.patch("scripts.market_data_service.fetch_candles", return_value=rows) as candle_mock:
            c1 = dashboard_router.market_candles("BTC-USDT-SWAP", bar="1H", limit=15)
            c2 = dashboard_router.market_candles("BTC-USDT-SWAP", bar="1H", limit=35)
            self.assertEqual(c1["source"], "OKX REST")
            self.assertEqual(len(c1["candles"]), 15)
            self.assertEqual(c2["source"], "cache")
            self.assertEqual(len(c2["candles"]), 35)
            candle_mock.assert_called_once()

    def test_admin_session_absolute_max_lifetime_and_session_management(self) -> None:
        store = admin_auth.AdminAuthStore(self.tmp / "admin.db")
        store.create_user("root", "StrongPass1234", role="superadmin")
        s1 = store.login("root", "StrongPass1234", ip="203.0.113.10", user_agent="BrowserA")
        s2 = store.login("root", "StrongPass1234", ip="203.0.113.11", user_agent="BrowserB")

        sessions = store.list_user_sessions(s1["user"]["id"], current_token=s1["session_token"])
        self.assertEqual(len(sessions), 2)
        self.assertEqual(sum(1 for item in sessions if item["current"]), 1)
        self.assertEqual({item["ip"] for item in sessions}, {"203.0.113.10", "203.0.113.11"})

        # Revoke other sessions while keeping current
        revoked = store.revoke_other_sessions(s1["user"]["id"], keep_token=s1["session_token"])
        self.assertEqual(revoked, 1)
        self.assertIsNotNone(store.validate_session(s1["session_token"]))
        self.assertIsNone(store.validate_session(s2["session_token"]))

        # Absolute lifetime ceiling invalidates even a rolling-renewed session past MAX_SESSION_SECONDS
        expired_created = int(time.time()) - admin_auth.MAX_SESSION_SECONDS - 10
        with store.connect() as conn:
            conn.execute(
                "UPDATE admin_sessions SET created_at=?, expires_at=?",
                (expired_created, int(time.time()) + 3600),
            )
        self.assertIsNone(store.validate_session(s1["session_token"]))

    def test_auth_router_sessions_and_logout_all_endpoints(self) -> None:
        store = admin_auth.AdminAuthStore(self.tmp / "router_auth.db")
        store.create_user("root", "StrongPass1234", role="superadmin")
        s1 = store.login("root", "StrongPass1234", ip="198.51.100.1", user_agent="UA1")
        s2 = store.login("root", "StrongPass1234", ip="198.51.100.2", user_agent="UA2")
        req = mock.Mock(client=mock.Mock(host="127.0.0.1"), headers={"user-agent": "UA1"})
        with mock.patch.object(auth_router, "get_auth_store", return_value=store), \
             mock.patch.object(auth_router, "current_admin", return_value=s1["user"]), \
             mock.patch.object(auth_router, "app_attr", return_value=lambda *a, **k: None):
            listed = auth_router.admin_auth_sessions(x_astra_session=s1["session_token"])
            self.assertEqual(len(listed["sessions"]), 2)
            out = auth_router.admin_logout_all(req, keep_current=True, x_astra_session=s1["session_token"])
            self.assertEqual(out["revoked"], 1)
            self.assertFalse(out["logged_out"])
            self.assertIsNotNone(store.validate_session(s1["session_token"]))
            self.assertIsNone(store.validate_session(s2["session_token"]))

    def test_request_id_middleware_rejects_log_injection_characters(self) -> None:
        client = TestClient(app_mod.app)
        resp_bad = client.get("/api/v1/healthz", headers={"X-Request-Id": "bad id\t[INFO] fake"})
        self.assertEqual(resp_bad.status_code, 200)
        rid = resp_bad.headers.get("X-Request-Id", "")
        self.assertRegex(rid, r"^req_[a-f0-9]{12}$")

        resp_good = client.get("/api/v1/healthz", headers={"X-Request-Id": "req_valid-123.abc"})
        self.assertEqual(resp_good.headers.get("X-Request-Id"), "req_valid-123.abc")


if __name__ == "__main__":
    unittest.main()
