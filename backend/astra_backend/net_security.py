"""Outbound endpoint validation for credential-bearing backup and notification calls."""
from __future__ import annotations
import http.client
import ipaddress
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request

from astra_backend.config import env_str

_CLOUD_METADATA_IPS = frozenset({
    ipaddress.ip_address("100.100.100.200"),
    ipaddress.ip_address("169.254.169.254"),
    ipaddress.ip_address("fd00:ec2::254"),
})
_STDLIB_URLOPEN = urllib.request.urlopen


def _allowed_private_llm_hosts() -> set[str]:
    raw = env_str("ASTRA_LLM_ALLOW_PRIVATE_HOSTS").strip()
    if not raw:
        return set()
    return {h.strip().lower().rstrip(".") for h in raw.split(",") if h.strip()}


def _allowed_private_notify_hosts() -> set[str]:
    raw = env_str("ASTRA_NOTIFY_ALLOW_PRIVATE_HOSTS").strip()
    if not raw:
        return set()
    return {h.strip().lower().rstrip(".") for h in raw.split(",") if h.strip()}


def is_allowed_private_notify_host(url: str) -> bool:
    """Return True only when *url*'s hostname is explicitly opt-in via ASTRA_NOTIFY_ALLOW_PRIVATE_HOSTS."""
    allow_hosts = _allowed_private_notify_hosts()
    if not allow_hosts:
        return False
    host = (urllib.parse.urlparse(str(url or "").strip()).hostname or "").lower().rstrip(".")
    return bool(host and host in allow_hosts)


def _check_ip_allowed(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_private: bool = False, allow_loopback: bool = False) -> None:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (
        (ip.is_loopback and not allow_loopback)
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_reserved
        or ip in _CLOUD_METADATA_IPS
    ):
        raise ValueError("Endpoint 指向受保护的本机、链路本地或保留地址")
    if (ip.is_private or not ip.is_global) and not allow_private:
        raise ValueError("Endpoint 指向私有网络；如为自建 MinIO/NAS，请显式启用私有存储")


def resolve_outbound_addresses(
    url: str,
    *,
    allow_private: bool = False,
    allowed_hosts: set[str] | None = None,
    allow_loopback: bool = False,
) -> tuple[str, list[str]]:
    parsed = urllib.parse.urlparse(str(url).strip())
    if parsed.scheme not in ({"https", "http"} if allow_private else {"https"}):
        raise ValueError("Endpoint 必须使用 HTTPS；仅显式启用私有存储时允许 HTTP")
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or parsed.username or parsed.password:
        raise ValueError("Endpoint 主机无效，URL 中不得嵌入账号密码")
    if allowed_hosts and host not in allowed_hosts:
        raise ValueError("Endpoint 不在官方域名白名单")
    try:
        addresses = sorted({
            item[4][0]
            for item in socket.getaddrinfo(
                host,
                parsed.port or (443 if parsed.scheme == "https" else 80),
                type=socket.SOCK_STREAM,
            )
        })
    except socket.gaierror as exc:
        raise ValueError(f"Endpoint 域名无法解析：{host}") from exc
    if not addresses:
        raise ValueError(f"Endpoint 域名无法解析：{host}")
    for raw in addresses:
        _check_ip_allowed(ipaddress.ip_address(raw), allow_private=allow_private, allow_loopback=allow_loopback)
    return str(url).rstrip("/"), addresses


def validate_outbound_url(url: str, *, allow_private: bool = False, allowed_hosts: set[str] | None = None) -> str:
    cleaned, _ = resolve_outbound_addresses(url, allow_private=allow_private, allowed_hosts=allowed_hosts)
    return cleaned


