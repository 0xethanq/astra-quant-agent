"""Gate.io V4 private account, order, history, and TP/SL price-order mixin (edition-scoped)."""
from __future__ import annotations

from decimal import Decimal
import hashlib
import logging
import re
import time
from typing import Any, Dict, List, Optional

from .base import ExchangeCapabilityError

_logger = logging.getLogger(__name__)

# Gate price_order rule: 1 = price >= trigger, 2 = price <= trigger
RULE_ABOVE, RULE_BELOW = 1, 2
AUTO_SIZE_CLOSE_LONG = "close_long"
AUTO_SIZE_CLOSE_SHORT = "close_short"
POSITION_MODES = ("single", "dual", "dual_plus")


def interpret_position_mode(account_payload: Any) -> str:
    """Resolve Gate futures position mode from read-only account payload."""
    if not isinstance(account_payload, dict):
        return "unknown"
    raw = account_payload.get("raw") if isinstance(account_payload.get("raw"), dict) else account_payload
    explicit = str(raw.get("position_mode") or "").strip().lower()
    if explicit in POSITION_MODES:
        return explicit
    dual = raw.get("in_dual_mode", raw.get("enable_new_dual_mode"))
    if isinstance(dual, bool):
        return "dual" if dual else "single"
    if isinstance(dual, str) and dual.strip().lower() in ("true", "false"):
        return "dual" if dual.strip().lower() == "true" else "single"
    return "unknown"


class GateAPIError(RuntimeError):
    """Gate V4 private API business error."""

    def __init__(self, label: str, message: str, status: int = 0):
        super().__init__(f"Gate {label or '--'}: {message or 'request failed'}")
        self.label = str(label or "")
        self.status = status


def format_gate_order_text(value: str) -> str:
    """Keep valid IDs stable and encode other IDs deterministically for Gate."""
    suffix = value.removeprefix("t-")
    if re.fullmatch(r"[0-9A-Za-z_.-]{1,28}", suffix):
        return f"t-{suffix}"
    prefix = re.sub(r"[^0-9A-Za-z_.-]", "", suffix)[:11]
    digest = hashlib.sha256(value.encode()).hexdigest()[:16]
    return f"t-{prefix}-{digest}"


