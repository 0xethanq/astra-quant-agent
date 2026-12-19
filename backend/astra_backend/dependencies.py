"""Shared dependencies, context vars, and auth utilities for ASTRA backend."""
from __future__ import annotations
import hmac
import ipaddress
import json
import sys
import time
from pathlib import Path
from typing import Any
from contextvars import ContextVar

from fastapi import HTTPException
from astra_backend.config import env_int, env_str, settings
from astra_backend.logging_setup import get_stderr_logger
from astra_backend.admin_auth import AdminAuthStore
from astra_backend.client_ip import client_ip as resolve_client_ip
from astra_backend import login_guard
from astra_backend.okx_client import OKXClient
import logging
_logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
#: 仓库根（frontend/ 与 backend/ 的父目录）；仓库根下路径一律基于 REPO_ROOT 构造
REPO_ROOT = ROOT.parent
DATA_DIR = ROOT / "data"
SCRIPTS_DIR = ROOT / "scripts"
VUE_DIST = REPO_ROOT / "frontend" / "dist"
BACKUP_LOG_FILE = ROOT / "logs" / "astra_backup_manual.log"
PROMPT_OVERRIDE_FILE = DATA_DIR / "system_prompt_override.txt"

MAX_POOL_SIZE = env_int("ASTRA_MAX_POOL_SIZE", 20)
MIN_POOL_SIZE = env_int("ASTRA_MIN_POOL_SIZE", 1)
STARTED_AT = time.time()
REQUEST_SESSION: ContextVar[str] = ContextVar("astra_admin_session", default="")

okx = OKXClient()
admin_auth = AdminAuthStore()


def app_attr(name: str, default: Any = None) -> Any:
    app_mod = sys.modules.get("astra_backend.app")
    if app_mod and hasattr(app_mod, name):
        return getattr(app_mod, name)
    return default


def get_auth_store() -> AdminAuthStore:
    app_mod = sys.modules.get("astra_backend.app")
    if app_mod and hasattr(app_mod, "admin_auth"):
        return app_mod.admin_auth
    return admin_auth


def require_admin_token(token: str) -> None:
    expected = settings.admin_token or settings.setup_token
    if not expected:
        raise HTTPException(status_code=503, detail="后台尚未设置 ASTRA_SETUP_TOKEN 或 ASTRA_ADMIN_TOKEN")
    if not hmac.compare_digest(token, expected):
        raise HTTPException(status_code=403, detail="管理员令牌无效")


def current_admin(x_astra_session: str | None = None, x_astra_admin_token: str | None = None) -> dict[str, Any]:
    auth_store = get_auth_store()
    session_tok = x_astra_session or REQUEST_SESSION.get()
    user = auth_store.validate_session(session_tok or "")
    if user:
        return user
    if x_astra_admin_token and not auth_store.has_users():
        require_admin_token(x_astra_admin_token)
        return {"id": 0, "username": "legacy-token", "role": "legacy", "enabled": 1}
    raise HTTPException(status_code=401, detail="管理员会话已失效，请重新登录")


def require_admin_header(x_astra_admin_token: Any = None, x_astra_session: Any = None) -> dict[str, Any]:
    app_mod = sys.modules.get("astra_backend.app")
    session_tok = x_astra_session if isinstance(x_astra_session, str) else REQUEST_SESSION.get()
    admin_tok = x_astra_admin_token if isinstance(x_astra_admin_token, str) else None
    if app_mod and hasattr(app_mod, "require_admin_header") and app_mod.require_admin_header is not require_admin_header:
        try:
            return app_mod.require_admin_header(admin_tok, session_tok)
        except TypeError:
            return app_mod.require_admin_header(admin_tok)
    return current_admin(session_tok, admin_tok)


def require_superadmin(x_astra_session: Any = None) -> dict[str, Any]:
    app_mod = sys.modules.get("astra_backend.app")
    if app_mod and hasattr(app_mod, "require_superadmin") and app_mod.require_superadmin is not require_superadmin:
        return app_mod.require_superadmin(x_astra_session)
    session_tok = x_astra_session if isinstance(x_astra_session, str) else REQUEST_SESSION.get()
    auth_store = get_auth_store()
    user = auth_store.validate_session(session_tok)
    if not user:
        raise HTTPException(status_code=401, detail="管理员会话已失效，请重新登录")
    if user["role"] != "superadmin":
        raise HTTPException(status_code=403, detail="仅超级管理员可以执行此操作")
    return user


