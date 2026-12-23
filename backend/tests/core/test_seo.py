"""Unit tests for server-side per-route SEO injection and crawler headers."""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

from astra_backend.editions import active_site_url
from astra_backend.seo import active_route_specs
from fastapi.responses import FileResponse, HTMLResponse

from astra_backend.seo import NOINDEX_ROBOTS, PUBLIC_ROBOTS, inject_route_seo, normalize_public_path
from astra_backend.version import APP_SITE


SAMPLE_HTML = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <title>AstraQuant | 量化交易终端</title>
  <meta name="description" content="首页描述" />
  <meta name="robots" content="{PUBLIC_ROBOTS}" />
  <link rel="canonical" href="{APP_SITE}/" />
  <meta property="og:title" content="AstraQuant" />
  <meta property="og:description" content="首页 OG" />
  <meta property="og:url" content="{APP_SITE}/" />
  <meta property="og:image" content="{APP_SITE}/images/dashboard_preview.png" />
  <meta name="twitter:title" content="AstraQuant" />
  <meta name="twitter:description" content="首页 TW" />
  <meta name="twitter:url" content="{APP_SITE}/" />
  <meta name="twitter:image" content="{APP_SITE}/images/dashboard_preview.png" />
  <script type="application/ld+json">
  {{"@context":"https://schema.org","@graph":[{{"@type":"WebSite","@id":"{APP_SITE}/#website","url":"{APP_SITE}/"}}]}}
  </script>
