"""Unified typed execution contract across active exchange adapters.

Eliminates reliance on emulated legacy URL paths by exposing a single,
capability-checked execution protocol (`ExecutionContract`) and a thin
adapter wrapper (`UnifiedExecutionClient`) over any registered adapter
or venue REST module.
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Protocol, Sequence, Tuple, runtime_checkable

from astra_backend.exchanges.base import ExchangeCapabilityError


@runtime_checkable
class ExecutionContract(Protocol):
    """Unified execution interface implemented or wrapped for every supported venue."""

    def place_order(
        self,
        symbol: str,
        side: str,
        size: float,
        *,
        price: Optional[float] = None,
        order_type: str = "limit",
        pos_side: Optional[str] = None,
        reduce_only: bool = False,
        client_order_id: Optional[str] = None,
    ) -> Dict[str, Any]: ...

    def amend_order(
        self,
        symbol: str,
        order_id: str,
        *,
        new_price: Optional[float] = None,
        new_size: Optional[float] = None,
    ) -> Dict[str, Any]: ...

    def cancel_order(self, symbol: str, order_id: str) -> Dict[str, Any]: ...

    def order_details(
        self,
        symbol: str,
        *,
        order_id: Optional[str] = None,
        client_order_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]: ...

    def pending_orders(self, symbol: Optional[str] = None) -> List[Dict[str, Any]]: ...

    def positions(self, symbol: Optional[str] = None) -> List[Dict[str, Any]]: ...

    def balances(self) -> Dict[str, Any]: ...

    def place_oco(
        self,
        symbol: str,
        pos_side: str,
        size: float,
        *,
        stop_loss_price: Optional[float] = None,
        take_profit_price: Optional[float] = None,
    ) -> Dict[str, Any]: ...

    def amend_sl(
        self,
        symbol: str,
        algo_id: str,
        new_stop_price: float,
        *,
        pos_side: Optional[str] = None,
    ) -> Dict[str, Any]: ...

    def cancel_algo(self, symbol: str, algo_id: str) -> Dict[str, Any]: ...

    def positions_history(
        self,
        *,
        symbol: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]: ...


def _require_callable(adapter: Any, *names: str) -> Any:
    for name in names:
        fn = getattr(adapter, name, None)
        if callable(fn):
            return fn
    venue = getattr(getattr(adapter, "capabilities", None), "venue", type(adapter).__name__)
    raise ExchangeCapabilityError(f"{venue} adapter does not implement any of {names}")


def index_positions_by_leg(
    positions: Sequence[Mapping[str, Any]],
) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """Index exchange positions by ``(inst_id, pos_side)`` so hedge-mode legs never collide."""
    indexed: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for row in positions or ():
        if not isinstance(row, Mapping):
            continue
        raw_sz = row.get("pos") if row.get("pos") is not None else row.get("size_signed")
        try:
            sz = float(raw_sz or 0.0)
        except (TypeError, ValueError):
            sz = 0.0
        if abs(sz) <= 1e-12:
            continue
        inst_id = str(row.get("instId") or row.get("inst_id") or row.get("symbol") or "").strip()
        if not inst_id:
            continue
        raw_ps = str(row.get("posSide") or row.get("pos_side") or "").strip().lower()
        if raw_ps in ("long", "short"):
            leg_side = raw_ps
        else:
            leg_side = "long" if sz > 0 else "short"
        indexed[(inst_id, leg_side)] = dict(row)
    return indexed


class UnifiedExecutionClient:
    """Capability-guarded wrapper normalizing any venue adapter into `ExecutionContract`."""

    def __init__(self, adapter: Any) -> None:
        self._adapter = adapter

    @property
    def venue(self) -> str:
        caps = getattr(self._adapter, "capabilities", None)
        return str(getattr(caps, "venue", "") or getattr(self._adapter, "venue", "unknown")).lower()

    def place_order(
        self,
        symbol: str,
        side: str,
        size: float,
        *,
        price: Optional[float] = None,
        order_type: str = "limit",
        pos_side: Optional[str] = None,
        reduce_only: bool = False,
        client_order_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        import inspect
        fn = _require_callable(self._adapter, "place_order")
        params = inspect.signature(fn).parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        kwargs: Dict[str, Any] = {"symbol": symbol, "side": side, "price": price, "reduce_only": reduce_only}
        if "contracts" in params or has_var_kw:
            kwargs["contracts"] = size
        elif "quantity" in params:
            kwargs["quantity"] = size
        elif "size" in params:
            kwargs["size"] = size
        if "order_type" in params or has_var_kw:
            kwargs["order_type"] = order_type
        if "pos_side" in params or has_var_kw:
            kwargs["pos_side"] = pos_side
        elif "position_side" in params:
            kwargs["position_side"] = pos_side
        if "client_order_id" in params or has_var_kw:
            kwargs["client_order_id"] = client_order_id
        elif "text" in params and client_order_id:
            kwargs["text"] = client_order_id
        res = fn(**kwargs)
        return res if isinstance(res, dict) else {"result": res}

    def amend_order(
        self,
        symbol: str,
        order_id: str,
        *,
        new_price: Optional[float] = None,
        new_size: Optional[float] = None,
    ) -> Dict[str, Any]:
        import inspect
        fn = _require_callable(self._adapter, "amend_order")
        params = inspect.signature(fn).parameters
        pos_names = [n for n, p in params.items() if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)]
        if pos_names and pos_names[0] == "order_id":
            res = fn(order_id, price=new_price, size=new_size)
        else:
            res = fn(symbol, order_id, price=new_price, size=new_size)
        return res if isinstance(res, dict) else {"result": res}

    def cancel_order(self, symbol: str, order_id: str) -> Dict[str, Any]:
        fn = _require_callable(self._adapter, "cancel_order")
        res = fn(symbol, order_id)
        return res if isinstance(res, dict) else {"result": res}

    def order_details(
        self,
        symbol: str,
        *,
        order_id: Optional[str] = None,
        client_order_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        import inspect
        fn = _require_callable(self._adapter, "order_details", "fetch_order")
        if fn.__name__ == "fetch_order":
            params = inspect.signature(fn).parameters
            if "symbol" in params:
                res = fn(symbol, order_id or client_order_id)
            else:
                res = fn(order_id or client_order_id)
        else:
            res = fn(symbol, ord_id=order_id, cl_ord_id=client_order_id)
        return res if isinstance(res, dict) else None

    def pending_orders(self, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        fn = _require_callable(self._adapter, "pending_orders", "open_orders")
        res = fn(symbol) if symbol is not None else fn()
        return list(res) if isinstance(res, list) else []

    def positions(self, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        fn = _require_callable(self._adapter, "positions")
        res = fn()
        rows = list(res) if isinstance(res, list) else []
        if symbol:
            rows = [r for r in rows if isinstance(r, dict) and (r.get("instId") == symbol or r.get("symbol") == symbol)]
        return rows

    def balances(self) -> Dict[str, Any]:
        fn = _require_callable(self._adapter, "balances", "account_snapshot")
        res = fn()
        if isinstance(res, dict):
            return res
        return {"rows": list(res) if isinstance(res, list) else []}

    def place_oco(
        self,
        symbol: str,
        pos_side: str,
        size: float,
        *,
        stop_loss_price: Optional[float] = None,
        take_profit_price: Optional[float] = None,
    ) -> Dict[str, Any]:
        import inspect
        fn = _require_callable(self._adapter, "place_oco", "attach_protective_orders")
        params = inspect.signature(fn).parameters
        if "sl_px" in params or "tp_px" in params:
            res = fn(symbol, pos_side, tp_px=take_profit_price, sl_px=stop_loss_price)
        else:
            res = fn(
                symbol,
                pos_side,
                size,
                stop_loss_price=stop_loss_price,
                take_profit_price=take_profit_price,
            )
        return res if isinstance(res, dict) else {"result": res}

    def amend_sl(
        self,
        symbol: str,
        algo_id: str,
        new_stop_price: float,
        *,
        pos_side: Optional[str] = None,
    ) -> Dict[str, Any]:
        import inspect
        fn = _require_callable(self._adapter, "amend_sl", "amend_price_order")
        params = inspect.signature(fn).parameters
        if fn.__name__ == "amend_price_order" and "trigger_price" in params:
            res = fn(algo_id, trigger_price=new_stop_price)
        else:
            res = fn(symbol, algo_id, new_stop_price)
        return res if isinstance(res, dict) else {"result": res}

    def cancel_algo(self, symbol: str, algo_id: str) -> Dict[str, Any]:
        fn = _require_callable(self._adapter, "cancel_algo", "cancel_algo_order", "cancel_price_order")
        res = fn(symbol, algo_id) if fn.__name__ != "cancel_price_order" else fn(algo_id)
        return res if isinstance(res, dict) else {"result": res}

    def positions_history(
        self,
        *,
        symbol: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        fn = _require_callable(self._adapter, "positions_history", "fetch_position_close", "fetch_orders_history")
        res = fn(symbol=symbol, limit=limit) if fn.__name__ != "positions_history" else fn(limit=limit)
        return list(res) if isinstance(res, list) else []
