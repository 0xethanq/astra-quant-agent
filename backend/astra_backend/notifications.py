"""ASTRA-native notification fan-out. No QwenPaw/OpenClaw runtime dependency."""
from __future__ import annotations
import base64
import datetime
import hashlib
import hmac
import json
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any
from astra_backend.config import env_snapshot
from astra_backend.env_loader import parse_dotenv_file
from astra_backend.logging_setup import redact_sensitive_text
from astra_backend.net_security import (
    is_allowed_private_notify_host,
    resolve_outbound_addresses,
    safe_urlopen,
    validate_outbound_url,
)
_ORIG_VALIDATE_OUTBOUND_URL = validate_outbound_url


def _safe_response_snippet(response: Any, max_len: int = 240) -> str:
    """Redact credentials and bound echoed upstream response bodies in error diagnostics."""
    if not response:
        return ""
    text = response if isinstance(response, str) else json.dumps(response, ensure_ascii=False, default=str)
    text = redact_sensitive_text(_scrub_url_secret(text))
    return text if len(text) <= max_len else text[: max_len - 3] + "..."

ROOT = Path(__file__).resolve().parents[1]
SECRET_LOADER = None
QQ_TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"  # noqa: S105 - public OAuth endpoint URL
QQ_API_BASE = "https://api.sgroup.qq.com"


def _env() -> dict[str, str]:
    values = parse_dotenv_file(ROOT / ".env", include_empty=True)
    # Dynamic encrypted secrets override both stale inherited values and legacy .env values.
    try:
        if SECRET_LOADER is not None:
            encrypted = SECRET_LOADER()
        elif ROOT == Path(__file__).resolve().parents[1]:
            from astra_gateway.secrets import load_secrets
            encrypted = load_secrets()
        else:
            encrypted = {}
    except Exception: encrypted = {}
    return {**env_snapshot(), **values, **encrypted}


def _scrub_url_secret(text: str) -> str:
    """脱敏异常或日志文本中的 Telegram bot token 与 URL userinfo 凭据。"""
    text = re.sub(r"bot\d{6,}:[A-Za-z0-9_-]{4,}", "bot***REDACTED***", text)
    text = re.sub(r"://[^/@\s]+:[^/@\s]+@", "://***:***@", text)
    return text


def _validate_and_pin_url(url: str, *, allow_private: bool = False) -> tuple[str, str | None]:
    if validate_outbound_url is not _ORIG_VALIDATE_OUTBOUND_URL:
        return validate_outbound_url(url, allow_private=allow_private), None
    cleaned, addresses = resolve_outbound_addresses(url, allow_private=allow_private)
    return cleaned, (addresses[0] if addresses else None)


def _host_matches(url: str, *suffixes: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").lower().rstrip(".")
    return any(host == s or host.endswith(f".{s}") for s in suffixes)


def _post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str] | None = None,
    *,
    pinned_ip: str | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    request_headers = {"Content-Type": "application/json", "User-Agent": "ASTRA-Standalone/6.6.2"}
    request_headers.update(headers or {})
    try:
        # Request 构造必须在 try 内：非法 scheme 抛 ValueError(f"unknown url type: {url}")，
        # 旧写法让它裸穿到 500 traceback，把含 token 的完整 URL 写进 uvicorn.log。
        request = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=request_headers, method="POST")
        # 通过禁止重定向的 safe_urlopen 发起请求，并固定首次解析 IP 防 DNS Rebinding
        opener = safe_urlopen(request, timeout=15, pinned_ip=pinned_ip) if pinned_ip else safe_urlopen(request, timeout=15)
        with opener as response:
            raw = response.read().decode("utf-8")
            try:
                data = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                data = {"raw": raw}
            return 200 <= response.status < 300, f"HTTP {response.status}", data
    except Exception as exc:
        return False, _scrub_url_secret(str(exc)), {}


