"""网关（gateway）状态 / 投递重放 / 作业执行端点。

从 `routers/gateway.py` 按域拆出；URL/方法/处理器名/tags 一字未改。
"""
from __future__ import annotations

import subprocess
import sys
from typing import Any
from fastapi import Body, Header, HTTPException
from astra_backend.config import env_snapshot, refresh_settings
from astra_backend.audit import record as audit_record
from astra_backend.dependencies import ROOT, SCRIPTS_DIR, require_admin_header, require_superadmin
from astra_backend.i18n import http_error, request_locale, tr
from astra_backend.schemas import GatewayReplayRequest, TradingSessionUpdate
from astra_backend.time_utils import get_business_timezone_name, validate_timezone_name
from astra_backend.trading_session_store import (load_trading_session,
                                                 save_trading_session)
from scripts.trader.session import (coverage_estimate, normalize_session,
                                    normalize_windows, resolve_session)
from astra_gateway import __version__ as GATEWAY_VERSION
from astra_gateway.publisher import DB_PATH as GATEWAY_DB_PATH
from astra_gateway.scheduler import scheduler_snapshot
from astra_gateway.pidfile import process_running, read_pid
from astra_gateway.store import GatewayStore

from fastapi import APIRouter

router = APIRouter(tags=["gateway"])


@router.get("/api/v1/admin/gateway")
def gateway_status(x_astra_admin_token: str | None = Header(default=None), limit: int = 50) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token)
    store = GatewayStore(GATEWAY_DB_PATH)
    pid = read_pid()
    running = process_running(pid)
    return {"version": GATEWAY_VERSION, "running": running, "pid": pid or None, "stats": store.stats(), "event_health": store.event_health(), "deliveries": store.recent(limit), "scheduler": scheduler_snapshot(store)}


@router.post("/api/v1/admin/gateway/deliveries/{delivery_id}/replay")
def replay_gateway_delivery(delivery_id: int, payload: GatewayReplayRequest, x_astra_admin_token: str | None = Header(default=None), accept_language: str | None = Header(default=None)) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token)
    loc = request_locale(accept_language=accept_language)
    if payload.confirmation.strip().upper() != f"REPLAY {delivery_id}":
        raise http_error(400, "auth.unlock_phrase", locale=loc, expected=f"REPLAY {delivery_id}")
    store = GatewayStore(GATEWAY_DB_PATH)
    if not store.replay_dead(delivery_id):
        raise http_error(409, "gateway.replay_dead_only", locale=loc)
    audit_record("gateway.delivery.replay", "accepted", {"delivery_id": delivery_id})
    return {"accepted": True, "delivery_id": delivery_id, "status": "pending"}


