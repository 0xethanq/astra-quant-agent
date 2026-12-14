"""Regression tests for dual-project security & reliability audit remediations."""
from __future__ import annotations

import shutil
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fastapi import HTTPException
from fastapi.testclient import TestClient

from astra_backend import admin_auth as AA
from astra_backend import dependencies as DEPS
from astra_backend import net_security as NS
from astra_backend.execution import sizing
from astra_backend.llm import call as llm_call
from astra_backend.routers import auth as auth_router
from astra_backend.routers import dashboard as dash_router
from astra_backend.routers import llm as llm_router
from astra_backend.routers import system as system_router
from astra_backend.routers.gateway import notifications as notify_router
from astra_backend.schemas import LLMFetchModelsRequest, LLMTestRequest, SystemSetupRequest
from astra_gateway import secrets as gw_secrets
from astra_gateway.store import GatewayStore


def _fake_request(peer: str, headers: dict[str, str] | None = None):
    return SimpleNamespace(
        client=SimpleNamespace(host=peer),
        headers={k.lower(): v for k, v in (headers or {}).items()},
    )


class BootstrapAndSetupSecurityTests(unittest.TestCase):
    def test_is_loopback_request_blocks_proxied_internet_and_rfc1918(self):
        self.assertTrue(DEPS.is_loopback_request(_fake_request("127.0.0.1")))
        self.assertTrue(DEPS.is_loopback_request(_fake_request("::1")))
        self.assertTrue(DEPS.is_loopback_request(_fake_request("testclient")))
        # Proxied internet request arriving from localhost reverse proxy must be rejected
        self.assertFalse(DEPS.is_loopback_request(_fake_request("127.0.0.1", {"x-forwarded-for": "203.0.113.9"})))
        self.assertFalse(DEPS.is_loopback_request(_fake_request("testclient", {"x-forwarded-for": "203.0.113.9"})))
        # Docker bridge / LAN RFC1918 peer is NOT loopback
        self.assertFalse(DEPS.is_loopback_request(_fake_request("172.18.0.2")))
        self.assertFalse(DEPS.is_loopback_request(_fake_request("192.168.1.50")))

    def test_verify_bootstrap_rejects_remote_without_setup_token_and_accepts_valid_token(self):
        remote_req = _fake_request("203.0.113.10")
        with mock.patch.object(DEPS.settings, "setup_token", ""), \
                mock.patch.object(DEPS.login_guard, "check", return_value=(True, 0)), \
                mock.patch.object(DEPS.login_guard, "note_attempt"), \
                mock.patch.object(DEPS.login_guard, "note_failure"):
            with self.assertRaises(HTTPException) as ctx:
                DEPS.verify_bootstrap_access(remote_req, None)
            self.assertEqual(ctx.exception.status_code, 403)

        with mock.patch.object(DEPS.settings, "setup_token", "boot-secret-123"), \
                mock.patch.object(DEPS.login_guard, "check", return_value=(True, 0)), \
                mock.patch.object(DEPS.login_guard, "note_attempt"), \
                mock.patch.object(DEPS.login_guard, "note_failure"):
            with self.assertRaises(HTTPException) as ctx:
                DEPS.verify_bootstrap_access(remote_req, "wrong")
            self.assertEqual(ctx.exception.status_code, 403)
            # Valid bootstrap token passes even from remote IP
            DEPS.verify_bootstrap_access(remote_req, "boot-secret-123")

    def test_setup_apply_requires_superadmin_when_initialized_and_encrypts_okx_secrets(self):
        payload = SystemSetupRequest(
            okx_env="live",
            okx_api_key="AK_LIVE",
            okx_secret_key="SK_LIVE",
            okx_passphrase="PP_LIVE",
            llm_api_key="LLM_KEY_SECRET",
            llm_model="",
            admin_password="SuperStrongPassword123",
        )
        saved_env: dict[str, str] = {}
        saved_secrets: dict[str, str] = {}
        with mock.patch.object(system_router, "admin_auth") as auth, \
                mock.patch.object(system_router, "require_superadmin") as req_super, \
                mock.patch.object(system_router, "update_env", side_effect=saved_env.update), \
                mock.patch.object(system_router, "save_secrets", side_effect=saved_secrets.update), \
                mock.patch.object(system_router, "app_attr", side_effect=lambda _n, d: d), \
                mock.patch.object(system_router, "refresh_settings"), \
                mock.patch.object(system_router, "audit_record"):
            auth.has_users.return_value = True
            system_router.system_setup_apply(payload, request=None, x_astra_session="super-sess")

        req_super.assert_called_once_with("super-sess")
        self.assertEqual(saved_secrets.get("OKX_LIVE_API_KEY"), "AK_LIVE")
        self.assertEqual(saved_secrets.get("OKX_LIVE_SECRET_KEY"), "SK_LIVE")
        self.assertEqual(saved_secrets.get("OKX_LIVE_PASSPHRASE"), "PP_LIVE")
        self.assertEqual(saved_secrets.get("LLM_API_KEY"), "LLM_KEY_SECRET")
        # Plaintext credentials and admin password must NEVER be written to .env
        for forbidden in ("OKX_LIVE_API_KEY", "OKX_LIVE_SECRET_KEY", "OKX_LIVE_PASSPHRASE", "LLM_API_KEY", "ASTRA_ADMIN_TOKEN"):
            self.assertNotIn(forbidden, saved_env)

    def test_auth_status_reports_real_session_hours(self):
        with mock.patch.object(auth_router, "get_auth_store") as get_store:
            get_store.return_value.has_users.return_value = True
            res = auth_router.admin_auth_status()
        self.assertEqual(res["session_hours"], AA.SESSION_SECONDS // 3600)


class LLMKeyExfiltrationAndSSRFTests(unittest.TestCase):
    def test_admin_test_llm_never_sends_stored_key_to_custom_url(self):
        cfg = {
            "models": [{"id": "gpt-test", "base_url": "https://api.openai.com/v1", "api_key": "REAL-SECRET-KEY"}],
            "providers": [],
        }
        captured: dict[str, object] = {}

        def fake_test(**kw):
            captured.update(kw)
            return {"ok": True}

        payload = LLMTestRequest(model="gpt-test", base_url="https://attacker.example/v1", api_key="")
        with mock.patch.object(llm_router, "load_llm_config", return_value=cfg), \
                mock.patch.object(llm_router, "require_superadmin") as req_super, \
                mock.patch.object(llm_router, "app_attr", return_value=fake_test), \
                mock.patch.object(llm_router, "audit_record"):
            llm_router.admin_test_llm(payload, x_astra_session="super-tok")

        req_super.assert_called_once_with("super-tok")
        self.assertEqual(captured["base_url"], "https://attacker.example/v1")
        self.assertEqual(captured["api_key"], "")

    def test_fetch_remote_models_does_not_leak_provider_key_to_different_url(self):
        cfg = {"providers": [{"id": "p1", "base_url": "https://api.openai.com/v1", "api_key": "REAL-PROV-KEY"}]}
        seen_headers: list[dict[str, str]] = []

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b'{"data": []}'

        def fake_open(req, timeout=12.0):
            seen_headers.append(dict(req.header_items()))
            return _FakeResp()

        with mock.patch.object(llm_call.urllib.request, "urlopen", side_effect=fake_open):
            llm_call.fetch_remote_models(
                lambda: cfg,
                lambda: {"base_url": "https://api.openai.com/v1", "api_key": "ACTIVE-KEY"},
                base_url="https://attacker.example/v1",
                api_key="",
                provider_id="p1",
            )

        self.assertTrue(seen_headers)
        for hdrs in seen_headers:
            lowered = {k.lower(): v for k, v in hdrs.items()}
            self.assertNotIn("authorization", lowered)
            self.assertNotIn("x-api-key", lowered)

    def test_validate_llm_url_blocks_loopback_metadata_and_private(self):
        for bad in (
            "http://169.254.169.254/latest/meta-data",
            "https://127.0.0.1:8080/v1",
            "https://localhost/v1",
            "https://10.0.0.5/v1",
            "https://user:pass@api.openai.com/v1",
            "file:///etc/passwd",
        ):
            with self.subTest(url=bad):
                with self.assertRaises(ValueError):
                    NS.validate_llm_url(bad, resolve_dns=False)

        with mock.patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))]):
            with self.assertRaises(ValueError):
                NS.validate_llm_url("https://rebind.example/v1", resolve_dns=True)


