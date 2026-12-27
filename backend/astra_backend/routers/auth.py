"""Authentication and user management routes."""
from __future__ import annotations
from typing import Any
from fastapi import APIRouter, Header, HTTPException, Request

from astra_backend.audit import record as audit_record
from astra_backend.client_ip import client_ip as resolve_client_ip, user_agent as resolve_user_agent
from astra_backend import login_guard
from astra_backend.i18n import http_error, request_locale
from astra_backend.dependencies import (
    REQUEST_SESSION, app_attr, get_auth_store, current_admin, require_superadmin, verify_bootstrap_access,
)
from astra_backend.admin_auth import MAX_SESSION_SECONDS, SESSION_SECONDS
from astra_backend.schemas import (
    AdminLoginRequest,
    AdminCreateRequest,
    AdminPasswordRequest,
    AdminEnabledRequest,
    AdminUnlockRequest,
)

router = APIRouter(tags=["auth"])


@router.get("/api/v1/admin/auth/status")
def admin_auth_status() -> dict[str, Any]:
    return {
        "initialized": get_auth_store().has_users(),
        "mode": "account-password",
        "session_hours": SESSION_SECONDS // 3600,
    }


@router.post("/api/v1/admin/auth/init")
def admin_auth_init(
    request: Request,
    payload: AdminLoginRequest,
    x_astra_setup_token: str | None = Header(default=None, alias="X-Astra-Setup-Token"),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    """首次部署初始化：当且仅当数据库内没有任何管理员时，允许创建第一个超级管理员。"""
    loc = request_locale(request, accept_language=accept_language)
    auth_store = get_auth_store()
    if auth_store.has_users():
        raise http_error(403, "auth.already_initialized", locale=loc)
    verify_bootstrap_access(request, x_astra_setup_token)
    ip = resolve_client_ip(request)
    ua = resolve_user_agent(request)
    rec_audit = app_attr("audit_record", audit_record)
    try:
        user = auth_store.create_user(payload.username.strip(), payload.password, role="superadmin")
        result = auth_store.login(payload.username.strip(), payload.password, ip=ip, user_agent=ua)
    except Exception as exc:
        rec_audit("admin.init", "failed", {"username": payload.username, "error": str(exc)}, ip=ip, user_agent=ua)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    rec_audit("admin.init", "success", {"username": user["username"]}, ip=ip, user_agent=ua)
    return result


@router.post("/api/v1/admin/login", include_in_schema=False)
@router.post("/api/v1/admin/auth/login")
def admin_login(request: Request, payload: AdminLoginRequest, accept_language: str | None = Header(default=None)) -> dict[str, Any]:
    loc = request_locale(request, accept_language=accept_language)
    ip = resolve_client_ip(request)
    ua = resolve_user_agent(request)
    rec_audit = app_attr("audit_record", audit_record)

    allowed, retry_after = login_guard.check(ip)
    if not allowed:
        rec_audit("admin.login", "rate_limited", {"username": payload.username, "ip": ip},
                  ip=ip, user_agent=ua)
        raise http_error(
            429,
            "auth.rate_limited",
            locale=loc,
            headers={"Retry-After": str(retry_after)},
            retry_after=retry_after,
        )

    login_guard.note_attempt(ip)
    try:
        result = get_auth_store().login(payload.username, payload.password, ip=ip, user_agent=ua)
    except PermissionError as exc:
        login_guard.note_failure(ip)
        rec_audit("admin.login", "failed", {"username": payload.username, "ip": ip},
                  ip=ip, user_agent=ua)
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    rec_audit("admin.login", "success", {"username": result["user"]["username"]},
              ip=ip, user_agent=ua)
    return result


@router.post("/api/v1/admin/logout", include_in_schema=False)
@router.post("/api/v1/admin/auth/logout")
def admin_logout(request: Request, x_astra_session: str | None = Header(default=None)) -> dict[str, Any]:
    auth_store = get_auth_store()
    rec_audit = app_attr("audit_record", audit_record)
    token = x_astra_session or REQUEST_SESSION.get() or ""
    user = auth_store.validate_session(token)
    auth_store.logout(token)
    if user:
        rec_audit("admin.logout", "success", {"username": user["username"]},
                  ip=resolve_client_ip(request), user_agent=resolve_user_agent(request))
    return {"logged_out": True}


@router.get("/api/v1/admin/auth/sessions")
def admin_auth_sessions(x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict[str, Any]:
    token = x_astra_session or REQUEST_SESSION.get() or ""
    user = current_admin(token, None)
    if user.get("role") == "legacy":
        raise HTTPException(status_code=401, detail="需要账号密码登录")
    return {
        "sessions": get_auth_store().list_user_sessions(int(user["id"]), current_token=token),
        "session_hours": SESSION_SECONDS // 3600,
        "max_session_hours": MAX_SESSION_SECONDS // 3600,
    }


@router.post("/api/v1/admin/auth/logout-all")
def admin_logout_all(
    request: Request,
    keep_current: bool = False,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    token = x_astra_session or REQUEST_SESSION.get() or ""
    user = current_admin(token, None)
    if user.get("role") == "legacy":
        raise HTTPException(status_code=401, detail="需要账号密码登录")
    revoked = get_auth_store().revoke_other_sessions(
        int(user["id"]),
        keep_token=token if keep_current else "",
    )
    app_attr("audit_record", audit_record)(
        "admin.logout_all",
        "success",
        {"username": user["username"], "keep_current": keep_current, "revoked": revoked},
        ip=resolve_client_ip(request),
        user_agent=resolve_user_agent(request),
    )
    return {"logged_out": not keep_current, "revoked": revoked}


@router.get("/api/v1/admin/auth/me")
def admin_me(x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"), accept_language: str | None = Header(default=None)) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    user = current_admin(x_astra_session, None)
    if user.get("role") == "legacy":
        raise http_error(401, "auth.password_login_required", locale=loc)
    return {"user": user}


@router.get("/api/v1/admin/users")
def admin_users(x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict[str, Any]:
    actor = require_superadmin(x_astra_session)
    return {"users": get_auth_store().list_users(), "current_user_id": actor["id"]}


@router.post("/api/v1/admin/users")
def create_admin_user(payload: AdminCreateRequest, x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict[str, Any]:
    actor = require_superadmin(x_astra_session)
    rec_audit = app_attr("audit_record", audit_record)
    try:
        user = get_auth_store().create_user(payload.username, payload.password, payload.role)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    rec_audit("admin.user.create", "success", {"actor": actor["username"], "username": user["username"], "role": user["role"]})
    return {"created": user}


@router.put("/api/v1/admin/users/{user_id}/enabled")
def update_admin_enabled(user_id: int, payload: AdminEnabledRequest, x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict[str, Any]:
    actor = require_superadmin(x_astra_session)
    rec_audit = app_attr("audit_record", audit_record)
    auth_store = get_auth_store()
    try:
        auth_store.set_enabled(user_id, payload.enabled, actor["id"])
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    rec_audit("admin.user.enabled", "success", {"actor": actor["username"], "user_id": user_id, "enabled": payload.enabled})
    return {"user": auth_store.get_user(user_id)}


@router.post("/api/v1/admin/users/{user_id}/unlock")
def unlock_admin_user(user_id: int, payload: AdminUnlockRequest, x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"), accept_language: str | None = Header(default=None)) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    actor = require_superadmin(x_astra_session)
    rec_audit = app_attr("audit_record", audit_record)
    expected = f"UNLOCK ADMIN {user_id}"
    if payload.confirmation.strip().upper() != expected:
        raise http_error(400, "auth.unlock_phrase", locale=loc, expected=expected)
    auth_store = get_auth_store()
    try:
        auth_store.unlock_user(user_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    rec_audit("admin.user.unlock", "success", {"actor": actor["username"], "user_id": user_id})
    return {"user": auth_store.get_user(user_id)}


@router.put("/api/v1/admin/users/{user_id}/password")
def update_admin_password(user_id: int, payload: AdminPasswordRequest, x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"), accept_language: str | None = Header(default=None)) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    actor = current_admin(x_astra_session, None)
    rec_audit = app_attr("audit_record", audit_record)
    auth_store = get_auth_store()
    if actor.get("role") == "legacy":
        raise http_error(401, "auth.password_login_required", locale=loc)
    if actor["id"] != user_id and actor["role"] != "superadmin":
        raise http_error(403, "auth.self_password_only", locale=loc)
    if actor["id"] == user_id and not auth_store.verify_password(actor["id"], payload.current_password):
        raise http_error(403, "auth.invalid_current_password", locale=loc)
    try:
        auth_store.change_password(user_id, payload.new_password)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    rec_audit("admin.password.update", "success", {"actor": actor["username"], "user_id": user_id})
    return {"changed": True, "reauthenticate": True}
