"""Shared dynamic facade attribute lookup for `astra_backend.replay` submodules."""
from __future__ import annotations

import sys
from typing import Any


def replay_attr(name: str, fallback: Any = None) -> Any:
    """Resolve test-patchable symbols via `astra_backend.strategy_replay` when loaded."""
    facade = sys.modules.get("astra_backend.strategy_replay")
    if facade is not None and hasattr(facade, name):
        return getattr(facade, name)
    return fallback
