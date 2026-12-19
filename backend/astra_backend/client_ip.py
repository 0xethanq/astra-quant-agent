"""客户端真实来源解析：在反向代理之后正确取到 IP，且绝不信任可伪造的请求头。

设计要点
--------
`X-Forwarded-For` 是客户端可自填的头。若无条件取最左值，攻击者只要带上
`X-Forwarded-For: 8.8.8.8` 就能伪造来源、绕过按 IP 的登录限速。

因此这里的规则是：
1. 先看**直连 TCP 对端**是否在可信代理网段内（默认仅回环地址）。
2. 直连不可信 -> 直接采用直连地址，**完全忽略** XFF / X-Real-IP。
3. 直连可信 -> 从 XFF **右侧向左**找第一个不可信地址作为真实客户端
   （右侧条目由我们自己控制的代理追加，左侧条目可被客户端伪造）。

可信代理网段可用 ASTRA_TRUSTED_PROXIES（逗号分隔 CIDR）覆盖。
"""
from __future__ import annotations

import ipaddress
from typing import Any
import logging

from astra_backend.config import env_str

_logger = logging.getLogger(__name__)

_DEFAULT_TRUSTED = "127.0.0.0/8,::1/128"
_MAX_LEN = 64


def _trusted_networks() -> list[Any]:
    raw = env_str("ASTRA_TRUSTED_PROXIES", "").strip() or _DEFAULT_TRUSTED
    nets: list[Any] = []
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            nets.append(ipaddress.ip_network(chunk, strict=False))
        except ValueError as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            continue
    return nets


def _clean_host(value: str) -> str:
    """去掉 IPv6 方括号与 zone id，返回可比较的地址字符串。"""
    host = str(value or "").strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if "%" in host:  # fe80::1%eth0
        host = host.split("%", 1)[0]
    return host


def is_trusted_ip(value: str, networks: list[Any] | None = None) -> bool:
    host = _clean_host(value)
    if not host:
        return False
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    for net in (networks if networks is not None else _trusted_networks()):
        if addr in net:
            return True
    return False


def _canonical_ip(value: str) -> str:
    try:
        address = ipaddress.ip_address(_clean_host(value))
    except ValueError:
        return ""
    return str(getattr(address, "ipv4_mapped", None) or address)


def client_ip(request: Any) -> str:
    """解析真实客户端 IP；无法判定时返回 'unknown'（绝不回退成可伪造的头值）。"""
    peer = _canonical_ip(getattr(getattr(request, "client", None), "host", "") or "")
    nets = _trusted_networks()

    # 直连对端不是我们控制的代理：头一律不信
    if not peer or not is_trusted_ip(peer, nets):
        return (peer or "unknown")[:_MAX_LEN]

    forwarded = str(request.headers.get("x-forwarded-for", "") or "")
    if forwarded:
        for raw in reversed(forwarded.split(",")):
            hop = _canonical_ip(raw)
            if not hop:
                return peer
            if not is_trusted_ip(hop, nets):
                return hop
        return peer

    return _canonical_ip(request.headers.get("x-real-ip", "")) or peer


def user_agent(request: Any, limit: int = 200) -> str:
    return str(request.headers.get("user-agent", "") or "")[:limit]