def _send_qq(env: dict[str, str], message: str) -> tuple[bool, str]:
    app_id = env.get("ASTRA_QQ_APP_ID", "").strip()
    secret = env.get("ASTRA_QQ_CLIENT_SECRET", "").strip()
    openid = env.get("ASTRA_QQ_OPENID", "").strip()
    if not app_id or not secret or not openid:
        return False, "QQ App ID / Client Secret / OpenID 未完整配置；可在后台点击「⚡ 自动获取 OpenID」完成绑定"
    ok, detail, token_data = _post_json(QQ_TOKEN_URL, {"appId": app_id, "clientSecret": secret})
    access_token = token_data.get("access_token") if ok else ""
    if not access_token:
        return False, f"QQ access token 获取失败：{detail} code={token_data.get('code','')} message={token_data.get('message','')}"
    sequence = int(datetime.datetime.now().timestamp() * 1000) % 1_000_000

    # Differentiate between Group OpenID and C2C User OpenID
    is_group = openid.startswith(("group_", "GRP_", "group-")) or len(openid) > 40
    endpoint = f"{QQ_API_BASE}/v2/groups/{urllib.parse.quote(openid, safe='')}/messages" if is_group else f"{QQ_API_BASE}/v2/users/{urllib.parse.quote(openid, safe='')}/messages"

    ok, detail, response = _post_json(
        endpoint,
        {"content": message, "msg_type": 0, "msg_seq": sequence},
        {"Authorization": f"QQBot {access_token}"},
    )
    if not ok:
        err_code = response.get("code")
        if err_code == 11255:
            return False, "QQ 拒绝发送：目标用户 OpenID 不存在或与当前 Bot 不匹配 (错误码 11255)；请在后台点击「⚡ 自动获取 OpenID」向机器人发送消息重新捕获"
        return False, f"{detail} {response}"
    if response.get("code") not in (None, 0, "0") or (response.get("message") and not response.get("id")):
        err_code = response.get("code")
        if err_code == 11255:
            return False, "QQ 拒绝发送：目标用户 OpenID 不存在或与当前 Bot 不匹配 (错误码 11255)；请在后台点击「⚡ 自动获取 OpenID」向机器人发送消息重新捕获"
        return False, f"QQ 业务拒绝 code={err_code} message={response.get('message','')}"
    return True, f"accepted: id={response.get('id') or response.get('message_id') or '--'}"


def enabled_channels(env: dict[str, str] | None = None) -> list[str]:
    env = _env() if env is None else env
    channels = []
    for channel in ("webhook", "discord", "slack", "wechat", "telegram", "qq", "feishu", "dingtalk"):
        if env.get(f"ASTRA_NOTIFY_{channel.upper()}_ENABLED") == "1":
            channels.append(channel)
    return channels


def diagnose_channel(channel: str, env: dict[str, str] | None = None) -> dict[str, Any]:
    """Configuration-only diagnosis. It never sends a user-visible message."""
    env = _env() if env is None else env
    required = {
        "webhook": ("ASTRA_NOTIFICATION_WEBHOOK",),
        "discord": ("ASTRA_DISCORD_WEBHOOK",),
        "slack": ("ASTRA_SLACK_WEBHOOK",),
        "wechat": ("ASTRA_WECHAT_WEBHOOK",),
        "feishu": ("ASTRA_FEISHU_WEBHOOK",),
        "dingtalk": ("ASTRA_DINGTALK_WEBHOOK",),
        "telegram": ("ASTRA_TELEGRAM_BOT_TOKEN", "ASTRA_TELEGRAM_CHAT_ID"),
        "qq": ("ASTRA_QQ_APP_ID", "ASTRA_QQ_CLIENT_SECRET", "ASTRA_QQ_OPENID"),
    }
    if channel not in required:
        return {"status": "failed", "detail": "未知通知通道"}
    missing = [key for key in required[channel] if not env.get(key)]
    if missing:
        if channel == "qq" and missing == ["ASTRA_QQ_OPENID"]:
            return {
                "status": "incomplete",
                "missing": missing,
                "detail": "QQ AppID 与 Secret 已就绪，但尚未获取目标 OpenID；请点击「⚡ 自动获取 OpenID」向机器人发消息完成自动绑定",
            }
        return {"status": "incomplete", "missing": missing, "detail": f"配置不完整，缺少：{', '.join(missing)}"}
    return {"status": "ready", "detail": "必要配置完整；可点击「发送测试」验证连通性"}


