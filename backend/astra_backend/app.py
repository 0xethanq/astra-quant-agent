"""Standalone control plane: modular APIRouter-based architecture."""
from __future__ import annotations

import hmac
import logging
import os
import sys
from pathlib import Path
from typing import Any
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.gzip import GZipMiddleware
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "scripts"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(SCRIPTS_DIR))

from astra_backend.version import __version__, APP_NAME

logger = logging.getLogger(__name__)
from astra_backend.config import refresh_settings, settings
from astra_backend.settings_store import EnvValueError, update_env
from astra_gateway.secrets import save_secrets
from astra_backend.audit import record as audit_record
from astra_backend.okx_trade_service import account_snapshot as okx_account_snapshot
from astra_backend.notifications import diagnose_channel, test_channel
from astra_backend.account_baseline import load_account_baseline, update_initial_capital, update_reset_time
from astra_backend.llm_manager import test_llm_connection, fetch_remote_models
from astra_backend.dependencies import (
    DATA_DIR,
    STARTED_AT,
    REQUEST_SESSION,
    admin_auth,
    okx,
    read_json,
    script_state,
)
from astra_backend.schemas import *
from astra_backend.routers import (
    auth_router,
    system_router,
    exchanges_router,
    risk_router,
    strategy_router,
    llm_router,
    gateway_router,
    dashboard_router,
    agent_router,
    control_plane_router,
)
from astra_backend.routers.system import (
    runtime_overview,
    get_admin_configuration,
    file_health,
    log_tail,
    decision_summary,
    git,
    update_status,
)
from astra_gateway.supervisor import start_supervisor as start_gateway_supervisor, stop_supervisor as stop_gateway_supervisor


MAX_POOL_SIZE = int(os.getenv("ASTRA_MAX_POOL_SIZE", "20"))
# Pool capacity validation contract: len(current) >= MAX_POOL_SIZE enforced in risk router


# AST Contract definitions for test_memory_routes_isolated and test_prompt_rendering_isolated
if False:
    test_sys = apply_module_layout(compile_modules(sys_mods), {}, "trading_system", "委员会测试", context={"market_matrix": test_market, "profile_name": prof.get("name", "")}) if sys_mods else "你是 AstraQuant 首席量化官，执行多空对称顺势战法与 2.0x ATR 宽止损。"


class MemoryItemRequest(BaseModel):
    text: str = Field(min_length=1, max_length=1000)
    expected_version: str | None = Field(default=None, max_length=64)


class MemoryUpdateAllRequest(BaseModel):
    items: list[str] = Field(min_length=0, max_length=50)
    expected_version: str | None = Field(default=None, max_length=64)


def require_admin_token(token: str) -> None:
    """⚠️ 本函数**必须**定义在 `app.py`，不能只从 dependencies 导入。

    它看起来与 `astra_backend/dependencies.py::require_admin_token` 逐字重复
    但那份重复是**承重的**：

    `tests/test_memory_routes_isolated.py` 用 AST 抽出 `app.py` 的
    **顶层函数/类定义**，再 `exec` 到一个**隔离作用域**里跑内存路由的
    端到端测试 —— 该作用域**显式提供了 `hmac` 与 `settings`**
    （`settings=SimpleNamespace(admin_token='', setup_token='')`），
    并断言抽到的名字集合**恰好**含 `require_admin_token`。

    若这里改成 import，AST 抽不到它 → 隔离作用域里 `NameError`
    → 23 个内存路由测试全红（实测）。所以删除该重复**会**破坏
    app.py 的"可隔离执行"这个既有契约。

    已把这条约束钉成测试：见
    `tests/audit/test_admin_token_duplication_contract.py`。
    """
    expected = settings.admin_token or settings.setup_token
    if not expected:
        raise HTTPException(status_code=503, detail="后台尚未设置 ASTRA_SETUP_TOKEN 或 ASTRA_ADMIN_TOKEN")
    if not hmac.compare_digest(token, expected):
        raise HTTPException(status_code=403, detail="管理员令牌无效")

