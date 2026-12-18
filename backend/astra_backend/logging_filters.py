"""Logging filters for backend ASGI servers."""
from __future__ import annotations

import logging


class UvicornHealthAccessFilter(logging.Filter):
    """Suppress noisy HTTP 200 GET /api/v1/health lines from uvicorn.access while keeping errors."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = getattr(record, "args", None)
        if isinstance(args, tuple) and len(args) >= 5:
            path = str(args[2]).split("?", 1)[0]
            try:
                status = int(args[4])
            except (TypeError, ValueError):
                status = 0
            if str(args[1]).upper() == "GET" and path == "/api/v1/health" and status == 200:
                return False
            return True
        try:
            msg = record.getMessage()
        except Exception:
            return True
        if "GET /api/v1/health " in msg and msg.rstrip().endswith(" 200"):
            return False
        return True


def install_uvicorn_health_filter() -> None:
    uv_access = logging.getLogger("uvicorn.access")
    if not any(isinstance(flt, UvicornHealthAccessFilter) for flt in uv_access.filters):
        uv_access.addFilter(UvicornHealthAccessFilter())
