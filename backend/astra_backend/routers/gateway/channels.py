"""通知渠道开关端点（`/api/v1/admin/channels/{channel}/toggle`）。

从 `routers/gateway.py`（977 行 / 34 路由）按域拆出；URL/方法/处理器名/tags 一字未改。
"""
from __future__ import annotations

import sys
from typing import Any
from fastapi import Header, HTTPException
from astra_backend.config import refresh_settings
from astra_backend.settings_store import update_env, remove_env, is_masked
from astra_gateway import secrets as _gateway_secrets
from astra_backend.audit import record as audit_record
from astra_backend.notifications import _env as notification_env
from astra_backend.dependencies import require_superadmin
from astra_backend.schemas import ChannelToggleRequest

from fastapi import APIRouter

router = APIRouter(tags=["gateway"])
save_secrets = _gateway_secrets.save_secrets
_ORIG_SAVE_SECRETS = save_secrets


def _persist_secrets(payload: dict[str, str]) -> None:
    """Allow monkeypatching either this module's `save_secrets` or `astra_gateway.secrets.save_secrets`."""
    mod_fn = sys.modules[__name__].save_secrets
    if mod_fn is not _ORIG_SAVE_SECRETS:
        mod_fn(payload)
    else:
        _gateway_secrets.save_secrets(payload)


