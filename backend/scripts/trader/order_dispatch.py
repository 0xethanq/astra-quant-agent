"""Order submission dispatch, ambiguous-transport recovery, and trace intent logging."""
from __future__ import annotations

import hashlib
import inspect
import logging
import urllib.error

from astra_backend.trace.order_intent_repo import TrialBlocked
from typing import Any, Dict, List, Optional, Tuple

_logger = logging.getLogger(__name__)


def make_client_order_id(
    venue: str,
    *,
    cycle_id: str = "",
    inst_id: str = "",
    side: str = "",
    intent_id: str = "",
) -> str:
    """Build deterministic, venue-compliant client order ID for idempotent retries."""
    if not cycle_id and not intent_id:
        import time as _time
        import uuid as _uuid
        intent_id = f"auto-{int(_time.time() * 1000)}-{_uuid.uuid4().hex[:8]}"
    raw = f"{cycle_id}|{inst_id}|{side}|{intent_id}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    if str(venue or "").strip().lower() == "gate":
        return f"t-aq{digest}"
    return f"aq{digest}"


def accepts_kwarg(fn: Any, kw: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return kw in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


def is_ambiguous_transport_error(exc: Exception) -> bool:
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, urllib.error.HTTPError):
            return cur.code in {500, 502, 503, 504}
        if isinstance(cur, (TimeoutError, ConnectionError, urllib.error.URLError)):
            return True
        if getattr(cur, "status", 0) in {500, 502, 503, 504}:
            return True
        if str(getattr(cur, "code", "")).lower() in {"network", "-1006", "-1007"}:
            return True
        if str(getattr(cur, "label", "")).lower() == "network":
            return True
        cur = cur.__cause__ or cur.__context__
    msg = str(exc or "").lower()
    if any(tok in msg for tok in ("scode", "invalid", "insufficient", "400 ", "510")):
        return False
    return any(
        tok in msg
        for tok in (
            "timeout", "timed out", "connection reset", "remote end closed",
            "remotedisconnected", "incompleteread", "ssleoferror",
            "brokenpipeerror", "broken pipe", "connectionabortederror",
            "-1006", "-1007", "http 500", "http 502", "http 503", "http 504",
            "http error 500", "http error 502", "http error 503", "http error 504",
            "502 bad gateway", "503 service", "504 gateway",
        )
    )


def is_valid_recovered_order(row: Any) -> bool:
    if not isinstance(row, dict):
        return False
    oid = row.get("ordId") or row.get("orderId")
    if not isinstance(oid, (str, int)) or not str(oid).strip():
        return False
    st = str(row.get("state") or "").strip().lower()
    return st not in {"canceled", "cancelled", "rejected", "expired"}


def open_order_intent_trace(
    *,
    venue_ctx: Dict[str, Any],
    env: Any,
    target_venue: str,
    inst_id: str,
    side: str,
    pos_side: str,
    ord_type: str,
    effective_px: float,
    size: float,
) -> tuple[str, Any]:
    """Attach a deterministic client_order_id and write the initial submitting trace."""
    cl_ord_id = str(
        venue_ctx.get("client_order_id")
        or make_client_order_id(
            target_venue,
            cycle_id=str(venue_ctx.get("cycle_id") or ""),
            inst_id=inst_id,
            side=side,
            intent_id=str(venue_ctx.get("decision_intent_id") or venue_ctx.get("intent_id") or ""),
        )
    )
    venue_ctx.update(client_order_id=cl_ord_id)
    try:
        from astra_backend.trace_store import get_trace_store

        trace_store = get_trace_store()
        trace_store.upsert_order_intent(
            client_order_id=cl_ord_id,
            intent_id=str(venue_ctx.get("decision_intent_id") or venue_ctx.get("intent_id") or cl_ord_id),
            cycle_id=str(venue_ctx.get("cycle_id") or ""),
            account_key=str(getattr(env, "identity", "") or "default"),
            venue=target_venue,
            environment=str(getattr(env, "mode", "") or "unknown"),
            strategy_version_id=str(((venue_ctx.get("entry_plan") or {}).get("strategy_version")) or "") or None,
            inst_id=inst_id,
            side=side,
            pos_side=pos_side,
            order_type=ord_type,
            planned_px=float(effective_px or 0.0) or None,
            requested_sz=float(size or 0.0) or None,
            state="submitting",
            protection_state="pending_fill",
            **({"trial_unit_usdt": venue_ctx.get("entry_plan", {})["trial_unit_usdt"]}
               if venue_ctx.get("trial_account") else {}),
        )
    except TrialBlocked:
        raise
    except Exception as exc:
        _logger.error("Entry blocked before submission: order trace unavailable (%s)", type(exc).__name__)
        trace_store = None
    return cl_ord_id, trace_store


def submit_order_with_recovery(
    *,
    inst_id: str,
    side: str,
    pos_side: str,
    size: float,
    ord_type: str,
    entry_px: Optional[float],
    effective_tp: float,
    effective_sl: float,
    cl_ord_id: Optional[str],
    trace_store: Any,
    venue_ctx: Optional[Dict[str, Any]],
    reservation: Any,
    okx_rest: Any,
    release_signal_reservation: Any,
) -> Tuple[bool, List[Dict[str, Any]] | str]:
    """Place order on the venue and attempt idempotent recovery on ambiguous transport faults."""
    place_kwargs: Dict[str, Any] = {
        "pos_side": pos_side,
        "td_mode": "cross",
        "ord_type": ord_type,
        "px": entry_px,
        "attach_tp": effective_tp,
        "attach_sl": effective_sl,
    }
    if cl_ord_id and accepts_kwarg(okx_rest.place_order, "cl_ord_id"):
        place_kwargs["cl_ord_id"] = cl_ord_id

    from astra_backend.execution.sizing import format_decimal_plain

    try:
        rows = okx_rest.place_order(inst_id, side, format_decimal_plain(size), **place_kwargs)
        return True, list(rows or [])
    except Exception as exc:
        if cl_ord_id and is_ambiguous_transport_error(exc):
            if trace_store is not None:
                try:
                    trace_store.apply_order_execution(
                        cl_ord_id, state="ambiguous", protection_state="unverified"
                    )
                except Exception as trace_exc:
                    _logger.warning("Failed to mark order %s ambiguous in trace_store: %s", cl_ord_id, trace_exc)
            recovered = None
            od_fn = getattr(okx_rest, "order_details", None)
            if callable(od_fn) and accepts_kwarg(od_fn, "cl_ord_id"):
                for _delay in (0.0, 0.4):
                    if _delay > 0:
                        import time as _time
                        _time.sleep(_delay)
                    try:
                        cand = od_fn(inst_id, "", cl_ord_id=cl_ord_id)
                        if is_valid_recovered_order(cand):
                            recovered = cand
                            break
                    except Exception as od_exc:
                        _logger.warning("Ambiguous order recovery lookup failed for %s: %s", cl_ord_id, od_exc)
                        recovered = None
            if recovered is not None:
                return True, [recovered]
            if isinstance(venue_ctx, dict):
                venue_ctx.update(ambiguous_cl_ord_id=cl_ord_id)
            return False, f"下单响应超时已转 ambiguous 待对账回查 ({cl_ord_id}): {exc}"

        if trace_store is not None and cl_ord_id:
            try:
                trace_store.apply_order_execution(
                    cl_ord_id, state="rejected", protection_state="none"
                )
            except Exception as trace_exc:
                _logger.warning("Failed to mark order %s rejected in trace_store: %s", cl_ord_id, trace_exc)
        release_signal_reservation(reservation, "下单异常")
        return False, str(exc)
