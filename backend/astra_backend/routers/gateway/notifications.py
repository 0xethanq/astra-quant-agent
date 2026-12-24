"""通知配置、诊断、QQ 绑定与通知计划端点。

从 `routers/gateway.py` 按域拆出；URL/方法/处理器名/tags 一字未改。
"""
from __future__ import annotations

import hmac
import ipaddress
import logging
import time
from typing import Any
from fastapi import Body, Header, HTTPException, Request
from astra_backend.config import refresh_settings
from astra_backend.settings_store import update_env, remove_env, mask, mask_url, is_masked
from astra_gateway.secrets import save_secrets
from astra_backend.audit import record as audit_record
from astra_backend.i18n import http_error, request_locale, tr
from astra_backend.notifications import _env as notification_env, diagnose_channel, test_channel
from astra_backend.dependencies import app_attr, is_loopback_request, require_admin_header, require_superadmin
from astra_backend.schemas import NotificationConfigUpdate, QQOpenIDCaptureStartRequest, NotificationTestRequest, NotificationScheduleUpdate
from astra_backend.schedule_store import load_schedule, save_schedule

from fastapi import APIRouter

router = APIRouter(tags=["gateway"])


@router.get("/api/v1/admin/notifications")
def admin_notifications(x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"), x_astra_admin_token: str | None = Header(default=None)) -> dict[str, Any]:
    """读取全部通知频道配置（嵌套结构 + 凭证字段脱敏）。"""
    refresh_settings()
    require_admin_header(x_astra_admin_token, x_astra_session)
    env = notification_env()
    return {
        "webhook": {"enabled": env.get("ASTRA_NOTIFY_WEBHOOK_ENABLED", "0") == "1", "url": mask_url(env.get("ASTRA_NOTIFICATION_WEBHOOK", ""))},
        "discord": {"enabled": env.get("ASTRA_NOTIFY_DISCORD_ENABLED", "0") == "1", "webhook": mask_url(env.get("ASTRA_DISCORD_WEBHOOK", ""))},
        "slack": {"enabled": env.get("ASTRA_NOTIFY_SLACK_ENABLED", "0") == "1", "webhook": mask_url(env.get("ASTRA_SLACK_WEBHOOK", ""))},
        "wechat": {"enabled": env.get("ASTRA_NOTIFY_WECHAT_ENABLED", "0") == "1", "webhook": mask_url(env.get("ASTRA_WECHAT_WEBHOOK", ""))},
        "feishu": {"enabled": env.get("ASTRA_NOTIFY_FEISHU_ENABLED", "0") == "1", "webhook": mask_url(env.get("ASTRA_FEISHU_WEBHOOK", "")), "secret": mask(env.get("ASTRA_FEISHU_SECRET", ""))},
        "dingtalk": {"enabled": env.get("ASTRA_NOTIFY_DINGTALK_ENABLED", "0") == "1", "webhook": mask_url(env.get("ASTRA_DINGTALK_WEBHOOK", "")), "secret": mask(env.get("ASTRA_DINGTALK_SECRET", ""))},
        "telegram": {"enabled": env.get("ASTRA_NOTIFY_TELEGRAM_ENABLED", "0") == "1", "bot_token": mask(env.get("ASTRA_TELEGRAM_BOT_TOKEN", "")), "chat_id": env.get("ASTRA_TELEGRAM_CHAT_ID", ""), "api_base": env.get("ASTRA_TELEGRAM_API_BASE", "")},
        "qq": {"enabled": env.get("ASTRA_NOTIFY_QQ_ENABLED", "0") == "1", "app_id": env.get("ASTRA_QQ_APP_ID", ""), "client_secret": mask(env.get("ASTRA_QQ_CLIENT_SECRET", "")), "openid": env.get("ASTRA_QQ_OPENID", "")},
    }


@router.put("/api/v1/admin/notifications")
def admin_update_notifications(
    payload: NotificationConfigUpdate,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    refresh_settings()
    require_superadmin(x_astra_session)
    current_env = notification_env()

    # 前端回传的掩码占位串视为未改动，跳过写回（保留加密库原值）
    for _mf in ("webhook_url", "discord_webhook", "slack_webhook", "wechat_webhook", "feishu_webhook", "feishu_secret", "dingtalk_webhook", "dingtalk_secret", "telegram_bot_token", "qq_client_secret"):
        _mv = getattr(payload, _mf, None)
        if _mv is not None and is_masked(_mv):
            setattr(payload, _mf, None)

    env_update = {}
    if payload.webhook_url is not None:
        env_update["ASTRA_NOTIFICATION_WEBHOOK"] = payload.webhook_url.strip()
    if payload.discord_webhook is not None:
        env_update["ASTRA_DISCORD_WEBHOOK"] = payload.discord_webhook.strip()
    if payload.slack_webhook is not None:
        env_update["ASTRA_SLACK_WEBHOOK"] = payload.slack_webhook.strip()
    if payload.wechat_webhook is not None:
        env_update["ASTRA_WECHAT_WEBHOOK"] = payload.wechat_webhook.strip()
    if payload.feishu_webhook is not None:
        env_update["ASTRA_FEISHU_WEBHOOK"] = payload.feishu_webhook.strip()
    if payload.feishu_secret is not None:
        env_update["ASTRA_FEISHU_SECRET"] = payload.feishu_secret.strip()
    if payload.dingtalk_webhook is not None:
        env_update["ASTRA_DINGTALK_WEBHOOK"] = payload.dingtalk_webhook.strip()
    if payload.dingtalk_secret is not None:
        env_update["ASTRA_DINGTALK_SECRET"] = payload.dingtalk_secret.strip()
    if payload.telegram_bot_token is not None:
        env_update["ASTRA_TELEGRAM_BOT_TOKEN"] = payload.telegram_bot_token.strip()
    if payload.telegram_chat_id is not None:
        env_update["ASTRA_TELEGRAM_CHAT_ID"] = payload.telegram_chat_id.strip()
    if payload.telegram_api_base is not None:
        env_update["ASTRA_TELEGRAM_API_BASE"] = payload.telegram_api_base.strip()
    if payload.qq_app_id is not None:
        env_update["ASTRA_QQ_APP_ID"] = payload.qq_app_id.strip()
    if payload.qq_client_secret is not None:
        env_update["ASTRA_QQ_CLIENT_SECRET"] = payload.qq_client_secret.strip()
    if payload.qq_openid is not None:
        env_update["ASTRA_QQ_OPENID"] = payload.qq_openid.strip()

    readiness = {
        "qq": bool((payload.qq_app_id or current_env.get("ASTRA_QQ_APP_ID")) and (payload.qq_openid or current_env.get("ASTRA_QQ_OPENID"))),
        "telegram": bool((payload.telegram_bot_token or current_env.get("ASTRA_TELEGRAM_BOT_TOKEN")) and payload.telegram_chat_id),
        "wechat": bool(payload.wechat_webhook or current_env.get("ASTRA_WECHAT_WEBHOOK")),
        "feishu": bool(payload.feishu_webhook or current_env.get("ASTRA_FEISHU_WEBHOOK")),
        "dingtalk": bool(payload.dingtalk_webhook or current_env.get("ASTRA_DINGTALK_WEBHOOK")),
        "webhook": bool(payload.webhook_url or current_env.get("ASTRA_NOTIFICATION_WEBHOOK")),
        "discord": bool(payload.discord_webhook or current_env.get("ASTRA_DISCORD_WEBHOOK")),
        "slack": bool(payload.slack_webhook or current_env.get("ASTRA_SLACK_WEBHOOK")),
    }

    loc = request_locale(accept_language=accept_language)
    warnings = []
    eff_qq = payload.qq_enabled
    if payload.qq_enabled and not readiness["qq"]:
        eff_qq = False
        warnings.append(tr("notify.qq_missing_warning", locale=loc))

    eff_tg = payload.telegram_enabled
    if payload.telegram_enabled and not readiness["telegram"]:
        eff_tg = False
        warnings.append(tr("notify.tg_missing_warning", locale=loc))

    eff_wx = payload.wechat_enabled
    if payload.wechat_enabled and not readiness["wechat"]:
        eff_wx = False
        warnings.append(tr("notify.wx_missing_warning", locale=loc))

    eff_fs = payload.feishu_enabled
    if payload.feishu_enabled and not readiness["feishu"]:
        eff_fs = False
        warnings.append(tr("notify.fs_missing_warning", locale=loc))

    eff_dt = payload.dingtalk_enabled
    if payload.dingtalk_enabled and not readiness["dingtalk"]:
        eff_dt = False
        warnings.append(tr("notify.dt_missing_warning", locale=loc))

    eff_wh = payload.webhook_enabled
    if payload.webhook_enabled and not readiness["webhook"]:
        eff_wh = False
        warnings.append(tr("notify.wh_missing_warning", locale=loc))

    eff_dc = payload.discord_enabled
    if payload.discord_enabled and not readiness["discord"]:
        eff_dc = False
        warnings.append(tr("notify.discord_missing_warning", locale=loc))

    eff_sl = payload.slack_enabled
    if payload.slack_enabled and not readiness["slack"]:
        eff_sl = False
        warnings.append(tr("notify.slack_missing_warning", locale=loc))

    env_update.update({
        "ASTRA_NOTIFY_WEBHOOK_ENABLED": "1" if eff_wh else "0",
        "ASTRA_NOTIFY_DISCORD_ENABLED": "1" if eff_dc else "0",
        "ASTRA_NOTIFY_SLACK_ENABLED": "1" if eff_sl else "0",
        "ASTRA_NOTIFY_WECHAT_ENABLED": "1" if eff_wx else "0",
        "ASTRA_NOTIFY_FEISHU_ENABLED": "1" if eff_fs else "0",
        "ASTRA_NOTIFY_DINGTALK_ENABLED": "1" if eff_dt else "0",
        "ASTRA_NOTIFY_TELEGRAM_ENABLED": "1" if eff_tg else "0",
        "ASTRA_NOTIFY_QQ_ENABLED": "1" if eff_qq else "0",
    })

    # 与 toggle 对称：敏感字段写入加密凭证库并从 .env 移除，.env 仅保留开关与非敏感 ID
    _secrets_put = {}
    for _attr, _key in (("webhook_url", "ASTRA_NOTIFICATION_WEBHOOK"),
                        ("discord_webhook", "ASTRA_DISCORD_WEBHOOK"),
                        ("slack_webhook", "ASTRA_SLACK_WEBHOOK"),
                        ("wechat_webhook", "ASTRA_WECHAT_WEBHOOK"),
                        ("feishu_webhook", "ASTRA_FEISHU_WEBHOOK"),
                        ("feishu_secret", "ASTRA_FEISHU_SECRET"),
                        ("dingtalk_webhook", "ASTRA_DINGTALK_WEBHOOK"),
                        ("dingtalk_secret", "ASTRA_DINGTALK_SECRET"),
                        ("telegram_bot_token", "ASTRA_TELEGRAM_BOT_TOKEN"),
                        ("qq_client_secret", "ASTRA_QQ_CLIENT_SECRET")):
        _val = getattr(payload, _attr, None)
        if _val:
            _secrets_put[_key] = _val.strip()
            env_update.pop(_key, None)
    if _secrets_put:
        save_secrets(_secrets_put)
        remove_env(list(_secrets_put))
    for _k in [k for k, v in env_update.items() if not v.strip()]:
        remove_env({_k})
        del env_update[_k]

    update_env(env_update)
    refresh_settings()

    audit_record("notifications.update", "success", {
        "webhook": eff_wh,
        "discord": eff_dc,
        "slack": eff_sl,
        "wechat": eff_wx,
        "feishu": eff_fs,
        "dingtalk": eff_dt,
        "telegram": eff_tg,
        "qq": eff_qq,
        "warnings": warnings,
    })
    if warnings:
        sep = "; " if loc == "en-US" else "；"
        msg = tr("notify.saved_with_warnings", locale=loc, warnings=sep.join(warnings))
    else:
        msg = tr("notify.saved_ok", locale=loc)
    return {"saved": True, "message": msg, "warnings": warnings}


@router.post("/api/v1/admin/notifications/diagnose")
def diagnose_notification(payload: NotificationTestRequest, x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"), x_astra_admin_token: str | None = Header(default=None)) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token, x_astra_session)
    fn_diag = app_attr("diagnose_channel", diagnose_channel)
    result = fn_diag(payload.channel)
    audit_record("notifications.diagnose", "completed", {"channel": payload.channel, "status": result.get("status")})
    return {"channel": payload.channel, "result": result, "sent": False}


@router.post("/api/v1/admin/notifications/test")
def send_notification_test(payload: NotificationTestRequest, x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"), accept_language: str | None = Header(default=None)) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    refresh_settings()
    require_superadmin(x_astra_session)
    if payload.confirmation.strip().upper() != f"SEND TEST {payload.channel.upper()}":
        raise http_error(400, "notify.test_confirm_phrase", locale=loc, channel=payload.channel.upper())
    fn_test = app_attr("test_channel", test_channel)
    result = fn_test(payload.channel)
    audit_record("notifications.test", "completed", {"channel": payload.channel, "result": result})
    return {"channel": payload.channel, "result": result, "sent": True, "meaning": tr("notify.test_meaning", locale=loc)}


@router.post("/api/v1/admin/notifications/qq/capture-openid/start")
def qq_capture_openid_start(payload: QQOpenIDCaptureStartRequest | None = None, x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"), accept_language: str | None = Header(default=None)) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    refresh_settings()
    require_superadmin(x_astra_session)
    from astra_backend.qq_bind import start_openid_capture
    app_id = payload.app_id if payload else None
    secret = payload.client_secret if payload else None
    timeout = payload.timeout if payload else 60
    try:
        res = start_openid_capture(app_id=app_id, client_secret=secret, timeout=timeout)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise http_error(502, "notify.qq_listen_failed", locale=loc, error=exc) from exc
    audit_record("qq.capture_openid.start", "success", {"capture_id": res.get("capture_id"), "app_id": res.get("app_id")})
    return res


@router.get("/api/v1/admin/notifications/qq/capture-openid/{capture_id}")
def qq_capture_openid_poll(capture_id: str, x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict[str, Any]:
    refresh_settings()
    require_superadmin(x_astra_session)
    from astra_backend.qq_bind import poll_openid_capture
    res = poll_openid_capture(capture_id)
    if res.get("status") == "captured":
        audit_record("qq.capture_openid.complete", "success", {"capture_id": capture_id, "openid": res.get("openid")})
    return res


@router.post("/api/v1/admin/notifications/qq/bind/start")
def qq_bind_start(x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"), accept_language: str | None = Header(default=None)) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    refresh_settings()
    require_superadmin(x_astra_session)
    from astra_backend.qq_bind import create_bind_task
    try:
        task = create_bind_task()
    except Exception as exc:
        audit_record("qq.bind.start", "failed", {"error": str(exc)[:200]})
        raise http_error(502, "notify.qq_bind_failed", locale=loc, error=exc) from exc
    qr_data_uri = ""
    try:
        import segno
        qr_data_uri = segno.make(task["connect_url"], error="M").png_data_uri(scale=6, border=2)
    except Exception as exc:
        logging.getLogger(__name__).debug("QR data URI generation unavailable: %s", exc)
    audit_record("qq.bind.start", "success", {"task_id": task["task_id"]})
    return {"task_id": task["task_id"], "qr_data_uri": qr_data_uri, "connect_url": task["connect_url"], "expires_in": task["expires_in"]}


@router.get("/api/v1/admin/notifications/qq/bind/{task_id}")
def qq_bind_poll(task_id: str, x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict[str, Any]:
    refresh_settings()
    require_superadmin(x_astra_session)
    from astra_backend.qq_bind import poll_bind_task
    try:
        result = poll_bind_task(task_id)
    except RuntimeError as exc:
        raise HTTPException(status_code=410, detail=str(exc)) from exc
    if result["status"] == "bound" or result["status"] == "awaiting_message":
        audit_record("qq.bind.complete", "success", {"app_id": result["app_id"], "status": result["status"], "openid_present": bool(result.get("openid"))})
    return result


@router.get("/api/v1/admin/notifications/schedule")
def notification_schedule(x_astra_admin_token: str | None = Header(default=None), accept_language: str | None = Header(default=None)) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    refresh_settings()
    require_admin_header(x_astra_admin_token)
    schedule = load_schedule()
    return {
        **schedule,
        "event_notifications": tr("notify.schedule_event_note", locale=loc),
        "restart_note": tr("notify.schedule_restart_note", locale=loc),
    }


@router.put("/api/v1/admin/notifications/schedule")
def update_notification_schedule(payload: NotificationScheduleUpdate, x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"), accept_language: str | None = Header(default=None)) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    normalized: list[str] = []
    for value in payload.briefing_times:
        value = value.strip()
        try:
            parsed = time.strptime(value, "%H:%M")
        except ValueError as exc:
            raise http_error(400, "notify.invalid_hhmm", locale=loc, value=value) from exc
        canonical = f"{parsed.tm_hour:02d}:{parsed.tm_min:02d}"
        if canonical not in normalized:
            normalized.append(canonical)
    normalized.sort()
    schedule = load_schedule()
    if payload.timezone is not None and str(payload.timezone).strip():
        from astra_backend.time_utils import validate_timezone_name
        try:
            schedule["timezone"] = validate_timezone_name(payload.timezone)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    schedule["briefing_times"] = normalized
    save_schedule(schedule)
    tz_label = schedule.get("timezone", "UTC")
    audit_record("notifications.schedule", "success", {"actor": actor.get("username", "admin") if isinstance(actor, dict) else "admin", "briefing_times": normalized, "timezone": tz_label})
    return {**schedule, "saved": True, "restart_note": tr("notify.schedule_restart_note", locale=loc)}


def _is_internal_client_ip(host: str | None) -> bool:
    if not host:
        return False
    raw = str(host).strip().lower()
    if raw in {"localhost", "testclient"}:
        return True
    try:
        addr = ipaddress.ip_address(raw)
        return bool(addr.is_loopback or addr.is_private)
    except ValueError:
        return False


@router.get("/api/v1/admin/notifications/ops-alerts")
def admin_ops_alerts_status(
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    x_astra_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    """Read-only status of the built-in operational SLO alert rules."""
    refresh_settings()
    require_admin_header(x_astra_admin_token, x_astra_session)
    from astra_backend.ops_alerts import run_ops_alert_evaluation
    return run_ops_alert_evaluation(notify=False)


@router.post("/api/v1/gateway/alertmanager-webhook")
def alertmanager_webhook_bridge(
    request: Request,
    payload: dict[str, Any] = Body(default={}),
    authorization: str | None = Header(default=None),
    x_alertmanager_token: str | None = Header(default=None, alias="X-Alertmanager-Token"),
) -> dict[str, Any]:
    """Bridge Prometheus Alertmanager v4 webhook alerts into AstraQuant's 6 notification channels."""
    refresh_settings()
    env = notification_env()
    expected_token = str(env.get("ASTRA_ALERTMANAGER_WEBHOOK_TOKEN") or "").strip()
    if expected_token:
        supplied = ""
        if authorization and authorization.lower().startswith("bearer "):
            supplied = authorization[7:].strip()
        elif x_alertmanager_token:
            supplied = x_alertmanager_token.strip()
        if not supplied or not hmac.compare_digest(supplied, expected_token):
            raise http_error(403, "notify.alertmanager_forbidden", locale=request_locale(request))
    else:
        if not is_loopback_request(request):
            raise http_error(403, "notify.alertmanager_loopback", locale=request_locale(request))

    from astra_backend.ops_alerts import format_alertmanager_webhook
    from astra_gateway.publisher import publish as gateway_publish

    entries = format_alertmanager_webhook(payload if isinstance(payload, dict) else {})
    event_ids: list[str] = []
    for entry in entries:
        event_ids.append(
            gateway_publish(
                event_type=entry["event_type"],
                title=entry["title"],
                message=entry["message"],
                payload=entry["payload"],
                priority=int(entry["priority"]),
            )
        )
    audit_record("gateway.alertmanager.webhook", "accepted", {"processed": len(event_ids)})
    return {"accepted": True, "processed": len(event_ids), "event_ids": event_ids}
