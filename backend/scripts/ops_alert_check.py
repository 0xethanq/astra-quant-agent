"""Scheduled lightweight operational SLO alert evaluator entry point."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from astra_backend.config import load_dotenv, load_encrypted_secrets
from astra_backend.logging_setup import get_stdout_logger
from astra_backend.ops_alerts import run_ops_alert_evaluation


def main() -> int:
    load_dotenv(ROOT / ".env")
    load_encrypted_secrets()
    result = run_ops_alert_evaluation(notify=True)
    summary = {
        "enabled": result.get("enabled"),
        "firing_count": result.get("firing_count", 0),
        "critical_count": result.get("critical_count", 0),
        "notified": len(result.get("notified") or []),
    }
    get_stdout_logger(__name__).info("%s", json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
