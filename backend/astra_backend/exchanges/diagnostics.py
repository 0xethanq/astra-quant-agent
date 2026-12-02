"""OKX 账户凭证连接诊断引擎（US-003）。

支持 OKX 的 LIVE / DEMO（模拟盘）资金环境与凭证验证：
1. 既有凭证检测（从密钥库读取已加密凭证）
2. 预保存检测（用户录入 Key/Secret 但尚未提交保存，先做预检验证）
3. 零凭证回退（只读公共网络与行情端点连通性测试）

封闭三律遵守：
- 支持依赖注入测试（http_client / urlopen 可 mock）
- 错误信息全结构化返回，永不抛出 500
- 严格遵循 OKX V5 鉴权规范
- 永不在诊断响应中泄露 API Secret 或 Passphrase 明文
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener, urlopen

from astra_backend.editions import exchange_http_proxy, get_edition
from . import env_profiles
from .identity import is_sandbox_environment
from .registry import venue_credentials, venue_passphrase

OKX_BASE_URL = "https://www.okx.com"


def _default_http_call(url: str, method: str = "GET", headers: Optional[Dict[str, str]] = None,
                       body: Optional[bytes] = None, timeout: float = 8.0) -> Tuple[int, Dict[str, Any], Dict[str, str]]:
    """标准 HTTP 请求封装；返回 (status_code, json_or_raw_dict, response_headers)。"""
    req = Request(url, data=body, headers=headers or {}, method=method.upper())
    proxy = exchange_http_proxy()
    opener = build_opener(ProxyHandler({"http": proxy, "https": proxy})) if proxy else None
    try:
        ctx = opener.open(req, timeout=timeout) if opener else urlopen(req, timeout=timeout)
        with ctx as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                data = json.loads(raw) if raw else {}
            except Exception:
                data = {"raw_text": raw[:500]}
            resp_headers = dict(resp.headers.items()) if hasattr(resp, "headers") else {}
            return status, data if isinstance(data, dict) else {"data": data}, resp_headers
    except HTTPError as exc:
        status = exc.code
        raw = ""
        try:
            raw = exc.read().decode("utf-8", errors="replace")
            data = json.loads(raw) if raw else {}
        except Exception:
            data = {"raw_text": raw[:500]}
        resp_headers = dict(exc.headers.items()) if hasattr(exc, "headers") else {}
        return status, data if isinstance(data, dict) else {"data": data}, resp_headers


def diagnose_venue_connection(
    venue: str,
    environment: str = "live",
    api_key: Optional[str] = None,
    secret_key: Optional[str] = None,
    passphrase: Optional[str] = None,
    timeout: float = 8.0,
    http_client: Optional[Callable[..., Tuple[int, Dict[str, Any], Dict[str, str]]]] = None,
) -> Dict[str, Any]:
    """诊断指定交易所及环境的连接与凭证有效性。"""
    v = str(venue or "").strip().lower()
    active_venue = get_edition().venue
    if v != active_venue:
        return {
            "ok": False,
            "venue": v,
            "environment": environment,
            "authenticated": False,
            "mode": "invalid_venue",
            "message": f"不支持的交易所：{venue!r}，可用: {[active_venue]}",
            "latency_ms": None,
            "details": {},
        }

    env = str(environment or "live").strip().lower()
    is_sandbox = is_sandbox_environment(env)
    caller = http_client or _default_http_call

    # 凭证归一化：仅当完全未提供凭证参数时（api_key is None and secret_key is None），才从密钥库加载已存凭证
    if api_key is None and secret_key is None:
        ak, sk = venue_credentials(v, env)
        if passphrase is None:
            pp = venue_passphrase(v, env)
        else:
            pp = str(passphrase or "").strip()
    else:
        ak = str(api_key or "").strip()
        sk = str(secret_key or "").strip()
        pp = str(passphrase or "").strip()

    has_credentials = bool(ak and sk)

    # 1. 零凭证情况：回退为公共端点网络连通性测试
    if not has_credentials:
        return _diagnose_public_ping(v, env, caller, timeout)

    # 2. 已认证私有端点探测
    t0 = time.monotonic()
    try:
        if v == "gate":
            return _diagnose_gate(env, ak, sk, caller, timeout, t0)
        if v == "binance":
            return _diagnose_binance(env, ak, sk, caller, timeout, t0)
        return _diagnose_okx(env, is_sandbox, ak, sk, pp, caller, timeout, t0)
    except Exception as exc:
        latency = max(1, round((time.monotonic() - t0) * 1000))
        return {
            "ok": False,
            "venue": v,
            "environment": env,
            "authenticated": False,
            "mode": "network_error",
            "latency_ms": latency,
            "message": f"连接异常: {type(exc).__name__} - {str(exc)[:180]}",
            "details": {"error_type": type(exc).__name__},
        }


def _gate_base_url(env: str) -> str:
    try:
        return env_profiles.resolve_base_url("gate", env, persist=False)
    except Exception:
        return "https://api-testnet.gateapi.io" if is_sandbox_environment(env) else "https://api.gateio.ws"


def _binance_base_url(env: str) -> str:
    try:
        return env_profiles.resolve_base_url("binance", env, persist=False)
    except Exception:
        if str(env).strip().lower() == "testnet":
            return "https://testnet.binancefuture.com"
        return "https://demo-fapi.binance.com" if is_sandbox_environment(env) else "https://fapi.binance.com"


def _diagnose_public_ping(venue: str, env: str, caller: Callable, timeout: float) -> Dict[str, Any]:
    t0 = time.monotonic()
    try:
        if venue == "gate":
            base_url = _gate_base_url(env)
            path = "/api/v4/futures/usdt/contracts?limit=1"
        elif venue == "binance":
            base_url = _binance_base_url(env)
            path = "/fapi/v1/ping"
        else:
            base_url = OKX_BASE_URL
            path = "/api/v5/public/time"

        status, data, _ = caller(f"{base_url}{path}", method="GET", timeout=timeout)
        latency = max(1, round((time.monotonic() - t0) * 1000))
        ok = (status == 200)
        return {
            "ok": ok,
            "venue": venue,
            "environment": env,
            "authenticated": False,
            "mode": "public_fallback",
            "latency_ms": latency,
            "message": f"{venue.upper()} 公共网络连通{'正常' if ok else '失败（HTTP ' + str(status) + '）'}（延迟 {latency}ms），未配置私有凭证",
            "details": {"status_code": status, "base_url": base_url, "endpoint": path},
        }
    except Exception as exc:
        latency = max(1, round((time.monotonic() - t0) * 1000))
        return {
            "ok": False,
            "venue": venue,
            "environment": env,
            "authenticated": False,
            "mode": "network_error",
            "latency_ms": latency,
            "message": f"{venue.upper()} 公共网络连通失败: {type(exc).__name__} - {str(exc)[:180]}",
            "details": {"error_type": type(exc).__name__},
        }


def _diagnose_gate(
    env: str,
    ak: str,
    sk: str,
    caller: Callable,
    timeout: float,
    t0: float,
) -> Dict[str, Any]:
    from .gate import GateAdapter

    base_url = _gate_base_url(env)
    path = "/api/v4/futures/usdt/accounts"
    ts = str(int(time.time()))
    sig_str = GateAdapter.sign_string("GET", path, "", "", ts)
    sign = hmac.new(sk.encode("utf-8"), sig_str.encode("utf-8"), hashlib.sha512).hexdigest()
    headers = {
        "KEY": ak,
        "Timestamp": ts,
        "SIGN": sign,
        "Accept": "application/json",
        "User-Agent": "ASTRA-Diag/1.0",
    }
    status, data, _ = caller(f"{base_url}{path}", method="GET", headers=headers, timeout=timeout)
    latency = max(1, round((time.monotonic() - t0) * 1000))
    if status == 200 and isinstance(data, dict) and not data.get("label"):
        return {
            "ok": True,
            "venue": "gate",
            "environment": env,
            "authenticated": True,
            "mode": "authenticated",
            "latency_ms": latency,
            "message": f"Gate {env.upper()} 凭证鉴权成功，连接正常（延迟 {latency}ms）",
            "details": {"base_url": base_url, "currency": data.get("currency", "USDT")},
        }
    label = str(data.get("label") or status) if isinstance(data, dict) else str(status)
    msg = str(data.get("message") or f"HTTP {status}") if isinstance(data, dict) else f"HTTP {status}"
    return {
        "ok": False,
        "venue": "gate",
        "environment": env,
        "authenticated": False,
        "mode": "auth_failed",
        "latency_ms": latency,
        "message": f"Gate 鉴权失败: [{label}] {msg}",
        "details": {"status_code": status, "label": label, "msg": msg, "base_url": base_url},
    }


def _diagnose_binance(
    env: str,
    ak: str,
    sk: str,
    caller: Callable,
    timeout: float,
    t0: float,
) -> Dict[str, Any]:
    from .binance import BinanceAdapter

    base_url = _binance_base_url(env)
    path = "/fapi/v3/account"
    query_str, sig = BinanceAdapter.sign_query({}, sk)
    headers = {
        "X-MBX-APIKEY": ak,
        "Accept": "application/json",
        "User-Agent": "ASTRA-Diag/1.0",
    }
    status, data, _ = caller(f"{base_url}{path}?{query_str}&signature={sig}", method="GET", headers=headers, timeout=timeout)
    latency = max(1, round((time.monotonic() - t0) * 1000))
    code = data.get("code") if isinstance(data, dict) else None
    has_neg_code = code is not None and str(code).lstrip("-").isdigit() and int(code) < 0
    if status == 200 and isinstance(data, dict) and not has_neg_code:
        return {
            "ok": True,
            "venue": "binance",
            "environment": env,
            "authenticated": True,
            "mode": "authenticated",
            "latency_ms": latency,
            "message": f"Binance {env.upper()} 凭证鉴权成功，连接正常（延迟 {latency}ms）",
            "details": {"base_url": base_url, "can_trade": data.get("canTrade", True)},
        }
    msg = str(data.get("msg") or f"HTTP {status}") if isinstance(data, dict) else f"HTTP {status}"
    return {
        "ok": False,
        "venue": "binance",
        "environment": env,
        "authenticated": False,
        "mode": "auth_failed",
        "latency_ms": latency,
        "message": f"Binance 鉴权失败: [{code if code is not None else status}] {msg}",
        "details": {"status_code": status, "code": code, "msg": msg, "base_url": base_url},
    }


def _diagnose_okx(env: str, is_sandbox: bool, ak: str, sk: str, pp: str,
                   caller: Callable, timeout: float, t0: float) -> Dict[str, Any]:
    base_url = OKX_BASE_URL
    path = "/api/v5/account/balance?ccy=USDT"
    ts = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    prehash = f"{ts}GET{path}"
    sign = base64.b64encode(hmac.new(sk.encode("utf-8"), prehash.encode("utf-8"), hashlib.sha256).digest()).decode("utf-8")

    headers = {
        "OK-ACCESS-KEY": ak,
        "OK-ACCESS-SIGN": sign,
        "OK-ACCESS-TIMESTAMP": ts,
        "OK-ACCESS-PASSPHRASE": pp,
        "Accept": "application/json",
        "User-Agent": "ASTRA-Diag/1.0",
    }
    if is_sandbox:
        headers["x-simulated-trading"] = "1"

    status, data, _ = caller(f"{base_url}{path}", method="GET", headers=headers, timeout=timeout)
    latency = max(1, round((time.monotonic() - t0) * 1000))

    code = str(data.get("code") or "")
    msg = str(data.get("msg") or "")
    if status == 200 and code == "0":
        return {
            "ok": True,
            "venue": "okx",
            "environment": env,
            "authenticated": True,
            "mode": "authenticated",
            "latency_ms": latency,
            "message": f"OKX {env.upper()} 凭证鉴权成功，连接正常（延迟 {latency}ms）",
            "details": {"code": "0", "has_balance_data": bool(data.get("data"))},
        }
    else:
        err_msg = msg or f"HTTP {status}"
        return {
            "ok": False,
            "venue": "okx",
            "environment": env,
            "authenticated": False,
            "mode": "auth_failed",
            "latency_ms": latency,
            "message": f"OKX 鉴权失败: [{code or status}] {err_msg}",
            "details": {"status_code": status, "code": code, "msg": msg},
        }
