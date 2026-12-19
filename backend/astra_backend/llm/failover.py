"""回退事件读取（路径由调用方传入）。"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List

_logger = logging.getLogger(__name__)


def recent_failover_events(events_file: Path, limit: int = 30) -> List[Dict[str, Any]]:
    if events_file.exists():
        try:
            with open(events_file, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, list):
                return loaded[: max(1, min(int(limit), 200))]
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            _logger.debug("Failed to read failover events %s: %s", events_file, exc)
    return []
