"""System health, readiness, metrics, public status, and agent/plugin summary routes."""
from __future__ import annotations

import hmac
import time
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from astra_backend.config import env_str, load_gateway_env, refresh_settings, settings
from astra_backend.dependencies import (
    DATA_DIR,
    REQUEST_SESSION,
    ROOT,
    admin_auth as _default_admin_auth,
    read_json as _default_read_json,
    require_admin_header as _default_require_admin_header,
    script_state as _default_script_state,
)
from astra_backend.editions import edition_public_payload, get_edition
from astra_backend.i18n import request_locale, tr
from astra_backend.routers.system._shared import sys_attr
from astra_backend.version import __version__, get_version
from astra_gateway.agents import agent_statuses
from astra_gateway.plugins import plugin_statuses
from astra_gateway.publisher import DB_PATH as GATEWAY_DB_PATH
from astra_gateway.secrets import status as secret_store_status
from astra_gateway.store import GatewayStore

router = APIRouter(tags=["system"])


def file_health(filename: str, expected_interval: int) -> dict[str, Any]:
    path = sys_attr("DATA_DIR", DATA_DIR) / filename
    if not path.exists():
        return {"name": filename, "exists": False, "age_seconds": None, "fresh": False}
    age = max(0, int(time.time() - path.stat().st_mtime))
    return {
        "name": filename,
        "exists": True,
        "age_seconds": age,
        "fresh": age <= expected_interval * 2,
        "bytes": path.stat().st_size,
    }


def log_tail(filename: str, lines: int = 30, locale: str | None = None) -> str:
    path = sys_attr("ROOT", ROOT) / "logs" / filename
    if not path.exists():
        return tr("system.no_logs", locale=locale)
    content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(content[-max(1, min(lines, 200)):])


def decision_summary() -> list[dict[str, Any]]:
    raw = sys_attr("read_json", _default_read_json)("ai_brain_decisions.json", {})
    result = []
    if isinstance(raw, dict):
        for inst_id, item in raw.items():
            decision = item.get("decision", {}) if isinstance(item, dict) else {}
            result.append({
                "instId": inst_id,
                "action": decision.get("action", "WAIT"),
                "confidence": decision.get("confidence", 0),
                "summary": decision.get("summary_reason", ""),
                "updated_at": item.get("time_str", "") if isinstance(item, dict) else "",
            })
    return result


@router.get("/api/v1/system/edition")
def system_edition() -> dict[str, Any]:
    """Public read-only metadata for the active AstraQuant edition."""
    payload = edition_public_payload()
    payload["version"] = __version__
    return payload


@router.get("/api/v1/health")
def health(accept_language: str | None = Header(default=None)) -> dict[str, Any]:
    sys_attr("refresh_settings", refresh_settings)()
    active_settings = sys_attr("settings", settings)
    edition = sys_attr("get_edition", get_edition)()
    venue_ready = (
        bool(active_settings.okx_api_key and active_settings.okx_secret_key and active_settings.okx_passphrase)
        if edition.requires_passphrase
        else bool(active_settings.okx_api_key and active_settings.okx_secret_key)
    )
    _llm_base = (
        active_settings.llm_base_url
        or env_str("LLM_BASE_URL")
        or env_str("OPENAI_BASE_URL")
        or ""
    )
    try:
        _host = sys_attr("urlparse", urlparse)(_llm_base).hostname or ""
    except ValueError:
        _host = ""
    _session_tok = REQUEST_SESSION.get()
    _authed_admin = False
    if _session_tok:
        try:
            _authed_admin = bool(sys_attr("admin_auth", _default_admin_auth).validate_session(_session_tok))
        except Exception:
            _authed_admin = False
    _exposed_host = _host if (_authed_admin and _host) else ("CONFIGURED" if _host else "NOT_CONFIGURED")
    creds = {
        "venue_configured": venue_ready,
        f"{edition.venue}_configured": venue_ready,
        "llm_configured": bool(active_settings.llm_api_key) and active_settings.llm_api_key != "your_llm_api_key_here",
        "simulated_trading": active_settings.okx_simulated,
    }
    return {
        "service": "astra-standalone-backend",
        "edition": edition.venue,
        "version": __version__,
        "status": "ok",
        "timestamp": int(time.time()),
        "credentials": creds,
        "data_flow": {
            "llm_endpoint_host": _exposed_host,
            "note": tr("system.data_flow_note", locale=request_locale(accept_language=accept_language)),
        },
    }


@router.get("/api/v1/healthz")
def healthz() -> dict[str, Any]:
    """Lightweight liveness probe."""
    return {"status": "ok", "version": __version__, "timestamp": int(time.time())}