def send_channel(channel: str, message: str, env: dict[str, str] | None = None) -> tuple[bool, str]:
    env = _env() if env is None else env
    if channel == "webhook":
        url = env.get("ASTRA_NOTIFICATION_WEBHOOK", "").strip()
        if not url:
            return False, "通用 Webhook URL 未配置"
        try:
            url, pinned_ip = _validate_and_pin_url(url, allow_private=is_allowed_private_notify_host(url))
        except ValueError as exc:
            return False, f"通用 Webhook URL 无效：{exc}"

        # Smart multi-service webhook adapter (strict hostname matching for secret signing)
        u_lower = url.lower()
        if _host_matches(url, "oapi.dingtalk.com", "dingtalk.com"):
            payload = {"msgtype": "text", "text": {"content": message}}
            # 钉钉加签支持 (HMAC-SHA256)
            ding_secret = env.get("ASTRA_DINGTALK_SECRET", "").strip()
            if ding_secret:
                ts = int(time.time() * 1000)
                sign_str = f"{ts}\n{ding_secret}"
                hmac_code = hmac.new(ding_secret.encode("utf-8"), sign_str.encode("utf-8"), hashlib.sha256).digest()
                sign = urllib.parse.quote_plus(base64.b64encode(hmac_code).decode("utf-8"))
                sep = "&" if "?" in url else "?"
                url = f"{url}{sep}timestamp={ts}&sign={sign}"
        elif _host_matches(url, "open.feishu.cn", "open.larksuite.com", "feishu.cn", "larksuite.com"):
            payload = {"msg_type": "text", "content": {"text": message}}
            # 飞书签名校验支持
            feishu_secret = env.get("ASTRA_FEISHU_SECRET", "").strip()
            if feishu_secret:
                ts = int(time.time())
                sign_str = f"{ts}\n{feishu_secret}"
                hmac_code = hmac.new(sign_str.encode("utf-8"), digestmod=hashlib.sha256).digest()
                sign = base64.b64encode(hmac_code).decode("utf-8")
                payload["timestamp"] = str(ts)
                payload["sign"] = sign
        elif "day.app" in u_lower or "bark" in u_lower:
            payload = {"title": "【AstraQuant】", "body": message, "group": "AstraQuant-Trade"}
        elif "discord.com" in u_lower or "discordapp.com" in u_lower:
            payload = {"content": message}
        elif "qyapi.weixin.qq.com" in u_lower:
            payload = {"msgtype": "text", "text": {"content": message}}
        elif "serverchan" in u_lower or "sctapi.ftqq.com" in u_lower or "sc.ftqq.com" in u_lower:
            payload = {"title": "【ASTRA 量化通知】", "desp": message}
        elif "pushdeer" in u_lower:
            payload = {"text": "【ASTRA 量化通知】", "desp": message}
        else:
            payload = {
                "source": "AstraQuant",
                "message": message,
                "text": message,
                "content": message,
            }

        ok, detail, response = _post_json(url, payload, pinned_ip=pinned_ip) if pinned_ip else _post_json(url, payload)
        if not ok:
            return False, f"{detail} {_safe_response_snippet(response)}".strip()
        if isinstance(response, dict):
            if response.get("success") is False or response.get("errcode", 0) not in (0, "0", None) or response.get("code", 0) not in (0, "0", None):
                return False, f"Webhook 业务返回异常：{_safe_response_snippet(response)}"
        return True, f"accepted: {detail}"

    if channel in ("discord", "slack"):
        env_key = "ASTRA_DISCORD_WEBHOOK" if channel == "discord" else "ASTRA_SLACK_WEBHOOK"
        label = "Discord" if channel == "discord" else "Slack"
        url = env.get(env_key, "").strip()
        if not url:
            return False, f"{label} Webhook 未配置"
        try:
            url, pinned_ip = _validate_and_pin_url(url, allow_private=False)
        except ValueError as exc:
            return False, f"{label} Webhook 无效：{exc}"
        # Discord hard-caps content at 2000 chars; Slack recommends < 4000.
        limit = 2000 if channel == "discord" else 3900
        body = message if len(message) <= limit else message[: limit - 3] + "..."
        payload = {"content": body} if channel == "discord" else {"text": body}
        ok, detail, response = _post_json(url, payload, pinned_ip=pinned_ip) if pinned_ip else _post_json(url, payload)
        if not ok:
            return False, f"{detail} {response}"
        if channel == "slack" and isinstance(response, dict) and response.get("ok") is False:
            return False, f"Slack 业务拒绝：{response.get('error') or response}"
        return True, f"accepted: {detail}"

    if channel == "wechat":
        url = env.get("ASTRA_WECHAT_WEBHOOK", "").strip()
        if not url:
            return False, "企业微信 Webhook 未配置"
        try:
            url, pinned_ip = _validate_and_pin_url(url, allow_private=False)
        except ValueError as exc:
            return False, f"企业微信 Webhook 无效：{exc}"
        ok, detail, response = (
            _post_json(url, {"msgtype": "text", "text": {"content": message}}, pinned_ip=pinned_ip)
            if pinned_ip
            else _post_json(url, {"msgtype": "text", "text": {"content": message}})
        )
        if not ok:
            return False, f"{detail} {response}"
        if int(response.get("errcode", -1)) != 0:
            return False, f"企业微信业务拒绝 errcode={response.get('errcode')} errmsg={response.get('errmsg','')}"
        return True, "accepted: HTTP 200 errcode=0"

    if channel == "telegram":
        token = env.get("ASTRA_TELEGRAM_BOT_TOKEN", "").strip()
        chat_id = env.get("ASTRA_TELEGRAM_CHAT_ID", "").strip()
        tg_base = (env.get("ASTRA_TELEGRAM_API_BASE", "") or "https://api.telegram.org").strip().rstrip("/")
        if not token or not chat_id:
            return False, "Telegram Bot Token / Chat ID 未完整配置"
        target_url = f"{tg_base}/bot{token}/sendMessage"
        # 对 Telegram api_base 执行同款出站安全校验（默认仅公网 HTTPS，自建内网反代需加入 ASTRA_NOTIFY_ALLOW_PRIVATE_HOSTS）
        try:
            target_url, pinned_ip = _validate_and_pin_url(
                target_url,
                allow_private=is_allowed_private_notify_host(target_url),
            )
        except ValueError as exc:
            return False, _scrub_url_secret(f"Telegram API Base URL 无效：{exc}")
        ok, detail, response = (
            _post_json(target_url, {"chat_id": chat_id, "text": message}, pinned_ip=pinned_ip)
            if pinned_ip
            else _post_json(target_url, {"chat_id": chat_id, "text": message})
        )
        if not ok:
            d_lower = detail.lower()
            if any(kw in d_lower for kw in ["timed out", "connection refused", "urlopen error", "temporary failure in name resolution"]):
                detail += " (排查建议：国内服务器直连 api.telegram.org 会超时，建议在后台配置 Telegram 反代 Base URL)"
            return False, f"{detail} {_safe_response_snippet(response)}".strip()
        if response.get("ok") is not True:
            return False, f"Telegram 业务拒绝：{response.get('description') or response}"
        return True, f"accepted: message_id={((response.get('result') or {}).get('message_id',''))}"

    if channel == "feishu":
        url = env.get("ASTRA_FEISHU_WEBHOOK", "").strip()
        if not url:
            return False, "飞书 Webhook 未配置"
        try:
            url, pinned_ip = _validate_and_pin_url(url, allow_private=False)
        except ValueError as exc:
            return False, f"飞书 Webhook 无效：{exc}"
        payload: dict[str, Any] = {"msg_type": "text", "content": {"text": message}}
        feishu_secret = env.get("ASTRA_FEISHU_SECRET", "").strip()
        if feishu_secret:
            ts = int(time.time())
            sign_str = f"{ts}\n{feishu_secret}"
            hmac_code = hmac.new(sign_str.encode("utf-8"), digestmod=hashlib.sha256).digest()
            sign = base64.b64encode(hmac_code).decode("utf-8")
            payload["timestamp"] = str(ts)
            payload["sign"] = sign
        ok, detail, response = _post_json(url, payload, pinned_ip=pinned_ip) if pinned_ip else _post_json(url, payload)
        if not ok:
            return False, f"{detail} {response}"
        code = response.get("code") or response.get("StatusCode")
        if code not in (0, "0", None):
            return False, f"飞书业务拒绝 code={code} msg={response.get('msg', '')}"
        return True, "accepted: HTTP 200 code=0"

    if channel == "dingtalk":
        url = env.get("ASTRA_DINGTALK_WEBHOOK", "").strip()
        if not url:
            return False, "钉钉 Webhook 未配置"
        try:
            url, pinned_ip = _validate_and_pin_url(url, allow_private=False)
        except ValueError as exc:
            return False, f"钉钉 Webhook 无效：{exc}"
        ding_secret = env.get("ASTRA_DINGTALK_SECRET", "").strip()
        if ding_secret:
            ts = int(time.time() * 1000)
            sign_str = f"{ts}\n{ding_secret}"
            hmac_code = hmac.new(ding_secret.encode("utf-8"), sign_str.encode("utf-8"), hashlib.sha256).digest()
            sign = urllib.parse.quote_plus(base64.b64encode(hmac_code).decode("utf-8"))
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}timestamp={ts}&sign={sign}"
        payload = {"msgtype": "text", "text": {"content": message}}
        ok, detail, response = _post_json(url, payload, pinned_ip=pinned_ip) if pinned_ip else _post_json(url, payload)
        if not ok:
            return False, f"{detail} {response}"
        errcode = response.get("errcode")
        if errcode not in (0, "0", None):
            return False, f"钉钉业务拒绝 errcode={errcode} errmsg={response.get('errmsg', '')}"
        return True, "accepted: HTTP 200 errcode=0"

    if channel == "qq":
        return _send_qq(env, message)
    return False, f"未知通知通道：{channel}"



def notify(text: str) -> dict[str, str]:
    from astra_backend.time_utils import now_business_iso
    env = _env(); timestamp = now_business_iso()
    message = f"【AstraQuant】{timestamp}\n{text.strip()}"; result: dict[str, str] = {}
    for channel in enabled_channels(env):
        ok, detail = send_channel(channel, message, env)
        result[channel] = f"accepted: {detail}" if ok else f"failed: {detail}"
    return result


def send_qq_message(text: str) -> bool:
    """Compatibility symbol retained for existing strategy scripts."""
    return any(value.startswith("accepted:") for value in notify(text).values())


def test_channel(channel: str) -> dict[str, str]:
    """Strictly test only the selected channel; another channel cannot mask failure."""
    env = _env()
    from astra_backend.time_utils import now_business_iso
    timestamp = now_business_iso()
    ok, detail = send_channel(channel, f"【AstraQuant】{timestamp}\n[通道测试] {channel.upper()} 通知测试：指定通道连接正常。", env)
    prefix = "accepted:" if ok else "failed:"
    return {channel: f"{prefix} {detail}"}
