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
            self.assertEqual(
                {s["venue"]: s["site_url"] for s in payload["sibling_editions"]},
                {
                    "okx": "https://okx.astraquant.top",
                    "gate": "https://gate.astraquant.top",
                    "binance": "https://bn.astraquant.top",
                },
            )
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
            self.assertNotIn("https://okx.astraquant.top/", robots)

            sitemap = asyncio.run(dash_router.sitemap_xml()).body.decode("utf-8")
            self.assertIn("https://gate.astraquant.top/", sitemap)
            self.assertNotIn("https://astraquant.top/", sitemap)
            self.assertNotIn("https://okx.astraquant.top/", sitemap)

            llms = asyncio.run(dash_router.llms_txt()).body.decode("utf-8")
            self.assertIn("https://gate.astraquant.top/", llms)
            self.assertNotIn("https://okx.astraquant.top/", llms)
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
            self.assertNotIn("https://okx.astraquant.top/", robots)
            self.assertNotIn("https://gate.astraquant.top/", robots)

            sitemap = asyncio.run(dash_router.sitemap_xml()).body.decode("utf-8")
            self.assertIn("https://bn.astraquant.top/", sitemap)
            self.assertNotIn("https://astraquant.top/", sitemap)
            self.assertNotIn("https://okx.astraquant.top/", sitemap)
            self.assertNotIn("https://gate.astraquant.top/", sitemap)

            llms = asyncio.run(dash_router.llms_txt()).body.decode("utf-8")
            self.assertIn("https://bn.astraquant.top/", llms)
            self.assertNotIn("https://okx.astraquant.top/", llms)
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

    def test_prompt_localization_decision_matching_and_venue_guards(self):
        from astra_backend.agent import proposals, tools_write
        from astra_backend.council.consensus import parse_trader_quote_table
        from scripts import ai_brain_trader as abt
        from scripts.brain.cycle_parts import normalize_position_management
        from scripts.brain.decisions import assemble_decision_cache
        from scripts.trader.cycle_snapshot import venue_position_span

        cases = (
            ("okx", "BTC-USDT-SWAP", "ETH-USDT-SWAP", "SOL-USDT-SWAP"),
            ("gate", "BTC_USDT", "ETH_USDT", "SOL_USDT"),
            ("binance", "BTCUSDT", "ETHUSDT", "SOLUSDT"),
        )
        for venue, btc_sym, eth_sym, sol_sym in cases:
            with self.subTest(venue=venue), mock.patch.dict(os.environ, {"ASTRA_EDITION": venue}):
                sys_prompt = abt.get_effective_system_prompt()
                self.assertIn(btc_sym, sys_prompt)
                if venue != "okx":
                    self.assertNotIn("BTC-USDT-SWAP", sys_prompt)
                    self.assertNotIn("ETH-USDT-SWAP", sys_prompt)

                with tempfile.TemporaryDirectory() as tmp:
                    Path(tmp, "asset_multipliers.json").write_text(
                        '{"multipliers": {"BTC": 1.2, "ETH": 0.8}}', encoding="utf-8"
                    )
                    pkgs = [
                        {"instId": btc_sym, "name": "BTC", "price": 100.0, "data_quality": "valid"},
                        {"instId": eth_sym, "name": "ETH", "price": 10.0, "data_quality": "valid"},
                        {"instId": sol_sym, "name": "SOL", "price": 5.0, "data_quality": "valid"},
                    ]
                    cache = assemble_decision_cache(
                        pkgs,
                        {
                            btc_sym: {"action": "WAIT", "confidence": 70, "margin_usdt": 100.0, "summary_reason": "native"},
                            "ETH-USDT-SWAP": {"action": "WAIT", "confidence": 60, "margin_usdt": 100.0, "summary_reason": "alias"},
                        },
                        set(),
                        {},
                        "2026-12-02 20:00:00",
                        "macro",
                        data_dir=tmp,
                        max_leverage=5.0,
                        min_leverage=2.0,
                        safe_float=lambda v, d=0.0: float(v or d),
                        get_system_version_tag=lambda: "v9",
                        validate=lambda p, d, a, s: ("WAIT", "", 0.0),
                    )
                    self.assertEqual(cache[btc_sym]["decision"]["decision_source"], "model")
                    self.assertEqual(cache[btc_sym]["decision"]["margin_usdt"], 100.0)
                    self.assertEqual(cache[eth_sym]["decision"]["decision_source"], "model")
                    self.assertEqual(cache[eth_sym]["decision"]["margin_usdt"], 100.0)
                    self.assertEqual(cache[eth_sym]["decision"]["summary_reason"], "alias")
                    self.assertEqual(cache[sol_sym]["decision"]["decision_source"], "omitted")

                pos_mgmt = normalize_position_management(
                    [
                        {"instId": btc_sym, "action": "HOLD", "confidence": 80, "reason": "ok"},
                        {"instId": "ETH-USDT-SWAP", "action": "UPDATE_SL", "suggested_sl_price": 9.0, "confidence": 85, "reason": "alias"},
                        {"instId": "DOGE-USDT-SWAP", "action": "CLOSE_MARKET", "confidence": 90, "reason": "unknown"},
                    ],
                    {btc_sym, eth_sym},
                    safe_float=lambda v, d=0.0: float(v or d),
                )
                by_id = {row["instId"]: row for row in pos_mgmt}
                self.assertEqual(set(by_id), {btc_sym, eth_sym})
                self.assertEqual(by_id[eth_sym]["action"], "UPDATE_SL")
                self.assertEqual(by_id[eth_sym]["suggested_sl_price"], 9.0)

                span = venue_position_span(okx_count=1, okx_long=1, okx_short=0, max_positions=6)
                self.assertIn(f"｜{venue} 1", span)

                with mock.patch("scripts.instrument_pool.load_instruments", return_value=[{"instId": btc_sym}, {"instId": eth_sym}]):
                    with self.assertRaises(ValueError) as prop_ctx:
                        proposals._apply_single_item(
                            {"domain": "instrument", "action": "remove", "payload": {"inst_id": btc_sym}},
                            "admin",
                        )
                    self.assertIn(btc_sym, str(prop_ctx.exception))
                    with self.assertRaises(ValueError) as tw_ctx:
                        tools_write._propose_instrument_change({"action": "remove", "inst_id": btc_sym, "reason": "test"})
                    self.assertIn("全局黑天鹅基准", str(tw_ctx.exception))

                quotes = parse_trader_quote_table(f"{btc_sym}: BUY_LONG\n{eth_sym}: WAIT")
                self.assertEqual({q["symbol"]: q["action"] for q in quotes}, {btc_sym: "BUY_LONG", eth_sym: "WAIT"})
                table_quotes = parse_trader_quote_table(
                    f"{btc_sym} | BUY_LONG | 100 | 95 | 115 | 50 | 80 | ok\n"
                    f"{eth_sym} | WAIT | - | - | - | - | 55 | range"
                )
                self.assertEqual({q["symbol"]: q["action"] for q in table_quotes}, {btc_sym: "BUY_LONG", eth_sym: "WAIT"})

    def test_single_venue_rest_facade_matches_okx_rest_exports(self):
        import ast
        import importlib.util
        from scripts import okx_rest
        from scripts.venues import binance_rest, gate_rest

        repo_root = Path(__file__).resolve().parents[3]
        exporter_path = repo_root / "tools" / "export_edition_repo.py"
        if not exporter_path.is_file():
            self.skipTest("standalone edition repo does not include tools/export_edition_repo.py")
        spec = importlib.util.spec_from_file_location("export_edition_repo_audit", exporter_path)
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)

        expected = set(okx_rest.__all__)
        self.assertIn("order_details", expected)
        self.assertIn("set_leverage", expected)
        for venue_name, venue_mod in (("gate", gate_rest), ("binance", binance_rest)):
            rendered = mod._render_single_venue_rest_facade(f"{venue_name.title()} Edition", f"{venue_name}_rest", "doc")
            tree = ast.parse(rendered)
            exported_all: set[str] = set()
            imported: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module == f"scripts.venues.{venue_name}_rest":
                    imported.update(alias.name for alias in node.names)
                elif isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id == "__all__":
                            exported_all = set(ast.literal_eval(node.value))
            self.assertEqual(exported_all, expected, f"{venue_name} facade __all__ drifted from okx_rest.__all__")
            self.assertEqual(imported, expected - {"OKXNotConfigured"}, f"{venue_name} facade imports drifted")
            for sym in expected - {"OKXNotConfigured"}:
                self.assertTrue(hasattr(venue_mod, sym), f"{venue_name}_rest missing exported symbol {sym}")


if __name__ == "__main__":
    unittest.main()
