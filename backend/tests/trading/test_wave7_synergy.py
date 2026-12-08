"""Wave 3 / Synergy regression tests: cross-venue funding signal & factor payload passthrough."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import urllib.error

from astra_backend.dashboard_payload import factors as F
from scripts.factors import cross_venue_funding as cvf


class _FakeResp:
    def __init__(self, payload: object):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class CrossVenueFundingTests(unittest.TestCase):
    def test_normalize_funding_to_8h_and_carry_spread(self):
        # 1h rate 0.0001 => 0.08% per 8h; 8h rate 0.0001 => 0.01% per 8h
        hl_rate = cvf.normalize_funding_to_8h(0.0001, 1.0)
        okx_rate = cvf.normalize_funding_to_8h(0.0001, 8.0)
        self.assertAlmostEqual(hl_rate, 0.08, places=6)
        self.assertAlmostEqual(okx_rate, 0.01, places=6)

        carry = cvf.compute_cross_venue_carry({
            "okx": {"rate_8h_pct": okx_rate, "interval_h": 8.0, "mark_price": 100000.0},
            "hyperliquid": {"rate_8h_pct": hl_rate, "interval_h": 1.0, "mark_price": 100050.0},
        })
        self.assertEqual(carry["venue_count"], 2)
        self.assertEqual(carry["best_long_venue"], "okx")
        self.assertEqual(carry["best_short_venue"], "hyperliquid")
        self.assertAlmostEqual(carry["spread_8h_pct"], 0.07, places=6)
        self.assertAlmostEqual(carry["basis_bps"], 5.0, places=2)

    def test_collect_degrades_cleanly_on_geo_block_and_retries_429(self):
        attempts = {"hl": 0}

        def fake_http(url: str, *, data=None, timeout=8.0, retries=2):
            if "hyperliquid" in url:
                attempts["hl"] += 1
                if attempts["hl"] == 1:
                    raise urllib.error.HTTPError(url, 429, "Too Many Requests", {"Retry-After": "0"}, None)
                return [
                    {"universe": [{"name": "BTC"}]},
                    [{"funding": "0.00005", "markPx": "100000"}],
                ]
            if "binance" in url:
                raise urllib.error.HTTPError(url, 451, "Unavailable For Legal Reasons", {}, None)
            if "gateio" in url:
                return [{"name": "BTC_USDT", "funding_rate": "0.0001", "funding_interval": 28800, "mark_price": "100010"}]
            return {}

        with mock.patch.dict(os.environ, {"ASTRA_TESTING": "1"}):
            with mock.patch.object(cvf, "_open_url") as open_mock:
                def opener(req, timeout=8.0):
                    url = req.full_url
                    if "hyperliquid" in url:
                        attempts["hl"] += 1
                        if attempts["hl"] == 1:
                            raise urllib.error.HTTPError(url, 429, "Too Many Requests", {"Retry-After": "0"}, None)
                        return _FakeResp([
                            {"universe": [{"name": "BTC"}]},
                            [{"funding": "0.00005", "markPx": "100000"}],
                        ])
                    if "binance" in url:
                        raise urllib.error.HTTPError(url, 451, "Unavailable For Legal Reasons", {}, None)
                    if "gateio" in url:
                        return _FakeResp([{"name": "BTC_USDT", "funding_rate": "0.0001", "funding_interval": 28800, "mark_price": "100010"}])
                    raise urllib.error.URLError("offline")

                open_mock.side_effect = opener
                res = cvf.collect_cross_venue_funding(["BTC-USDT-SWAP"], venues=("hyperliquid", "gate", "binance"))

        self.assertEqual(attempts["hl"], 2)
        self.assertIn("binance", res["errors"])
        btc = res["symbols"]["BTC"]
        self.assertEqual(btc["venue_count"], 2)
        self.assertEqual(btc["best_long_venue"], "gate")
        self.assertEqual(btc["best_short_venue"], "hyperliquid")


class FactorCrossVenueFundingPassthroughTests(unittest.TestCase):
    def test_passthrough_none_when_absent_and_reads_json_when_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            lib = tdir / "factor_library_snapshot.json"
            dec = tdir / "ai_brain_decisions.json"
            st = tdir / "trading_state.json"
            lib.write_text(json.dumps({"instruments": [{"instId": "BTC-USDT-SWAP", "smart_money_derivatives": {}}]}), encoding="utf-8")
            dec.write_text("{}", encoding="utf-8")
            st.write_text("{}", encoding="utf-8")

            with mock.patch.object(F, "load_instruments", return_value=[{"instId": "BTC-USDT-SWAP", "name": "BTC"}]):
                rows_absent, _ = F._build_factors_from_local_files(lib, dec, st, [], "2026-12-08 12:00:00")
            self.assertIsNone(rows_absent[0]["derivatives"]["cross_venue_funding"])

            cvf_file = tdir / "cross_venue_funding.json"
            cvf_file.write_text(
                json.dumps({"symbols": {"BTC": {"spread_8h_pct": 0.05, "best_long_venue": "okx", "best_short_venue": "hyperliquid"}}}),
                encoding="utf-8",
            )
            with mock.patch.object(F, "load_instruments", return_value=[{"instId": "BTC-USDT-SWAP", "name": "BTC"}]):
                rows_present, _ = F._build_factors_from_local_files(lib, dec, st, [], "2026-12-08 12:00:00")
            self.assertEqual(rows_present[0]["derivatives"]["cross_venue_funding"]["spread_8h_pct"], 0.05)


if __name__ == "__main__":
    unittest.main()
