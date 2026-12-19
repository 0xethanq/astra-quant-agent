"""Shared dynamic package attribute lookup for `routers/system` submodules."""
from __future__ import annotations

import sys
from typing import Any


def sys_attr(name: str, fallback: Any = None) -> Any:
    """Resolve an attribute through `astra_backend.routers.system` so test patches on the package work."""
    pkg = sys.modules.get("astra_backend.routers.system")
    if pkg is not None and hasattr(pkg, name):
        return getattr(pkg, name)
    return fallback
