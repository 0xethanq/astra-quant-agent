"""Isolated Binance USDⓈ-M edition adapter, REST facade, market data, factor, and ledger tests."""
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
import scripts.instrument_pool as instrument_pool
import scripts.market_data_service as mds
import scripts.okx_rest as okx_rest
from astra_backend import broker_attribution
from astra_backend.exchanges.base import InstrumentSpec
from astra_backend.exchanges.binance import (
    BinanceAPIError,
    BinanceAdapter,
    _normalize_binance_ids,
    _snap_depth_limit,
    interpret_position_mode,
)
from scripts.factors.venue_derivatives import (
    fetch_binance_derivatives_snapshot,
    fetch_binance_taker_volume,
)
from scripts.ledger.binance_history import build_binance_trade
from scripts.okx_runtime import OKXEnvironment
from scripts.venues import binance_rest


def _binance_env(mode: str = "demo") -> OKXEnvironment:
    base_map = {
        "live": "https://fapi.binance.com",
        "demo": "https://demo-fapi.binance.com",
        "testnet": "https://testnet.binancefuture.com",
    }
    return OKXEnvironment(
        mode=mode,
        api_key="BN_TEST_KEY",
        secret_key="BN_TEST_SECRET",
        passphrase="",
        base_url=base_map.get(mode, "https://demo-fapi.binance.com"),
        source="test",
        venue="binance",
    )


