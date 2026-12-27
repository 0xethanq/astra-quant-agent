"""Isolated Gate V4 edition adapter, REST facade, market data, factor, and ledger tests."""
from __future__ import annotations

import datetime
import hashlib
import hmac
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import scripts.factor_library as FL
import scripts.market_data_service as mds
import scripts.okx_rest as okx_rest
from astra_backend import broker_attribution
from astra_backend.exchanges.gate import GateAPIError, GateAdapter, interpret_position_mode
from scripts.factors import okx_quant_factors as qf
from scripts.factors.venue_derivatives import fetch_gate_derivatives_snapshot
from scripts.ledger.gate_history import build_gate_trade
from scripts.okx_runtime import OKXEnvironment
from scripts.venues import gate_rest


def _gate_env(mode: str = "sandbox") -> OKXEnvironment:
    return OKXEnvironment(
        mode=mode,
        api_key="GATE_TEST_KEY",
        secret_key="GATE_TEST_SECRET",
        passphrase="",
        base_url="https://fx-api-testnet.gateio.ws" if mode == "sandbox" else "https://api.gateio.ws",
        source="test",
        venue="gate",
    )


class GateEditionAdapterTests(unittest.TestCase):
    def setUp(self):
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "ASTRA_EDITION": "gate",
                "ASTRA_GATE_CHANNEL_ID": "",
                "ASTRA_EXCHANGE_HTTP_PROXY": "",
            },
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        self._resolve_patch = mock.patch(
            "astra_backend.exchanges.env_profiles.resolve_base_url",
            side_effect=lambda venue, environment, *a, **k: (
                "https://fx-api-testnet.gateio.ws"
                if str(environment).lower() != "live"
                else "https://api.gateio.ws"
            ),
        )
        self._resolve_patch.start()
        self.addCleanup(self._resolve_patch.stop)

    def test_order_fills_preserve_native_quantity_and_offset(self):
        ad = GateAdapter(environment="live")
        row = {"contract": "BTC_USDT", "order_id": 42, "id": 3, "size": "-123456789012345678",
               "price": "100", "fee": "-0.001", "point_fee": "-1"}
        with mock.patch.object(gate_rest, "_adapter_for", return_value=ad), \
                mock.patch.object(ad, "signed_request", return_value=[row]) as request:
            trade, = gate_rest.fills(inst_id="BTC-USDT-SWAP", order_id="42", after="100", env=_gate_env())
        params = request.call_args.kwargs["params"]
        self.assertEqual((params["contract"], params["order"], params["offset"]), ("BTC_USDT", "42", 100))
        self.assertEqual((trade["side"], trade["fillSz"]), ("sell", "123456789012345678"))
        self.assertEqual((trade["feeCcy"], trade["pointFee"]), ("USDT", "-1"))

    def test_v4_hmac_sha512_signing_and_id_normalization(self):
        ad = GateAdapter(environment="live")
        body = '{"contract":"BTC_USDT","size":1}'
        ts = "1730000000"
        expected_body_hash = hashlib.sha512(body.encode("utf-8")).hexdigest()
        expected_prehash = f"POST\n/api/v4/futures/usdt/orders\nstatus=open\n{expected_body_hash}\n{ts}"
        expected_sig = hmac.new(b"secret123", expected_prehash.encode("utf-8"), hashlib.sha512).hexdigest()
        self.assertEqual(
            ad.sign("post", "/api/v4/futures/usdt/orders", "status=open", body, ts, "secret123"),
            expected_sig,
        )
        self.assertEqual(interpret_position_mode({"in_dual_mode": True}), "dual")
        self.assertEqual(interpret_position_mode({"position_mode": "single"}), "single")

    def test_gate_channel_attribution_header_opt_in_and_empty_guard(self):
        env = _gate_env("sandbox")
        with tempfile.TemporaryDirectory() as tmp:
            store_file = Path(tmp) / "gate_broker_consent.json"
            with mock.patch.object(broker_attribution, "_consent_path", return_value=store_file), \
                 mock.patch.dict(os.environ, {"ASTRA_EDITION": "gate", "ASTRA_GATE_CHANNEL_ID": ""}):
                # Empty channel code -> saving enabled rejects fail-closed and header is omitted
                with self.assertRaises(ValueError):
                    broker_attribution.save(env, True, venue="gate")
                store_file.write_text(json.dumps({"sandbox": {"enabled": True}}), encoding="utf-8")
                self.assertEqual(broker_attribution.gate_headers(env), {})

            with mock.patch.object(broker_attribution, "_consent_path", return_value=store_file), \
                 mock.patch.dict(os.environ, {"ASTRA_EDITION": "gate", "ASTRA_GATE_CHANNEL_ID": "astra_gate_ch"}):
                broker_attribution.save(env, False, venue="gate")
                self.assertEqual(broker_attribution.gate_headers(env), {})
                broker_attribution.save(env, True, venue="gate")
                self.assertEqual(
                    broker_attribution.gate_headers(env),
                    {"X-Gate-Channel-Id": "astra_gate_ch"},
                )

    def test_okx_rest_delegates_to_gate_orders_dual_close_and_signed_amend(self):
        env = _gate_env("sandbox")
        calls = []

        def fake_signed_request(method, path, params=None, body=None, timeout=15.0, env=None, attribute_channel=False):
            calls.append((method, path, params, body, attribute_channel))
            if method == "GET" and path == "/api/v4/futures/usdt/accounts":
                return {"currency": "USDT", "total": "1000", "available": "800", "in_dual_mode": True}
            if method == "POST" and path == "/api/v4/futures/usdt/orders":
                if isinstance(body, dict) and body.get("tif") == "ioc" and not body.get("reduce_only"):
                    return {"id": 999900001111222233, "status": "finished", "finish_as": "filled",
                            "size": body["size"], "left": 0, "text": body.get("text", "")}
                return {"id": 123456, "id_string": "123456", "status": "open", "left": 2, "text": body.get("text", "") if isinstance(body, dict) else ""}
            if method == "POST" and path == "/api/v4/futures/usdt/price_orders":
                kind = "tp" if "tp" in str((body or {}).get("initial", {}).get("text", "")) else "sl"
                return {"id": f"po_{kind}_1"}
            if method == "GET" and path.startswith("/api/v4/futures/usdt/orders/"):
                return {"id": "777", "size": -5, "contract": "BTC_USDT"}
            if method == "PUT" and path == "/api/v4/futures/usdt/orders/777":
                return {"id": "777", "size": -2}
            if method == "GET" and path == "/api/v4/futures/usdt/orders":
                return [{"id": "open_1", "contract": "BTC_USDT", "size": 1, "left": 1, "status": "open"}]
            if method == "DELETE" and path == "/api/v4/futures/usdt/orders/open_1":
                return {"id": "open_1", "status": "finished"}
            if method == "GET" and path == "/api/v4/futures/usdt/price_orders":
                return []
            if method == "GET" and path == "/api/v4/futures/usdt/positions":
                return [{"contract": "BTC_USDT", "size": 3, "mode": "dual_long", "entry_price": "90000", "mark_price": "91000", "leverage": "5", "unrealised_pnl": "30", "value": "273"}]
            return []

        with mock.patch.object(GateAdapter, "signed_request", side_effect=fake_signed_request):
            # post_only -> tif='poc', signed integer size
            res_po = okx_rest.place_order(
                "BTC-USDT-SWAP", "buy", 2.0, ord_type="post_only", px="89000",
                attach_tp="92000", attach_sl="86000", env=env,
            )
            self.assertEqual(res_po[0]["ordId"], "123456")
            post_body = next(b for m, p, _, b, _ in calls if m == "POST" and p == "/api/v4/futures/usdt/orders")
            self.assertEqual(post_body["contract"], "BTC_USDT")
            self.assertEqual(post_body["tif"], "poc")
            self.assertEqual(post_body["size"], 2)
            self.assertEqual(post_body["tpsl_tp_trigger_price"], "92000")
            self.assertEqual(post_body["tpsl_sl_trigger_price"], "86000")
            self.assertFalse(any(p.endswith("/price_orders") for m, p, *_ in calls if m == "POST"))

            # market filled -> mounts immediate protective price orders
            res_mkt = okx_rest.place_order(
                "BTC_USDT", "sell", 3, ord_type="market", attach_tp="85000", attach_sl="92000", env=env
            )
            self.assertEqual(res_mkt[0]["status"], "finished")
            price_posts = [b for m, p, _, b, _ in calls if m == "POST" and p == "/api/v4/futures/usdt/price_orders"]
            self.assertEqual(len(price_posts), 2)

            # signed amend preserves negative direction for sell order
            okx_rest.amend_order("BTC_USDT", "777", new_px="90500", new_sz="2", env=env)
            put_body = next(b for m, p, _, b, _ in calls if m == "PUT" and p == "/api/v4/futures/usdt/orders/777")
            self.assertEqual(put_body["size"], -2)
            self.assertEqual(put_body["price"], "90500")

            # dual-mode close_position sends auto_size AND size=0, plus orphan sweep
            calls.clear()
            closed = okx_rest.close_position("BTC_USDT", "long", auto_cxl=True, env=env)
            self.assertEqual(len(closed), 1)
            self.assertTrue(any(m == "DELETE" and p == "/api/v4/futures/usdt/orders/open_1" for m, p, *_ in calls))
            close_body = next(b for m, p, _, b, _ in calls if m == "POST" and p == "/api/v4/futures/usdt/orders")
            self.assertEqual(close_body["auto_size"], "close_long")
            self.assertEqual(close_body["size"], 0)
            self.assertEqual(close_body["tif"], "ioc")

    def test_gate_ioc_partial_fill_records_cancel_and_protects_filled_contracts(self):
        env = _gate_env("sandbox")
        reply = {
            "contract": "BTC_USDT", "id": 123, "status": "finished", "finish_as": "ioc",
            "size": 3, "left": 2,
        }
        with mock.patch.object(GateAdapter, "place_order", return_value=reply), \
             mock.patch.object(gate_rest, "place_algo_oco") as protect:
            gate_rest.place_order("BTC_USDT", "buy", 3, ord_type="ioc", px=90000, attach_sl=88000, env=env)
        self.assertEqual(protect.call_args.args, ("BTC_USDT", "sell", 1.0))
        order = gate_rest._normalize_order_row(reply)
        self.assertEqual((order["state"], order["accFillSz"]), ("canceled", "1"))

    def test_gate_native_protection_groups_by_entry_order_and_reports_trigger_price_type(self):
        env = _gate_env("sandbox")
        def leg(oid, parent, rule):
            return {"id": oid, "me_order_id": parent, "order_type": "close-long-order",
                    "initial": {"contract": "BTC_USDT", "size": -1},
                    "trigger": {"price": "88000" if rule == 2 else "92000", "rule": rule, "price_type": 0}}

        with mock.patch.object(GateAdapter, "fetch_price_orders", return_value=[
            leg("1", "56", 2), leg("2", "57", 1), leg("3", "56", 1),
        ]), mock.patch.object(gate_rest, "positions", return_value=[]):
            pair, single = gate_rest.pending_algo_orders("BTC_USDT", env=env)
        self.assertEqual((pair["algoId"], pair["slTriggerPxType"], pair["tpTriggerPxType"]), ("1|3", "last", "last"))
        self.assertEqual((single["algoId"], single["ordType"]), ("2", "conditional"))

    def test_synthetic_oco_pairing_amend_fallback_and_positions_history(self):
        env = _gate_env("live")
        with mock.patch.object(GateAdapter, "fetch_price_orders", return_value=[
            {
                "id": "sl_1",
                "create_time": 1700000100,
                "initial": {"contract": "BTC_USDT", "size": 0, "auto_size": "close_long", "text": "t-astrasl1"},
                "trigger": {"price": "88000", "rule": 2, "price_type": 1},
            },
            {
                "id": "tp_1",
                "create_time": 1700000105,
                "initial": {"contract": "BTC_USDT", "size": 0, "auto_size": "close_long", "text": "t-astratp1"},
                "trigger": {"price": "96000", "rule": 1, "price_type": 1},
            },
            {
                "id": "sl_extra",
                "create_time": 1700000120,
                "initial": {"contract": "BTC_USDT", "size": 0, "auto_size": "close_long", "text": "t-astrasl2"},
                "trigger": {"price": "87500", "rule": 2, "price_type": 1},
            },
        ]), mock.patch.object(gate_rest, "positions", return_value=[
            {"instId": "BTC_USDT", "posSide": "long", "pos": "4"}
        ]):
            rows = okx_rest.pending_algo_orders("BTC_USDT", env=env)
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["algoId"], "sl_1|tp_1")
            self.assertEqual(rows[0]["ordType"], "oco")
            self.assertEqual(rows[1]["algoId"], "sl_extra")
            self.assertEqual(rows[1]["ordType"], "conditional")

        # amend_algo_sl fallback to replace-then-cancel on GateAPIError
        with mock.patch.object(GateAdapter, "amend_price_order", side_effect=GateAPIError("AMEND_FAIL", "not editable")), \
             mock.patch.object(gate_rest, "pending_algo_orders", return_value=[{"algoId": "sl_1|tp_1", "slAlgoId": "sl_1", "posSide": "long"}]), \
             mock.patch.object(GateAdapter, "place_price_order", return_value={"id": "sl_2"}) as mock_place, \
             mock.patch.object(GateAdapter, "cancel_price_order") as mock_cancel:
            res = okx_rest.amend_algo_sl("sl_1|tp_1", "89500", inst_id="BTC_USDT", env=env)
            self.assertEqual(res[0]["sCode"], "0")
            self.assertEqual(res[0]["algoId"], "sl_2|tp_1")
            mock_place.assert_called_once()
            mock_cancel.assert_called_once_with("sl_1", env=env)

        # positions_history long vs short precedence with missing prices
        with mock.patch.object(GateAdapter, "fetch_position_close", return_value=[
            {"id": "10", "contract": "BTC_USDT", "side": "long", "long_price": None, "short_price": "92000", "pnl": "12", "time": 1700000200},
            {"id": "11", "contract": "ETH_USDT", "side": "short", "long_price": "3100", "short_price": None, "pnl": "-5", "time": 1700000300},
        ]):
            hist = okx_rest.positions_history(env=env)
            self.assertEqual(hist[0]["openAvgPx"], "0")
            self.assertEqual(hist[0]["closeAvgPx"], "92000")
            self.assertEqual(hist[1]["openAvgPx"], "0")
            self.assertEqual(hist[1]["closeAvgPx"], "3100")

    def test_market_data_service_gate_candles_newest_first_and_derivatives(self):
        # Gate candlesticks arrive oldest-first with seconds timestamp
        with mock.patch.object(mds, "_gate_public_get") as mock_get:
            def _router(path, params=None, timeout=4.0):
                if path == "/api/v4/futures/usdt/candlesticks":
                    return [
                        {"t": 1700000000, "o": "90000", "h": "90500", "l": "89900", "c": "90200", "v": 100, "sum": "9020000"},
                        {"t": 1700000900, "o": "90200", "h": "91000", "l": "90100", "c": "90800", "v": 150, "sum": "13620000"},
                    ]
                if path == "/api/v4/futures/usdt/tickers":
                    return [{"contract": "BTC_USDT", "last": "90800", "highest_bid": "90790", "lowest_ask": "90810", "change_percentage": "2.0"}]
                if path == "/api/v4/futures/usdt/order_book":
                    return {"bids": [{"p": "90790", "s": 10}], "asks": [{"p": "90810", "s": -8}]}
                if path == "/api/v4/futures/usdt/contracts/BTC_USDT":
                    return {"name": "BTC_USDT", "funding_rate": "0.0001", "funding_rate_indicative": "0.00015", "total_size": "50000", "quanto_multiplier": "0.0001", "mark_price": "90805", "index_price": "90800"}
                if path == "/api/v4/futures/usdt/contract_stats":
                    return [
                        {"time": 1700000000, "open_interest_usd": 100000000, "lsr_account": 1.2, "top_lsr_account": 1.4, "top_lsr_size": 1.6},
                        {"time": 1700003600, "open_interest_usd": 105000000, "lsr_account": 1.3, "top_lsr_account": 1.5, "top_lsr_size": 1.8},
                    ]
                if path == "/api/v4/futures/usdt/liq_orders":
                    return [{"size": -200, "fill_price": "90100", "time": 1700003000}]
                return None

            mock_get.side_effect = _router
            candles = mds.fetch_candles("BTC_USDT", bar="15m", limit=2)
            self.assertEqual(len(candles), 2)
            # Newest-first + millisecond string
            self.assertEqual(candles[0][0], "1700000900000")
            self.assertEqual(candles[1][0], "1700000000000")
            self.assertEqual(candles[0][4], "90800")

            tick = mds.fetch_ticker("BTC-USDT-SWAP")
            self.assertEqual(tick["instId"], "BTC_USDT")
            self.assertEqual(tick["last"], "90800")

            ob = mds.fetch_orderbook_depth("BTC_USDT", sz=5)
            self.assertEqual(ob["bids"][0], ["90790", "10.0"])
            self.assertEqual(ob["asks"][0], ["90810", "8.0"])

            fr = mds.fetch_funding_rate("BTC_USDT")
            self.assertEqual(fr, 0.015)

            oi = mds.fetch_open_interest("BTC_USDT")
            self.assertEqual(oi["oi"], "50000")

            snap = fetch_gate_derivatives_snapshot("BTC", "BTC_USDT")
            self.assertTrue(snap["available"])
            self.assertEqual(snap["oi_series_usd"], [105000000.0, 100000000.0])

        # factor_library under Gate keeps smart_money available=False & skips OKX options/loan
        with mock.patch.object(FL, "fetch_ticker", return_value={"last": "90800", "bidPx": "90790", "askPx": "90810", "open24h": "89000"}), \
             mock.patch.object(FL, "fetch_orderbook_depth", return_value={"bids": [["90790", "10"]], "asks": [["90810", "8"]]}), \
             mock.patch.object(FL, "fetch_candles", return_value=[["1700000900000", "90000", "91000", "89900", "90800", "100"]] * 30), \
             mock.patch.object(FL, "fetch_indicators_batch", return_value={}), \
             mock.patch("scripts.factors.venue_derivatives.fetch_gate_derivatives_snapshot", return_value={
                 "funding_rate_pct": 0.01, "next_funding_rate_pct": 0.012,
                 "oi_usd": 105000000.0, "oi_series_usd": [105000000.0, 100000000.0],
                 "long_short_ratio": 1.3, "elite_account_ratio": 1.5, "elite_position_ratio": 1.8,
                 "liquidation_details": None, "mark_price": 90805.0, "index_price": 90800.0, "available": True,
             }):
            res = FL.compute_instrument_factors({"instId": "BTC_USDT", "name": "BTC", "ccy": "BTC", "ctVal": 0.0001}, {})
            self.assertFalse(res["smart_money_derivatives"]["available"])
            self.assertFalse(res["options_structure"]["available"])
            self.assertEqual(res["options_structure"]["put_call_oi_ratio"], "--")
            self.assertIsNone(res["smart_money_derivatives"]["basis_annualized_pct"])
            self.assertIsNone(res["smart_money_derivatives"]["loan_rate_usdt"])
            self.assertEqual(res["smart_money_derivatives"]["funding_rate_pct"], 0.01)

    def test_gate_history_ledger_row_schema(self):
        tz_bj = datetime.timezone(datetime.timedelta(hours=8))
        env = _gate_env("live")
        row = build_gate_trade(
            h={
                "posId": "gc_42",
                "instId": "BTC_USDT",
                "direction": "long",
                "openAvgPx": "90000",
                "closeAvgPx": "91000",
                "cTime": "1775000000000",
                "uTime": "1775003600000",
                "_raw": {"pnl_pnl": "25.0", "pnl_fee": "-1.5", "pnl_fund": "0.5", "pnl": "24.0", "max_size": 250, "leverage": 5},
            },
            reset_time="2026-01-01 00:00:00",
            allowed={"BTC_USDT"},
            close_orders=[],
            env=env,
            tz_bj=tz_bj,
            id_suffix="_1775000000",
            datetime=datetime,
            get_ct_val=lambda _inst: 0.0001,
        )
        self.assertIsNotNone(row)
        self.assertEqual(row["venue"], "gate")
        self.assertEqual(row["source"], "gate_position_close")
        self.assertEqual(row["inst"], "BTC")
        self.assertEqual(row["side"], "多")
        self.assertEqual(row["net_pnl"], 24.0)
        self.assertEqual(row["fee"], -1.5)
        self.assertEqual(row["funding_fee"], 0.5)
        self.assertEqual(row["status"], "closed")

    def test_gate_edition_trader_lifecycle_executes_not_skipped(self):
        import types
        import scripts.ai_factor_trader as aft
        import scripts.trader.scale_out as so_mod
        from astra_backend import risk_reservation

        env = _gate_env("demo")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            mgr = risk_reservation.get_manager(db_path=str(tmp_path / "res.db"))
            with mock.patch.object(aft, "current_environment", return_value=env), \
                 mock.patch.object(aft, "load_preferred_venue", return_value="auto"), \
                 mock.patch.object(aft, "reservation_manager", return_value=mgr):
                routed = aft.route_and_reserve_signal(
                    "BTC_USDT", "buy", 90000.0, notional_usdt=300.0, margin_usdt=100.0, intent_id="BTC_USDT:BUY_LONG:1"
                )
            self.assertTrue(routed["ok"], routed)
            self.assertEqual(routed["venue"], "gate")

            # close_position_confirmed executes for gate without explicit venue arg
            closed_cmds = []
            fake_rest = types.SimpleNamespace(
                pending_orders=lambda *a, **k: [],
                cancel_order=lambda *a, **k: None,
                close_position=lambda inst, ps, **kw: closed_cmds.append((inst, ps)),
                pending_algo_orders=lambda *a, **k: [{"state": "live", "posSide": "long", "slTriggerPx": "88000", "algoId": "sl1|tp1"}],
                amend_algo_sl=lambda *a, **k: [{"algoId": "sl2|tp1", "sCode": "0"}],
                place_order=lambda *a, **k: [{"ordId": "so1", "sCode": "0"}],
                order_details=lambda *a, **k: {"state": "filled", "accFillSz": "1.5"},
                cancel_algo_orders=lambda *a, **k: [{"sCode": "0"}],
            )
            with mock.patch.object(aft, "okx_rest", fake_rest), \
                 mock.patch.object(aft, "current_environment", return_value=env), \
                 mock.patch.object(aft, "query_positions", return_value=(True, [], "")), \
                 mock.patch("scripts.trader.venue_query.time.sleep", return_value=None):
                ok_c, msg_c = aft.close_position_confirmed("BTC_USDT", "long", 5.0)
            self.assertTrue(ok_c, msg_c)
            self.assertEqual(closed_cmds, [("BTC_USDT", "long")])

            # position_exit hard stop executes for venue='gate'
            recorded = []
            actions = []
            with mock.patch.object(aft, "protection_signals", return_value=True), \
                 mock.patch.object(aft, "close_position_confirmed", return_value=(True, "closed")), \
                 mock.patch.object(aft, "record_trade", side_effect=lambda payload: recorded.append(dict(payload))), \
                 mock.patch.object(aft, "add_stop_cooldown", return_value=None), \
                 mock.patch.object(aft, "record_signal_snapshot", return_value=None):
                exited, why = aft.manage_position_tp_and_trailing(
                    {"instId": "BTC_USDT", "name": "BTC", "price": 87000.0, "atr": 500.0, "precision": 1, "ctVal": 0.0001, "type": "crypto", "market_data_valid": True},
                    {"pos": "5", "side": "long", "avgPx": "90000", "upl": -1.5, "venue": "gate"},
                    {"BTC_USDT_long": {"trailingStopPx": 88000.0, "initialStopPx": 88000.0, "takeProfitPx": 95000.0, "entryTs": 1700000000}},
                    "2026-12-02 12:00:00",
                    actions,
                )
            self.assertTrue(exited, why)
            self.assertTrue(recorded)

            # position_mgmt executes CLOSE_MARKET for venue='gate'
            instr_file = tmp_path / "ai_pm.json"
            instr_file.write_text(json.dumps({
                "timestamp": int(__import__("time").time()),
                "instructions": [{"instId": "BTC_USDT", "action": "CLOSE_MARKET", "confidence": 95, "reason": "tp"}],
            }), encoding="utf-8")
            pm_actions = []
            with mock.patch.object(aft, "AI_POSITION_MANAGEMENT_FILE", str(instr_file)), \
                 mock.patch.object(aft, "close_position_confirmed", return_value=(True, "ok")) as mock_pm_close, \
                 mock.patch.object(aft, "okx_rest", fake_rest):
                aft.execute_ai_position_management(
                    {"BTC_USDT": {"posSide": "long", "pos": "5", "markPx": "92000", "venue": "gate"}},
                    {"BTC_USDT_long": {"entryTs": 1700000000}},
                    "2026-12-02 12:00:00",
                    pm_actions,
                )
            mock_pm_close.assert_called_once()
            self.assertTrue(any("GATE" in a for a in pm_actions), pm_actions)

            # scale_out executes for venue='gate'
            so_actions = []
            with mock.patch.object(so_mod, "SCALE_OUT_EVENTS_FILE", tmp_path / "so.jsonl"), \
                 mock.patch("scripts.trader.scale_out.SCALE_OUT_ENABLED", True):
                ok_so, why_so = so_mod.execute_scale_out_if_eligible(
                    {"instId": "BTC_USDT", "name": "BTC", "price": 93000.0, "atr": 1000.0, "precision": 1, "ctVal": 0.0001, "minSz": 1.0, "market_data_valid": True},
                    {"side": "long", "avgPx": 90000.0, "pos": 10.0, "venue": "gate"},
                    {"BTC_USDT_long": {"initialSz": 10.0, "currentSz": 10.0, "entry_sz": 10.0, "takeProfitPx": 96000.0, "trailingStopPx": 88000.0, "scale_out_phase": 0}},
                    "2026-12-02 12:00:00",
                    so_actions,
                    okx_rest=fake_rest,
                    record_trade=lambda p: None,
                    close_trade_payload=lambda **kw: kw,
                )
            self.assertTrue(ok_so, why_so)

    def test_gate_pending_orders_preserves_short_side_and_reduce_only(self):
        env = _gate_env("sandbox")
        raw_orders = [
            {
                "id": 135107989475172485,
                "id_string": "135107989475172485",
                "contract": "SOL_USDT",
                "size": -3,
                "left": -3,
                "price": "59.19",
                "tif": "gtc",
                "status": "open",
                "is_close": False,
                "is_reduce_only": False,
                "text": "t-astra-short-1",
                "create_time_ms": 1796743190768,
            },
            {
                "id": 135107989475172486,
                "id_string": "135107989475172486",
                "contract": "SOL_USDT",
                "size": 3,
                "left": 3,
                "price": "57.60",
                "tif": "gtc",
                "status": "open",
                "is_close": False,
                "is_reduce_only": True,
                "text": "t-astra-reduce-short",
                "create_time_ms": 1796743190769,
            },
            {
                "id": 135107989475172487,
                "id_string": "135107989475172487",
                "contract": "ETH_USDT",
                "size": 5,
                "left": 5,
                "price": "1400.0",
                "tif": "gtc",
                "status": "open",
                "is_close": False,
                "is_reduce_only": False,
                "text": "t-astra-long-1",
                "create_time_ms": 1796743190770,
            },
        ]
        with mock.patch.object(GateAdapter, "signed_request", return_value=raw_orders):
            pending = gate_rest.pending_orders(env=env)

        by_id = {o["ordId"]: o for o in pending}
        short_open = by_id["135107989475172485"]
        self.assertEqual(short_open["side"], "sell")
        self.assertEqual(short_open["posSide"], "short")
        self.assertEqual(short_open["sz"], "3")
        self.assertEqual(short_open["reduceOnly"], "false")

        reduce_short = by_id["135107989475172486"]
        self.assertEqual(reduce_short["side"], "buy")
        self.assertEqual(reduce_short["posSide"], "short")
        self.assertEqual(reduce_short["reduceOnly"], "true")

        long_open = by_id["135107989475172487"]
        self.assertEqual(long_open["side"], "buy")
        self.assertEqual(long_open["posSide"], "long")
        self.assertEqual(long_open["sz"], "5")

    def test_gate_trading_mixin_helpers(self):
        from astra_backend.exchanges._gate_trading_mixin import (
            format_gate_order_text,
            interpret_position_mode,
        )

        self.assertEqual(interpret_position_mode({"raw": {"position_mode": "dual_plus"}}), "dual_plus")
        self.assertEqual(interpret_position_mode({"in_dual_mode": True}), "dual")
        self.assertEqual(interpret_position_mode({"in_dual_mode": "false"}), "single")
        self.assertEqual(interpret_position_mode(None), "unknown")
        self.assertEqual(format_gate_order_text("t-abc_123"), "t-abc_123")
        encoded = format_gate_order_text("very-long-client-order-id-with-extra-suffix-0123456789")
        self.assertTrue(encoded.startswith("t-"))
        self.assertLessEqual(len(encoded), 30)


if __name__ == "__main__":
    unittest.main()
