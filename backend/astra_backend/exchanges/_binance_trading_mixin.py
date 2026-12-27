"""Binance USDⓈ-M private account, order, history, and algo conditional-order mixin (edition-scoped)."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import logging
import time
from typing import Any, Dict, List, Mapping, Optional

from astra_backend import broker_attribution
from .base import ExchangeCapabilityError

_logger = logging.getLogger(__name__)

POSITION_MODES = ("one_way", "hedge")


class BinanceAPIError(RuntimeError):
    """Binance USDⓈ-M private API business or HTTP error."""

    def __init__(self, code: Any, message: str, status: int = 0):
        super().__init__(f"Binance {code if code not in (None, '') else '--'}: {message or 'request failed'}")
        self.code = code
        self.status = status


def interpret_position_mode(payload: Any) -> str:
    """Resolve Binance USDⓈ-M position mode from ``/fapi/v1/positionSide/dual`` payload."""
    if not isinstance(payload, Mapping):
        return "unknown"
    dual = payload.get("dualSidePosition")
    if isinstance(dual, bool):
        return "hedge" if dual else "one_way"
    if isinstance(dual, str) and dual.strip().lower() in ("true", "false"):
        return "hedge" if dual.strip().lower() == "true" else "one_way"
    return "unknown"


def _fmt_decimal(value: Any) -> str:
    """Lossless fixed-point decimal string formatting without scientific notation."""
    if isinstance(value, bool) or value in (None, ""):
        raise ExchangeCapabilityError("numeric value is required")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ExchangeCapabilityError(f"invalid decimal value: {value!r}") from exc
    if not dec.is_finite():
        raise ExchangeCapabilityError(f"non-finite decimal value: {value!r}")
    text = format(dec, "f")
    return text.rstrip("0").rstrip(".") if "." in text else (text or "0")


class _BinanceTradingMixin:
    """Private account, positions, regular orders, history, and algo orders for Binance."""

    def detect_position_mode(self, env: Any | None = None, *, force_refresh: bool = False) -> str:
        """Read-only probe of ``/fapi/v1/positionSide/dual`` (``one_way`` / ``hedge`` / ``unknown``) with 300s TTL cache."""
        cache = getattr(self, "_pos_mode_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            self._pos_mode_cache = cache
        env_key = str(getattr(env, "identity", "") or getattr(self, "environment", "demo"))
        now = time.monotonic()
        cached = cache.get(env_key)
        if not force_refresh and cached is not None:
            cached_mode, cached_ts = cached
            if (now - cached_ts) < 300.0 and cached_mode in ("one_way", "hedge"):
                return cached_mode
        try:
            data = self.signed_request("GET", "/fapi/v1/positionSide/dual", env=env)
        except Exception:
            # Preserve last-known valid position mode on transient network blips so hedge accounts don't downgrade to one_way.
            if cached is not None and cached[0] in ("one_way", "hedge"):
                return cached[0]
            return "unknown"
        mode = interpret_position_mode(data)
        if mode in ("one_way", "hedge"):
            cache[env_key] = (mode, now)
        return mode

    def account_snapshot(self, env: Any | None = None) -> Dict[str, Any]:
        try:
            data = self.signed_request("GET", "/fapi/v3/account", env=env)
        except BinanceAPIError as exc:
            if exc.status == 404:
                data = self.signed_request("GET", "/fapi/v2/account", env=env)
            else:
                raise
        if not isinstance(data, dict):
            raise BinanceAPIError("bad_response", "account returned unexpected structure")
        wallet_usdt = float(data.get("totalWalletBalance") or 0.0)
        upl = float(data.get("totalUnrealizedProfit") or 0.0)
        margin_bal = float(data.get("totalMarginBalance") or (wallet_usdt + upl))
        avail_usdt = float(data.get("availableBalance") or 0.0)
        return {
            "venue": "binance",
            "currency": "USDT",
            "equity_usdt": margin_bal,
            "wallet_usdt": wallet_usdt,
            "available_usdt": avail_usdt,
            "unrealized_pnl": upl,
            "raw": data,
        }

    def positions(self, env: Any | None = None, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        params = {"symbol": self.native_symbol(symbol)} if symbol else None
        try:
            data = self.signed_request("GET", "/fapi/v3/positionRisk", params=params, env=env)
        except BinanceAPIError as exc:
            if exc.status == 404:
                data = self.signed_request("GET", "/fapi/v2/positionRisk", params=params, env=env)
            else:
                raise
        rows = data if isinstance(data, list) else []
        out: List[Dict[str, Any]] = []
        for p in rows:
            if not isinstance(p, dict):
                continue
            amt = float(p.get("positionAmt") or 0.0)
            if abs(amt) < 1e-12:
                continue
            pside_raw = str(p.get("positionSide") or "BOTH").strip().upper()
            if pside_raw in ("LONG", "SHORT"):
                side = pside_raw.lower()
            else:
                side = "long" if amt > 0 else "short"
            sym = str(p.get("symbol") or "")
            margin = float(p.get("positionInitialMargin") or p.get("initialMargin") or p.get("isolatedMargin") or 0.0)
            notional = abs(float(p.get("notional") or 0.0))
            if notional <= 0:
                mark = float(p.get("markPrice") or 0.0)
                notional = abs(amt) * mark
            out.append({
                "venue": "binance",
                "inst_id": sym,
                "base": self.canonical(sym),
                "side": side,
                "position_side": pside_raw,
                "size_signed": amt,
                "amount": abs(amt),
                "entry_price": float(p.get("entryPrice") or 0.0),
                "mark_price": float(p.get("markPrice") or 0.0),
                "leverage": float(p.get("leverage") or 1.0),
                "margin": margin,
                "notional": notional,
                "margin_mode": str(p.get("marginType") or "cross").lower(),
                "unrealized_pnl": float(p.get("unRealizedProfit") or 0.0),
                "liq_price": float(p.get("liquidationPrice") or 0.0) or None,
                "raw": p,
            })
        return out

    def set_leverage(
        self,
        symbol: str,
        leverage: float,
        margin_mode: str = "cross",
        *,
        env: Any | None = None,
    ) -> Any:
        inst = self.native_symbol(symbol)
        target_margin = "ISOLATED" if "isolat" in str(margin_mode or "").lower() else "CROSSED"
        try:
            self.signed_request(
                "POST",
                "/fapi/v1/marginType",
                params={"symbol": inst, "marginType": target_margin},
                env=env,
            )
        except BinanceAPIError as exc:
            if str(exc.code) not in ("-4046", "-4047", "-4048"):
                raise
        return self.signed_request(
            "POST",
            "/fapi/v1/leverage",
            params={"symbol": inst, "leverage": int(leverage)},
            env=env,
        )

    def place_order(
        self,
        symbol: str,
        side: str,
        quantity: Any,
        price: Optional[float] = None,
        order_type: str = "LIMIT",
        tif: str = "GTC",
        position_side: Optional[str] = None,
        reduce_only: bool = False,
        client_order_id: str = "",
        *,
        result_response: bool = False,
        env: Any | None = None,
    ) -> Dict[str, Any]:
        selected = self._resolve_runtime_env(env)
        inst = self.native_symbol(symbol)
        side_up = "BUY" if str(side).lower() in ("buy", "long", "b") else "SELL"
        otype_up = str(order_type or ("LIMIT" if price is not None else "MARKET")).strip().upper()
        qty_dec = Decimal(str(quantity or 0))
        if qty_dec <= 0:
            raise ExchangeCapabilityError("Binance quantity must be positive")
        raw_cid = str(client_order_id or f"astra{int(time.time() * 1000) % 1000000000}")
        attributed_cid = broker_attribution.format_binance_client_id(raw_cid, selected)

        params: Dict[str, Any] = {
            "symbol": inst,
            "side": side_up,
            "type": otype_up,
            "quantity": _fmt_decimal(qty_dec),
            "newClientOrderId": attributed_cid,
        }
        if result_response:
            params["newOrderRespType"] = "RESULT"
        ps_up = str(position_side or "").strip().upper()
        if ps_up in ("LONG", "SHORT"):
            params["positionSide"] = ps_up
        elif reduce_only:
            params["reduceOnly"] = "true"

        if otype_up != "MARKET":
            if price is None:
                raise ExchangeCapabilityError(f"Binance {otype_up} order requires price")
            params["price"] = _fmt_decimal(price)
            params["timeInForce"] = str(tif or "GTC").strip().upper()

        data = self.signed_request("POST", "/fapi/v1/order", params=params, env=selected)
        if not isinstance(data, dict) or not (data.get("orderId") or data.get("clientOrderId")):
            raise BinanceAPIError("bad_response", f"unexpected order response: {str(data)[:160]}")
        return data

    def amend_order(
        self,
        symbol: str,
        order_id: Any,
        *,
        side: str,
        quantity: Any,
        price: Any,
        env: Any | None = None,
    ) -> Dict[str, Any]:
        inst = self.native_symbol(symbol)
        params: Dict[str, Any] = {
            "symbol": inst,
            "orderId": str(order_id),
            "side": "BUY" if str(side).lower() in ("buy", "long", "b") else "SELL",
            "quantity": _fmt_decimal(quantity),
            "price": _fmt_decimal(price),
        }
        data = self.signed_request("PUT", "/fapi/v1/order", params=params, env=env)
        if not isinstance(data, dict):
            raise BinanceAPIError("bad_response", f"unexpected amend response: {str(data)[:160]}")
        return data

    def cancel_order(
        self,
        symbol: str,
        order_id: Any,
        *,
        client_order_id: Optional[str] = None,
        env: Any | None = None,
    ) -> Any:
        inst = self.native_symbol(symbol)
        ord_str = str(order_id or "").strip()
        cid_str = str(client_order_id or "").strip()
        if ord_str.lower() in ("all", "*") and not cid_str:
            return self.signed_request("DELETE", "/fapi/v1/allOpenOrders", params={"symbol": inst}, env=env)
        if not ord_str and not cid_str:
            raise ValueError("Binance cancel_order requires order_id or client_order_id")
        params: Dict[str, Any] = {"symbol": inst}
        if ord_str:
            params["orderId"] = str(order_id)
        elif client_order_id:
            params["origClientOrderId"] = str(client_order_id)
        return self.signed_request("DELETE", "/fapi/v1/order", params=params, env=env)

    def fetch_order(
        self,
        symbol: str,
        order_id: Any,
        *,
        client_order_id: Optional[str] = None,
        env: Any | None = None,
    ) -> Optional[Dict[str, Any]]:
        params: Dict[str, Any] = {"symbol": self.native_symbol(symbol)}
        if order_id:
            params["orderId"] = str(order_id)
        elif client_order_id:
            params["origClientOrderId"] = str(client_order_id)
        data = self.signed_request("GET", "/fapi/v1/order", params=params, env=env)
        return data if isinstance(data, dict) else None

    def open_orders(self, *, symbol: Optional[str] = None, env: Any | None = None) -> List[Dict[str, Any]]:
        params = {"symbol": self.native_symbol(symbol)} if symbol else None
        data = self.signed_request("GET", "/fapi/v1/openOrders", params=params, env=env)
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def fetch_orders_history(
        self,
        *,
        symbol: str,
        limit: int = 100,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
        env: Any | None = None,
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {
            "symbol": self.native_symbol(symbol),
            "limit": min(max(1, int(limit)), 1000),
        }
        if start_time is not None:
            params["startTime"] = int(start_time)
        if end_time is not None:
            params["endTime"] = int(end_time)
        data = self.signed_request("GET", "/fapi/v1/allOrders", params=params, env=env)
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def fetch_user_trades(
        self,
        *,
        symbol: str,
        limit: int = 100,
        order_id: Optional[str] = None,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
        env: Any | None = None,
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {
            "symbol": self.native_symbol(symbol),
            "limit": min(max(1, int(limit)), 1000),
        }
        if order_id:
            params["orderId"] = order_id
        if start_time is not None:
            params["startTime"] = int(start_time)
        if end_time is not None:
            params["endTime"] = int(end_time)
        data = self.signed_request("GET", "/fapi/v1/userTrades", params=params, env=env)
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def fetch_income(
        self,
        *,
        symbol: Optional[str] = None,
        income_type: Optional[str] = None,
        limit: int = 100,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
        env: Any | None = None,
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"limit": min(max(1, int(limit)), 1000)}
        if symbol:
            params["symbol"] = self.native_symbol(symbol)
        if income_type:
            params["incomeType"] = str(income_type)
        if start_time is not None:
            params["startTime"] = int(start_time)
        if end_time is not None:
            params["endTime"] = int(end_time)
        data = self.signed_request("GET", "/fapi/v1/income", params=params, env=env)
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def place_algo_order(
        self,
        symbol: str,
        pos_side: str,
        *,
        trigger_px: float,
        kind: str,
        working_type: str = "MARK_PRICE",
        quantity: Optional[Any] = None,
        position_mode: Optional[str] = None,
        client_algo_id: str = "",
        env: Any | None = None,
    ) -> Dict[str, Any]:
        selected = self._resolve_runtime_env(env)
        inst = self.native_symbol(symbol)
        is_long = str(pos_side).lower().startswith("l")
        close_side = "SELL" if is_long else "BUY"
        order_type = "TAKE_PROFIT_MARKET" if str(kind).lower() == "tp" else "STOP_MARKET"
        raw_cid = str(client_algo_id or f"astra{kind}{int(time.time() * 1000) % 100000000}")
        attributed_cid = broker_attribution.format_binance_client_id(raw_cid, selected)

        params: Dict[str, Any] = {
            "algoType": "CONDITIONAL",
            "symbol": inst,
            "side": close_side,
            "type": order_type,
            "triggerPrice": _fmt_decimal(trigger_px),
            "workingType": str(working_type or "MARK_PRICE").upper(),
            "clientAlgoId": attributed_cid,
        }
        pmode = str(position_mode or "").strip().lower()
        is_hedge = pmode == "hedge"
        if is_hedge:
            params["positionSide"] = "LONG" if is_long else "SHORT"

        if quantity is not None and float(quantity) > 0:
            params["quantity"] = _fmt_decimal(quantity)
            if not is_hedge:
                params["reduceOnly"] = "true"
        else:
            params["closePosition"] = "true"

        data = self.signed_request("POST", "/fapi/v1/algoOrder", params=params, env=selected)
        if not isinstance(data, dict) or not (data.get("algoId") or data.get("clientAlgoId")):
            raise BinanceAPIError("bad_response", f"{kind} algoOrder missing algoId: {str(data)[:120]}")
        return data

    def fetch_open_algo_orders(
        self,
        symbol: Optional[str] = None,
        *,
        env: Any | None = None,
    ) -> List[Dict[str, Any]]:
        params = {"symbol": self.native_symbol(symbol)} if symbol else None
        data = self.signed_request("GET", "/fapi/v1/openAlgoOrders", params=params, env=env)
        if isinstance(data, list):
            return [row for row in data if isinstance(row, dict)]
        if isinstance(data, dict) and isinstance(data.get("orders"), list):
            return [row for row in data["orders"] if isinstance(row, dict)]
        return []

    def cancel_algo_order(
        self,
        algo_id: Any,
        *,
        symbol: Optional[str] = None,
        client_algo_id: Optional[str] = None,
        env: Any | None = None,
    ) -> Any:
        params: Dict[str, Any] = {}
        if symbol:
            params["symbol"] = self.native_symbol(symbol)
        if algo_id:
            params["algoId"] = str(algo_id)
        elif client_algo_id:
            params["clientAlgoId"] = str(client_algo_id)
        return self.signed_request("DELETE", "/fapi/v1/algoOrder", params=params, env=env)

    def attach_protective_orders(
        self,
        symbol: str,
        pos_side: str,
        tp_px: Optional[float] = None,
        sl_px: Optional[float] = None,
        working_type: str = "MARK_PRICE",
        position_mode: Optional[str] = None,
        quantity: Optional[Any] = None,
        fallback_quantity: Optional[Any] = None,
        env: Any | None = None,
    ) -> Dict[str, str]:
        placed: Dict[str, str] = {}
        fresh_ids: List[str] = []
        legs = []
        if sl_px:
            legs.append(("sl", float(sl_px)))
        if tp_px:
            legs.append(("tp", float(tp_px)))
        if not legs:
            raise ExchangeCapabilityError("TP/SL requires at least one leg")
        is_long = str(pos_side).lower().startswith("l")
        want_close_side = "SELL" if is_long else "BUY"
        try:
            for kind, px in legs:
                try:
                    data = self.place_algo_order(
                        symbol,
                        pos_side,
                        trigger_px=px,
                        kind=kind,
                        working_type=working_type,
                        quantity=quantity,
                        position_mode=position_mode,
                        env=env,
                    )
                    aid_new = str(data.get("algoId") or data.get("clientAlgoId") or "")
                    placed[kind] = aid_new
                    if aid_new:
                        fresh_ids.append(aid_new)
                except BinanceAPIError as b_exc:
                    if str(b_exc.code) != "-4130" or quantity is not None:
                        raise
                    reused_id = ""
                    try:
                        open_algos = self.fetch_open_algo_orders(symbol, env=env)
                    except Exception:
                        open_algos = []
                    for row in open_algos:
                        if str(row.get("closePosition")).lower() not in {"1", "true"}:
                            continue
                        if str(row.get("side") or "").upper() != want_close_side:
                            continue
                        otype = str(row.get("orderType") or row.get("type") or "").upper()
                        is_tp_row = "TAKE_PROFIT" in otype
                        is_sl_row = ("STOP" in otype) and not is_tp_row
                        if (kind == "tp" and is_tp_row) or (kind == "sl" and is_sl_row):
                            reused_id = str(row.get("algoId") or row.get("clientAlgoId") or "")
                            if reused_id:
                                break
                    if reused_id:
                        placed[kind] = reused_id
                    elif fallback_quantity is not None and float(fallback_quantity) > 0:
                        data = self.place_algo_order(
                            symbol,
                            pos_side,
                            trigger_px=px,
                            kind=kind,
                            working_type=working_type,
                            quantity=fallback_quantity,
                            position_mode=position_mode,
                            env=env,
                        )
                        aid_new = str(data.get("algoId") or data.get("clientAlgoId") or "")
                        placed[kind] = aid_new
                        if aid_new:
                            fresh_ids.append(aid_new)
                    else:
                        raise
        except Exception:
            for aid in fresh_ids:
                if not aid:
                    continue
                try:
                    self.cancel_algo_order(aid, symbol=symbol, env=env)
                except Exception as cancel_exc:
                    _logger.warning("Failed to rollback Binance algo order %s: %s", aid, cancel_exc)
            raise
        return placed