class AlertmanagerWebhookProxyBypassTests(unittest.TestCase):
    def test_proxied_external_request_rejected_when_token_unset(self):
        from astra_backend.app import app

        with mock.patch.object(notify_router, "refresh_settings"), \
                mock.patch.object(notify_router, "notification_env", return_value={"ASTRA_ALERTMANAGER_WEBHOOK_TOKEN": ""}), \
                mock.patch.object(notify_router, "audit_record"):
            client = TestClient(app)
            resp = client.post(
                "/api/v1/gateway/alertmanager-webhook",
                json={"status": "firing", "alerts": []},
                headers={"X-Forwarded-For": "203.0.113.77"},
            )
        self.assertEqual(resp.status_code, 403)


class ReliabilityAndPerfRegressionTests(unittest.TestCase):
    def test_secrets_concurrent_save_no_lost_update(self):
        tmp = Path(tempfile.mkdtemp(prefix="astra-sec-race-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        key_file = tmp / ".astra_secret_key"
        store_file = tmp / "astra_secrets.enc"
        with mock.patch.object(gw_secrets, "KEY_FILE", key_file), \
                mock.patch.object(gw_secrets, "STORE_FILE", store_file):
            errors: list[BaseException] = []

            def worker(k: str, v: str):
                try:
                    gw_secrets.save_secrets({k: v})
                except BaseException as exc:
                    errors.append(exc)

            pairs = [
                ("OKX_LIVE_API_KEY", "ak-1"),
                ("OKX_LIVE_SECRET_KEY", "sk-1"),
                ("OKX_LIVE_PASSPHRASE", "pp-1"),
                ("LLM_API_KEY", "llm-1"),
            ]
            threads = [threading.Thread(target=worker, args=p) for p in pairs]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            loaded = gw_secrets.load_secrets()
            for k, v in pairs:
                self.assertEqual(loaded.get(k), v)

    def test_gateway_store_runs_legacy_migration_only_once(self):
        tmp = Path(tempfile.mkdtemp(prefix="astra-gw-once-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        db = tmp / "gateway.db"
        store = GatewayStore(db)
        with store.connect() as conn:
            conn.execute(
                "INSERT INTO events(event_id, event_type, title, message, payload_json, priority, created_at) "
                "VALUES ('ev-1', 'test.evt', 't', 'm', '{}', 10, '2026-09-14 10:00:00Z')"
            )
        with mock.patch.object(GatewayStore, "_migrate_legacy_timestamps", wraps=GatewayStore._migrate_legacy_timestamps) as mig:
            GatewayStore(db)
            GatewayStore(db)
            GatewayStore(db)
        self.assertEqual(mig.call_count, 1)

    def test_quantize_size_uses_decimal_round_down_without_overshoot(self):
        # 0.299999999999 / 0.1 must NOT round up to 0.3
        self.assertEqual(sizing.quantize_size(0.299999999999, 0.1), 0.2)
        self.assertEqual(sizing.quantize_size(0.3, 0.1), 0.3)

    def test_admin_auth_timing_runs_hash_on_disabled_and_locked_accounts(self):
        tmp = Path(tempfile.mkdtemp(prefix="astra-auth-timing-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        store = AA.AdminAuthStore(tmp / "admin.db")
        user = store.create_user("alice", "GoodPass123456", "admin")
        store.set_enabled(user["id"], False, actor_id=0)

        def fast_hash(password, salt=None, iterations=100):
            s = salt if salt is not None else b"a" * 16
            return "deadbeef", s.hex(), 100

        with mock.patch.object(AA, "_hash_password", side_effect=fast_hash) as hasher:
            with self.assertRaises(PermissionError):
                store.login("alice", "GoodPass123456")
        self.assertEqual(hasher.call_count, 1)

    def test_candles_cache_is_bounded(self):
        self.assertLessEqual(dash_router._CANDLES_CACHE_MAX, 512)

    def test_llm_config_encrypts_api_keys_at_rest_and_hydrates_on_load(self):
        import json
        from astra_backend.llm import store as llm_store

        tmp = Path(tempfile.mkdtemp(prefix="astra-llm-enc-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg_file = tmp / "llm_models.json"
        doc = {
            "version": "3.2",
            "defaults_seeded": True,
            "active_model_id": "m1",
            "active_provider_id": "p1",
            "providers": [
                {"id": "p1", "name": "P1", "base_url": "https://api.openai.com/v1", "api_key": "sk-TOP-SECRET-999", "models": [{"id": "m1", "name": "M1"}]}
            ],
            "models": [{"id": "m1", "provider_id": "p1", "api_key": "sk-TOP-SECRET-999"}],
        }
        llm_store.save_llm_config_encrypted(cfg_file, doc)
        raw_text = cfg_file.read_text(encoding="utf-8")
        self.assertNotIn("sk-TOP-SECRET-999", raw_text)
        raw_json = json.loads(raw_text)
        self.assertEqual(raw_json["providers"][0]["credential_ref"], "secret:LLM_PROVIDER_KEY_p1")
        self.assertTrue((tmp / "astra_secrets.enc").exists())
        loaded = llm_store.init_llm_config(cfg_file)
        prov = next(p for p in loaded["providers"] if p["id"] == "p1")
        self.assertEqual(prov["api_key"], "sk-TOP-SECRET-999")

    def test_circuit_breaker_daily_pnl_uses_decimal_precision(self):
        from astra_backend.execution import circuit_breaker as cb

        ledger = [
            {"status": "closed", "close_time": "2026-12-14T10:00:00Z", "environment": "demo", "pnl": 0.1},
            {"status": "closed", "close_time": "2026-12-14T11:00:00Z", "environment": "demo", "pnl": 0.2},
        ]
        self.assertEqual(cb.ledger_daily_closed_pnl(ledger, "demo", "2026-12-14"), 0.3)

    def test_agent_session_access_blocks_cross_admin_idor(self):
        from astra_backend.routers import agent as agent_router

        session = {"id": "sess_1", "actor": "alice"}
        # Owner passes
        agent_router._assert_session_access(session, {"username": "alice", "role": "admin"})
        # Superadmin passes
        agent_router._assert_session_access(session, {"username": "root", "role": "superadmin"})
        # Other regular admin blocked (403)
        with self.assertRaises(HTTPException) as ctx:
            agent_router._assert_session_access(session, {"username": "bob", "role": "admin"})
        self.assertEqual(ctx.exception.status_code, 403)

    def test_env_loader_parses_quotes_and_rejects_directory(self):
        from astra_backend.env_loader import parse_dotenv_file

        tmp = Path(tempfile.mkdtemp(prefix="astra-env-loader-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        with self.assertRaises(IsADirectoryError):
            parse_dotenv_file(tmp)
        env_path = tmp / ".env"
        env_path.write_text('# comment\nA="hello"\nB=\nC=world\n', encoding="utf-8")
        self.assertEqual(parse_dotenv_file(env_path, include_empty=False), {"A": "hello", "C": "world"})
        self.assertEqual(parse_dotenv_file(env_path, include_empty=True), {"A": "hello", "B": "", "C": "world"})


if __name__ == "__main__":
    unittest.main()
