"""Standalone control plane: modular APIRouter-based architecture."""
from __future__ import annotations

import logging
import re
import sys
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.gzip import GZipMiddleware

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "scripts"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from astra_backend.account_baseline import (  # noqa: E402
    load_account_baseline,
    update_initial_capital,
    update_reset_time,
)
from astra_backend.audit import record as audit_record  # noqa: E402
from astra_backend.config import env_bool, is_testing_env, refresh_settings, settings  # noqa: E402
from astra_backend.dependencies import (  # noqa: E402
    DATA_DIR,
    MAX_POOL_SIZE,
    REQUEST_SESSION,
    STARTED_AT,
    admin_auth,
    current_admin,
    okx,
    read_json,
    require_admin_header,
    require_admin_token,
    require_superadmin,
    script_state,
)
from astra_backend.editions import build_csp_header  # noqa: E402
from astra_backend.errors import (  # noqa: E402
    env_value_error_handler as _env_value_error_handler,
    register_exception_handlers,
)
from astra_backend.llm_manager import fetch_remote_models, test_llm_connection  # noqa: E402
from astra_backend.logging_setup import REQUEST_ID_VAR, configure_logging  # noqa: E402
from astra_backend.notifications import diagnose_channel, test_channel  # noqa: E402
from astra_backend.okx_trade_service import account_snapshot as okx_account_snapshot  # noqa: E402
from astra_backend.routers import (  # noqa: E402
    agent_router,
    auth_router,
    control_plane_router,
    dashboard_router,
    exchanges_router,
    gateway_router,
    llm_router,
    memory_router,
    risk_router,
    strategy_hub_router,
    strategy_router,
    system_router,
)
from astra_backend.routers.system import (  # noqa: E402
    decision_summary,
    file_health,
    get_admin_configuration,
    git,
    log_tail,
    runtime_overview,
    update_status,
)
from astra_backend.settings_store import EnvValueError, update_env  # noqa: E402
from astra_backend.version import APP_NAME, __version__  # noqa: E402
from astra_gateway.secrets import save_secrets  # noqa: E402
from astra_gateway.supervisor import (  # noqa: E402
    start_supervisor as start_gateway_supervisor,
    stop_supervisor as stop_gateway_supervisor,
)

configure_logging()
logger = logging.getLogger(__name__)

__all__ = [
    "APP_NAME",
    "DATA_DIR",
    "EnvValueError",
    "MAX_POOL_SIZE",
    "ROOT",
    "STARTED_AT",
    "__version__",
    "_env_value_error_handler",
    "admin_auth",
    "admin_session_context",
    "app",
    "audit_record",
    "current_admin",
    "decision_summary",
    "diagnose_channel",
    "fetch_remote_models",
    "file_health",
    "get_admin_configuration",
    "git",
    "lifespan",
    "load_account_baseline",
    "log_tail",
    "okx",
    "okx_account_snapshot",
    "read_json",
    "refresh_settings",
    "require_admin_header",
    "require_admin_token",
    "require_superadmin",
    "runtime_overview",
    "save_secrets",
    "script_state",
    "settings",
    "start_gateway_supervisor",
    "stop_gateway_supervisor",
    "test_channel",
    "test_llm_connection",
    "update_env",
    "update_initial_capital",
    "update_reset_time",
    "update_status",
]


@asynccontextmanager
async def lifespan(_: FastAPI):
    try:
        from astra_backend.logging_filters import install_uvicorn_health_filter

        install_uvicorn_health_filter()
    except Exception as exc:
        logger.warning("Failed to install uvicorn health access filter: %s", exc)
    try:
        from astra_backend.strategy_migration import reconcile_deployed_strategy_release

        reconcile_deployed_strategy_release()
    except Exception:
        logger.exception("Failed to reconcile deployed strategy release on startup")
    refresh_settings()
    admin_auth.initialize_from_legacy(settings.admin_token or settings.setup_token)
    try:
        from scripts.instrument_pool import POOL_FILE, default_instruments_for, save_instruments

        if not POOL_FILE.exists():
            save_instruments(default_instruments_for())
    except Exception:
        logger.exception("Failed to initialize default instrument pool on startup")
    if not env_bool("ASTRA_STANDALONE_GATEWAY", False):
        start_gateway_supervisor()
    try:
        from astra_backend.dashboard_cache import start_dashboard_background_worker

        start_dashboard_background_worker()
    except Exception:
        logger.exception("Failed to start dashboard background worker")
    from astra_backend.insights.monitoring import start_worker
    from astra_backend.shadow_worker import start_shadow_worker
    shadows = None if is_testing_env() else start_shadow_worker()
    monitor = None if is_testing_env() else start_worker(ROOT)
    try:
        yield
    finally:
        if shadows:
            shadows.set()
        if monitor:
            monitor.set()
    try:
        from astra_backend.dashboard_cache import stop_dashboard_background_worker

        stop_dashboard_background_worker()
    except Exception:
        logger.exception("Failed to stop dashboard background worker")
    if not env_bool("ASTRA_STANDALONE_GATEWAY", False):
        stop_gateway_supervisor()


_ENABLE_OPENAPI = (
    env_bool("ASTRA_ENABLE_OPENAPI", False)
    or is_testing_env()
)

app = FastAPI(
    title=f"{APP_NAME} Standalone Backend",
    version=__version__,
    lifespan=lifespan,
    docs_url="/api/docs" if _ENABLE_OPENAPI else None,
    redoc_url="/api/redoc" if _ENABLE_OPENAPI else None,
    openapi_url="/openapi.json" if _ENABLE_OPENAPI else None,
)

register_exception_handlers(app)
app.add_middleware(GZipMiddleware, minimum_size=1000)


_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


@app.middleware("http")
async def admin_session_context(request: Request, call_next):
    raw_token = request.headers.get("X-Astra-Session") or request.headers.get("X-R20-Session", "")
    raw_req_id = (request.headers.get("X-Request-Id") or "").strip()
    request_id = raw_req_id if _REQUEST_ID_RE.fullmatch(raw_req_id) else f"req_{uuid.uuid4().hex[:12]}"
    session_token = REQUEST_SESSION.set(raw_token)
    req_id_token = REQUEST_ID_VAR.set(request_id)
    try:
        response = await call_next(request)
        path = request.url.path
        if path.startswith("/api/v1/admin") or path.startswith("/admin") or path.startswith("/api/v1/account"):
            response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
        response.headers.setdefault("X-Request-Id", request_id)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        response.headers.setdefault(
            "Content-Security-Policy",
            build_csp_header(path, request.headers.get("host")),
        )
        return response
    finally:
        REQUEST_ID_VAR.reset(req_id_token)
        REQUEST_SESSION.reset(session_token)


# Include modular routers
app.include_router(auth_router)
app.include_router(system_router)
app.include_router(exchanges_router)
app.include_router(risk_router)
app.include_router(strategy_router)
app.include_router(strategy_hub_router)
app.include_router(llm_router)
app.include_router(gateway_router)
app.include_router(agent_router)
app.include_router(control_plane_router)
app.include_router(memory_router)
app.include_router(dashboard_router)

# 静态资源与 SPA 壳挂载
from astra_backend.web_shell import mount_static_assets  # noqa: E402

mount_static_assets(app)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=settings.host, port=settings.port)