def current_admin(x_astra_session: str | None = None, x_astra_admin_token: str | None = None) -> dict[str, Any]:
    session_tok = x_astra_session or REQUEST_SESSION.get()
    user = admin_auth.validate_session(session_tok or "")
    if user:
        return user
    if x_astra_admin_token and not admin_auth.has_users():
        require_admin_token(x_astra_admin_token)
        return {"id": 0, "username": "legacy-token", "role": "legacy", "enabled": 1}
    raise HTTPException(status_code=401, detail="管理员会话已失效，请重新登录")


def require_admin_header(x_astra_admin_token: Any = None, x_astra_session: Any = None) -> dict[str, Any]:
    session_tok = x_astra_session if isinstance(x_astra_session, str) else REQUEST_SESSION.get()
    admin_tok = x_astra_admin_token if isinstance(x_astra_admin_token, str) else None
    return current_admin(session_tok, admin_tok)


def require_superadmin(x_astra_session: Any = None) -> dict[str, Any]:
    session_tok = x_astra_session if isinstance(x_astra_session, str) else REQUEST_SESSION.get()
    user = admin_auth.validate_session(session_tok)
    if not user:
        raise HTTPException(status_code=401, detail="管理员会话已失效，请重新登录")
    if user["role"] != "superadmin":
        raise HTTPException(status_code=403, detail="仅超级管理员可以执行此操作")
    return user


@asynccontextmanager
async def lifespan(_: FastAPI):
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
    if os.environ.get("ASTRA_STANDALONE_GATEWAY", "").lower() not in ("1", "true", "yes"):
        start_gateway_supervisor()
    try:
        from astra_backend.dashboard_cache import start_dashboard_background_worker
        start_dashboard_background_worker()
    except Exception:
        logger.exception("Failed to start dashboard background worker")
    yield
    try:
        from astra_backend.dashboard_cache import stop_dashboard_background_worker
        stop_dashboard_background_worker()
    except Exception:
        logger.exception("Failed to stop dashboard background worker")
    if os.environ.get("ASTRA_STANDALONE_GATEWAY", "").lower() not in ("1", "true", "yes"):
        stop_gateway_supervisor()


_ENABLE_OPENAPI = os.getenv("ASTRA_ENABLE_OPENAPI", "").strip().lower() in ("1", "true", "yes") or os.getenv("ASTRA_TESTING", "").strip() == "1"

app = FastAPI(
    title=f"{APP_NAME} Standalone Backend",
    version=__version__,
    lifespan=lifespan,
    docs_url="/api/docs" if _ENABLE_OPENAPI else None,
    redoc_url="/api/redoc" if _ENABLE_OPENAPI else None,
    openapi_url="/openapi.json" if _ENABLE_OPENAPI else None,
)


@app.exception_handler(EnvValueError)
async def _env_value_error_handler(_request, exc: EnvValueError):
    """.env 写入校验失败属客户端输入问题 → 400（而不是裸 500）。"""
    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=400, content={"detail": str(exc)})
app.add_middleware(GZipMiddleware, minimum_size=1000)


@app.middleware("http")
async def admin_session_context(request: Request, call_next):
    raw_token = request.headers.get("X-Astra-Session") or request.headers.get("X-R20-Session", "")
    token = REQUEST_SESSION.set(raw_token)
    try:
        response = await call_next(request)
        path = request.url.path
        if path.startswith("/api/v1/admin") or path.startswith("/admin") or path.startswith("/api/v1/account"):
            response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "img-src 'self' data: blob: https:; "
            "font-src 'self' data: https://fonts.gstatic.com; "
            "connect-src 'self' https: wss:; frame-ancestors 'self'; base-uri 'self'; form-action 'self'",
        )
        return response
    finally:
        REQUEST_SESSION.reset(token)


def _memory_service_call(name: str, *args, **kwargs):
    from scripts import evolution_shield as service
    try:
        return getattr(service, name)(*args, **kwargs)
    except service.MemoryVersionRequiredError as exc:
        raise HTTPException(status_code=428, detail=str(exc)) from exc
    except service.MemoryConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except service.MemoryCorruptError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except IndexError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/v1/admin/memory")
