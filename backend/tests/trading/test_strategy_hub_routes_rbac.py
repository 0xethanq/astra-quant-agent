"""HTTP API & RBAC enforcement tests for `/api/v1/admin/strategy-hub/*`."""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from fastapi import HTTPException
from fastapi.testclient import TestClient

from astra_backend.app import app
from astra_backend.editions import edition_public_payload
from astra_backend.strategy_hub import PACKAGE_FORMAT


class StrategyHubRoutesRbacTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._env_patch = mock.patch.dict(os.environ, {"ASTRA_DATA_DIR": self._tmp.name, "ASTRA_EDITION": "okx"})
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        self.client = TestClient(app)

    def _valid_factor_package(self) -> dict:
        return {
            "format": PACKAGE_FORMAT,
            "spec_version": "1.0",
            "kind": "factor",
            "package_id": "community/ema-bull-cross",
            "version": "1.0.0",
            "metadata": {"name": "EMA Bull Cross", "summary": "EMA21 above EMA55"},
            "compatibility": {"min_client_version": "1.0.0", "venues": ["okx", "gate", "binance"]},
            "payload": {
                "name": "EMA Bull Cross",
                "direction": "long",
                "conditions": [{"feature": "ema21_4h", "op": ">", "value": "ema55_4h"}],
                "description": "4H bull alignment",
            },
        }

    def test_unauthenticated_requests_rejected(self):
        for method, path, body in (
            ("GET", "/api/v1/admin/strategy-hub/capabilities", None),
            ("GET", "/api/v1/admin/strategy-hub/factors", None),
            ("POST", "/api/v1/admin/strategy-hub/inspect", {"package": self._valid_factor_package()}),
            ("POST", "/api/v1/admin/strategy-hub/import", {"package": self._valid_factor_package()}),
            ("POST", "/api/v1/admin/strategy-hub/export", {"kind": "council"}),
            ("POST", "/api/v1/admin/strategy-hub/factors", {"kind": "factor", "payload": {}}),
            ("DELETE", "/api/v1/admin/strategy-hub/factors/fac-123", None),
        ):
            res = self.client.request(method, path, json=body)
            self.assertIn(res.status_code, (401, 403), f"{method} {path} unexpectedly returned {res.status_code}")

    def test_non_superadmin_cannot_import_or_mutate_factors(self):
        forbidden = HTTPException(status_code=403, detail="Superadmin required")
        with mock.patch("astra_backend.routers.strategy_hub.require_admin_header", return_value={"username": "viewer"}), \
             mock.patch("astra_backend.routers.strategy_hub.require_superadmin", side_effect=forbidden):
            # Read/inspect allowed for admin
            cap_res = self.client.get("/api/v1/admin/strategy-hub/capabilities")
            self.assertEqual(cap_res.status_code, 200)
            ins_res = self.client.post("/api/v1/admin/strategy-hub/inspect", json={"package": self._valid_factor_package()})
            self.assertEqual(ins_res.status_code, 200)
            self.assertTrue(ins_res.json()["ok"])

            # Mutating endpoints blocked for non-superadmin
            imp_res = self.client.post("/api/v1/admin/strategy-hub/import", json={"package": self._valid_factor_package()})
            self.assertEqual(imp_res.status_code, 403)
            fac_res = self.client.post(
                "/api/v1/admin/strategy-hub/factors",
                json={"kind": "factor", "payload": self._valid_factor_package()["payload"]},
            )
            self.assertEqual(fac_res.status_code, 403)
            del_res = self.client.delete("/api/v1/admin/strategy-hub/factors/fac-123")
            self.assertEqual(del_res.status_code, 403)

    def test_superadmin_http_roundtrip_and_strict_extra_forbid(self):
        with mock.patch("astra_backend.routers.strategy_hub.require_admin_header", return_value={"username": "root"}), \
             mock.patch("astra_backend.routers.strategy_hub.require_superadmin", return_value={"username": "root", "role": "superadmin"}), \
             mock.patch("astra_backend.routers.strategy_hub.audit_record") as audit_mock:
            # Extra unknown field rejected (ConfigDict extra="forbid")
            bad = self.client.post(
                "/api/v1/admin/strategy-hub/inspect",
                json={"package": self._valid_factor_package(), "unexpected": True},
            )
            self.assertEqual(bad.status_code, 422)

            # Import factor package via HTTP
            imp = self.client.post(
                "/api/v1/admin/strategy-hub/import",
                json={"package": self._valid_factor_package(), "origin": "file"},
            )
            self.assertEqual(imp.status_code, 201)
            item_id = imp.json()["imported_id"]
            self.assertTrue(item_id.startswith("fac-"))
            self.assertTrue(audit_mock.called)

            # Export imported factor back out
            exp = self.client.post(
                "/api/v1/admin/strategy-hub/export",
                json={"kind": "factor", "target_id": item_id},
            )
            self.assertEqual(exp.status_code, 200)
            self.assertTrue(exp.json()["filename"].endswith(".astra"))
            self.assertEqual(exp.json()["package"]["kind"], "factor")

            # List and delete factor
            lst = self.client.get("/api/v1/admin/strategy-hub/factors")
            self.assertEqual(lst.status_code, 200)
            self.assertEqual(len(lst.json()["items"]), 1)

            dl = self.client.delete(f"/api/v1/admin/strategy-hub/factors/{item_id}")
            self.assertEqual(dl.status_code, 200)
            self.assertTrue(dl.json()["deleted"])

    def test_edition_public_payload_respects_strict_promo_mode_for_community_urls(self):
        normal = edition_public_payload({"ASTRA_EDITION": "gate", "ASTRA_STRICT_PROMO_MODE": "0"})
        self.assertEqual(normal["community_url"], "https://community.astraquant.top")
        self.assertEqual(normal["forum_url"], "https://forum.astraquant.top")

        strict = edition_public_payload({"ASTRA_EDITION": "gate", "ASTRA_STRICT_PROMO_MODE": "1"})
        self.assertEqual(strict["community_url"], "")
        self.assertEqual(strict["forum_url"], "")


if __name__ == "__main__":
    unittest.main()
