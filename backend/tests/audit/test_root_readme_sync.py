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
    m = re.search(r"const\s+VALID_TABS\s*:\s*StrategyTab\[\]\s*=\s*\[([^\]]+)\]", text)
    if not m:
        raise AssertionError("Unable to parse VALID_TABS from StrategyCenterPage.vue")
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

        en_text = README_EN.read_text(encoding="utf-8")
        en_matches = {int(m) for m in re.findall(r"\b(\d+)(?:-Param Fail-Closed Risk Engine| risk parameters| validated physics risk gates)", en_text)}
        self.assertEqual(
            en_matches,
            {actual},
            f"README.md risk param counts {en_matches} != actual schema count {actual}",
        )

        zh_text = README_ZH.read_text(encoding="utf-8")
        zh_matches = {int(m) for m in re.findall(r"(\d+)\s*项(?:物理风控参数|风控参数| Fail-Closed 物理风控引擎)", zh_text)}
        self.assertEqual(
            zh_matches,
            {actual},
            f"README.zh-CN.md risk param counts {zh_matches} != actual schema count {actual}",
        )

    def test_strategy_center_tab_count_matches_frontend(self):
        self._require_primary_root_readmes()
        actual_tabs = _strategy_tab_count()
        self.assertGreaterEqual(actual_tabs, 5)

        en_text = README_EN.read_text(encoding="utf-8")
        en_tabs = {int(m) for m in re.findall(r"\b(\d+)-[Tt]ab\s+(?:\*\*)?Strategy Config", en_text)}
        self.assertEqual(
            en_tabs,
            {actual_tabs},
            f"README.md strategy tab counts {en_tabs} != StrategyCenterPage.vue ({actual_tabs})",
        )

        zh_text = README_ZH.read_text(encoding="utf-8")
        zh_tabs = {int(m) for m in re.findall(r"(\d+)\s*标签\s*(?:\*\*)?策略配置中心", zh_text)}
        self.assertEqual(
            zh_tabs,
            {actual_tabs},
            f"README.zh-CN.md strategy tab counts {zh_tabs} != StrategyCenterPage.vue ({actual_tabs})",
        )


if __name__ == "__main__":
    unittest.main()
