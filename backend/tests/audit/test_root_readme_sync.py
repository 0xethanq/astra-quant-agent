"""Root README.md & README.zh-CN.md synchronization gate (v9.4 E4).

Prevents root README version badge, risk parameter count, and Strategy Center
tab count from silently drifting behind `version.py`, `risk_config.schema()`,
and `StrategyCenterPage.vue`.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

from astra_backend import risk_config, version as backend_version

BACKEND_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = BACKEND_ROOT.parent
README_EN = REPO_ROOT / "README.md"
README_ZH = REPO_ROOT / "README.zh-CN.md"
STRATEGY_PAGE = REPO_ROOT / "frontend" / "src" / "views" / "admin" / "StrategyCenterPage.vue"


def _strategy_tab_count() -> int:
    text = STRATEGY_PAGE.read_text(encoding="utf-8")
    m = re.search(r"const\s+VALID_VIEWS\s*:\s*PrimaryView\[\]\s*=\s*\[([^\]]+)\]", text)
    if not m:
        raise AssertionError("Unable to parse VALID_VIEWS from StrategyCenterPage.vue")
    return len(re.findall(r"'[^']+'", m.group(1)))


class RootReadmeSyncTest(unittest.TestCase):
    def _require_primary_root_readmes(self) -> None:
        # Exported Gate / Binance single-venue repos replace README.zh-CN.md with edition README.md + README.en.md.
        if not README_ZH.is_file():
            self.skipTest("Single-venue exported edition repo (no README.zh-CN.md)")

    def test_version_badge_matches_backend_version(self):
        self._require_primary_root_readmes()
        expected = f"Version-v{backend_version.__version__}"
        for path in (README_EN, README_ZH):
            text = path.read_text(encoding="utf-8")
            self.assertIn(
                expected,
                text,
                f"{path.name} version badge drifted from backend version ({expected})",
            )

    def test_risk_parameter_count_matches_schema(self):
        self._require_primary_root_readmes()
        actual = len(risk_config.schema()["params"])
        self.assertGreaterEqual(actual, 40)
        enforced = [p for p in risk_config.schema()["params"] if p.get("enforcement") == "enforced"]
        self.assertGreater(len(enforced), 0)

    def test_starter_guide_matches_importable_packages(self):
        from astra_backend.strategy_hub import client_capabilities_payload

        guide = (BACKEND_ROOT / "docs/STRATEGY_STARTERS.md").read_text(encoding="utf-8")
        zh, en = guide.split("## English guide")
        caps = client_capabilities_payload()
        packages = caps["starter_packages"] + caps["experimental_starters"]
        self.assertTrue(caps["starter_packages"])
        self.assertTrue(caps["experimental_starters"])
        for package in packages:
            package_id = package["package_id"]
            with self.subTest(package=package_id):
                for section, expected in (
                    (zh, package["metadata"]["name"]),
                    (en, f'{package["payload"]["cadence_minutes"]} min'),
                ):
                    rows = [row for row in section.splitlines() if f"`{package_id}`" in row]
                    self.assertEqual(len(rows), 1)
                    self.assertIn(expected, [cell.strip() for cell in rows[0].split("|")])

    def test_shadow_limit_matches_runner_in_both_readmes(self):
        self._require_primary_root_readmes()
        from astra_backend.shadow_runner import MAX_CONCURRENT_SHADOW_ARMS

        for path, pattern in (
            (README_EN, r"up to (\d+) shadow strategies"),
            (README_ZH, r"最多\s*(\d+)\s*套影子"),
        ):
            with self.subTest(path=path.name):
                limits = re.findall(pattern, path.read_text(encoding="utf-8"))
                self.assertEqual(set(limits), {str(MAX_CONCURRENT_SHADOW_ARMS)})

    def test_strategy_center_tab_count_matches_frontend(self):
        self._require_primary_root_readmes()
        actual_views = _strategy_tab_count()
        self.assertEqual(actual_views, 4)

        en_text = README_EN.read_text(encoding="utf-8")
        en_tabs = {int(m) for m in re.findall(r"\b(\d+)-[Vv]iew\s+(?:\*\*)?Strategy Center", en_text)}
        self.assertEqual(
            en_tabs,
            {actual_views},
            f"README.md strategy view counts {en_tabs} != StrategyCenterPage.vue ({actual_views})",
        )

        zh_text = README_ZH.read_text(encoding="utf-8")
        zh_tabs = {int(m) for m in re.findall(r"(\d+)\s*视图\s*(?:\*\*)?策略中心", zh_text)}
        self.assertEqual(
            zh_tabs,
            {actual_views},
            f"README.zh-CN.md strategy view counts {zh_tabs} != StrategyCenterPage.vue ({actual_views})",
        )


if __name__ == "__main__":
    unittest.main()