def is_loopback_request(request: Any) -> bool:
    """True only when the resolved real client IP is genuine loopback (never proxied internet)."""
    if request is None:
        return False
    raw_peer = str(getattr(getattr(request, "client", None), "host", "") or "").strip().lower()
    headers = getattr(request, "headers", None) or {}
    xff = str(headers.get("x-forwarded-for", "") or "").strip()
    x_real = str(headers.get("x-real-ip", "") or "").strip()
    if raw_peer == "testclient":
        if not xff and not x_real:
            return True
        candidate = xff.split(",")[-1].strip() if xff else x_real
    else:
        candidate = resolve_client_ip(request)
    if not candidate or candidate == "unknown":
        return False
    try:
        addr = ipaddress.ip_address(candidate)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        return bool(addr.is_loopback)
    except ValueError:
        return False


def verify_bootstrap_access(request: Any, x_astra_setup_token: str | None = None) -> None:
    """Guard first-run unauthenticated bootstrap routes against remote takeover."""
    if request is None:
        return
    ip = resolve_client_ip(request)
    allowed, retry_after = login_guard.check(ip)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="初始化尝试过于频繁，请稍后再试",
            headers={"Retry-After": str(retry_after)},
        )
    login_guard.note_attempt(ip)
    expected = (settings.setup_token or "").strip()
    if expected:
        supplied = str(x_astra_setup_token or "").strip()
        if not supplied or not hmac.compare_digest(supplied, expected):
            login_guard.note_failure(ip)
            raise HTTPException(status_code=403, detail="需要有效的 X-Astra-Setup-Token 才能执行首次初始化")
        return
    if not is_loopback_request(request):
        login_guard.note_failure(ip)
        raise HTTPException(
            status_code=403,
            detail="首次部署初始化仅限本机回环访问，或请先设置 ASTRA_SETUP_TOKEN 并通过 X-Astra-Setup-Token 提交",
        )


def read_json(filename: str, default: Any) -> Any:
    base_dir = DATA_DIR
    override_dir = env_str("ASTRA_DATA_DIR", "").strip()
    if override_dir and DATA_DIR == ROOT / "data":
        base_dir = Path(override_dir)
    path = base_dir / filename
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except json.JSONDecodeError as exc:
        # 损坏与缺失从此不同权——返回 default 保持服务不炸，
        # 但必须在日志吼出来。
        get_stderr_logger(__name__).critical(
            "[read_json] CRITICAL data/%s 损坏不可解析，已按默认值降级展示: %s",
            filename,
            exc,
        )
        return default
    except OSError as exc:
        get_stderr_logger(__name__).warning("[read_json] warn data/%s 读取失败: %s", filename, exc)
        return default


def script_state(script_name: str) -> dict[str, Any]:
    path = SCRIPTS_DIR / script_name
    return {"name": script_name, "exists": path.exists(), "path": str(path)}


def resolve_backend_log_name(logs_dir: Path) -> str:
    """Resolve the active backend log filename across watchdog (`astra_backend.log`) and direct uvicorn (`uvicorn.log`)."""
    candidates = ("astra_backend.log", "uvicorn.log")
    non_empty: list[tuple[float, str]] = []
    existing: list[tuple[float, str]] = []
    for name in candidates:
        cand = Path(logs_dir) / name
        try:
            st = cand.stat()
        except OSError as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            continue
        if not cand.is_file():
            continue
        mtime = float(st.st_mtime)
        existing.append((mtime, name))
        if st.st_size > 0:
            non_empty.append((mtime, name))
    if non_empty:
        non_empty.sort(key=lambda item: (item[0], -candidates.index(item[1])), reverse=True)
        return non_empty[0][1]
    if existing:
        existing.sort(key=lambda item: (item[0], -candidates.index(item[1])), reverse=True)
        return existing[0][1]
    return "uvicorn.log"