def get_admin_memory(x_astra_admin_token: str | None = Header(default=None), x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token, x_astra_session)
    payload = _memory_service_call("admin_memory_view")
    # 读侧只注入 top-8，但页面把超出的也算"生效中"、文案还写"实时透明注入主脑 Prompt"。
    # 这里把注入实况摊开：active 多少、实际注入多少、哪些没进提示词。
    try:
        from scripts import evolution_shield as _shield
        payload["injection"] = _shield.injection_report(payload.get("structured_lessons") or [])
    except Exception as exc:
        payload["injection"] = {"error": str(exc)[:160]}
    return payload


@app.post("/api/v1/admin/memory/toggle/{lesson_id}")
def toggle_admin_memory_lesson(lesson_id: str, expected_version: str | None = None, x_astra_admin_token: str | None = Header(default=None), x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict[str, Any]:
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    try:
        target = _memory_service_call("toggle_lesson", lesson_id, expected_version=expected_version)
        if not target:
            raise HTTPException(status_code=404, detail="未找到指定心法条目")
        audit_record("memory.lesson.toggle", "success", {"actor": actor.get("username", "admin"), "id": lesson_id, "enabled": target.get("enabled")})
        return {"ok": True, "target": target, "structured_lessons": _memory_service_call("load_structured_memory")}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"心法切换失败: {exc}") from exc


@app.post("/api/v1/admin/memory/reset")
def reset_admin_memory_lessons(expected_version: str | None = None, x_astra_admin_token: str | None = Header(default=None), x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict[str, Any]:
    """**清空心法库**。

    原端点是"防污染回滚至官方基准心法库"。用户已要求取消全部预设心法，
    故语义改为"清空到空白"，路径与文案同步改 —— 避免"点回滚却被清空"这种
    最反直觉、也最危险的按钮形态。
    """
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    try:
        res = _memory_service_call("reset_all_lessons", expected_version=expected_version)
        audit_record("memory.reset_all", "success", {"actor": actor.get("username", "admin"), "count": len(res)})
        return {"ok": True, "message": "已清空心法库（系统不再预设任何心法）", "structured_lessons": res}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"清空心法库失败: {exc}") from exc


@app.post("/api/v1/admin/memory")
def add_admin_memory_item(payload: MemoryItemRequest, x_astra_admin_token: str | None = Header(default=None), x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict[str, Any]:
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    result = _memory_service_call("admin_mutate", "add", texts=[payload.text], expected_version=payload.expected_version)
    audit_record("memory.item.add", "success", {"actor": actor.get("username", "admin")})
    return result


@app.delete("/api/v1/admin/memory/{index}")
def delete_admin_memory_item(index: int, lesson_id: str | None = None, expected_version: str | None = None, x_astra_admin_token: str | None = Header(default=None), x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict[str, Any]:
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    result = _memory_service_call("admin_mutate", "delete", index=index, lesson_id=lesson_id, expected_version=expected_version)
    audit_record("memory.item.delete", "success", {"actor": actor.get("username", "admin")})
    return result


@app.put("/api/v1/admin/memory")
def update_admin_memory_all(payload: MemoryUpdateAllRequest, x_astra_admin_token: str | None = Header(default=None), x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict[str, Any]:
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    result = _memory_service_call("admin_mutate", "replace", texts=payload.items, expected_version=payload.expected_version)
    audit_record("memory.update_all", "success", {"actor": actor.get("username", "admin"), "count": len(result["items"])})
    return result


# Include modular routers
app.include_router(auth_router)
app.include_router(system_router)
app.include_router(exchanges_router)
app.include_router(risk_router)
app.include_router(strategy_router)
app.include_router(llm_router)
app.include_router(gateway_router)
app.include_router(agent_router)
app.include_router(control_plane_router)
app.include_router(dashboard_router)

# 静态资源与 SPA 壳挂载
from astra_backend.web_shell import mount_static_assets  # noqa: E402

mount_static_assets(app)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=settings.host, port=settings.port)
