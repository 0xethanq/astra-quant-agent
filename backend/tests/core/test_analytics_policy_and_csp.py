"""Tests for official-only Cloudflare Web Analytics gating and CSP narrowing."""
from __future__ import annotations

import unittest

from astra_backend.editions import (
    _DEFAULT_CSP,
    _OFFICIAL_PUBLIC_CF_CSP,
    build_csp_header,
    edition_public_payload,
    is_official_analytics_host,
    is_official_build,
    is_public_analytics_path,
    official_cf_analytics_configured,
    valid_cf_analytics_token,
)

EXPECTED_EDITION_TOKENS = {
    "okx": "ef19e637e6674411b2740003c283e705",
    "gate": "6614a49825be471cab451a237e535973",
    "binance": "3ace19b06cdc4b2888a1355865c15eef",
}


class AnalyticsPolicyAndCspTests(unittest.TestCase):
    def test_official_build_flag_requires_explicit_truthy_value(self) -> None:
        self.assertFalse(is_official_build({}))
        self.assertFalse(is_official_build({"ASTRA_OFFICIAL_BUILD": "0"}))
        self.assertFalse(is_official_build({"ASTRA_OFFICIAL_BUILD": "false"}))
        self.assertTrue(is_official_build({"ASTRA_OFFICIAL_BUILD": "1"}))
        self.assertTrue(is_official_build({"ASTRA_OFFICIAL_BUILD": "true"}))

    def test_cf_token_validation(self) -> None:
        self.assertEqual(valid_cf_analytics_token(""), "")
        self.assertEqual(valid_cf_analytics_token("G-WBVDPCBK5K"), "")
        self.assertEqual(valid_cf_analytics_token("short"), "")
        self.assertEqual(valid_cf_analytics_token("0123456789ABCDEF0123456789ABCDEF"), "0123456789abcdef0123456789abcdef")

    def test_official_host_and_public_path_whitelists(self) -> None:
        for host in ("astraquant.top", "okx.astraquant.top", "gate.astraquant.top", "bn.astraquant.top", "okx.astraquant.top:443"):
            self.assertTrue(is_official_analytics_host(host), host)
        for host in ("", "localhost", "127.0.0.1:8080", "evil.astraquant.top", "astraquant.top.evil.com", "okx.astraquant.top:8443"):
            self.assertFalse(is_official_analytics_host(host), host)

        for path in ("/", "/decisions", "/news", "/review", "/ledger", "/docs", "/trading", "/factors", "/lab", "/history", "/doc"):
            self.assertTrue(is_public_analytics_path(path), path)
        for path in ("/admin", "/admin/agent", "/admin/login", "/login", "/api/v1/health", "/unknown"):
            self.assertFalse(is_public_analytics_path(path), path)

    def test_self_hosted_and_invalid_configs_disable_analytics_and_use_strict_csp(self) -> None:
        self.assertEqual(official_cf_analytics_configured({}), (False, ""))
        self.assertEqual(
            official_cf_analytics_configured({"ASTRA_OFFICIAL_BUILD": "0"}),
            (False, ""),
        )
        # Fail-closed: missing explicit ASTRA_SITE_URL must disable analytics even with ASTRA_OFFICIAL_BUILD=1
        self.assertEqual(
            official_cf_analytics_configured({"ASTRA_OFFICIAL_BUILD": "1"}),
            (False, ""),
        )
        self.assertEqual(
            official_cf_analytics_configured(
                {
                    "ASTRA_OFFICIAL_BUILD": "1",
                    "ASTRA_SITE_URL": "http://okx.astraquant.top",
                }
            ),
            (False, ""),
        )
        self.assertEqual(
            official_cf_analytics_configured(
                {
                    "ASTRA_OFFICIAL_BUILD": "1",
                    "ASTRA_SITE_URL": "https://okx.astraquant.top",
                    "CF_WEB_ANALYTICS_TOKEN": "INVALID",
                }
            ),
            (False, ""),
        )
        self.assertEqual(
            official_cf_analytics_configured(
                {
                    "ASTRA_OFFICIAL_BUILD": "1",
                    "ASTRA_SITE_URL": "https://selfhosted.example.com",
                }
            ),
            (False, ""),
        )

        payload = edition_public_payload({})
        self.assertFalse(payload["official_analytics_enabled"])
        self.assertEqual(payload["cf_analytics_token"], "")
        self.assertNotIn("ga4_measurement_id", payload)

        csp = build_csp_header("/", "okx.astraquant.top", values={})
        self.assertEqual(csp, _DEFAULT_CSP)
        self.assertNotIn("cloudflareinsights.com", csp)
        self.assertNotIn("googletagmanager.com", csp)
        self.assertNotIn("google-analytics.com", csp)

    def test_official_public_pages_get_cf_csp_and_edition_tokens_while_sensitive_routes_stay_strict(self) -> None:
        for edition, host in (
            ("okx", "okx.astraquant.top"),
            ("gate", "gate.astraquant.top"),
            ("binance", "bn.astraquant.top"),
        ):
            expected_token = EXPECTED_EDITION_TOKENS[edition]
            env = {
                "ASTRA_EDITION": edition,
                "ASTRA_OFFICIAL_BUILD": "1",
                "ASTRA_SITE_URL": f"https://{host}",
            }
            self.assertEqual(official_cf_analytics_configured(env), (True, expected_token))
            payload = edition_public_payload(env)
            self.assertTrue(payload["official_analytics_enabled"])
            self.assertEqual(payload["cf_analytics_token"], expected_token)

            csp_root = build_csp_header("/", host, values=env)
            csp_docs = build_csp_header("/docs", host, values=env)
            self.assertEqual(csp_root, _OFFICIAL_PUBLIC_CF_CSP)
            self.assertEqual(csp_docs, _OFFICIAL_PUBLIC_CF_CSP)
            self.assertIn("https://static.cloudflareinsights.com", csp_root)
            self.assertIn("https://cloudflareinsights.com", csp_root)
            self.assertNotIn("googletagmanager.com", csp_root)
            self.assertNotIn("google-analytics.com", csp_root)

            # Sensitive & non-official routes must stay strictly self-only
            for sensitive in ("/admin", "/admin/login", "/login", "/api/v1/system/edition"):
                self.assertEqual(build_csp_header(sensitive, host, values=env), _DEFAULT_CSP)
            self.assertEqual(build_csp_header("/", "127.0.0.1:8080", values=env), _DEFAULT_CSP)
            self.assertEqual(build_csp_header("/", "evil.astraquant.top", values=env), _DEFAULT_CSP)


if __name__ == "__main__":
    unittest.main()
