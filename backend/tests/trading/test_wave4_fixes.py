"""Wave 4 regression tests: OKXClient proxy, bounded retries, failover, and fail-closed private routing."""
from __future__ import annotations

import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from astra_backend import okx_client


class _RespCtx:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_RespCtx":
        return self

    def __exit__(self, *args: object) -> bool:
        return False


class OKXClientHardeningTests(unittest.TestCase):
    def test_public_get_retries_429_honoring_capped_retry_after(self) -> None:
        client = okx_client.OKXClient()
        seen_urls: list[str] = []
        sleeps: list[float] = []
        err = HTTPError(
            "https://www.okx.com/api/v5/market/ticker",
            429,
            "Too Many Requests",
            {"Retry-After": "99"},
            io.BytesIO(b""),
        )

        def fake_open(req, timeout=10.0):
            seen_urls.append(req.full_url)
            if len(seen_urls) == 1:
                raise err
            return _RespCtx({"code": "0", "data": [{"instId": "BTC-USDT-SWAP", "last": "95000"}]})

        with patch.object(okx_client, "_open_url", side_effect=fake_open), \
             patch.object(okx_client, "_retry_sleep", side_effect=lambda d: sleeps.append(d)):
            data = client.ticker("BTC-USDT-SWAP")

        self.assertEqual(data, [{"instId": "BTC-USDT-SWAP", "last": "95000"}])
        self.assertEqual(
            seen_urls,
            [
                "https://www.okx.com/api/v5/market/ticker?instId=BTC-USDT-SWAP",
                "https://www.okx.com/api/v5/market/ticker?instId=BTC-USDT-SWAP",
            ],
        )
        self.assertEqual(sleeps, [5.0])

    def test_public_get_fails_over_to_aws_host_on_network_error(self) -> None:
        client = okx_client.OKXClient()
        seen_urls: list[str] = []

        def fake_open(req, timeout=10.0):
            seen_urls.append(req.full_url)
            if req.full_url.startswith("https://www.okx.com"):
                raise URLError("primary edge timeout")
            return _RespCtx({"code": "0", "data": [["1700000000000", "90000"]]})

        with patch.object(okx_client, "_open_url", side_effect=fake_open):
            candles = client.candles("BTC-USDT-SWAP", bar="1H", limit=10)

        self.assertEqual(candles, [["1700000000000", "90000"]])
        self.assertEqual(
            seen_urls,
            [
                "https://www.okx.com/api/v5/market/candles?instId=BTC-USDT-SWAP&bar=1H&limit=10",
                "https://aws.okx.com/api/v5/market/candles?instId=BTC-USDT-SWAP&bar=1H&limit=10",
            ],
        )

    def test_public_get_does_not_retry_400_or_business_error(self) -> None:
        client = okx_client.OKXClient()
        calls_400: list[str] = []
        bad_req = HTTPError(
            "https://www.okx.com/api/v5/market/ticker",
            400,
            "Bad Request",
            {},
            io.BytesIO(b""),
        )

        def fail_400(req, timeout=10.0):
            calls_400.append(req.full_url)
            raise bad_req

        with patch.object(okx_client, "_open_url", side_effect=fail_400):
            with self.assertRaises(HTTPError) as ctx:
                client.ticker("BAD-ID")
        self.assertEqual(ctx.exception.code, 400)
        self.assertEqual(len(calls_400), 1)

        calls_biz: list[str] = []

        def okx_biz_err(req, timeout=10.0):
            calls_biz.append(req.full_url)
            return _RespCtx({"code": "51000", "msg": "bad instId"})

        with patch.object(okx_client, "_open_url", side_effect=okx_biz_err):
            with self.assertRaises(RuntimeError) as ctx2:
                client.instruments("SWAP", "BAD-ID")
        self.assertIn("bad instId", str(ctx2.exception))
        self.assertEqual(len(calls_biz), 1)

    def test_private_and_post_paths_always_delegate_to_okx_rest(self) -> None:
        client = okx_client.OKXClient()
        with patch.object(okx_client, "_open_url", side_effect=AssertionError("public transport must not run")), \
             patch.object(okx_client, "current_environment", return_value="paper"), \
             patch.object(okx_client.okx_rest, "request", return_value=[{"ordId": "123"}]) as mock_req:
            out_post = client._request("POST", "/api/v5/market/ticker", {"instId": "BTC-USDT-SWAP"})
            out_priv = client._request("GET", "/api/v5/account/balance", None)

        self.assertEqual(out_post, [{"ordId": "123"}])
        self.assertEqual(out_priv, [{"ordId": "123"}])
        self.assertEqual(mock_req.call_count, 2)
        mock_req.assert_any_call("POST", "/api/v5/market/ticker", {"instId": "BTC-USDT-SWAP"}, env="paper")
        mock_req.assert_any_call("GET", "/api/v5/account/balance", None, env="paper")

    def test_proxy_url_routes_through_proxy_opener(self) -> None:
        class _FakeOpener:
            def __init__(self) -> None:
                self.seen = []

            def open(self, req, timeout=10.0):
                self.seen.append((req.full_url, timeout))
                return _RespCtx({"code": "0", "data": []})

        opener = _FakeOpener()
        req = okx_client.Request("https://www.okx.com/api/v5/market/ticker", method="GET")
        with patch.object(okx_client, "exchange_http_proxy", return_value="http://127.0.0.1:7890"), \
             patch.object(okx_client, "build_opener", return_value=opener) as mock_builder, \
             patch.object(okx_client, "urlopen", side_effect=AssertionError("direct urlopen must not be called")):
            with okx_client._open_url(req, timeout=7.5) as resp:
                self.assertEqual(json.loads(resp.read().decode("utf-8")), {"code": "0", "data": []})

        self.assertEqual(mock_builder.call_count, 1)
        handler = mock_builder.call_args[0][0]
        self.assertIsInstance(handler, okx_client.ProxyHandler)
        self.assertEqual(handler.proxies, {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"})
        self.assertEqual(opener.seen, [("https://www.okx.com/api/v5/market/ticker", 7.5)])


if __name__ == "__main__":
    unittest.main()
