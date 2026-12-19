"""Admin audit trail and log-tail viewing routes."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Header

from astra_backend.audit import recent as _default_recent_audit
from astra_backend.config import refresh_settings
from astra_backend.dependencies import ROOT, require_admin_header as _default_require_admin_header, resolve_backend_log_name
from astra_backend.i18n import http_error, request_locale
from astra_backend.routers.system._shared import sys_attr
from astra_backend.routers.system.health import log_tail as _default_log_tail

router = APIRouter(tags=["system"])

ADMIN_LOG_SOURCES = {
    "trader": "ai_factor_trader.log",
    "backend": "uvicorn.log",
    "scheduler": "astra_gateway.log",
    "gateway": "astra_gateway.log",
}


@router.get("/api/v1/admin/audit")
def admin_audit(x_astra_admin_token: str | None = Header(default=None), limit: int = 50) -> dict[str, Any]:
    sys_attr("refresh_settings", refresh_settings)()
    sys_attr("require_admin_header", _default_require_admin_header)(x_astra_admin_token)
    return {"records": sys_attr("recent_audit", _default_recent_audit)(limit)}


@router.get("/api/v1/admin/logs")
def admin_logs(
    source: str = "trader",
    lines: int = 100,
    x_astra_admin_token: str | None = Header(default=None),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    sys_attr("refresh_settings", refresh_settings)()
    sys_attr("require_admin_header", _default_require_admin_header)(x_astra_admin_token)
    sources = sys_attr("ADMIN_LOG_SOURCES", ADMIN_LOG_SOURCES)
    if source not in sources:
        raise http_error(400, "system.invalid_log_source", locale=loc, sources=", ".join(sources))
    root_dir = sys_attr("ROOT", ROOT)
    filename = (
        sys_attr("resolve_backend_log_name", resolve_backend_log_name)(root_dir / "logs")
        if source == "backend"
        else sources[source]
    )
    return {
        "source": source,
        "file": filename,
        "content": sys_attr("log_tail", _default_log_tail)(filename, lines, locale=loc),
    }
