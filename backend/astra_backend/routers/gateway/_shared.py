"""gateway 域路由共享助手（通过 app_attr 解析运行期 ROOT 路径）。"""
from __future__ import annotations

from pathlib import Path

from astra_backend.dependencies import ROOT, app_attr


def _get_root() -> Path:
    return Path(app_attr("ROOT", ROOT))
