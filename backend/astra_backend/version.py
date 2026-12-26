"""Central Source of Truth for AstraQuant version and branding.

对外品牌 = `AstraQuant`；内部代号 = `ASTRA`（包名 `astra_backend` / `astra_gateway`
与 `ASTRA_*` 环境变量键**有意保留**，理由见 `README.md` 的「品牌与内部代号」一节）。
"""
from __future__ import annotations

import logging
from pathlib import Path

_logger = logging.getLogger(__name__)

__version__ = "1.1.0-beta.2"
APP_VERSION = f"v{__version__}"
APP_EPOCH = 1
APP_RELEASE_STAGE = "Beta"
LEGACY_TEST_VERSIONS = "v7.0.0-v9.5.0-beta"
APP_NAME = "AstraQuant"
APP_NAME_EN = "AstraQuant"
#: 官方站点（页面内的 canonical / og:url 同源）。
APP_SITE = "https://okx.astraquant.top"
#: 官方仓库。
APP_REPO = "https://github.com/0xethanq/astra-quant-agent"


def active_site_url() -> str:
    """Return the runtime canonical site URL for the active edition."""
    try:
        from .editions import active_site_url as _ed_site_url

        return _ed_site_url()
    except Exception:
        return APP_SITE


def active_repo_url() -> str:
    """Return the runtime repository URL for the active edition."""
    try:
        from .editions import active_repo_url as _ed_repo_url

        return _ed_repo_url()
    except Exception:
        return APP_REPO


def get_version() -> str:
    """动态读取当前工作区真实声明的版本号。

    优先从磁盘文件读取最新版本；若读取失败则回退到导入期的静态 __version__。
    确保无论常驻进程是否重启，展示层与对外 API 均能即时感知本地 Git 状态与版本变更。
    """
    try:
        v_path = Path(__file__).resolve()
        content = v_path.read_text(encoding="utf-8")
        for line in content.splitlines():
            line = line.strip()
            if line.startswith("__version__") and "=" in line:
                return line.split("=")[1].strip().strip('"').strip("'")
    except Exception as exc:
        _logger.debug("Fallback version read failed: %s", exc)
    return __version__
