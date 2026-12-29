"""SSRF protection, offline fail-soft degradation, and RBAC tests for M4 Strategy Hub remote client."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

from fastapi import HTTPException
from fastapi.testclient import TestClient
import httpx

from astra_backend.app import app
from astra_backend.strategy_hub import (
    PACKAGE_FORMAT,
    compute_canonical_sha256,
    fetch_remote_catalog,
    fetch_remote_package_json,
    remote_hub_enabled,
    validate_remote_url,
)
from astra_backend.strategy_hub import remote_client as rc


def _valid_remote_factor() -> dict:
    pkg = {
        "format": PACKAGE_FORMAT,
        "spec_version": "1.0",
        "kind": "factor",
        "package_id": "astra-official/remote-ema-bull",
        "version": "1.0.0",
        "metadata": {"name": "Remote EMA Bull", "summary": "Fetched remotely"},
        "compatibility": {"min_client_version": "1.0.0", "venues": ["okx", "gate", "binance"]},
        "payload": {
            "name": "Remote EMA Bull",
            "direction": "long",
            "conditions": [{"feature": "ema21_4h", "op": ">", "value": "ema55_4h"}],
            "description": "4H bull alignment",
        },
    }
    pkg["integrity"] = {"canonical_sha256": compute_canonical_sha256(pkg)}
    return pkg


class StrategyHubRemoteClientTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        rc._CATALOG_CACHE.clear()
        self._env = mock.patch.dict(
            os.environ,
            {
                "ASTRA_DATA_DIR": self._tmp.name,
                "ASTRA_EDITION": "okx",
                "ASTRA_STRICT_PROMO_MODE": "0",
                "ASTRA_STRATEGY_HUB_REMOTE_ENABLED": "1",
            },
        )
        self._env.start()
        self.addCleanup(self._env.stop)
        self.client = TestClient(app)

    def test_disabled_by_default_and_under_strict_promo_mode(self):
        with mock.patch.dict(os.environ, {"ASTRA_STRATEGY_HUB_REMOTE_ENABLED": "0"}):
            self.assertFalse(remote_hub_enabled())
            cat = fetch_remote_catalog()
            self.assertFalse(cat["enabled"])
            self.assertEqual(cat["items"], [])
        with mock.patch.dict(os.environ, {"ASTRA_STRATEGY_HUB_REMOTE_ENABLED": "1", "ASTRA_STRICT_PROMO_MODE": "1"}):
            self.assertFalse(remote_hub_enabled())

    def test_ssrf_url_validation_rejects_http_untrusted_and_private_ips(self):
        for bad_url in (
            "http://community.astraquant.top/api/v1/packages/a/download",
            "https://evil.example.com/pkg.astra",
            "https://community.astraquant.top:8443/pkg.astra",
            "https://user:pass@community.astraquant.top/pkg.astra",
            "https://raw.githubusercontent.com/attacker/repo/main/x.astra",
        ):
            with self.assertRaises(ValueError, msg=f"Should reject {bad_url}"):
                validate_remote_url(bad_url, resolve_dns=False)

        # Private / loopback / metadata IPs blocked after DNS resolution
        for private_ip in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "192.168.1.5", "::1"):
            fake_addr = [(2, 1, 6, "", (private_ip, 443))]
            with mock.patch("astra_backend.strategy_hub.remote_client.socket.getaddrinfo", return_value=fake_addr):
                with self.assertRaises(ValueError, msg=f"Should block private IP {private_ip}"):
                    validate_remote_url("https://community.astraquant.top/api/v1/packages/x/download", resolve_dns=True)

        # Public IP on allowlisted host succeeds
        pub_addr = [(2, 1, 6, "", ("104.21.10.20", 443))]
        with mock.patch("astra_backend.strategy_hub.remote_client.socket.getaddrinfo", return_value=pub_addr):
            ok_url = validate_remote_url(
                "https://raw.githubusercontent.com/0xethanq/astra-quant-strategies/main/official/factors/ema.astra",
                resolve_dns=True,
            )
            self.assertTrue(ok_url.startswith("https://"))

    def test_suite_filters_reach_hub_and_isolate_cached_results(self):
        path = "/api/v1/admin/strategy-hub/catalog"
        filters = {"kind": "strategy", "style": "trend", "timeframe": "4h", "risk_tier": "balanced", "offset": 24}
        with (
            mock.patch("astra_backend.routers.strategy_hub.require_admin_header", return_value={"username": "viewer"}),
            mock.patch.object(rc, "validate_remote_url"),
            mock.patch.object(rc, "_http_get_bounded", return_value=b'{"items": []}') as fetch,
        ):
            for flag in ("false", "true", "true"):
                res = self.client.get(path, params={**filters, "requires_llm": flag})
                self.assertEqual(res.status_code, 200)
                params = fetch.call_args.kwargs["params"]
                self.assertEqual(params["requires_llm"], flag)
                self.assertEqual({k: params[k] for k in filters}, filters)
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(self.client.get(path, params={"timeframe": "unknown"}).status_code, 422)

    def test_catalog_degrades_offline_cleanly_on_network_failure(self):
        pub_addr = [(2, 1, 6, "", ("104.21.10.20", 443))]
        with mock.patch("astra_backend.strategy_hub.remote_client.socket.getaddrinfo", return_value=pub_addr), \
             mock.patch("astra_backend.strategy_hub.remote_client._http_get_bounded", side_effect=httpx.ConnectTimeout("timeout")):
            cat = fetch_remote_catalog()
            self.assertTrue(cat["enabled"])
            self.assertTrue(cat["offline"])
            self.assertEqual(cat["items"], [])

    def test_remote_inspect_and_import_url_rbac_and_roundtrip(self):
        pkg_bytes = json.dumps(_valid_remote_factor()).encode("utf-8")
        pub_addr = [(2, 1, 6, "", ("104.21.10.20", 443))]
        url = "https://community.astraquant.top/api/v1/packages/astra-official/remote-ema-bull/download"

        # Non-superadmin blocked on import-url
        forbidden = HTTPException(status_code=403, detail="Superadmin required")
        with mock.patch("astra_backend.routers.strategy_hub.require_admin_header", return_value={"username": "viewer"}), \
             mock.patch("astra_backend.routers.strategy_hub.require_superadmin", side_effect=forbidden):
            res = self.client.post("/api/v1/admin/strategy-hub/import-url", json={"url": url})
            self.assertEqual(res.status_code, 403)

        # Superadmin inspect-url + import-url succeeds
        with mock.patch("astra_backend.routers.strategy_hub.require_admin_header", return_value={"username": "root"}), \
             mock.patch("astra_backend.routers.strategy_hub.require_superadmin", return_value={"username": "root", "role": "superadmin"}), \
             mock.patch("astra_backend.routers.strategy_hub.audit_record") as audit_mock, \
             mock.patch("astra_backend.strategy_hub.remote_client.socket.getaddrinfo", return_value=pub_addr), \
             mock.patch("astra_backend.strategy_hub.remote_client._http_get_bounded", return_value=pkg_bytes):
            ins = self.client.post("/api/v1/admin/strategy-hub/inspect-url", json={"url": url})
            self.assertEqual(ins.status_code, 200)
            self.assertTrue(ins.json()["inspection"]["ok"])

            imp = self.client.post("/api/v1/admin/strategy-hub/import-url", json={"url": url})
            self.assertEqual(imp.status_code, 201)
            self.assertTrue(imp.json()["ok"])
            self.assertEqual(imp.json()["source_meta"]["origin"], "community")
            self.assertTrue(audit_mock.called)

    def test_fetch_remote_package_rejects_when_disabled(self):
        with mock.patch.dict(os.environ, {"ASTRA_STRATEGY_HUB_REMOTE_ENABLED": "0"}):
            with self.assertRaises(ValueError):
                fetch_remote_package_json("https://community.astraquant.top/api/v1/packages/a/download")


if __name__ == "__main__":
    unittest.main()
