"""Wave 2 (P1) regression tests: bounded venue retries, Gate OCO fail-closed, metrics, and backend logs."""
from __future__ import annotations

import contextlib
import importlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from astra_backend import metrics as M
from astra_backend.dependencies import resolve_backend_log_name
from astra_backend.exchanges import binance as binance_mod
from astra_backend.exchanges import gate as gate_mod
from astra_backend.routers import system as system_router


def _http_err(url: str, code: int, body: dict | str, headers: dict | None = None) -> HTTPError:
    raw = json.dumps(body) if isinstance(body, dict) else str(body)
    return HTTPError(url, code, "ERR", headers or {}, io.BytesIO(raw.encode("utf-8")))


class _RespCtx:
    def __init__(self, payload: object):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _DummySession:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    def get(self, url, params=None, timeout=4.0, proxies=None):
        idx = self.calls
        self.calls += 1
        outcome = self.outcomes[idx]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class ExchangeBoundedRetryTests(unittest.TestCase):
    def test_binance_public_get_retries_on_429_and_503_with_retry_after(self):
        adapter = binance_mod.BinanceAdapter()
        sleeps: list[float] = []
        sess = _DummySession([
            SimpleNamespace(status_code=429, headers={"Retry-After": "2"}, json=lambda: {}),
            SimpleNamespace(status_code=503, headers={}, json=lambda: {}),
            SimpleNamespace(status_code=200, headers={}, json=lambda: {"ok": True}),
        ])
        with (
            patch.object(adapter, "get_session", return_value=sess),
            patch.object(binance_mod, "_retry_sleep", side_effect=sleeps.append),
        ):
            res = adapter._public_get("/fapi/v1/ping")
        self.assertEqual(res, {"ok": True})
        self.assertEqual(sess.calls, 3)
        self.assertEqual(sleeps, [2.0, 0.5])

    def test_binance_public_get_does_not_retry_418(self):
        adapter = binance_mod.BinanceAdapter()
        sess = _DummySession([
            SimpleNamespace(status_code=418, headers={"Retry-After": "10"}, json=lambda: {}),
            SimpleNamespace(status_code=200, headers={}, json=lambda: {"should_not_reach": True}),
        ])
        with patch.object(adapter, "get_session", return_value=sess):
            res = adapter._public_get("/fapi/v1/ping")
        self.assertIsNone(res)
        self.assertEqual(sess.calls, 1)

    def test_binance_signed_get_resigns_each_retry_and_post_never_retries(self):
        adapter = binance_mod.BinanceAdapter()
        env = SimpleNamespace(api_key="k", secret_key="s", base_url="https://fapi.binance.com")

        # GET retries on 429 and refreshes timestamp/signature each attempt
        times = iter([1000.0, 1001.0])
        seen_urls: list[str] = []
        sleeps: list[float] = []

        def fake_open(req, timeout=15.0):
            seen_urls.append(req.full_url)
            if len(seen_urls) == 1:
                raise _http_err(req.full_url, 429, {"code": -1003, "msg": "too many"}, {"Retry-After": "1"})
            return _RespCtx({"balance": "100"})

        with (
            patch.object(binance_mod.time, "time", side_effect=lambda: next(times)),
            patch.object(binance_mod, "_open_url", side_effect=fake_open),
            patch.object(binance_mod, "_retry_sleep", side_effect=sleeps.append),
        ):
            out = adapter.signed_request("GET", "/fapi/v2/balance", env=env)
        self.assertEqual(out, {"balance": "100"})
        self.assertEqual(len(seen_urls), 2)
        self.assertIn("timestamp=1000000", seen_urls[0])
        self.assertIn("timestamp=1001000", seen_urls[1])
        self.assertNotEqual(seen_urls[0], seen_urls[1])
        self.assertEqual(sleeps, [1.0])

        # POST never retries on 503
        post_calls = 0

        def fake_post_open(req, timeout=15.0):
            nonlocal post_calls
            post_calls += 1
            raise _http_err(req.full_url, 503, {"code": -1000, "msg": "busy"})

        with patch.object(binance_mod, "_open_url", side_effect=fake_post_open):
            with self.assertRaises(binance_mod.BinanceAPIError):
                adapter.signed_request("POST", "/fapi/v1/order", params={"symbol": "BTCUSDT"}, env=env)
        self.assertEqual(post_calls, 1)

    def test_gate_public_and_signed_get_retries_and_post_no_retry(self):
        adapter = gate_mod.GateAdapter()
        sleeps: list[float] = []
        sess = _DummySession([
            RuntimeError("reset"),
            SimpleNamespace(status_code=429, headers={"Retry-After": "9"}, json=lambda: {}),
            SimpleNamespace(status_code=200, headers={}, json=lambda: [{"name": "BTC_USDT"}]),
        ])
        with (
            patch.object(adapter, "get_session", return_value=sess),
            patch.object(gate_mod, "_retry_sleep", side_effect=sleeps.append),
        ):
            res = adapter._public_get("/api/v4/futures/usdt/contracts")
        self.assertEqual(res, [{"name": "BTC_USDT"}])
        self.assertEqual(sess.calls, 3)
        # Retry-After=9 capped at 5.0
        self.assertEqual(sleeps, [0.25, 5.0])

        env = SimpleNamespace(api_key="gk", secret_key="gs", base_url="https://api.gateio.ws")
        seen_headers: list[dict] = []
        ticks = iter([2000.0, 2002.0])

        def fake_gate_get(req, timeout=15.0):
            seen_headers.append(dict(req.headers))
            if len(seen_headers) == 1:
                raise _http_err(req.full_url, 503, {"label": "SERVER_ERROR", "message": "busy"})
            return _RespCtx({"total": "50"})

        with (
            patch.object(gate_mod.time, "time", side_effect=lambda: next(ticks)),
            patch.object(gate_mod, "_open_url", side_effect=fake_gate_get),
            patch.object(gate_mod, "_retry_sleep"),
        ):
            out = adapter.signed_request("GET", "/api/v4/futures/usdt/accounts", env=env)
        self.assertEqual(out, {"total": "50"})
        self.assertEqual(len(seen_headers), 2)
        self.assertEqual(seen_headers[0]["Timestamp"], "2000")
        self.assertEqual(seen_headers[1]["Timestamp"], "2002")
        self.assertNotEqual(seen_headers[0]["Sign"], seen_headers[1]["Sign"])

        # POST never retries on 503
        post_calls = 0

        def fake_gate_post(req, timeout=15.0):
            nonlocal post_calls
            post_calls += 1
            raise _http_err(req.full_url, 503, {"label": "SERVER_ERROR", "message": "busy"})

        with patch.object(gate_mod, "_open_url", side_effect=fake_gate_post):
            with self.assertRaises(gate_mod.GateAPIError):
                adapter.signed_request("POST", "/api/v4/futures/usdt/orders", body={"contract": "BTC_USDT"}, env=env)
        self.assertEqual(post_calls, 1)