class BinanceEditionAdapterTests(unittest.TestCase):
    def setUp(self):
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "ASTRA_EDITION": "binance",
                "ASTRA_BINANCE_BROKER_ID": "",
                "ASTRA_EXCHANGE_HTTP_PROXY": "",
            },
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

    def test_order_fills_preserve_commission_asset_precision_and_rebates(self):
        ad = BinanceAdapter(environment="live")
        row = {"symbol": "BTCUSDT", "orderId": 42, "id": 1, "qty": "0.100000000000000001",
               "price": "100", "commission": "-0.000000000000000001", "commissionAsset": "BNB"}
        with mock.patch.object(binance_rest, "_adapter_for", return_value=ad), \
                mock.patch.object(ad, "signed_request", return_value=[row]) as request:
            trade, = binance_rest.fills(inst_id="BTC-USDT-SWAP", order_id="42", begin=12, end=24, env=_binance_env())
        params = request.call_args.kwargs["params"]
        self.assertEqual((params["symbol"], params["orderId"], params["startTime"], params["endTime"]),
                         ("BTCUSDT", "42", 12, 24))
        self.assertEqual(trade["fillSz"], row["qty"])
        self.assertEqual((trade["feeCcy"], trade["fee"]), ("BNB", "1E-18"))

    def test_hmac_sha256_signing_int64_normalization_and_position_mode(self):
        ad = BinanceAdapter(environment="live")
        qs, sig = ad.sign_query(
            {"symbol": "BTCUSDT", "side": "BUY", "recvWindow": 5000, "timestamp": 1730000000000},
            "secret123",
        )
        expected_qs = "symbol=BTCUSDT&side=BUY&recvWindow=5000&timestamp=1730000000000"
        expected_sig = hmac.new(b"secret123", expected_qs.encode("utf-8"), hashlib.sha256).hexdigest()
        self.assertEqual(qs, expected_qs)
        self.assertEqual(sig, expected_sig)

        normed = _normalize_binance_ids({"orderId": 999900001111222233, "algoId": 888800001111222244})
        self.assertEqual(normed["orderId"], "999900001111222233")
        self.assertEqual(normed["algoId"], "888800001111222244")

        self.assertEqual(interpret_position_mode({"dualSidePosition": True}), "hedge")
        self.assertEqual(interpret_position_mode({"dualSidePosition": False}), "one_way")
        self.assertEqual(interpret_position_mode({"dualSidePosition": "true"}), "hedge")
        self.assertEqual(interpret_position_mode({}), "unknown")

    def test_binance_broker_client_id_opt_in_and_fail_closed_guard(self):
        env = _binance_env("demo")
        with tempfile.TemporaryDirectory() as tmp:
            store_file = Path(tmp) / "binance_broker_consent.json"
            with mock.patch.object(broker_attribution, "_consent_path", return_value=store_file), \
                 mock.patch.dict(os.environ, {"ASTRA_EDITION": "binance", "ASTRA_BINANCE_BROKER_ID": ""}):
                with self.assertRaises(ValueError):
                    broker_attribution.save(env, True, venue="binance")
                store_file.write_text(json.dumps({"demo": {"enabled": True}}), encoding="utf-8")
                self.assertEqual(broker_attribution.format_binance_client_id("O12345", env), "O12345")

            with mock.patch.object(broker_attribution, "_consent_path", return_value=store_file), \
                 mock.patch.dict(os.environ, {"ASTRA_EDITION": "binance", "ASTRA_BINANCE_BROKER_ID": "AQBN01"}):
                broker_attribution.save(env, False, venue="binance")
                self.assertEqual(broker_attribution.format_binance_client_id("O12345", env), "O12345")
                broker_attribution.save(env, True, venue="binance")
                prefixed = broker_attribution.format_binance_client_id("SO_" + "x" * 40, env)
                self.assertTrue(prefixed.startswith("x-AQBN01-SO_"))
                self.assertLessEqual(len(prefixed), 36)

    def test_okx_rest_delegates_to_binance_orders_amend_and_close_modes(self):
        env = _binance_env("demo")
        calls: list[tuple[str, str, dict | None]] = []
        mode_flag = {"dual": False, "amount": "0.2"}

        def fake_signed_request(method, path, params=None, timeout=15.0, env=None):
            calls.append((method, path, dict(params) if isinstance(params, dict) else None))
            if method == "GET" and path == "/fapi/v1/positionSide/dual":
                return {"dualSidePosition": mode_flag["dual"]}
            if method == "POST" and path == "/fapi/v1/order":
                tif = (params or {}).get("timeInForce")
                otype = (params or {}).get("type")
                if otype == "MARKET":
                    qty_s = str((params or {}).get("quantity") or "0.2")
                    if not (params or {}).get("reduceOnly"):
                        mode_flag["amount"] = f"-{qty_s}" if params["side"] == "SELL" else qty_s
                    return {"orderId": "999900001111222233", "status": "FILLED", "executedQty": qty_s}
                return {"orderId": "123456", "clientOrderId": (params or {}).get("newClientOrderId", ""), "status": "NEW", "timeInForce": tif}
            if method == "POST" and path == "/fapi/v1/algoOrder":
                kind = "tp" if (params or {}).get("type") == "TAKE_PROFIT_MARKET" else "sl"
                return {"algoId": f"algo_{kind}_1", "clientAlgoId": (params or {}).get("clientAlgoId", "")}
            if method == "GET" and path == "/fapi/v1/order":
                return {"orderId": "777", "symbol": "BTCUSDT", "side": "SELL", "origQty": "0.5", "price": "90000"}
            if method == "PUT" and path == "/fapi/v1/order":
                return {"orderId": "777", "symbol": "BTCUSDT", "origQty": "0.25", "price": "90500"}
            if method == "GET" and path == "/fapi/v1/openOrders":
                return [{"orderId": "open_1", "symbol": "BTCUSDT", "side": "BUY", "positionSide": "BOTH", "origQty": "0.1", "executedQty": "0", "status": "NEW"}]
            if method == "DELETE" and path == "/fapi/v1/order":
                return {"orderId": "open_1", "status": "CANCELED"}
            if method == "GET" and path == "/fapi/v1/openAlgoOrders":
                return [{"algoId": "alg_1", "symbol": "BTCUSDT", "side": "SELL", "orderType": "STOP_MARKET", "positionSide": "BOTH", "triggerPrice": "88000", "quantity": "0", "closePosition": True}]
            if method == "DELETE" and path == "/fapi/v1/algoOrder":
                return {"algoId": "alg_1", "code": 200}
            if method == "GET" and path in ("/fapi/v3/positionRisk", "/fapi/v2/positionRisk"):
                ps = "LONG" if mode_flag["dual"] else "BOTH"
                return [{"symbol": "BTCUSDT", "positionSide": ps, "positionAmt": mode_flag["amount"], "entryPrice": "90000", "markPrice": "91000", "leverage": "5", "unRealizedProfit": "200", "notional": "18200"}]
            return []

        with mock.patch.object(BinanceAdapter, "signed_request", side_effect=fake_signed_request):
            # post_only -> GTX
            res_po = okx_rest.place_order("BTC-USDT-SWAP", "buy", 0.25, ord_type="post_only", px="89000", env=env)
            self.assertEqual(res_po[0]["ordId"], "123456")
            post_params = next(p for m, path, p in calls if m == "POST" and path == "/fapi/v1/order")
            self.assertEqual(post_params["symbol"], "BTCUSDT")
            self.assertEqual(post_params["timeInForce"], "GTX")
            self.assertEqual(post_params["quantity"], "0.25")

            # market filled -> mounts STOP_MARKET & TAKE_PROFIT_MARKET via /fapi/v1/algoOrder
            res_mkt = okx_rest.place_order(
                "BTCUSDT", "sell", 0.2, ord_type="market", attach_tp="85000", attach_sl="92000", env=env
            )
            self.assertEqual(res_mkt[0]["status"], "FILLED")
            market_params = next(p for m, path, p in calls if m == "POST" and path == "/fapi/v1/order"
                                 and p["type"] == "MARKET")
            self.assertEqual(market_params["newOrderRespType"], "RESULT")
            algo_posts = [p for m, path, p in calls if m == "POST" and path == "/fapi/v1/algoOrder"]
            self.assertEqual(len(algo_posts), 2)
            self.assertEqual({p["type"] for p in algo_posts}, {"TAKE_PROFIT_MARKET", "STOP_MARKET"})
            self.assertTrue(all(p["workingType"] == "MARK_PRICE" for p in algo_posts))

            # amend_order -> PUT /fapi/v1/order
            okx_rest.amend_order("BTCUSDT", "777", new_px="90500", new_sz="0.25", env=env)
            put_params = next(p for m, path, p in calls if m == "PUT" and path == "/fapi/v1/order")
            self.assertEqual(put_params["quantity"], "0.25")
            self.assertEqual(put_params["price"], "90500")

            # One-way close_position -> sweeps open regular + algo orders, sends reduceOnly=true
            mode_flag["amount"] = "0.2"
            calls.clear()
            closed_oneway = okx_rest.close_position("BTCUSDT", "long", auto_cxl=True, env=env)
            self.assertEqual(len(closed_oneway), 1)
            self.assertTrue(any(m == "DELETE" and path == "/fapi/v1/order" for m, path, _ in calls))
            self.assertTrue(any(m == "DELETE" and path == "/fapi/v1/algoOrder" for m, path, _ in calls))
            close_p = next(p for m, path, p in calls if m == "POST" and path == "/fapi/v1/order")
            self.assertEqual(close_p["reduceOnly"], "true")
            self.assertNotIn("positionSide", close_p)

            # Hedge close_position -> sends positionSide=LONG and NO reduceOnly
            calls.clear()
            mode_flag["dual"] = True
            closed_hedge = okx_rest.close_position("BTCUSDT", "long", auto_cxl=False, env=env)
            self.assertEqual(len(closed_hedge), 1)
            hedge_p = next(p for m, path, p in calls if m == "POST" and path == "/fapi/v1/order")
            self.assertEqual(hedge_p["positionSide"], "LONG")
            self.assertNotIn("reduceOnly", hedge_p)

    def test_full_stop_moves_via_quantity_order_before_cancel(self):
        from scripts.venues import binance_rest

        adapter = mock.Mock()
        adapter.detect_position_mode.return_value = "one_way"
        adapter.fetch_open_algo_orders.return_value = [
            {"algoId": "old-stop", "side": "SELL", "closePosition": True, "workingType": "MARK_PRICE"},
        ]
        adapter.place_algo_order.side_effect = [
            binance_rest.BinanceAPIError(-4130, "existing close-position order"),
            {"algoId": "new-stop"},
        ]
        with mock.patch.object(binance_rest, "_adapter_for", return_value=adapter), \
             mock.patch.object(binance_rest, "positions", return_value=[{"posSide": "long", "pos": "0.2"}]):
            result = binance_rest.amend_algo_sl("old-stop", 91_000, inst_id="BTCUSDT", env=_binance_env("demo"))
        self.assertEqual(result[0]["algoId"], "new-stop")
        orders = [call for call in adapter.mock_calls if call[0] in {"place_algo_order", "cancel_algo_order"}]
        self.assertEqual([call[0] for call in orders], ["place_algo_order", "place_algo_order", "cancel_algo_order"])
        self.assertEqual(orders[1].kwargs["quantity"], 0.2)
        self.assertEqual(orders[2].args, ("old-stop",))

    def test_binance_ioc_partial_fill_protects_only_the_executed_quantity(self):
        env = _binance_env("demo")
        with mock.patch.object(BinanceAdapter, "detect_position_mode", return_value="one_way"), \
             mock.patch.object(BinanceAdapter, "place_order", return_value={
                 "orderId": "123", "status": "EXPIRED", "executedQty": "0.01",
             }) as place, mock.patch.object(binance_rest, "place_algo_oco") as protect:
            rows = binance_rest.place_order(
                "BTCUSDT", "buy", "0.05", ord_type="ioc", px=90000, attach_sl=88000, env=env,
            )
        self.assertTrue(place.call_args.kwargs["result_response"])
        self.assertEqual(protect.call_args.args, ("BTCUSDT", "sell", 0.01))
        self.assertEqual(rows[0]["ordId"], "123")

    def test_synthetic_oco_pairing_sl_ratchet_and_positions_history(self):
        env = _binance_env("live")
        with mock.patch.object(BinanceAdapter, "fetch_open_algo_orders", return_value=[
            {
                "algoId": "sl_1",
                "createTime": 1700000100000,
                "symbol": "BTCUSDT",
                "side": "SELL",
                "orderType": "STOP_MARKET",
                "positionSide": "BOTH",
                "triggerPrice": "88000",
                "closePosition": True,
            },
            {
                "algoId": "tp_1",
                "createTime": 1700000105000,
                "symbol": "BTCUSDT",
                "side": "SELL",
                "orderType": "TAKE_PROFIT_MARKET",
                "positionSide": "BOTH",
                "triggerPrice": "96000",
                "closePosition": True,
            },
            {
                "algoId": "sl_extra",
                "createTime": 1700000120000,
                "symbol": "BTCUSDT",
                "side": "SELL",
                "orderType": "STOP_MARKET",
                "positionSide": "BOTH",
                "triggerPrice": "87500",
                "closePosition": True,
            },
        ]), mock.patch.object(binance_rest, "positions", return_value=[
            {"instId": "BTCUSDT", "posSide": "long", "pos": "0.5"}
        ]):
            rows = okx_rest.pending_algo_orders("BTCUSDT", env=env)
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["algoId"], "sl_1|tp_1")
            self.assertEqual(rows[0]["ordType"], "oco")
            self.assertEqual(rows[1]["algoId"], "sl_extra")
            self.assertEqual(rows[1]["ordType"], "conditional")

        # amend_algo_sl replace-then-cancel ratchet
        with mock.patch.object(BinanceAdapter, "fetch_open_algo_orders", return_value=[
            {"algoId": "sl_1", "symbol": "BTCUSDT", "side": "SELL", "positionSide": "BOTH", "closePosition": True},
        ]), mock.patch.object(BinanceAdapter, "detect_position_mode", return_value="one_way"), \
             mock.patch.object(BinanceAdapter, "place_algo_order", return_value={"algoId": "sl_2"}) as mock_place, \
             mock.patch.object(BinanceAdapter, "cancel_algo_order") as mock_cancel:
            res = okx_rest.amend_algo_sl("sl_1|tp_1", "89500", inst_id="BTCUSDT", env=env)
            self.assertEqual(res[0]["sCode"], "0")
            self.assertEqual(res[0]["algoId"], "sl_2|tp_1")
            mock_place.assert_called_once()
            mock_cancel.assert_called_once_with("sl_1", symbol="BTCUSDT", env=env)

        # positions_history aggregation from /fapi/v1/userTrades
        with mock.patch.object(BinanceAdapter, "fetch_income", return_value=[{"symbol": "BTCUSDT"}]), \
             mock.patch.object(BinanceAdapter, "fetch_user_trades", return_value=[
                 {"id": "1", "orderId": "501", "symbol": "BTCUSDT", "side": "SELL", "positionSide": "BOTH", "qty": "0.2", "price": "92000", "realizedPnl": "400", "commission": "3.68", "time": 1700000200000},
             ]):
            hist = okx_rest.positions_history(inst_id="BTCUSDT", env=env)
            self.assertEqual(len(hist), 1)
            self.assertEqual(hist[0]["direction"], "long")
            self.assertEqual(hist[0]["closeAvgPx"], "92000")
            self.assertEqual(hist[0]["realizedPnl"], "400")

    def test_market_data_service_binance_and_factor_library_t0_t05(self):
        self.assertEqual(_snap_depth_limit(1), 5)
        self.assertEqual(_snap_depth_limit(7), 10)
        self.assertEqual(_snap_depth_limit(75), 100)

        with mock.patch.object(mds, "_binance_public_get") as mock_get:
            def _router(path, params=None, timeout=4.0):
                if path == "/fapi/v1/klines":
                    return [
                        [1700000000000, "90000", "90500", "89900", "90200", "10", 1700000899999, "902000", 50, "6", "541200", "0"],
                        [1700000900000, "90200", "91000", "90100", "90800", "15", 1700001799999, "1362000", 75, "9", "817200", "0"],
                    ]
                if path == "/fapi/v1/ticker/24hr":
                    if params and params.get("symbol"):
                        return {"symbol": "BTCUSDT", "lastPrice": "90800", "openPrice": "89000", "highPrice": "91200", "lowPrice": "88800", "volume": "1200", "quoteVolume": "108000000", "closeTime": 1700001800000}
                    return [{"symbol": "BTCUSDT", "lastPrice": "90800", "openPrice": "89000", "volume": "1200", "quoteVolume": "108000000"}]
                if path == "/fapi/v1/depth":
                    return {"bids": [["90790", "2.5"]], "asks": [["90810", "1.5"]], "E": 1700001800000}
                if path == "/fapi/v1/premiumIndex":
                    return {"symbol": "BTCUSDT", "markPrice": "90805", "indexPrice": "90800", "lastFundingRate": "0.00015"}
                if path == "/fapi/v1/openInterest":
                    return {"symbol": "BTCUSDT", "openInterest": "2500", "time": 1700001800000}
                if path == "/futures/data/openInterestHist":
                    return [
                        {"symbol": "BTCUSDT", "sumOpenInterest": "2400", "sumOpenInterestValue": "216000000", "timestamp": 1700000000000},
                        {"symbol": "BTCUSDT", "sumOpenInterest": "2500", "sumOpenInterestValue": "227000000", "timestamp": 1700003600000},
                    ]
                if path in (
                    "/futures/data/globalLongShortAccountRatio",
                    "/futures/data/topLongShortAccountRatio",
                    "/futures/data/topLongShortPositionRatio",
                ):
                    return [{"symbol": "BTCUSDT", "longShortRatio": "1.45", "timestamp": 1700003600000}]
                if path == "/futures/data/takerlongshortRatio":
                    return [{"buySellRatio": "1.25", "buyVol": "10", "sellVol": "8", "timestamp": 1700003600000}]
                return None

            mock_get.side_effect = _router
            candles = mds.fetch_candles("BTCUSDT", bar="15m", limit=2)
            self.assertEqual(len(candles), 2)
            self.assertEqual(candles[0][0], "1700000900000")
            self.assertEqual(candles[1][0], "1700000000000")

            tick = mds.fetch_ticker("BTC-USDT-SWAP")
            self.assertEqual(tick["instId"], "BTCUSDT")
            self.assertEqual(tick["last"], "90800")

            bulk = mds.fetch_tickers_bulk()
            self.assertIn("BTCUSDT", bulk)

            ob = mds.fetch_orderbook_depth("BTCUSDT", sz=5)
            self.assertEqual(ob["bids"][0], ["90790", "2.5"])

            fr = mds.fetch_funding_rate("BTCUSDT")
            self.assertEqual(fr, 0.015)

            oi = mds.fetch_open_interest("BTCUSDT")
            self.assertEqual(oi["oi"], "2500")
            self.assertEqual(oi["oiUsd"], "227012500.0")

            snap = fetch_binance_derivatives_snapshot("BTC", "BTCUSDT")
            self.assertTrue(snap["available"])
            self.assertEqual(snap["oi_series_usd"], [227000000.0, 216000000.0])
            self.assertEqual(snap["long_short_ratio"], 1.45)

            taker = fetch_binance_taker_volume("BTCUSDT", period="5m", price=90000.0)
            self.assertIsNotNone(taker)
            self.assertEqual(taker[0][1], "720000.00")
            self.assertEqual(taker[0][2], "900000.00")

        with mock.patch.object(FL, "fetch_ticker", return_value={"last": "90800", "bidPx": "90790", "askPx": "90810", "open24h": "89000"}), \
             mock.patch.object(FL, "fetch_orderbook_depth", return_value={"bids": [["90790", "10"]], "asks": [["90810", "8"]]}), \
             mock.patch.object(FL, "fetch_candles", return_value=[["1700000900000", "90000", "91000", "89900", "90800", "100"]] * 30), \
             mock.patch.object(FL, "fetch_indicators_batch", return_value={}), \
             mock.patch("scripts.factors.venue_derivatives.fetch_binance_taker_volume", return_value=[["1700003600000", "50000.00", "80000.00"]]), \
             mock.patch("scripts.factors.venue_derivatives.fetch_binance_derivatives_snapshot", return_value={
                 "funding_rate_pct": 0.015, "next_funding_rate_pct": 0.015,
                 "oi_usd": 227000000.0, "oi_series_usd": [227000000.0, 216000000.0],
                 "long_short_ratio": 1.45, "elite_account_ratio": 1.45, "elite_position_ratio": 1.45,
                 "liquidation_details": None, "mark_price": 90805.0, "index_price": 90800.0, "available": True,
             }):
            res = FL.compute_instrument_factors({"instId": "BTCUSDT", "name": "BTC", "ccy": "BTC", "ctVal": 1.0}, {})
            self.assertFalse(res["smart_money_derivatives"]["available"])
            self.assertFalse(res["options_structure"]["available"])
            self.assertIsNone(res["smart_money_derivatives"]["basis_annualized_pct"])
            self.assertIsNone(res["smart_money_derivatives"]["loan_rate_usdt"])
            self.assertEqual(res["smart_money_derivatives"]["funding_rate_pct"], 0.015)
            self.assertEqual(res["volume_money_flow"]["cvd_5m_usd"], 30000.0)

    def test_public_market_requests_use_production_in_every_account_mode(self):
        paths = (
            "/fapi/v1/ticker/24hr",
            "/fapi/v1/klines",
            "/fapi/v1/depth",
            "/fapi/v1/premiumIndex",
            "/fapi/v1/openInterest",
            "/futures/data/openInterestHist",
            "/futures/data/takerlongshortRatio",
        )
        for mode in ("demo", "testnet", "live"):
            with self.subTest(mode=mode), \
                 mock.patch("scripts.okx_runtime.selected_environment", return_value=_binance_env(mode)), \
                 mock.patch.object(mds, "get_market_session") as market_session:
                response = market_session.return_value.get.return_value
                response.status_code = 200
                response.json.return_value = {}
                for path in paths:
                    mds._binance_public_get(path)
                self.assertEqual(
                    [call.args[0] for call in market_session.return_value.get.call_args_list],
                    [f"https://fapi.binance.com{path}" for path in paths],
                )

    def test_instrument_pool_and_binance_history_ledger_schema(self):
        defaults = instrument_pool.default_instruments_for("binance")
        self.assertEqual([item["name"] for item in defaults], ["BTC", "ETH", "SOL", "BNB"])
        self.assertTrue(all(item["instId"].endswith("USDT") and item["ctVal"] == 1.0 for item in defaults))

        parsed = instrument_pool.from_binance_symbol({
            "symbol": "DOGEUSDT",
            "baseAsset": "DOGE",
            "filters": [
                {"filterType": "PRICE_FILTER", "tickSize": "0.00001000"},
                {"filterType": "LOT_SIZE", "minQty": "1.00000000"},
            ],
        })
        self.assertEqual(parsed["instId"], "DOGEUSDT")
        self.assertEqual(parsed["tickSz"], "0.00001")
        self.assertEqual(parsed["precision"], 5)
        self.assertEqual(parsed["ctVal"], 1.0)

        spec = InstrumentSpec(
            venue="binance",
            inst_id="SOLUSDT",
            base="SOL",
            tick_size=0.01,
            step_size=0.1,
            ct_val=1.0,
            min_size=0.1,
            max_leverage=50.0,
        )
        spec_entry = instrument_pool.from_exchange_spec(spec)
        self.assertEqual(spec_entry["instId"], "SOLUSDT")
        self.assertEqual(spec_entry["minSz"], "0.1")

        tz_bj = datetime.timezone(datetime.timedelta(hours=8))
        env = _binance_env("live")
        row = build_binance_trade(
            h={
                "posId": "bn_42",
                "instId": "BTCUSDT",
                "direction": "long",
                "openAvgPx": "90000",
                "closeAvgPx": "91000",
                "closeTotalPos": "0.025",
                "realizedPnl": "25.0",
                "fee": "-1.5",
                "fundingFee": "0.5",
                "cTime": "1775000000000",
                "uTime": "1775003600000",
                "lever": "5",
            },
            reset_time="2026-01-01 00:00:00",
            allowed={"BTCUSDT"},
            close_orders=[{"instId": "BTCUSDT", "posSide": "net", "uTime": "1775003601000", "clOrdId": "x-AQBN01-SO1234"}],
            env=env,
            tz_bj=tz_bj,
            id_suffix="_1775000000",
            datetime=datetime,
            get_ct_val=lambda _inst: 1.0,
        )
        self.assertIsNotNone(row)
        self.assertEqual(row["venue"], "binance")
        self.assertEqual(row["source"], "binance_position_close")
        self.assertEqual(row["inst"], "BTC")
        self.assertEqual(row["side"], "多")
        self.assertEqual(row["net_pnl"], 24.0)
        self.assertEqual(row["fee"], -1.5)
        self.assertEqual(row["funding_fee"], 0.5)
        self.assertEqual(row["exit_reason"], "🎯 首批分批止盈")

    def test_binance_edition_trader_lifecycle_executes_not_skipped(self):
        import types
        import scripts.ai_factor_trader as aft
        import scripts.trader.scale_out as so_mod
        from astra_backend import risk_reservation

        env = _binance_env("demo")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            mgr = risk_reservation.get_manager(db_path=str(tmp_path / "res.db"))
            with mock.patch.object(aft, "current_environment", return_value=env), \
                 mock.patch.object(aft, "load_preferred_venue", return_value="auto"), \
                 mock.patch.object(aft, "reservation_manager", return_value=mgr):
                routed = aft.route_and_reserve_signal(
                    "BTCUSDT", "buy", 90000.0, notional_usdt=300.0, margin_usdt=100.0, intent_id="BTCUSDT:BUY_LONG:1"
                )
            self.assertTrue(routed["ok"], routed)
            self.assertEqual(routed["venue"], "binance")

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
                ok_c, msg_c = aft.close_position_confirmed("BTCUSDT", "long", 0.5)
            self.assertTrue(ok_c, msg_c)
            self.assertEqual(closed_cmds, [("BTCUSDT", "long")])

            recorded = []
            actions = []
            with mock.patch.object(aft, "protection_signals", return_value=True), \
                 mock.patch.object(aft, "close_position_confirmed", return_value=(True, "closed")), \
                 mock.patch.object(aft, "record_trade", side_effect=lambda payload: recorded.append(dict(payload))), \
                 mock.patch.object(aft, "add_stop_cooldown", return_value=None), \
                 mock.patch.object(aft, "record_signal_snapshot", return_value=None):
                exited, why = aft.manage_position_tp_and_trailing(
                    {"instId": "BTCUSDT", "name": "BTC", "price": 87000.0, "atr": 500.0, "precision": 1, "ctVal": 1.0, "type": "crypto", "market_data_valid": True},
                    {"pos": "0.5", "side": "long", "avgPx": "90000", "upl": -1500.0, "venue": "binance"},
                    {"BTCUSDT_long": {"trailingStopPx": 88000.0, "initialStopPx": 88000.0, "takeProfitPx": 95000.0, "entryTs": 1700000000}},
                    "2026-12-02 12:00:00",
                    actions,
                )
            self.assertTrue(exited, why)
            self.assertTrue(recorded)

            instr_file = tmp_path / "ai_pm.json"
            instr_file.write_text(json.dumps({
                "timestamp": int(__import__("time").time()),
                "instructions": [{"instId": "BTCUSDT", "action": "CLOSE_MARKET", "confidence": 95, "reason": "tp"}],
            }), encoding="utf-8")
            pm_actions = []
            with mock.patch.object(aft, "AI_POSITION_MANAGEMENT_FILE", str(instr_file)), \
                 mock.patch.object(aft, "close_position_confirmed", return_value=(True, "ok")) as mock_pm_close, \
                 mock.patch.object(aft, "okx_rest", fake_rest):
                aft.execute_ai_position_management(
                    {"BTCUSDT": {"posSide": "long", "pos": "0.5", "markPx": "92000", "venue": "binance"}},
                    {"BTCUSDT_long": {"entryTs": 1700000000}},
                    "2026-12-02 12:00:00",
                    pm_actions,
                )
            mock_pm_close.assert_called_once()
            self.assertTrue(any("BINANCE" in a for a in pm_actions), pm_actions)

            so_actions = []
            with mock.patch.object(so_mod, "SCALE_OUT_EVENTS_FILE", tmp_path / "so.jsonl"), \
                 mock.patch("scripts.trader.scale_out.SCALE_OUT_ENABLED", True):
                ok_so, why_so = so_mod.execute_scale_out_if_eligible(
                    {"instId": "BTCUSDT", "name": "BTC", "price": 93000.0, "atr": 1000.0, "precision": 1, "ctVal": 1.0, "minSz": 0.001, "market_data_valid": True},
                    {"side": "long", "avgPx": 90000.0, "pos": 0.5, "venue": "binance"},
                    {"BTCUSDT_long": {"initialSz": 0.5, "currentSz": 0.5, "entry_sz": 0.5, "takeProfitPx": 96000.0, "trailingStopPx": 88000.0, "scale_out_phase": 0}},
                    "2026-12-02 12:00:00",
                    so_actions,
                    okx_rest=fake_rest,
                    record_trade=lambda p: None,
                    close_trade_payload=lambda **kw: kw,
                )
            self.assertTrue(ok_so, why_so)


if __name__ == "__main__":
    unittest.main()