@router.post("/api/v1/admin/gateway/jobs/{job_id}/run")
def run_gateway_job(
    job_id: str,
    payload: dict[str, Any] = Body(default={}),
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    allowed_jobs = {
        "self_improvement": {
            "script": "self_improvement_engine.py",
            "args": ["--force"],
            "timeout": 180,
            "label": "Self-improvement review" if loc == "en-US" else "自进化复盘",
        },
        "trader": {
            "script": "ai_factor_trader.py",
            "args": [],
            "timeout": 180,
            "label": "AI quantitative trading cycle" if loc == "en-US" else "AI量化主脑决策",
            # 手工触发「立即运行」携带 ASTRA_SESSION_FORCE=1，优先于交易时段闸门
            "env": {"ASTRA_SESSION_FORCE": "1"},
        },
        "factor_library": {
            "script": "factor_library.py",
            "args": [],
            "timeout": 120,
            "label": "Multi-factor matrix compute" if loc == "en-US" else "多因子矩阵计算",
        },
        "news": {
            "script": "news_sentiment_harvester.py",
            "args": [],
            "timeout": 120,
            "label": "Market news & sentiment harvest" if loc == "en-US" else "全网情绪抓取",
        },
        "daily_briefing": {
            "script": "daily_summary_and_backup.py",
            "args": [],
            "timeout": 180,
            "label": "Daily briefing & backup" if loc == "en-US" else "每日战报生成",
        },
    }
    job_cfg = allowed_jobs.get(job_id)
    if not job_cfg:
        raise http_error(404, "gateway.job_not_found", locale=loc, job_id=job_id)

    script_path = SCRIPTS_DIR / job_cfg["script"]
    if not script_path.exists():
        raise http_error(500, "gateway.script_missing", locale=loc, script_path=script_path)

    cmd = [sys.executable, str(script_path), *job_cfg["args"]]
    try:
        result = subprocess.run(
            cmd,
            cwd=ROOT,
            text=True,
            capture_output=True,
            timeout=job_cfg["timeout"],
            env={**env_snapshot(), **(job_cfg.get("env") or {})},
        )
    except subprocess.TimeoutExpired as exc:
        audit_record(
            f"gateway.job.{job_id}.run",
            "timeout",
            {"actor": actor.get("username", "admin"), "timeout": job_cfg["timeout"]},
        )
        raise http_error(504, "gateway.job_timeout", locale=loc, timeout=job_cfg["timeout"]) from exc

    audit_record(
        f"gateway.job.{job_id}.run",
        "success" if result.returncode == 0 else "failed",
        {"actor": actor.get("username", "admin"), "returncode": result.returncode},
    )
    if result.returncode != 0:
        err_detail = (
            result.stderr[-600:].strip()
            or result.stdout[-600:].strip()
            or tr("gateway.unknown_error", locale=loc)
        )
        raise http_error(502, "gateway.job_failed", locale=loc, code=result.returncode, detail=err_detail)

    return {
        "ok": True,
        "completed": True,
        "job_id": job_id,
        "detail": tr("gateway.job_completed", locale=loc, label=job_cfg["label"]),
        "output": result.stdout[-2000:],
    }


@router.get("/api/v1/admin/gateway/trading-session")
def trading_session_config(
    x_astra_admin_token: str | None = Header(default=None),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    """读取交易时段配置、当前实时状态与覆盖估算（与 scripts/trader/session.py 共用同一判定口径）。"""
    loc = request_locale(accept_language=accept_language)
    refresh_settings()
    require_admin_header(x_astra_admin_token)
    raw = load_trading_session()
    config, errors = normalize_session(raw)
    state = resolve_session(config)
    state["errors"] = [*errors, *state.get("errors", [])]
    return {
        **config,
        "state": state,
        "coverage": coverage_estimate(config),
        "timezone_note": tr("gateway.timezone_note", locale=loc, timezone=config["timezone"]),
        "restart_note": tr("gateway.session_restart_note", locale=loc),
    }


@router.put("/api/v1/admin/gateway/trading-session")
def update_trading_session(
    payload: TradingSessionUpdate,
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    """交易时段配置写入：先按运行时相同口径归一化校验，再落盘（非法输入返回 400 且不写入）。"""
    loc = request_locale(accept_language=accept_language)
    refresh_settings()
    require_superadmin(x_astra_session)

    if payload.mode_outside not in ("manage_only", "off"):
        raise http_error(400, "gateway.invalid_outside_mode", locale=loc, mode=payload.mode_outside)

    requested = [{"days": list(w.days), "start": w.start.strip(), "end": w.end.strip()}
                 for w in payload.windows]
    windows, errors = normalize_windows(requested)
    if errors:
        raise HTTPException(status_code=400, detail=("; " if loc == "en-US" else "；").join(errors))

    existing = load_trading_session()
    requested_tz = (payload.timezone or "").strip() or str(existing.get("timezone") or "").strip() or get_business_timezone_name()
    try:
        canonical_tz = validate_timezone_name(requested_tz)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    config, _ = normalize_session({
        "enabled": bool(payload.enabled),
        "mode_outside": payload.mode_outside,
        "timezone": canonical_tz,
        "windows": windows,
    })
    save_trading_session(config)
    audit_record("gateway.trading_session", "success",
                 {"enabled": config["enabled"], "mode_outside": config["mode_outside"],
                  "window_count": len(config["windows"]), "timezone": config["timezone"]})
    state = resolve_session(config)
    return {**config, "saved": True, "state": state, "coverage": coverage_estimate(config),
            "restart_note": tr("gateway.session_restart_note", locale=loc)}