class GateRestFailClosedOcoTests(unittest.TestCase):
    def setUp(self):
        import scripts.venues.gate_rest as gate_rest
        self.gate_rest = importlib.reload(gate_rest)

    def test_positions_failure_aborts_before_attach_when_size_positive(self):
        dummy_adapter = SimpleNamespace(
            detect_position_mode=lambda env=None: "single",
            attach_protective_orders=lambda *a, **kw: self.fail("should not place protective orders"),
        )
        with (
            patch.object(self.gate_rest, "_resolve_env", return_value=SimpleNamespace(mode="demo", venue="gate")),
            patch.object(self.gate_rest, "_adapter_for", return_value=dummy_adapter),
            patch("scripts.trader.brackets.instrument_price_tick", return_value=0.1),
            patch("scripts.trader.brackets.align_protection_price", side_effect=lambda p, *a, **kw: p),
            patch.object(self.gate_rest, "positions", side_effect=RuntimeError("positions timeout")),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                self.gate_rest.place_algo_oco(
                    inst_id="BTC-USDT-SWAP",
                    side="sell",
                    size="3",
                    tp_trigger_px="110000",
                    sl_trigger_px="95000",
                    pos_side="long",
                )
        self.assertIn("positions()", str(ctx.exception))

    def test_partial_oco_leg_cancels_stray_leg_and_raises(self):
        canceled: list[str] = []
        dummy_adapter = SimpleNamespace(
            detect_position_mode=lambda env=None: "single",
            attach_protective_orders=lambda *a, **kw: {"sl": "sl-999", "tp": ""},
        )
        with (
            patch.object(self.gate_rest, "_resolve_env", return_value=SimpleNamespace(mode="demo", venue="gate")),
            patch.object(self.gate_rest, "_adapter_for", return_value=dummy_adapter),
            patch("scripts.trader.brackets.instrument_price_tick", return_value=0.1),
            patch("scripts.trader.brackets.align_protection_price", side_effect=lambda p, *a, **kw: p),
            patch.object(self.gate_rest, "positions", return_value=[]),
            patch.object(
                self.gate_rest,
                "cancel_algo_orders",
                side_effect=lambda algo_id, **kw: canceled.append(str(algo_id)) or [],
            ),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                self.gate_rest.place_algo_oco(
                    inst_id="BTC-USDT-SWAP",
                    side="sell",
                    size="3",
                    tp_trigger_px="110000",
                    sl_trigger_px="95000",
                    pos_side="long",
                )
        self.assertEqual(canceled, ["sl-999"])
        self.assertIn("incomplete", str(ctx.exception).lower())


class MetricsAndLogResolutionTests(unittest.TestCase):
    def test_optional_metrics_omitted_when_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            self.assertIsNone(M.collect_protection_watchdog(td / "protection_watchdog_state.json"))
            self.assertIsNone(M.collect_circuit_breaker(td / "circuit_breaker.json"))
            self.assertIsNone(M.collect_execution_backlog(td / "astra_trace.db", td / "astra_gateway.db"))

            snap = M.build_snapshot(
                data_dir=td,
                venue_health={"updated_utc": "2026-12-08 00:00:00", "venues": {}},
                model_stats={"total_calls": 1, "successful_calls": 1, "avg_duration_ms": 10, "total_tokens": 1},
                risk_limits={"max_leverage": 5.0},
                market_data_health={"written_at_ms": 1700000000000},
                now=1700000005.0,
            )
            self.assertFalse(snap["sources"]["protection_watchdog"])
            self.assertFalse(snap["sources"]["circuit_breaker"])
            self.assertFalse(snap["sources"]["execution_backlog"])
            text = M.render_prometheus(snap)
            self.assertIn('astra_metrics_source_ok{source="protection_watchdog",required="0"} 0', text)
            self.assertNotIn("astra_protection_watchdog_age_seconds", text)
            self.assertNotIn("astra_circuit_breaker_active", text)
            self.assertNotIn("astra_execution_order_intents_backlog", text)

    def test_optional_metrics_emit_cleanly_and_close_sqlite(self):
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            (td / "protection_watchdog_state.json").write_text(
                json.dumps({
                    "ts": 1000,
                    "checked_positions": 2,
                    "repaired": [{"id": 1}],
                    "renewed": [],
                    "warnings": ["w1", "w2"],
                    "errors": [],
                }),
                encoding="utf-8",
            )
            (td / "circuit_breaker.json").write_text(
                json.dumps({"active": True, "expires_at_ts": 1300}),
                encoding="utf-8",
            )
            trace_db = td / "astra_trace.db"
            with contextlib.closing(sqlite3.connect(str(trace_db))) as conn:
                conn.execute("CREATE TABLE order_intents (state TEXT NOT NULL, protection_state TEXT NOT NULL)")
                conn.executemany(
                    "INSERT INTO order_intents (state, protection_state) VALUES (?, ?)",
                    [("submitted", "unverified"), ("pending", "ok"), ("filled", "missing")],
                )
                conn.commit()
            gw_db = td / "astra_gateway.db"
            with contextlib.closing(sqlite3.connect(str(gw_db))) as conn:
                conn.execute("CREATE TABLE deliveries (status TEXT NOT NULL)")
                conn.executemany("INSERT INTO deliveries (status) VALUES (?)", [("pending",), ("retry",), ("sent",)])
                conn.commit()

            snap = M.build_snapshot(
                data_dir=td,
                venue_health={"updated_utc": "2026-12-08 00:00:00", "venues": {}},
                model_stats={"total_calls": 1, "successful_calls": 1, "avg_duration_ms": 10, "total_tokens": 1},
                risk_limits={"max_leverage": 5.0},
                market_data_health={"written_at_ms": 1000000},
                now=1060.0,
            )
            text = M.render_prometheus(snap)
            self.assertIn("astra_protection_watchdog_age_seconds 60", text)
            self.assertIn("astra_protection_watchdog_repaired_count 1", text)
            self.assertIn("astra_protection_watchdog_warnings_count 2", text)
            self.assertIn("astra_circuit_breaker_active 1", text)
            self.assertIn("astra_circuit_breaker_remaining_seconds 240", text)
            self.assertIn('astra_execution_order_intents_backlog{state="submitted"} 1', text)
            self.assertIn("astra_execution_order_intents_unprotected 2", text)
            self.assertIn('astra_gateway_deliveries_backlog{status="pending"} 1', text)
            self.assertIn('astra_gateway_deliveries_backlog{status="retry"} 1', text)

            # Verify HELP/TYPE pairing across full output including new metrics
            helps = [ln.split()[2] for ln in text.splitlines() if ln.startswith("# HELP ")]
            types = [ln.split()[2] for ln in text.splitlines() if ln.startswith("# TYPE ")]
            self.assertEqual(helps, types)
            self.assertEqual(len(helps), len(set(helps)))

    def test_resolve_backend_log_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            logs = Path(tmp)
            self.assertEqual(resolve_backend_log_name(logs), "uvicorn.log")
            self.assertIs(system_router.resolve_backend_log_name, resolve_backend_log_name)

            ab = logs / "astra_backend.log"
            uv = logs / "uvicorn.log"
            ab.write_text("line1\n", encoding="utf-8")
            uv.write_text("", encoding="utf-8")
            os.utime(ab, (1000, 1000))
            os.utime(uv, (2000, 2000))
            # Prefer non-empty file over newer empty file
            self.assertEqual(resolve_backend_log_name(logs), "astra_backend.log")

            uv.write_text("uvicorn ready\n", encoding="utf-8")
            os.utime(uv, (2500, 2500))
            self.assertEqual(resolve_backend_log_name(logs), "uvicorn.log")


if __name__ == "__main__":
    unittest.main()
