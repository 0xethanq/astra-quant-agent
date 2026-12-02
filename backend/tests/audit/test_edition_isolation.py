"""Audit gate for single-venue edition isolation (OKX baseline & Gate edition)."""
from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException

from astra_backend.editions import get_edition
from astra_backend.exchanges.registry import registered_venues
from astra_backend.routers import dashboard as dash_router
from astra_backend.routers import system as sys_router
from astra_backend.version import APP_REPO, APP_SITE


class EditionIsolationTests(unittest.TestCase):
    def _call_admin_about(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "gateway.db"
            with mock.patch.object(sys_router, "require_admin_header"), \
                 mock.patch.object(sys_router, "refresh_settings"), \
                 mock.patch.object(sys_router, "read_pid", return_value=None), \
                 mock.patch.object(sys_router, "process_running", return_value=False), \
                 mock.patch.object(sys_router, "GATEWAY_DB_PATH", db_path), \
                 mock.patch.object(sys_router, "app_attr", side_effect=lambda name, default=None: default):
                return sys_router.admin_about(x_astra_admin_token="test", x_astra_session=None)

    def test_okx_default_edition_invariants(self):
        with mock.patch.dict(os.environ, {"ASTRA_EDITION": "okx", "ASTRA_STRICT_PROMO_MODE": "0"}):
            ed = get_edition()
            self.assertEqual(ed.venue, "okx")
            self.assertEqual(registered_venues(), ["okx"])
            payload = sys_router.system_edition()
            self.assertEqual(payload["venue"], "okx")
            self.assertEqual(payload["site_url"], APP_SITE)
            self.assertEqual(payload["repo_url"], APP_REPO)
            self.assertFalse(payload["strict_promo_mode"])
            self.assertEqual(payload["rebates_url"], "https://tradeskill.si/rebates.html?venue=okx")
            self.assertEqual(len(payload["sibling_editions"]), 3)
            self.assertTrue(any(s["venue"] == "okx" and s["current"] for s in payload["sibling_editions"]))

            with mock.patch.object(sys_router, "refresh_settings"):
                refs = sys_router.referral_channels()
            self.assertTrue(any(c.get("key") == "okx" for c in refs.get("channels", [])))
            self.assertTrue(len(refs.get("partner_channels", [])) >= 1)

            about = self._call_admin_about()
            self.assertEqual(about["repository"]["url"], APP_REPO)
            self.assertEqual(about["product"]["edition"], "okx")

    def test_gate_edition_zero_okx_leakage_across_api_and_seo(self):
        env_vars = {
            "ASTRA_EDITION": "gate",
            "ASTRA_STRICT_PROMO_MODE": "0",
            "ASTRA_SITE_URL": "",
            "ASTRA_REPO_URL": "",
        }
        with mock.patch.dict(os.environ, env_vars):
            ed = get_edition()
            self.assertEqual(ed.venue, "gate")
            self.assertEqual(registered_venues(), ["gate"])

            payload = sys_router.system_edition()
            self.assertEqual(payload["venue"], "gate")
            self.assertEqual(payload["btc_symbol"], "BTC_USDT")
            self.assertEqual(payload["symbol_suffix"], "_USDT")
            self.assertEqual(payload["site_url"], "https://gate.astraquant.top")
            self.assertEqual(payload["sibling_editions"], [])
            self.assertEqual(payload["rebates_url"], "https://tradeskill.si/rebates.html?venue=gate")
            self.assertNotIn("okx.com", payload["site_url"])
            self.assertNotIn("okx", payload["repo_url"].lower())
            with mock.patch.dict(os.environ, {"ASTRA_SHOWCASE_SIBLINGS": "1"}):
                showcase = sys_router.system_edition()
                self.assertEqual(len(showcase["sibling_editions"]), 3)

            with mock.patch.object(sys_router, "refresh_settings"):
                refs = sys_router.referral_channels()
            channels = refs.get("channels", [])
            self.assertEqual(len(channels), 1)
            self.assertEqual(channels[0]["key"], "gate")
            self.assertEqual(channels[0]["code"], "MCHDBKYF")
            self.assertEqual(refs.get("partner_channels", []), [])

            about = self._call_admin_about()
            self.assertNotIn("okx", about["repository"]["url"].lower())
            self.assertEqual(about["product"]["edition"], "gate")
            self.assertIn("gate", about["channels"])
            self.assertNotIn("okx", about["channels"])

            robots = asyncio.run(dash_router.robots_txt()).body.decode("utf-8")
            self.assertIn("https://gate.astraquant.top/sitemap.xml", robots)
            self.assertNotIn("https://astraquant.top/", robots)

            sitemap = asyncio.run(dash_router.sitemap_xml()).body.decode("utf-8")
            self.assertIn("https://gate.astraquant.top/", sitemap)
            self.assertNotIn("https://astraquant.top/", sitemap)

            llms = asyncio.run(dash_router.llms_txt()).body.decode("utf-8")
            self.assertIn("https://gate.astraquant.top/", llms)
            self.assertNotIn("okx", llms.lower())

    def test_binance_edition_zero_cross_venue_leakage_across_api_and_seo(self):
        env_vars = {
            "ASTRA_EDITION": "binance",
            "ASTRA_STRICT_PROMO_MODE": "0",
            "ASTRA_SITE_URL": "",
            "ASTRA_REPO_URL": "",
        }
        with mock.patch.dict(os.environ, env_vars):
            ed = get_edition()
            self.assertEqual(ed.venue, "binance")
            self.assertEqual(registered_venues(), ["binance"])

            payload = sys_router.system_edition()
            self.assertEqual(payload["venue"], "binance")
            self.assertEqual(payload["btc_symbol"], "BTCUSDT")
            self.assertEqual(payload["symbol_suffix"], "USDT")
            self.assertEqual(payload["site_url"], "https://bn.astraquant.top")
            self.assertEqual(payload["sibling_editions"], [])
            self.assertEqual(payload["rebates_url"], "https://tradeskill.si/rebates.html?venue=binance")
            self.assertNotIn("okx.com", payload["site_url"])
            self.assertNotIn("okx", payload["repo_url"].lower())
            self.assertNotIn("gate", payload["repo_url"].lower())
            with mock.patch.dict(os.environ, {"ASTRA_SHOWCASE_SIBLINGS": "1"}):
                showcase = sys_router.system_edition()
                self.assertEqual(len(showcase["sibling_editions"]), 3)

            with mock.patch.object(sys_router, "refresh_settings"):
                refs = sys_router.referral_channels()
            channels = refs.get("channels", [])
            self.assertEqual(len(channels), 1)
            self.assertEqual(channels[0]["key"], "binance")
            self.assertEqual(channels[0]["code"], "1142479220")
            self.assertEqual(refs.get("partner_channels", []), [])

            about = self._call_admin_about()
            self.assertNotIn("okx", about["repository"]["url"].lower())
            self.assertNotIn("gate", about["repository"]["url"].lower())
            self.assertEqual(about["product"]["edition"], "binance")
            self.assertIn("binance", about["channels"])
            self.assertNotIn("okx", about["channels"])
            self.assertNotIn("gate", about["channels"])

            robots = asyncio.run(dash_router.robots_txt()).body.decode("utf-8")
            self.assertIn("https://bn.astraquant.top/sitemap.xml", robots)
            self.assertNotIn("https://astraquant.top/", robots)
            self.assertNotIn("https://gate.astraquant.top/", robots)

            sitemap = asyncio.run(dash_router.sitemap_xml()).body.decode("utf-8")
            self.assertIn("https://bn.astraquant.top/", sitemap)
            self.assertNotIn("https://astraquant.top/", sitemap)
            self.assertNotIn("https://gate.astraquant.top/", sitemap)

            llms = asyncio.run(dash_router.llms_txt()).body.decode("utf-8")
            self.assertIn("https://bn.astraquant.top/", llms)
            self.assertNotIn("okx", llms.lower())
            self.assertNotIn("gate", llms.lower())

            self.assertTrue(ed.is_valid_symbol("BTCUSDT"))
            self.assertFalse(ed.is_valid_symbol("BTC-USDT"))
            self.assertFalse(ed.is_valid_symbol("BTC_USDT"))
            for bad_sym in ("BTC-USDT", "BTC_USDT", "USDT", "BTC-USDT-SWAP"):
                with self.assertRaises(HTTPException) as ctx:
                    dash_router.market_candles(bad_sym)
                self.assertEqual(ctx.exception.status_code, 400)

    def test_strict_promo_mode_strips_referrals_and_tradeskill(self):
        for edition in ("gate", "binance"):
            with mock.patch.dict(os.environ, {"ASTRA_EDITION": edition, "ASTRA_STRICT_PROMO_MODE": "1", "ASTRA_SHOWCASE_SIBLINGS": "1"}):
                payload = sys_router.system_edition()
                self.assertTrue(payload["strict_promo_mode"])
                self.assertEqual(payload["sibling_editions"], [])
                self.assertEqual(payload["rebates_url"], "")
                with mock.patch.object(sys_router, "refresh_settings"):
                    refs = sys_router.referral_channels()
                self.assertEqual(refs.get("channels", []), [])
                self.assertEqual(refs.get("partner_channels", []), [])
                about = self._call_admin_about()
                self.assertEqual(about["channels"], {})

    def test_dashboard_cache_not_ready_and_payload_labels_match_edition(self):
        import datetime as _dt
        from astra_backend import dashboard_cache as dc
        from astra_backend.dashboard_payload.market import _load_multi_venue_portfolio
        from astra_backend.dashboard_payload.order_view import collect_pending_order_rows
        from astra_backend.dashboard_payload.position_view import collect_position_rows
        from astra_backend.portfolio_aggregator import aggregate_venue_accounts
        from scripts import okx_rest

        cases = (
            ("gate", "Gate", "BTC_USDT", "demo"),
            ("binance", "Binance", "BTCUSDT", "testnet"),
        )
        tz_bj = _dt.timezone(_dt.timedelta(hours=8))
        for venue, label, symbol, env_mode in cases:
            with mock.patch.dict(os.environ, {"ASTRA_EDITION": venue, "ASTRA_TRADING_ENV": env_mode}):
                msg = dc._not_ready_text()
                self.assertIn(label, msg)
                self.assertNotIn("OKX", msg)

                def _boom():
                    raise okx_rest.OKXNotConfigured("missing")

                ok, data, err = dc._fetch_json(_boom)
                self.assertFalse(ok)
                self.assertIsNone(data)
                self.assertEqual(err, msg)
                self.assertNotIn("OKX", err)

                with mock.patch.object(dc, "CACHE_DATA", None), \
                     mock.patch.object(dc, "LAST_CACHE_TIME", 0), \
                     mock.patch.object(dc, "_is_meaningful_dashboard_snapshot", return_value=False), \
                     mock.patch.object(dc.okx_rest, "balances", side_effect=okx_rest.OKXNotConfigured("no key")), \
                     mock.patch.object(dc.okx_rest, "positions", side_effect=okx_rest.OKXNotConfigured("no key")), \
                     mock.patch.object(dc.okx_rest, "pending_orders", side_effect=okx_rest.OKXNotConfigured("no key")):
                    dc.update_cache_cycle()
                    health = dc.CACHE_DATA["data_health"]
                    self.assertEqual(health["status"], "NOT_READY")
                    self.assertEqual(health["message"], msg)
                    self.assertTrue(all(label in e and "OKX" not in e for e in health["errors"]))

                pos_rows = []
                collect_position_rows(
                    [{"instId": symbol, "pos": "1", "avgPx": "100", "markPx": "105", "upl": "5"}],
                    pos_rows,
                    {},
                    load_instruments=lambda: [{"instId": symbol, "ctVal": 1.0}],
                )
                self.assertEqual(pos_rows[0]["venue"], venue)
                self.assertEqual(pos_rows[0]["exchange"], venue)
                self.assertEqual(pos_rows[0]["name"], "BTC")

                ord_rows = []
                collect_pending_order_rows(
                    [{"instId": symbol, "ordId": "1", "side": "buy", "posSide": "long", "px": "100", "sz": "1"}],
                    ord_rows,
                    tz_beijing=tz_bj,
                    datetime=_dt,
                )
                self.assertEqual(ord_rows[0]["venue"], venue)
                self.assertEqual(ord_rows[0]["exchange"], venue)
                self.assertEqual(ord_rows[0]["name"], "BTC")

                agg = aggregate_venue_accounts(
                    {venue: {"status": "ready", "equity": 100.0, "available": 80.0}},
                    env_mode,
                )
                self.assertEqual(agg["reporting_venues"], [venue])
                self.assertIn(venue, agg["asset_distribution"])
                self.assertNotIn("okx", agg["asset_distribution"])

                with mock.patch("scripts.okx_runtime.current_environment", return_value=mock.Mock(mode=env_mode)):
                    mv = _load_multi_venue_portfolio(100.0, 80.0, [], [])
                self.assertEqual(mv["reporting_venues"], [venue])
                self.assertIn(venue, mv["asset_distribution"])


if __name__ == "__main__":
    unittest.main()