class _GateTradingMixin:
    """Private trading, account, order-history, and TP/SL price-order methods for Gate."""

    def account_snapshot(self, env: Any | None = None) -> Dict[str, Any]:
        data = self.signed_request("GET", "/api/v4/futures/usdt/accounts", env=env)
        if not isinstance(data, dict):
            raise GateAPIError("bad_response", "accounts returned unexpected structure")
        wallet_total = float(data.get("total") or 0)
        upl = float(data.get("unrealised_pnl") or 0)
        return {
            "venue": "gate",
            "currency": str(data.get("currency") or "USDT"),
            "wallet_usdt": wallet_total,
            "equity_usdt": wallet_total + upl,
            "available_usdt": float(data.get("available") or 0),
            "position_margin": float(data.get("position_margin") or 0),
            "order_margin": float(data.get("order_margin") or 0),
            "unrealized_pnl": upl,
            "in_dual_mode": bool(data.get("in_dual_mode")),
            "raw": data,
        }

    def positions(self, env: Any | None = None) -> List[Dict[str, Any]]:
        data = self.signed_request(
            "GET",
            "/api/v4/futures/usdt/positions",
            {"holding": "true"},
            env=env,
        )
        rows = data if isinstance(data, list) else []
        out = []
        for p in rows:
            if not isinstance(p, dict):
                continue
            size = float(p.get("size") or 0)
            if abs(size) < 1e-12:
                continue
            mode = str(p.get("mode") or "").strip().lower()
            side = "long" if mode == "dual_long" else ("short" if mode == "dual_short" else ("long" if size > 0 else "short"))
            _gate_ct_val = float(p.get("quanto_multiplier") or p.get("ct_val") or 0.0)
            _gate_row = {
                "venue": "gate",
                "inst_id": str(p.get("contract") or ""),
                "base": self.canonical(str(p.get("contract") or "")),
                "side": side,
                "size_signed": size,
                "entry_price": float(p.get("entry_price") or 0),
                "mark_price": float(p.get("mark_price") or 0),
                "leverage": float(p.get("leverage") or 0) or float(p.get("cross_leverage_limit") or 0),
                "margin": float(p.get("margin") or p.get("initial_margin") or 0),
                "notional": abs(float(p.get("value") or 0)),
                "margin_mode": str(p.get("margin_mode") or ""),
                "unrealized_pnl": float(p.get("unrealised_pnl") or 0),
                "liq_price": float(p.get("liq_price") or 0) or None,
                "raw": p,
            }
            if _gate_ct_val > 0:
                _gate_row["ct_val"] = _gate_ct_val
            out.append(_gate_row)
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
        lev_int = int(leverage)
        is_isolated = "isolat" in str(margin_mode or "").lower()
        params = (
            {"leverage": str(lev_int)}
            if is_isolated
            else {"leverage": "0", "cross_leverage_limit": str(lev_int)}
        )
        res = self.signed_request(
            "POST",
            f"/api/v4/futures/usdt/positions/{inst}/leverage",
            params=params,
            env=env,
        )
        if isinstance(res, dict) and not res.get("lever"):
            cross_lim = float(res.get("cross_leverage_limit") or 0.0)
            iso_lim = float(res.get("leverage") or 0.0)
            eff = cross_lim if (not is_isolated and cross_lim > 0) else iso_lim
            if eff > 0:
                res = {**res, "lever": str(int(eff) if eff.is_integer() else eff)}
        return res

    def _decimal_amount_allowed(self, symbol: str) -> bool:
        try:
            if not self.capabilities.decimal_amount:
                return False
            spec = self.fetch_instrument_spec(symbol)
            if spec is None:
                return False
            raw_min = (spec.raw or {}).get("order_size_min")
            if raw_min is None:
                return False
            return Decimal(str(raw_min)) < Decimal(1)
        except Exception:
            return False

    def place_order(
        self,
        symbol: str,
        side: str,
        contracts: float,
        price: Optional[float] = None,
        tif: str = "gtc",
        text: str = "",
        amount: Optional[str] = None,
        reduce_only: bool = False,
        *,
        auto_size: Optional[str] = None,
        close: bool = False,
        tp_trigger_price: Optional[str] = None,
        sl_trigger_price: Optional[str] = None,
        env: Any | None = None,
    ) -> Dict[str, Any]:
        from astra_backend.execution.sizing import format_decimal_plain

        inst = self.native_symbol(symbol)
        long_side = str(side).lower() in ("long", "buy", "b")
        order: Dict[str, Any] = {
            "contract": inst,
            "price": "0" if price is None else format_decimal_plain(price),
            "tif": "ioc" if price is None else tif,
            "text": format_gate_order_text(text) if text else f"t-astra{int(time.time() * 1000) % 100000000}",
        }
        if reduce_only:
            order["reduce_only"] = True
        if close:
            order["close"] = True
        if auto_size:
            order["auto_size"] = auto_size
        if not close and not auto_size:
            if amount is not None and str(amount).strip() != "":
                amt = Decimal(str(amount).strip())
                if amt <= 0:
                    raise ExchangeCapabilityError("amount must be positive")
                if not self._decimal_amount_allowed(symbol):
                    raise ExchangeCapabilityError(
                        f"Gate {inst} decimal amount is not allowed for this contract spec"
                    )
                order["amount"] = str(amt if long_side else -amt)
            else:
                n = int(round(abs(contracts)))
                if n <= 0:
                    raise ExchangeCapabilityError("contracts must be a positive integer")
                order["size"] = n if long_side else -n
        elif "size" not in order and (close or auto_size):
            order["size"] = 0

        if not (reduce_only or close or auto_size):
            if tp_trigger_price:
                order["tpsl_tp_trigger_price"] = tp_trigger_price
            if sl_trigger_price:
                order["tpsl_sl_trigger_price"] = sl_trigger_price

        data = self.signed_request(
            "POST",
            "/api/v4/futures/usdt/orders",
            body=order,
            env=env,
            attribute_channel=True,
        )
        if not isinstance(data, dict) or not (data.get("id") or data.get("text")):
            raise GateAPIError("bad_response", f"unexpected order response: {str(data)[:160]}")
        return data

    def amend_order(
        self,
        order_id: Any,
        *,
        price: Optional[str] = None,
        size: Optional[int] = None,
        env: Any | None = None,
    ) -> Any:
        body: Dict[str, Any] = {}
        if price is not None:
            body["price"] = str(price)
        if size is not None:
            body["size"] = int(size)
        return self.signed_request(
            "PUT",
            f"/api/v4/futures/usdt/orders/{order_id}",
            body=body,
            env=env,
            attribute_channel=True,
        )

    def cancel_order(self, symbol: str, order_id: Any, *, env: Any | None = None) -> Any:
        inst = self.native_symbol(symbol)
        oid = str(order_id or "").strip()
        if not oid:
            raise ValueError("Gate cancel_order requires an explicit order_id or 'all'/'*'")
        if oid.lower() in ("all", "*"):
            return self.signed_request(
                "DELETE",
                "/api/v4/futures/usdt/orders",
                params={"contract": inst},
                env=env,
            )
        return self.signed_request(
            "DELETE",
            f"/api/v4/futures/usdt/orders/{oid}",
            env=env,
        )

    def fetch_order(self, order_id: Any, *, env: Any | None = None) -> Optional[Dict[str, Any]]:
        data = self.signed_request("GET", f"/api/v4/futures/usdt/orders/{order_id}", env=env)
        return data if isinstance(data, dict) else None

    def _normalize_order_item(self, o: Dict[str, Any], default_symbol: str = "") -> Dict[str, Any]:
        item = dict(o)
        sz_val = 0.0
        for k in ("size", "amount"):
            v = o.get(k)
            if v is not None:
                try:
                    sz_val = float(v)
                    if sz_val != 0:
                        break
                except (TypeError, ValueError) as exc:
                    _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
        side = "buy" if sz_val > 0 else ("sell" if sz_val < 0 else "")
        contract = str(o.get("contract") or default_symbol or "")
        base = self.canonical(contract) if contract else default_symbol
        item.setdefault("venue", "gate")
        item.setdefault("order_id", str(o.get("id") or ""))
        item.setdefault("side", side)
        item.setdefault("base", base)
        item.setdefault("reduce_only", bool(o.get("is_reduce_only") or o.get("is_close")))
        item["size_signed"] = sz_val
        item["size"] = abs(sz_val)
        return item

    def open_orders(self, *, symbol: Optional[str] = None, env: Any | None = None) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"status": "open", "limit": "100"}
        if symbol:
            params["contract"] = self.native_symbol(symbol)
        data = self.signed_request("GET", "/api/v4/futures/usdt/orders", params=params, env=env)
        if not isinstance(data, list):
            return []
        return [self._normalize_order_item(o, default_symbol=symbol or "") for o in data if isinstance(o, dict)]

    def fetch_orders_history(
        self,
        *,
        symbol: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        env: Any | None = None,
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"status": "finished", "limit": int(limit), "offset": int(offset)}
        if symbol:
            params["contract"] = self.native_symbol(symbol)
        data = self.signed_request("GET", "/api/v4/futures/usdt/orders", params=params, env=env)
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def fetch_my_trades(
        self,
        *,
        symbol: Optional[str] = None,
        order_id: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        env: Any | None = None,
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"limit": int(limit), "offset": int(offset)}
        if symbol:
            params["contract"] = self.native_symbol(symbol)
        if order_id:
            params["order"] = str(order_id)
        data = self.signed_request("GET", "/api/v4/futures/usdt/my_trades", params=params, env=env)
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def fetch_position_close(
        self,
        *,
        symbol: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        from_ts: Optional[int] = None,
        to_ts: Optional[int] = None,
        env: Any | None = None,
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"limit": int(limit), "offset": int(offset)}
        if symbol:
            params["contract"] = self.native_symbol(symbol)
        if from_ts is not None:
            params["from"] = int(from_ts)
        if to_ts is not None:
            params["to"] = int(to_ts)
        data = self.signed_request("GET", "/api/v4/futures/usdt/position_close", params=params, env=env)
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def fetch_account_book(
        self,
        *,
        limit: int = 100,
        offset: int = 0,
        from_ts: Optional[int] = None,
        to_ts: Optional[int] = None,
        entry_type: Optional[str] = None,
        env: Any | None = None,
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"limit": int(limit), "offset": int(offset)}
        if from_ts is not None:
            params["from"] = int(from_ts)
        if to_ts is not None:
            params["to"] = int(to_ts)
        if entry_type:
            params["type"] = entry_type
        data = self.signed_request("GET", "/api/v4/futures/usdt/account_book", params=params, env=env)
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    @staticmethod
    def trigger_rule(pos_side: str, kind: str) -> int:
        is_long = str(pos_side).lower().startswith("l")
        if kind == "tp":
            return RULE_ABOVE if is_long else RULE_BELOW
        return RULE_BELOW if is_long else RULE_ABOVE

    def detect_position_mode(self, env: Any | None = None) -> str:
        try:
            snap = self.account_snapshot(env=env)
        except Exception:
            return "unknown"
        return interpret_position_mode(snap)

    def fetch_price_orders(
        self,
        symbol: Optional[str] = None,
        *,
        status: str = "open",
        limit: int = 100,
        env: Any | None = None,
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"status": status, "limit": str(limit)}
        if symbol:
            params["contract"] = self.native_symbol(symbol)
        try:
            data = self.signed_request("GET", "/api/v4/futures/usdt/price_orders", params=params, env=env)
            return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []
        except GateAPIError as err:
            if "CONTRACT_NOT_FOUND" in str(err) or "not found" in str(err).lower():
                return []
            raise

    def place_price_order(
        self,
        symbol: str,
        pos_side: str,
        *,
        trigger_px: float,
        kind: str,
        expiration: int = 604800,
        price_type: int = 0,
        size: Optional[int] = None,
        position_mode: Optional[str] = None,
        text: str = "",
        env: Any | None = None,
    ) -> Dict[str, Any]:
        inst = self.native_symbol(symbol)
        is_long = str(pos_side).lower().startswith("l")
        rule = self.trigger_rule(pos_side, kind)
        initial: Dict[str, Any] = {
            "contract": inst,
            "price": "0",
            "tif": "ioc",
            "reduce_only": True,
            "text": text or f"t-astra{kind}{int(time.time() * 1000) % 100000000}",
        }
        if size is not None and int(size) > 0:
            n = int(size)
            initial["size"] = -n if is_long else n
        elif str(position_mode or "").strip().lower() == "dual":
            initial["auto_size"] = AUTO_SIZE_CLOSE_LONG if is_long else AUTO_SIZE_CLOSE_SHORT
        else:
            initial["size"] = 0
            initial["close"] = True

        from astra_backend.execution.sizing import format_decimal_plain

        payload = {
            "initial": initial,
            "trigger": {
                "strategy_type": 0,
                "price_type": int(price_type),
                "price": format_decimal_plain(trigger_px),
                "rule": int(rule),
                "expiration": int(expiration),
            },
        }
        try:
            data = self.signed_request(
                "POST",
                "/api/v4/futures/usdt/price_orders",
                body=payload,
                env=env,
                attribute_channel=True,
            )
        except GateAPIError as gerr:
            if (size is None or int(size) <= 0) and (
                "AUTO_INVALID_PARAM_CLOSE" in gerr.label or "dual mode" in str(gerr).lower()
            ):
                initial.pop("close", None)
                initial.pop("size", None)
                initial["auto_size"] = AUTO_SIZE_CLOSE_LONG if is_long else AUTO_SIZE_CLOSE_SHORT
                data = self.signed_request(
                    "POST",
                    "/api/v4/futures/usdt/price_orders",
                    body=payload,
                    env=env,
                    attribute_channel=True,
                )
            else:
                raise
        if not isinstance(data, dict) or not data.get("id"):
            raise GateAPIError("bad_response", f"{kind} price_order missing id: {str(data)[:120]}")
        return data

    def amend_price_order(
        self,
        order_id: Any,
        *,
        trigger_price: Optional[str] = None,
        price_type: Optional[int] = None,
        size: Optional[int] = None,
        amount: Optional[str] = None,
        auto_size: Optional[str] = None,
        close: Optional[bool] = None,
        env: Any | None = None,
    ) -> Any:
        if order_id in (None, ""):
            raise ExchangeCapabilityError("amend_price_order requires order_id")
        if auto_size is not None and auto_size not in (AUTO_SIZE_CLOSE_LONG, AUTO_SIZE_CLOSE_SHORT):
            raise ExchangeCapabilityError(f"invalid auto_size={auto_size!r}")
        from astra_backend.execution.sizing import format_decimal_plain

        body: Dict[str, Any] = {"order_id": str(order_id)}
        if trigger_price is not None:
            body["trigger_price"] = format_decimal_plain(trigger_price)
        if price_type is not None:
            body["price_type"] = int(price_type)
        if amount is not None and str(amount).strip() != "":
            body["amount"] = format_decimal_plain(amount)
        elif size is not None:
            body["size"] = int(size)
        if auto_size is not None:
            body["auto_size"] = auto_size
        if close is not None:
            body["close"] = bool(close)
        return self.signed_request(
            "PUT",
            "/api/v4/futures/usdt/price_orders/amend",
            body=body,
            env=env,
            attribute_channel=True,
        )

    def cancel_price_order(self, order_id: Any, *, env: Any | None = None) -> Any:
        return self.signed_request(
            "DELETE",
            f"/api/v4/futures/usdt/price_orders/{order_id}",
            env=env,
        )

    def attach_protective_orders(
        self,
        symbol: str,
        pos_side: str,
        tp_px: Optional[float] = None,
        sl_px: Optional[float] = None,
        expiration: int = 604800,
        price_type: int = 0,
        position_mode: Optional[str] = None,
        size: Optional[int] = None,
        env: Any | None = None,
    ) -> Dict[str, str]:
        placed: Dict[str, str] = {}
        legs = []
        if tp_px:
            legs.append(("tp", float(tp_px)))
        if sl_px:
            legs.append(("sl", float(sl_px)))
        if not legs:
            raise ExchangeCapabilityError("TP/SL requires at least one leg")
        try:
            for kind, px in legs:
                data = self.place_price_order(
                    symbol,
                    pos_side,
                    trigger_px=px,
                    kind=kind,
                    expiration=expiration,
                    price_type=price_type,
                    size=size,
                    position_mode=position_mode,
                    env=env,
                )
                placed[kind] = str(data["id"])
        except Exception:
            for oid in placed.values():
                try:
                    self.cancel_price_order(oid, env=env)
                except Exception as cancel_exc:
                    _logger.warning("Failed to rollback Gate price order %s: %s", oid, cancel_exc)
            raise
        return placed