@router.put("/api/v1/admin/channels/{channel}/toggle")
def toggle_channel(channel: str, payload: ChannelToggleRequest, x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict[str, Any]:
    """通知频道开关（支持在切换启用状态时一并保存凭证）。"""
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    keys = {
        "qq": "ASTRA_NOTIFY_QQ_ENABLED",
        "telegram": "ASTRA_NOTIFY_TELEGRAM_ENABLED",
        "discord": "ASTRA_NOTIFY_DISCORD_ENABLED",
        "slack": "ASTRA_NOTIFY_SLACK_ENABLED",
        "wechat": "ASTRA_NOTIFY_WECHAT_ENABLED",
        "feishu": "ASTRA_NOTIFY_FEISHU_ENABLED",
        "dingtalk": "ASTRA_NOTIFY_DINGTALK_ENABLED",
        "webhook": "ASTRA_NOTIFY_WEBHOOK_ENABLED",
    }
    channel_names = {
        "qq": "QQ 官方 Bot",
        "telegram": "Telegram Bot",
        "discord": "Discord",
        "slack": "Slack",
        "wechat": "企业微信",
        "feishu": "飞书 (Feishu/Lark)",
        "dingtalk": "钉钉 (DingTalk)",
        "webhook": "通用 Webhook",
    }
    if channel not in keys:
        raise HTTPException(status_code=404, detail="未知频道")

    # If the user provided inputs while toggling, save them after filtering masked placeholders
    if channel == "wechat" and payload.wechat_webhook is not None and not is_masked(payload.wechat_webhook):
        val = payload.wechat_webhook.strip()
        if val:
            _persist_secrets({"ASTRA_WECHAT_WEBHOOK": val})
            remove_env({"ASTRA_WECHAT_WEBHOOK"})
    elif channel == "feishu":
        if payload.feishu_secret is not None and payload.feishu_secret.strip() and not is_masked(payload.feishu_secret):
            _persist_secrets({"ASTRA_FEISHU_SECRET": payload.feishu_secret.strip()})
            remove_env({"ASTRA_FEISHU_SECRET"})
        if payload.feishu_webhook is not None and not is_masked(payload.feishu_webhook):
            val = payload.feishu_webhook.strip()
            if val:
                _persist_secrets({"ASTRA_FEISHU_WEBHOOK": val})
                remove_env({"ASTRA_FEISHU_WEBHOOK"})
    elif channel == "dingtalk":
        if payload.dingtalk_secret is not None and payload.dingtalk_secret.strip() and not is_masked(payload.dingtalk_secret):
            _persist_secrets({"ASTRA_DINGTALK_SECRET": payload.dingtalk_secret.strip()})
            remove_env({"ASTRA_DINGTALK_SECRET"})
        if payload.dingtalk_webhook is not None and not is_masked(payload.dingtalk_webhook):
            val = payload.dingtalk_webhook.strip()
            if val:
                _persist_secrets({"ASTRA_DINGTALK_WEBHOOK": val})
                remove_env({"ASTRA_DINGTALK_WEBHOOK"})
    elif channel in ("discord", "slack"):
        attr = "discord_webhook" if channel == "discord" else "slack_webhook"
        env_key = "ASTRA_DISCORD_WEBHOOK" if channel == "discord" else "ASTRA_SLACK_WEBHOOK"
        val = getattr(payload, attr, None)
        if val is not None and not is_masked(val):
            val = val.strip()
            if val:
                _persist_secrets({env_key: val})
                remove_env({env_key})
    elif channel == "webhook" and payload.webhook_url is not None and not is_masked(payload.webhook_url):
        val = payload.webhook_url.strip()
        if val:
            _persist_secrets({"ASTRA_NOTIFICATION_WEBHOOK": val})
            remove_env({"ASTRA_NOTIFICATION_WEBHOOK"})
    elif channel == "telegram":
        if payload.telegram_bot_token is not None and payload.telegram_bot_token.strip() and not is_masked(payload.telegram_bot_token):
            _persist_secrets({"ASTRA_TELEGRAM_BOT_TOKEN": payload.telegram_bot_token.strip()})
            remove_env({"ASTRA_TELEGRAM_BOT_TOKEN"})
        tg_env = {}
        if payload.telegram_chat_id is not None:
            tg_env["ASTRA_TELEGRAM_CHAT_ID"] = payload.telegram_chat_id.strip()
        if payload.telegram_api_base is not None:
            tg_env["ASTRA_TELEGRAM_API_BASE"] = payload.telegram_api_base.strip()
        if tg_env:
            update_env(tg_env)
    elif channel == "qq":
        if payload.qq_client_secret is not None and payload.qq_client_secret.strip() and not is_masked(payload.qq_client_secret):
            _persist_secrets({"ASTRA_QQ_CLIENT_SECRET": payload.qq_client_secret.strip()})
            remove_env({"ASTRA_QQ_CLIENT_SECRET"})
        qq_env = {}
        if payload.qq_app_id is not None:
            qq_env["ASTRA_QQ_APP_ID"] = payload.qq_app_id.strip()
        if payload.qq_openid is not None:
            qq_env["ASTRA_QQ_OPENID"] = payload.qq_openid.strip()
        if qq_env:
            update_env(qq_env)

    name = channel_names.get(channel, channel)
    if payload.enabled:
        env = notification_env()
        readiness = {
            "qq": bool(env.get("ASTRA_QQ_APP_ID") and env.get("ASTRA_QQ_CLIENT_SECRET") and env.get("ASTRA_QQ_OPENID")),
            "telegram": bool(env.get("ASTRA_TELEGRAM_BOT_TOKEN") and env.get("ASTRA_TELEGRAM_CHAT_ID")),
            "wechat": bool(env.get("ASTRA_WECHAT_WEBHOOK")),
            "feishu": bool(env.get("ASTRA_FEISHU_WEBHOOK")),
            "dingtalk": bool(env.get("ASTRA_DINGTALK_WEBHOOK")),
            "webhook": bool(env.get("ASTRA_NOTIFICATION_WEBHOOK")),
            "discord": bool(env.get("ASTRA_DISCORD_WEBHOOK")),
            "slack": bool(env.get("ASTRA_SLACK_WEBHOOK")),
        }
        if not readiness.get(str(channel), False):
            if channel == "qq":
                if not env.get("ASTRA_QQ_OPENID"):
                    raise HTTPException(status_code=400, detail="QQ 缺少目标用户 OpenID，请先点击「⚡ 自动获取 OpenID」向 Bot 发送消息完成绑定")
                raise HTTPException(status_code=400, detail="QQ App ID 或 Client Secret 尚未配置完整")
            elif channel == "wechat":
                raise HTTPException(status_code=400, detail="企业微信尚未配置 Webhook URL，请先填入有效 Webhook 地址再开启")
            elif channel == "feishu":
                raise HTTPException(status_code=400, detail="飞书尚未配置 Webhook URL，请先填入有效 Webhook 地址再开启")
            elif channel == "dingtalk":
                raise HTTPException(status_code=400, detail="钉钉尚未配置 Webhook URL，请先填入有效 Webhook 地址再开启")
            elif channel == "webhook":
                raise HTTPException(status_code=400, detail="通用 Webhook 尚未配置 URL，请先填入有效 Webhook 地址再开启")
            elif channel == "discord":
                raise HTTPException(status_code=400, detail="Discord 尚未配置 Webhook URL，请先填入有效 Webhook 地址再开启")
            elif channel == "slack":
                raise HTTPException(status_code=400, detail="Slack 尚未配置 Webhook URL，请先填入有效 Webhook 地址再开启")
            elif channel == "telegram":
                raise HTTPException(status_code=400, detail="Telegram 缺少 Bot Token 或 Chat ID，请填写完整后再开启")
            raise HTTPException(status_code=400, detail=f"{name} 凭证或目标未配置完整，请先填写有效配置再开启")

    update_env({keys[channel]: "1" if payload.enabled else "0"})
    audit_record("channel.toggle", "success", {"channel": channel, "enabled": payload.enabled, "actor": actor.get("username", "admin") if isinstance(actor, dict) else "admin"})
    return {"channel": channel, "enabled": payload.enabled, "message": f"{name} 通道已成功{'开启' if payload.enabled else '关闭'}"}