@router.get("/api/v1/readyz")
def readyz() -> Any:
    """Readiness probe checking SQLite control-plane & gateway store reachability."""
    checks: dict[str, str] = {}
    ready = True
    try:
        sys_attr("admin_auth", _default_admin_auth).has_users()
        checks["admin_db"] = "ok"
    except Exception as exc:
        checks["admin_db"] = f"error: {type(exc).__name__}"
        ready = False
    try:
        sys_attr("GatewayStore", GatewayStore)(sys_attr("GATEWAY_DB_PATH", GATEWAY_DB_PATH)).job_runs(limit=1)
        checks["gateway_db"] = "ok"
    except Exception as exc:
        checks["gateway_db"] = f"error: {type(exc).__name__}"
        ready = False
    payload = {"status": "ready" if ready else "not_ready", "version": __version__, "checks": checks}
    if not ready:
        return JSONResponse(status_code=503, content=payload)
    return payload


@router.get("/api/v1/status")
def status() -> dict[str, Any]:
    # 无鉴权公开端点仅返回版本与脚本存在性概览，不暴露持仓、决策明细或服务器绝对路径
    fn_state = sys_attr("script_state", _default_script_state)
    def _public_script(name: str) -> dict[str, Any]:
        item = fn_state(name)
        return {k: v for k, v in item.items() if k != "path"} if isinstance(item, dict) else {"name": name}
    return {
        "version": sys_attr("get_version", get_version)(),
        "mode": "read_only_control_plane",
        "scripts": [
            _public_script("ai_factor_trader.py"),
            _public_script("ai_brain_trader.py"),
            _public_script("daemon_web_sync.py"),
            _public_script("self_improvement_engine.py"),
            _public_script("nightly_backup_and_clean.py"),
        ],
    }


@router.get("/api/v1/admin/health-center")
def admin_health_center(
    request: Request,
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> JSONResponse:
    sys_attr("require_admin_header", _default_require_admin_header)(x_astra_admin_token, x_astra_session)
    if request.query_params:
        raise HTTPException(status_code=422, detail="Unexpected query parameters")
    from astra_backend.health_center import health_snapshot

    return JSONResponse(health_snapshot(), headers={"Cache-Control": "no-store"})


@router.get("/api/v1/admin/metrics")
def admin_metrics(
    format: str = "prometheus",
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    authorization: str | None = Header(default=None),
):
    """Expose metrics to an administrator session or a dedicated scrape credential."""
    if isinstance(authorization, str):
        scheme, _, token = authorization.partition(" ")
        expected = str(load_gateway_env()["metrics_token"])
        if (
            scheme.lower() != "bearer"
            or not expected
            or not hmac.compare_digest(token.encode(), expected.encode())
        ):
            raise HTTPException(status_code=401, detail="Metrics bearer token is invalid")
    else:
        sys_attr("require_admin_header", _default_require_admin_header)(x_astra_admin_token, x_astra_session)
    from astra_backend import metrics as metrics_mod

    snapshot = metrics_mod.build_snapshot()
    if str(format or "").strip().lower() == "json":
        return snapshot
    return PlainTextResponse(
        metrics_mod.render_prometheus(snapshot),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


@router.get("/api/v1/admin/agents")
def admin_agents(x_astra_admin_token: str | None = Header(default=None)) -> dict[str, Any]:
    sys_attr("refresh_settings", refresh_settings)()
    sys_attr("require_admin_header", _default_require_admin_header)(x_astra_admin_token)
    store = sys_attr("GatewayStore", GatewayStore)(sys_attr("GATEWAY_DB_PATH", GATEWAY_DB_PATH))
    return {
        "agents": sys_attr("agent_statuses", agent_statuses)(store.job_runs(100)),
        "model_stats": store.model_stats(),
        "model_calls": store.model_calls(50),
        "prompt_policy": "交易主脑和自进化均由 Python 直接构造并传输提示词；Gateway 只记录无内容遥测。",
        "secret_store": sys_attr("secret_store_status", secret_store_status)(),
    }


@router.get("/api/v1/admin/plugins")
def admin_plugins(x_astra_admin_token: str | None = Header(default=None)) -> dict[str, Any]:
    sys_attr("refresh_settings", refresh_settings)()
    sys_attr("require_admin_header", _default_require_admin_header)(x_astra_admin_token)
    return {
        "plugins": sys_attr("plugin_statuses", plugin_statuses)(),
        "installation_policy": "builtin-only",
        "reason": "实盘控制面不允许远程上传或执行任意插件代码",
    }
