"""Public publisher API for strategy and scheduler processes."""
from __future__ import annotations
import sys
from pathlib import Path
from typing import Any

from astra_backend.config import env_path, env_str, resolve_db_path
from astra_backend.notifications import enabled_channels
from astra_gateway.events import GatewayEvent
from astra_gateway.store import GatewayStore

ROOT = Path(__file__).resolve().parents[1]
DB_PATH = resolve_db_path("ASTRA_GATEWAY_DB", "astra_gateway.db", root=ROOT)


def publish(
    event_type: str,
    title: str,
    message: str,
    payload: dict[str, Any] | None = None,
    priority: int = 50,
    channels: list[str] | None = None,
) -> str:
    # Test suite isolation: if running under unittest/pytest and no explicit test DB is set,
    # never leak mock/fixture events into the production gateway queue.
    if not env_str("ASTRA_GATEWAY_DB") and ("unittest" in sys.modules or "pytest" in sys.modules):
        if not env_str("ASTRA_ALLOW_TEST_PUBLISH"):
            return "test-noop"

    db_path = env_path("ASTRA_GATEWAY_DB", DB_PATH)
    event = GatewayEvent(event_type=event_type, title=title, message=message, payload=payload or {}, priority=priority)
    targets = enabled_channels() if channels is None else channels
    return GatewayStore(db_path).publish(event, targets)
