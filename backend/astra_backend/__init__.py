"""ASTRA standalone backend package.
- `shadow_report.py` — Summarize sandbox accounting and shadow risk.
- `strategy_tracker_migration.py` — Reconcile active strategy attributes on persisted positions.
- `strategy_models.py` — Strategy draft contracts and mode validation.
- `market_guard.py` — Public market endpoint allowlist and per-IP rate limiting.
"""
from .config import settings
from .version import __version__, APP_VERSION, APP_NAME, APP_NAME_EN

__all__ = ["settings", "__version__", "APP_VERSION", "APP_NAME", "APP_NAME_EN"]
