"""Wave 5 regression tests: SSRF hardening in net_security, okx_rest proxy & Retry-After, and docker-start."""
from __future__ import annotations

import io
import json
import socket
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from astra_backend import net_security
from scripts import okx_rest
from scripts.okx_runtime import OKXEnvironment


def _addr(ip: str):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    return [(family, socket.SOCK_STREAM, 6, "", (ip, 443))]


class _RespCtx:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_RespCtx":
        return self

    def __exit__(self, *args: object) -> bool:
        return False


def _demo_env() -> OKXEnvironment:
    return OKXEnvironment(
        mode="demo",
        api_key="test-key",
        secret_key="test-secret",
        passphrase="test-passphrase",
        base_url="https://www.okx.com",
        source="wave5-test",
    )


class NetSecuritySsrfTests(unittest.TestCase):
    def test_cloud_metadata_and_ipv4_mapped_loopback_rejected_even_with_allow_private(self) -> None:
        for ip in ("100.100.100.200", "::ffff:127.0.0.1", "::ffff:169.254.169.254", "::ffff:100.100.100.200"):
            with self.subTest(ip=ip):
                with patch("socket.getaddrinfo", return_value=_addr(ip)):
                    with self.assertRaises(ValueError):
                        net_security.validate_outbound_url("https://metadata.example/latest")
                    with self.assertRaises(ValueError):
                        net_security.validate_outbound_url("https://metadata.example/latest", allow_private=True)

    def test_cgnat_and_ipv4_mapped_private_require_allow_private(self) -> None:
        for ip in ("100.64.0.1", "::ffff:10.0.0.1"):
            with self.subTest(ip=ip):
                with patch("socket.getaddrinfo", return_value=_addr(ip)):
                    with self.assertRaises(ValueError):
                        net_security.validate_outbound_url("https://internal.example/hook")
                    self.assertEqual(
                        net_security.validate_outbound_url("https://internal.example/hook", allow_private=True),
                        "https://internal.example/hook",
                    )

    def test_public_ip_allowed_by_default(self) -> None:
        with patch("socket.getaddrinfo", return_value=_addr("93.184.216.34")):
            self.assertEqual(
                net_security.validate_outbound_url("https://example.com/hook/"),
                "https://example.com/hook",
            )


class OkxRestHardeningTests(unittest.TestCase):
    def test_proxy_routes_through_proxy_opener(self) -> None:
        class _FakeOpener:
            def __init__(self) -> None:
                self.seen = []

            def open(self, req, timeout=20.0):
                self.seen.append((req.full_url, timeout))
                return _RespCtx({"code": "0", "data": [{"ccy": "USDT"}]})

        opener = _FakeOpener()
        with patch("astra_backend.editions.exchange_http_proxy", return_value="http://127.0.0.1:7890"), \
             patch.object(okx_rest, "_venue_delegate", return_value=None), \
             patch.object(okx_rest, "build_opener", return_value=opener) as mock_builder, \
             patch.object(okx_rest, "urlopen", side_effect=AssertionError("bare urlopen must not run")):
            rows = okx_rest.request("GET", "/api/v5/account/balance", env=_demo_env())

        self.assertEqual(rows, [{"ccy": "USDT"}])
        handler = mock_builder.call_args[0][0]
        self.assertIsInstance(handler, okx_rest.ProxyHandler)
        self.assertEqual(handler.proxies, {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"})
        self.assertEqual(len(opener.seen), 1)

    def test_unproxied_get_uses_urlopen_and_honors_capped_retry_after(self) -> None:
        calls = 0

        def fake_urlopen(req, timeout=20.0):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise HTTPError(
                    req.full_url,
                    429,
                    "Too Many Requests",
                    {"Retry-After": "99"},
                    io.BytesIO(b""),
                )
            return _RespCtx({"code": "0", "data": [{"instId": "BTC-USDT-SWAP"}]})

        with patch("astra_backend.editions.exchange_http_proxy", return_value=""), \
             patch.object(okx_rest, "_venue_delegate", return_value=None), \
             patch.object(okx_rest, "urlopen", side_effect=fake_urlopen), \
             patch.object(okx_rest.time, "sleep") as mock_sleep:
            rows = okx_rest.request("GET", "/api/v5/account/positions", env=_demo_env())

        self.assertEqual(rows, [{"instId": "BTC-USDT-SWAP"}])
        self.assertEqual(calls, 2)
        mock_sleep.assert_called_once_with(5.0)

    def test_post_never_retries_on_429_or_503(self) -> None:
        for status in (429, 503):
            with self.subTest(status=status):
                err = HTTPError(
                    "https://www.okx.com/api/v5/trade/order",
                    status,
                    "Transient",
                    {"Retry-After": "1"},
                    io.BytesIO(b""),
                )
                with patch("astra_backend.editions.exchange_http_proxy", return_value=""), \
                     patch.object(okx_rest, "_venue_delegate", return_value=None), \
                     patch.object(okx_rest, "urlopen", side_effect=err) as mock_open, \
                     patch.object(okx_rest.time, "sleep") as mock_sleep:
                    with self.assertRaises(RuntimeError):
                        okx_rest.request("POST", "/api/v5/trade/cancel-order", {"instId": "BTC-USDT-SWAP", "ordId": "1"}, env=_demo_env())
                self.assertEqual(mock_open.call_count, 1)
                mock_sleep.assert_not_called()


class DockerStartHardeningTests(unittest.TestCase):
    def test_docker_start_uses_strict_mode_and_creates_config_dir(self) -> None:
        script = (ROOT / "deploy" / "docker-start.sh").read_text(encoding="utf-8")
        self.assertIn("set -euo pipefail", script)
        self.assertIn('"$ROOT_DIR/config"', script)


if __name__ == "__main__":
    unittest.main()