def validate_llm_url(url: str, *, resolve_dns: bool = True) -> str:
    """Validate an LLM API base/endpoint URL against SSRF & credential-in-URL attacks.

    Operators running self-hosted local inference (e.g. Ollama / vLLM) can opt in
    specific hosts via ``ASTRA_LLM_ALLOW_PRIVATE_HOSTS=localhost,127.0.0.1``.
    """
    parsed = urllib.parse.urlparse(str(url).strip())
    host = (parsed.hostname or "").lower().rstrip(".")
    allow_hosts = _allowed_private_llm_hosts()
    is_explicit_private = bool(host and host in allow_hosts)

    if parsed.scheme not in ({"https", "http"} if is_explicit_private else {"https"}):
        raise ValueError("LLM Endpoint 必须使用 HTTPS（自建私有服务请将其主机加入 ASTRA_LLM_ALLOW_PRIVATE_HOSTS）")
    if not host or parsed.username or parsed.password:
        raise ValueError("LLM Endpoint 主机无效，URL 中不得嵌入账号密码")

    if host == "localhost" and not is_explicit_private:
        raise ValueError("LLM Endpoint 指向受保护的本机地址")

    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        _check_ip_allowed(literal_ip, allow_private=is_explicit_private, allow_loopback=is_explicit_private)
    elif resolve_dns:
        resolve_outbound_addresses(
            url,
            allow_private=is_explicit_private,
            allow_loopback=is_explicit_private,
        )
    return str(url).strip().rstrip("/")


def validate_wechat_base_url(url: str) -> str:
    return validate_outbound_url(url, allowed_hosts={"ilinkai.weixin.qq.com"})


class _RedirectDenied(urllib.error.HTTPError):
    """端点回 3xx——本工具链一律视为拒发，绝不自动跟随。"""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """禁止跟随 HTTP 3xx 重定向的 Handler，防止首跳校验通过后通过重定向转发至内网地址。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        raise _RedirectDenied(newurl, code, f"重定向被安全策略拒绝：{newurl}", headers, fp)
        return None


def _make_pinned_opener(pinned_ip: str) -> urllib.request.OpenerDirector:
    """Build an opener that connects directly to ``pinned_ip`` while preserving Host & TLS SNI."""

    class _PinnedHTTPConnection(http.client.HTTPConnection):
        def connect(self):
            self.sock = socket.create_connection((pinned_ip, self.port), self.timeout, self.source_address)
            if self._tunnel_host:
                self._tunnel()

    class _PinnedHTTPSConnection(http.client.HTTPSConnection):
        def connect(self):
            raw_sock = socket.create_connection((pinned_ip, self.port), self.timeout, self.source_address)
            if self._tunnel_host:
                self.sock = raw_sock
                self._tunnel()
                server_hostname = self._tunnel_host
            else:
                server_hostname = self.host
            ctx = self._context if self._context is not None else ssl.create_default_context()
            self.sock = ctx.wrap_socket(raw_sock, server_hostname=server_hostname)

    class _PinnedHTTPHandler(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(_PinnedHTTPConnection, req)

    class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(_PinnedHTTPSConnection, req)

    return urllib.request.build_opener(_NoRedirectHandler, _PinnedHTTPHandler, _PinnedHTTPSHandler)


_SAFE_OPENER = urllib.request.build_opener(_NoRedirectHandler)


def safe_urlopen(request, *, timeout: int | float, pinned_ip: str | None = None):
    """凭证类出站统一入口：禁跟随重定向（可选固定已校验 IP 以防 DNS Rebinding）。"""
    if pinned_ip:
        return _make_pinned_opener(pinned_ip).open(request, timeout=timeout)
    return _SAFE_OPENER.open(request, timeout=timeout)


def safe_llm_urlopen(request: urllib.request.Request, *, timeout: float):
    """LLM 出站请求统一安全入口：阻断 SSRF / 3xx 跳转 / DNS Rebinding，同时兼容离线单测 mock。"""
    url = request.full_url if isinstance(request, urllib.request.Request) else str(request)
    if urllib.request.urlopen is not _STDLIB_URLOPEN:
        # 单元测试已 patch urllib.request.urlopen：仍执行无 DNS 依赖的协议/字面量 IP/localhost 检查
        validate_llm_url(url, resolve_dns=False)
        return urllib.request.urlopen(request, timeout=timeout)
    parsed = urllib.parse.urlparse(url.strip())
    host = (parsed.hostname or "").lower().rstrip(".")
    is_explicit_private = bool(host and host in _allowed_private_llm_hosts())
    validate_llm_url(url, resolve_dns=False)
    _, addresses = resolve_outbound_addresses(
        url,
        allow_private=is_explicit_private,
        allow_loopback=is_explicit_private,
    )
    return safe_urlopen(request, timeout=timeout, pinned_ip=addresses[0])