</head>
<body><div id="app"></div></body>
</html>
"""


class SeoInjectionTests(unittest.TestCase):
    def test_public_images_exist_and_have_absolute_urls(self):
        docs = Path(__file__).resolve().parents[2] / "docs"
        for locale in ("en-US", "zh-CN"):
            specs = active_route_specs(locale)
            for route in (*specs, "/trading"):
                with self.subTest(locale=locale, route=route):
                    image = specs[normalize_public_path(route)].image_path
                    self.assertTrue(image.startswith("/images/"))
                    self.assertTrue((docs / image.lstrip("/")).is_file(), image)
                    response = inject_route_seo(HTMLResponse(SAMPLE_HTML), route, is_public=True, locale=locale)
                    url = active_site_url().rstrip("/") + image
                    self.assertIn(f'<meta property="og:image" content="{url}"', response.body.decode())

    def test_normalize_public_path_maps_exact_aliases(self):
        self.assertEqual(normalize_public_path("/doc"), "/docs")
        self.assertEqual(normalize_public_path("/doc/"), "/docs")
        self.assertEqual(normalize_public_path("/docs/architecture"), "/docs/architecture")
        self.assertEqual(normalize_public_path("/trading?ref=check"), "/")
        self.assertEqual(normalize_public_path("/factors/"), "/decisions")
        self.assertEqual(normalize_public_path("/lab"), "/review")
        self.assertEqual(normalize_public_path("/history"), "/ledger")
        self.assertEqual(normalize_public_path("/decisions/"), "/decisions")
        self.assertEqual(normalize_public_path("/"), "/")

    def test_public_subroute_rewrites_title_canonical_social_and_jsonld(self):
        src = HTMLResponse(SAMPLE_HTML, headers={"Cache-Control": "no-cache"})
        out = inject_route_seo(src, "/decisions", is_public=True, locale="zh-CN")
        body = out.body.decode("utf-8")
        self.assertIn("<title>AI 决策 | AstraQuant</title>", body)
        self.assertIn(f'<link rel="canonical" href="{APP_SITE}/decisions"', body)
        self.assertIn(f'<meta property="og:url" content="{APP_SITE}/decisions"', body)
        self.assertIn(f'<meta property="og:image" content="{APP_SITE}/images/v920_decisions.png"', body)
        self.assertIn(f'<meta name="twitter:image" content="{APP_SITE}/images/v920_decisions.png"', body)
        body_markup = body.split("<body>", 1)[1]
        self.assertIn('<div id="app"></div><noscript><main ', body_markup)
        fallback = body_markup.split("<noscript>", 1)[1].split("</noscript>", 1)[0]
        self.assertIn("<h1>AI 决策</h1>", fallback)
        self.assertNotIn("<h1>", body_markup.replace(f"<noscript>{fallback}</noscript>", ""))
        self.assertIn('href="/docs"', body)
        self.assertNotIn('href="/trading"', body)
        self.assertNotIn('href="/factors"', body)
        self.assertEqual(out.headers.get("cache-control"), "no-cache")
        self.assertNotIn("x-robots-tag", out.headers)
        match = re.search(r'<script type="application/ld\+json">(.*?)</script>', body, re.S)
        assert match is not None
        graph_types = {node["@type"] for node in json.loads(match.group(1))["@graph"]}
        self.assertEqual(graph_types, {"WebSite", "WebPage", "BreadcrumbList"})

    def test_trading_alias_matches_the_home_page(self):
        src = HTMLResponse(SAMPLE_HTML)
        home = inject_route_seo(src, "/")
        self.assertEqual(inject_route_seo(src, "/trading").body, home.body)
        self.assertIn(f'<link rel="canonical" href="{APP_SITE}/"', home.body.decode())

    def test_admin_route_sets_noindex_header_and_meta(self):
        src = HTMLResponse(SAMPLE_HTML)
        out = inject_route_seo(src, "/admin/agent", is_public=False, locale="zh-CN")
        body = out.body.decode("utf-8")
        self.assertEqual(out.headers.get("x-robots-tag"), NOINDEX_ROBOTS)
        self.assertIn(f'content="{NOINDEX_ROBOTS}"', body)
        self.assertIn("<title>控制台 | AstraQuant</title>", body)
        self.assertNotIn("<main", body)

    def test_non_head_or_file_response_preserves_contract(self):
        plain = HTMLResponse("spa")
        self.assertIs(inject_route_seo(plain, "/trading", is_public=True), plain)
        admin_plain = HTMLResponse("spa")
        out = inject_route_seo(admin_plain, "/admin", is_public=False)
        self.assertEqual(out.headers.get("x-robots-tag"), NOINDEX_ROBOTS)
        f_resp = FileResponse(__file__)
        out_f = inject_route_seo(f_resp, "/admin/legacy.html", is_public=False)
        self.assertEqual(out_f.headers.get("x-robots-tag"), NOINDEX_ROBOTS)

    def test_explicit_lang_override_renders_requested_locale(self):
        out = inject_route_seo(HTMLResponse(SAMPLE_HTML), "/", is_public=True, locale="zh-CN")
        body = out.body.decode("utf-8")
        self.assertIn('<html lang="zh-CN">', body)
        self.assertIn("<title>AstraQuant | OKX 永续合约 AI 量化交易终端</title>", body)
        out_en = inject_route_seo(HTMLResponse(SAMPLE_HTML), "/", is_public=True, locale="en-US")
        self.assertIn('<html lang="en">', out_en.body.decode("utf-8"))

    def test_english_accept_language_or_en_html_renders_english_metadata(self):
        en_html = HTMLResponse(SAMPLE_HTML.replace('<html lang="zh-CN">', '<html lang="en">'))
        out = inject_route_seo(en_html, "/decisions", is_public=True, accept_language="en-US,en;q=0.9")
        body = out.body.decode("utf-8")
        self.assertIn('<html lang="en">', body)
        self.assertIn("<title>AI Decisions | AstraQuant</title>", body)
        self.assertIn("<h1>AI Decisions</h1>", body)
        self.assertIn('"inLanguage":"en-US"', body)

        out_override = inject_route_seo(
            HTMLResponse(SAMPLE_HTML),
            "/docs",
            is_public=True,
            accept_language="en-US",
            site_url="https://custom.global.example",
        )
        override_body = out_override.body.decode("utf-8")
        self.assertIn('<link rel="canonical" href="https://custom.global.example/docs"', override_body)
        self.assertIn("AstraQuant Deployment &amp; User Documentation", override_body)


if __name__ == "__main__":
    unittest.main()
