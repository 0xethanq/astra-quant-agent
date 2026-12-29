"""30-second cloud protection watchdog daemon (Phase 2B).

Independently repairs uncovered open positions (for example between 15-minute
trader cycles when an entry limit order fills or an OKX leg partially fills)
and renews expiring cloud protection orders (such as Gate 7-day price orders)
strictly replace-then-cancel while remapping ``tracker["leg_algo_ids"]``.
"""
from __future__ import annotations

import inspect
import json
import logging
import os

_logger = logging.getLogger(__name__)
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from astra_backend.config import resolve_data_dir
from astra_backend.exchanges.base import canonical_base
from astra_backend.file_locks import NonBlockingFileLock
from astra_backend.execution.profit_guard import matches_position, observe_position, record_stop_observation
from astra_backend.math_utils import safe_float
from scripts.trader.brackets import align_protection_price, instrument_price_tick
from astra_backend.time_utils import to_seconds
from scripts.trader.cloud_protection import (
    _extract_new_algo_id,
    _live_exit_legs,
    _live_oco_coverage,
    _remap_leg_algo_ids,
    ensure_cloud_position_protection,
    sync_cloud_algo_stop,
)
from scripts.trader.venue_protection import DEFAULT_RENEW_WITHIN_S, _expiry

DATA_DIR = resolve_data_dir(ROOT)
WATCHDOG_LOCK_FILE = DATA_DIR / ".protection_watchdog.lock"
TRADER_LOCK_FILE = DATA_DIR / ".ai_factor_trader.lock"
TRADER_EXEC_LOCK_FILE = DATA_DIR / ".ai_trade_exec.lock"
_DEFAULT_TRADER_EXEC_LOCK_FILE = TRADER_EXEC_LOCK_FILE
WATCHDOG_STATE_FILE = DATA_DIR / "protection_watchdog_state.json"
POSITION_TRACKER_FILE = DATA_DIR / "position_trackers.json"
OPEN_INTENT_TTL_S = 6 * 3600

__all__ = [
    "WATCHDOG_LOCK_FILE",
    "WATCHDOG_STATE_FILE",
    "POSITION_TRACKER_FILE",
    "run_protection_watchdog",
    "main",
]


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    prev_stat = None
    try:
        if path.exists():
            prev_stat = path.stat()
    except OSError:
        prev_stat = None
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + "-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        if prev_stat is not None:
            try:
                os.chmod(tmp, prev_stat.st_mode & 0o777)
                if hasattr(os, "chown"):
                    os.chown(tmp, prev_stat.st_uid, prev_stat.st_gid)
            except OSError:
                _logger.debug("Preserve owner/mode skipped for %s", path)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
        raise


def _load_json_dict(path: Path) -> Dict[str, Any]:
    data, _ = _load_json_dict_checked(path)
    return data


def _load_json_dict_checked(path: Path) -> Tuple[Dict[str, Any], bool]:
    if not path.exists():
        return {}, True
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return (raw, True) if isinstance(raw, dict) else ({}, False)
    except Exception as exc:
        _logger.warning("Watchdog failed to read %s (write-back disabled to prevent wipe): %s", path, exc)
        return {}, False


def _find_tracker(
    trackers: Dict[str, Any],
    inst_id: str,
    pos_side: str,
) -> Optional[Dict[str, Any]]:
    for key in (f"{inst_id}_{pos_side}", f"{inst_id}:{pos_side}", inst_id):
        row = trackers.get(key)
        if isinstance(row, dict):
            r_side = str(row.get("posSide") or pos_side).lower()
            if r_side in (pos_side, "net", ""):
                return row
    return None


def _filled_entry_plan(
    intents: list, position: dict, pos_side: str, account: str, okx_rest_mod: Any, now_s: float
) -> dict:
    """Match exchange-confirmed fills to a recent, account-scoped entry intent."""
    opened = safe_float(position.get("cTime"), 0.0) or safe_float(position.get("uTime"), 0.0)
    entry_px = safe_float(position.get("avgPx"), 0.0)
    if not account or opened <= 0 or entry_px <= 0:
        return {}
    side = "buy" if pos_side == "long" else "sell"
    inst_id = str(position["instId"])
    base = canonical_base(inst_id)
    pos_size = abs(safe_float(position.get("pos"), 0.0))
    for intent in reversed(intents):
        if not isinstance(intent, dict):
            continue
        plan = intent.get("entry_plan")
        if (not isinstance(plan, dict) or plan.get("account") != account or not plan.get("order_id")
                or canonical_base(str(intent.get("instId") or "")) != base
                or str(intent.get("side") or "").lower() != side):
            continue
        needs_watch = bool(plan.get("needs_fill_protection_watch"))
        max_age = max(OPEN_INTENT_TTL_S, 86_400) if needs_watch else OPEN_INTENT_TTL_S
        age = now_s - safe_float(intent.get("ts"), 0.0) / 1000
        if not -30 <= age <= max_age:
            continue
        try:
            order = okx_rest_mod.order_details(inst_id, str(plan["order_id"]))
        except Exception as exc:
            _logger.debug("Watchdog order_details skipped for %s/%s: %s", inst_id, plan.get("order_id"), exc)
            continue
        if not isinstance(order, dict):
            continue
        fill_time = safe_float(order.get("uTime"), 0.0)
        time_tol_ms = 600_000 if needs_watch else 120_000
        px_tol = entry_px * (0.005 if needs_watch else 1e-5)
        filled_sz = safe_float(order.get("accFillSz"), 0.0)
        size_ok = (filled_sz > 0 and pos_size > 0) if needs_watch else (filled_sz >= pos_size - 1e-9)
        if (str(order.get("ordId") or "") == str(plan["order_id"])
                and str(order.get("side") or "").lower() == side
                and abs(fill_time - opened) <= time_tol_ms
                and abs(safe_float(order.get("avgPx"), 0.0) - entry_px) <= px_tol
                and size_ok):
            return plan
        continue
    return {}


def _row_expiry_seconds(row: Dict[str, Any]) -> Optional[float]:
    for key in ("expireTime", "expire_time"):
        raw_val = row.get(key)
        if raw_val not in (None, "", 0, "0"):
            num = safe_float(raw_val, 0.0)
            if num > 0:
                sec = to_seconds(num)
                if sec is not None and sec > 1e9:
                    return float(sec)
    expires_at, _ = _expiry(row)
    return float(expires_at) if expires_at is not None else None


def _resolve_tp_sl_targets(
    tracker: Optional[Dict[str, Any]],
    algos: Iterable[Dict[str, Any]],
    pos_side: str,
) -> Tuple[float, float, Optional[float]]:
    tr = tracker or {}
    tp_px = safe_float(tr.get("takeProfitPx"), 0.0)
    sl_px = safe_float(tr.get("trailingStopPx") or tr.get("initialStopPx") or tr.get("stopLossPx"), 0.0)
    tp1_raw = tr.get("scale_out_tp")
    tp1_px = safe_float(tp1_raw, 0.0) if tp1_raw not in (None, "", 0) else 0.0
    if tp_px <= 0 or sl_px <= 0:
        for row in algos:
            if str(row.get("posSide") or pos_side).lower() not in (pos_side, "net"):
                continue
            if tp_px <= 0:
                tp_px = safe_float(row.get("tpTriggerPx"), 0.0)
            if sl_px <= 0:
                sl_px = safe_float(row.get("slTriggerPx"), 0.0)
    return tp_px, sl_px, (tp1_px if tp1_px > 0 else None)


def _lookup_instrument_specs(inst_id: str) -> Tuple[int, float]:
    try:
        from scripts.instrument_pool import load_instruments

        for item in load_instruments():
            if isinstance(item, dict) and item.get("instId") == inst_id:
                prec = int(item.get("precision", 4) or 4)
                min_sz = safe_float(item.get("minSz"), 0.0)
                return max(0, prec), max(0.0, min_sz)
    except Exception as exc:
        _logger.debug("Instrument specs lookup fallback for %s: %s", inst_id, exc)
    return 4, 0.0


def _call_ensure_protection(
    ensure_fn: Callable[..., Tuple[bool, str]],
    inst_id: str,
    pos_side: str,
    pos_sz: float,
    tp_px: float,
    sl_px: float,
    *,
    tp1_px: Optional[float],
    tracker: Optional[Dict[str, Any]],
    simulated: bool,
) -> Tuple[bool, str]:
    px_prec, leg_min_sz = _lookup_instrument_specs(inst_id)
    try:
        from scripts.risk_constants import SCALE_OUT_RATIO
        so_ratio = float(SCALE_OUT_RATIO or 0.50)
    except Exception:
        so_ratio = 0.50
    tr = tracker if isinstance(tracker, dict) else {}
    pinned_exit = str(tr.get("strategy_exit_policy") or "").strip().lower()
    is_chandelier = pinned_exit == "chandelier" or bool(tr.get("dual_engine_setup"))
    if not pinned_exit and not is_chandelier:
        try:
            from astra_backend.config import env_flag
            is_chandelier = env_flag("ASTRA_CHANDELIER_4H_EXIT", False)
        except Exception as cfg_exc:
            _logger.debug("Chandelier flag check fallback: %s", cfg_exc)
    is_range_exit = bool(tr.get("scenario_exit") or tr.get("fixed_range_exit"))
    split_ok = bool(
        tp1_px
        and not is_chandelier
        and not is_range_exit
        and tr
        and int(tr.get("scale_out_phase", 0) or 0) == 0
    )
    candidates: Dict[str, Any] = {
        "tp1_px": tp1_px if split_ok else None,
        "scale_out_ratio": so_ratio,
        "leg_min_sz": leg_min_sz,
        "prec": 2,
        "px_prec": px_prec,
        "legs_state": tracker,
        "simulated": simulated,
        "split_enabled": split_ok,
        "reconcile_stop": True,
    }
    try:
        sig = inspect.signature(ensure_fn)
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        kwargs = (
            candidates
            if has_var_kw
            else {k: v for k, v in candidates.items() if k in sig.parameters}
        )
    except (TypeError, ValueError):
        kwargs = {}
    return ensure_fn(inst_id, pos_side, pos_sz, tp_px, sl_px, **kwargs)


def _remap_after_renewal(
    tracker: Optional[Dict[str, Any]],
    row: Dict[str, Any],
    resp_item: Dict[str, Any],
    old_id: str,
    new_id: str,
) -> None:
    if not isinstance(tracker, dict):
        return
    leg_map = tracker.get("leg_algo_ids")
    if not isinstance(leg_map, dict):
        return
    # Remap specific sub-legs BEFORE the composite old_id ("sl|tp") so a combined
    # match cannot overwrite sub-leg entries before role-specific remapping runs.
    old_sl_id = str(row.get("slAlgoId") or "")
    new_sl_id = str(resp_item.get("slAlgoId") or "")
    if old_sl_id and new_sl_id:
        _remap_leg_algo_ids(leg_map, old_sl_id, new_sl_id, role="sl")
    old_tp_id = str(row.get("tpAlgoId") or "")
    new_tp_id = str(resp_item.get("tpAlgoId") or "")
    if old_tp_id and new_tp_id:
        _remap_leg_algo_ids(leg_map, old_tp_id, new_tp_id, role="tp")
    if "|" in old_id and "|" in new_id:
        old_sl, old_tp = old_id.split("|", 1)
        new_sl, new_tp = new_id.split("|", 1)
        _remap_leg_algo_ids(leg_map, old_sl, new_sl, role="sl")
        _remap_leg_algo_ids(leg_map, old_tp, new_tp, role="tp")
    _remap_leg_algo_ids(leg_map, old_id, new_id)


def _renew_expiring_leg(
    okx_rest_mod: Any,
    inst_id: str,
    pos_side: str,
    pos_sz: float,
    row: Dict[str, Any],
    tracker: Optional[Dict[str, Any]],
) -> Tuple[bool, str]:
    old_id = str(row.get("algoId") or row.get("slAlgoId") or row.get("tpAlgoId") or "").strip()
    if not old_id:
        return False, "missing_algo_id"

    sl_px = safe_float(row.get("slTriggerPx"), 0.0)
    tp_px = safe_float(row.get("tpTriggerPx"), 0.0)
    ord_type = str(row.get("ordType") or "").lower()
    if ord_type == "oco":
        if tp_px <= 0:
            tp_px = safe_float((tracker or {}).get("takeProfitPx"), 0.0)
        if sl_px <= 0:
            sl_px = safe_float(
                (tracker or {}).get("trailingStopPx")
                or (tracker or {}).get("initialStopPx")
                or (tracker or {}).get("stopLossPx"),
                0.0,
            )
    if sl_px <= 0 and tp_px <= 0:
        return False, f"missing_trigger_px:{old_id}"

    close_side = "sell" if pos_side == "long" else "buy"
    leg_sz = safe_float(row.get("sz") or row.get("actualSz"), 0.0) or pos_sz
    trig_type = str(row.get("slTriggerPxType") or row.get("tpTriggerPxType") or "mark").strip().lower() or "mark"

    # If a previous cycle already placed a replacement for this old_id and only failed to cancel old_id,
    # retry canceling old_id instead of spawning another duplicate leg.
    cancel_pending = (tracker or {}).get("_renew_cancel_pending")
    if isinstance(cancel_pending, dict) and old_id in cancel_pending:
        try:
            okx_rest_mod.cancel_algo_orders([{"instId": inst_id, "algoId": old_id}], inst_id=inst_id)
            cancel_pending.pop(old_id, None)
            return True, f"canceled_pending_old:{old_id}"
        except Exception as exc:
            return False, f"cancel_pending_retry_error:{old_id}:{type(exc).__name__}"

    # Replace first; never cancel the live leg if placing the replacement fails.
    try:
        place_kwargs: Dict[str, Any] = {
            "pos_side": pos_side,
            "tp_trigger_px": tp_px if tp_px > 0 else "",
            "sl_trigger_px": sl_px if sl_px > 0 else "",
        }
        try:
            sig = inspect.signature(okx_rest_mod.place_algo_oco)
            if "trigger_px_type" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                place_kwargs["trigger_px_type"] = trig_type
        except (TypeError, ValueError):
            _logger.debug("Signature inspect skipped for place_algo_oco")
        resp = okx_rest_mod.place_algo_oco(
            inst_id,
            close_side,
            leg_sz,
            **place_kwargs,
        )
    except Exception as exc:
        return False, f"replace_error:{old_id}:{type(exc).__name__}"

    if not isinstance(resp, list) or not resp or not isinstance(resp[0], dict):
        return False, f"replace_empty:{old_id}"
    s_code = resp[0].get("sCode")
    if s_code not in (None, "", "0", 0):
        return False, f"replace_rejected:{old_id}:sCode={s_code}"

    new_id = _extract_new_algo_id(resp, old_id) or str(resp[0].get("algoId") or "").strip()
    if not new_id or new_id == old_id:
        return False, f"replace_missing_new_id:{old_id}"

    try:
        okx_rest_mod.cancel_algo_orders([{"instId": inst_id, "algoId": old_id}], inst_id=inst_id)
    except Exception as exc:
        _remap_after_renewal(tracker, row, resp[0], old_id, new_id)
        if isinstance(tracker, dict):
            pend = tracker.setdefault("_renew_cancel_pending", {})
            if isinstance(pend, dict):
                pend[old_id] = new_id
        return False, f"cancel_old_error:{old_id}->{new_id}:{type(exc).__name__}"

    _remap_after_renewal(tracker, row, resp[0], old_id, new_id)
    return True, f"renewed:{old_id}->{new_id}"


def run_protection_watchdog(
    *,
    okx_rest_mod: Any = None,
    load_trackers_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    save_trackers_fn: Optional[Callable[[Dict[str, Any]], None]] = None,
    ensure_protection_fn: Optional[Callable[..., Tuple[bool, str]]] = None,
    now_s: Optional[float] = None,
    renew_within_s: float = DEFAULT_RENEW_WITHIN_S,
    state_path: Optional[str | Path] = None,
    tracker_path: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """Check open SWAP positions for coverage gaps and expiring protection legs."""
    now_ts = float(now_s if now_s is not None else time.time())
    st_path = Path(state_path) if state_path else WATCHDOG_STATE_FILE
    tr_path = Path(tracker_path) if tracker_path else POSITION_TRACKER_FILE

    if okx_rest_mod is None:
        from scripts import okx_rest as okx_rest_mod  # type: ignore[assignment]

    if load_trackers_fn is not None:
        try:
            trackers = dict(load_trackers_fn())
            trackers_readable = True
        except Exception as exc:
            _logger.warning("Watchdog load_trackers_fn failed (write-back disabled): %s", exc)
            trackers, trackers_readable = {}, False
    else:
        trackers, trackers_readable = _load_json_dict_checked(tr_path)
    try:
        intents = json.loads((tr_path.parent / "open_order_intents.json").read_text(encoding="utf-8"))
    except (ValueError, OSError):
        intents = []
    if not isinstance(intents, list):
        intents = []

    if ensure_protection_fn is None:
        def _default_ensure(
            inst_id: str,
            pos_side: str,
            size: float,
            tp_px: float,
            sl_px: float,
            *,
            tp1_px: Any = None,
            scale_out_ratio: float = 0.30,
            leg_min_sz: float = 0.0,
            prec: int = 4,
            px_prec: Optional[int] = None,
            legs_state: Any = None,
            simulated: bool = False,
            split_enabled: bool = True,
            reconcile_stop: bool = True,
        ) -> Tuple[bool, str]:
            return ensure_cloud_position_protection(
                inst_id,
                pos_side,
                size,
                tp_px,
                sl_px,
                okx_rest=okx_rest_mod,
                _live_oco_coverage=lambda rows, side: _live_oco_coverage(
                    rows, side, _float_or_zero=lambda v: safe_float(v, 0.0)
                ),
                tp1_px=tp1_px,
                scale_out_ratio=scale_out_ratio,
                leg_min_sz=leg_min_sz,
                prec=prec,
                px_prec=px_prec,
                legs_state=legs_state,
                simulated=simulated,
                split_enabled=split_enabled,
                reconcile_stop=reconcile_stop,
            )

        ensure_fn = _default_ensure
    else:
        ensure_fn = ensure_protection_fn

    try:
        from scripts.okx_runtime import current_environment
        environment = current_environment()
        simulated = bool(
            getattr(
                environment,
                "simulated",
                str(getattr(environment, "mode", "demo")).lower() in ("demo", "testnet", "sandbox"),
            )
        )
        account = environment.identity
    except Exception:
        simulated = True
        account = ""

    repaired: List[Dict[str, Any]] = []
    renewed: List[Dict[str, Any]] = []
    warnings: List[str] = []
    errors: List[str] = []

    def _call_with_retry(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        delays = (0.5, 1.5)
        for attempt in range(len(delays) + 1):
            try:
                return fn(*args, **kwargs)
            except OSError:
                if attempt >= len(delays):
                    raise
                time.sleep(delays[attempt])

    try:
        positions = _call_with_retry(okx_rest_mod.positions, inst_type="SWAP") or []
    except Exception as exc:
        report = {
            "ts": int(now_ts),
            "checked_positions": 0,
            "repaired": repaired,
            "renewed": renewed,
            "warnings": warnings,
            "errors": [f"positions_query_failed:{type(exc).__name__}"],
        }
        _atomic_write_json(st_path, report)
        return report

    try:
        try:
            all_algos = _call_with_retry(
                okx_rest_mod.pending_algo_orders,
                inst_id=None, inst_type="SWAP", ord_type="conditional,oco",
            ) or []
        except TypeError:
            all_algos = _call_with_retry(okx_rest_mod.pending_algo_orders) or []
    except Exception:
        all_algos = None

    checked = 0
    trackers_dirty = False
    renewed_ids: set[str] = set()

    for pos in positions:
        if not isinstance(pos, dict):
            continue
        inst_id = str(pos.get("instId") or "").strip()
        pos_sz = abs(safe_float(pos.get("pos"), 0.0))
        if not inst_id or pos_sz <= 0:
            continue
        checked += 1
        pos_side = str(pos.get("posSide") or "").strip().lower()
        if pos_side not in ("long", "short"):
            pos_side = "long" if safe_float(pos.get("pos"), 0.0) >= 0 else "short"

        if all_algos is not None:
            pos_algos = [r for r in all_algos if isinstance(r, dict) and r.get("instId") == inst_id]
        else:
            try:
                pos_algos = okx_rest_mod.pending_algo_orders(
                    inst_id, inst_type="SWAP", ord_type="conditional,oco",
                ) or []
            except Exception:
                errors.append(f"protection_read_failed:{inst_id}:{pos_side}")
                continue

        tracker = _find_tracker(trackers, inst_id, pos_side)
        tp_legs = _live_exit_legs(pos_algos, pos_side, "tp")
        sl_legs = _live_exit_legs(pos_algos, pos_side, "sl")
        tp_cov = sum(sz for _, sz, _ in tp_legs.values())
        sl_cov = sum(sz for _, sz, _ in sl_legs.values())
        threshold = pos_sz * 0.999
        trailing_sl = safe_float((tracker or {}).get("trailingStopPx"), 0.0)
        sl_drifted = trailing_sl > 0 and any(
            px < trailing_sl * 0.9985 if pos_side == "long" else px > trailing_sl * 1.0015
            for px, _, _ in sl_legs.values()
        )

        # Tighten covered positions only. Closing remains the trader's responsibility.
        if (tracker and sl_cov >= threshold and tp_cov >= threshold and not sl_drifted
                and matches_position(tracker, pos, account, pos_side)):
            tick = instrument_price_tick(inst_id)
            proposed = observe_position(tracker, mark=pos["markPx"], tick=tick, now_s=int(now_ts), amend_only=True)
            trackers_dirty = True
            if proposed and proposed.crossed:
                warnings.append(f"profit_guard_crossed:{inst_id}:{pos_side}")
            elif proposed:
                verified = sync_cloud_algo_stop(
                    inst_id, pos_side, proposed.stop, okx_rest=okx_rest_mod, tighten_only=True,
                    orders=pos_algos, verify=True, tracker=tracker)
                record_stop_observation(tracker, proposed.stop, int(now_ts), verified)
                if verified:
                    price = align_protection_price(proposed.stop, tick, is_long=pos_side == "long")
                    tracker.update(trailingStopPx=price, stage_desc=proposed.reason)
                else:
                    errors.append(f"profit_guard_unverified:{inst_id}:{pos_side}")
                # Leg ids can change on amend. Do not renew stale ids this cycle.
                continue

        if sl_cov < threshold or tp_cov < threshold or sl_drifted:
            tp_px, sl_px, tp1_px = _resolve_tp_sl_targets(tracker, pos_algos, pos_side)
            if tracker is None and (tp_px <= 0 or sl_px <= 0):
                plan = _filled_entry_plan(intents, pos, pos_side, account, okx_rest_mod, now_ts)
                tp_px = tp_px or safe_float(plan.get("take_profit"), 0.0)
                sl_px = sl_px or safe_float(plan.get("stop_loss"), 0.0)
            if sl_px > 0 and (sl_cov < threshold or tp_px > 0 or sl_drifted):
                ok, detail = _call_ensure_protection(
                    ensure_fn,
                    inst_id,
                    pos_side,
                    pos_sz,
                    tp_px,
                    sl_px,
                    tp1_px=tp1_px,
                    tracker=tracker,
                    simulated=simulated,
                )
                if ok:
                    repaired.append({
                        "instId": inst_id,
                        "posSide": pos_side,
                        "pos": pos_sz,
                        "sl_cov": sl_cov,
                        "tp_cov": tp_cov,
                        "detail": detail,
                    })
                    trackers_dirty = True
                    # Refresh pos_algos after repair so expiring-leg renewal never renews already-replaced legs.
                    try:
                        try:
                            refreshed_algos = okx_rest_mod.pending_algo_orders(inst_id, ord_type="conditional,oco")
                        except TypeError:
                            refreshed_algos = okx_rest_mod.pending_algo_orders(inst_id)
                        if isinstance(refreshed_algos, list):
                            pos_algos = [
                                r for r in refreshed_algos
                                if isinstance(r, dict) and str(r.get("instId") or "") == inst_id
                            ]
                    except Exception as refresh_exc:
                        _logger.debug("Post-repair algo refresh skipped for %s: %s", inst_id, refresh_exc)
                else:
                    errors.append(f"repair_failed:{inst_id}:{pos_side}:{detail}")
            elif sl_cov < threshold or tp_px > 0:
                warnings.append(f"uncovered_missing_targets:{inst_id}:{pos_side}")

        for row in pos_algos:
            if not isinstance(row, dict):
                continue
            if str(row.get("state") or "live").lower() not in ("live", "effective", "open", "active"):
                continue
            if str(row.get("posSide") or pos_side).lower() not in (pos_side, "net"):
                continue
            algo_id = str(row.get("algoId") or row.get("slAlgoId") or row.get("tpAlgoId") or "").strip()
            if not algo_id or algo_id in renewed_ids:
                continue
            exp_s = _row_expiry_seconds(row)
            if exp_s is None:
                continue
            remaining_s = exp_s - now_ts
            if remaining_s <= float(renew_within_s):
                ok, detail = _renew_expiring_leg(
                    okx_rest_mod, inst_id, pos_side, pos_sz, row, tracker,
                )
                if ok:
                    renewed_ids.add(algo_id)
                    renewed.append({
                        "instId": inst_id,
                        "posSide": pos_side,
                        "algoId": algo_id,
                        "remaining_s": round(remaining_s, 1),
                        "detail": detail,
                    })
                    trackers_dirty = True
                else:
                    if str(detail).startswith("cancel_old_error:"):
                        # 新单已挂出且 _renew_cancel_pending / leg_algo_ids 已在内存更新，必须落盘防下轮重复续期
                        trackers_dirty = True
                    errors.append(f"renew_failed:{inst_id}:{pos_side}:{detail}")

    if trackers_dirty and trackers_readable:
        if save_trackers_fn is not None:
            save_trackers_fn(trackers)
        else:
            _atomic_write_json(tr_path, trackers)
    elif trackers_dirty and not trackers_readable:
        warnings.append("trackers_unreadable_writeback_skipped")

    ws_proximity_hits: List[Dict[str, Any]] = []
    try:
        ws_snap_path = st_path.parent / "market_stream_health.json"
        if ws_snap_path.is_file():
            ws_raw = json.loads(ws_snap_path.read_text(encoding="utf-8"))
            if isinstance(ws_raw, dict) and isinstance(ws_raw.get("latest_prices"), dict):
                ws_proximity_hits = check_ws_protection_proximity(trackers, ws_raw["latest_prices"])
    except Exception as ws_exc:
        _logger.debug("Watchdog WS proximity check skipped: %s", ws_exc)

    report = {
        "ts": int(now_ts),
        "checked_positions": checked,
        "repaired": repaired,
        "renewed": renewed,
        "ws_proximity_hits": ws_proximity_hits,
        "warnings": warnings,
        "errors": errors,
    }
    _atomic_write_json(st_path, report)
    return report


def check_ws_protection_proximity(
    trackers: Dict[str, Any],
    latest_prices: Dict[str, Dict[str, Any]],
    *,
    threshold_pct: float = 0.35,
) -> List[Dict[str, Any]]:
    """只读辅助判断：持仓 WS 实时价是否逼近或穿越 SL/TP，用于提前触发标准 REST 看护巡检。"""
    if not isinstance(trackers, dict) or not isinstance(latest_prices, dict) or not trackers or not latest_prices:
        return []
    thresh = max(0.05, float(threshold_pct))
    hits: List[Dict[str, Any]] = []
    for key, row in trackers.items():
        if not isinstance(row, dict):
            continue
        inst_id = str(row.get("instId") or "").strip()
        pos_side = str(row.get("posSide") or row.get("side") or "").strip().lower()
        if not inst_id and "_" in str(key):
            inst_id, pos_side = str(key).rsplit("_", 1)
            pos_side = pos_side.lower()
        if not inst_id or pos_side not in ("long", "short"):
            continue
        px_info = latest_prices.get(inst_id)
        if not isinstance(px_info, dict):
            continue
        live_px = safe_float(px_info.get("mark") or px_info.get("last"), 0.0)
        if live_px <= 0:
            continue
        sl_px = safe_float(
            row.get("trailingStopPx") or row.get("initialStopPx") or row.get("stopLossPx"),
            0.0,
        )
        tp_px = safe_float(row.get("scale_out_tp") or row.get("tp1Px") or row.get("takeProfitPx"), 0.0)
        if sl_px > 0:
            dist_pct = ((live_px - sl_px) / sl_px * 100.0) if pos_side == "long" else ((sl_px - live_px) / sl_px * 100.0)
            if dist_pct <= thresh:
                hits.append({
                    "instId": inst_id,
                    "posSide": pos_side,
                    "boundary": "sl",
                    "live_px": live_px,
                    "target_px": sl_px,
                    "dist_pct": round(dist_pct, 4),
                })
                continue
        if tp_px > 0:
            dist_pct = ((tp_px - live_px) / tp_px * 100.0) if pos_side == "long" else ((live_px - tp_px) / tp_px * 100.0)
            if dist_pct <= thresh:
                hits.append({
                    "instId": inst_id,
                    "posSide": pos_side,
                    "boundary": "tp",
                    "live_px": live_px,
                    "target_px": tp_px,
                    "dist_pct": round(dist_pct, 4),
                })
    return hits


def _resolve_exec_lock_path() -> Path:
    if TRADER_EXEC_LOCK_FILE != _DEFAULT_TRADER_EXEC_LOCK_FILE:
        return Path(TRADER_EXEC_LOCK_FILE)
    return Path(DATA_DIR) / ".ai_trade_exec.lock"


def main() -> int:
    lock = NonBlockingFileLock(WATCHDOG_LOCK_FILE)
    if not lock.try_acquire():
        return 0
    exec_lock = NonBlockingFileLock(_resolve_exec_lock_path(), mode=0o644)
    acquired = exec_lock.try_acquire()
    for _ in range(2):
        if acquired:
            break
        time.sleep(1.0)
        acquired = exec_lock.try_acquire()
    if not acquired:
        lock.release()
        return 0
    try:
        report = run_protection_watchdog()
        if report["repaired"] or report["renewed"] or report["errors"]:
            from astra_backend.logging_setup import get_stdout_logger

            get_stdout_logger(__name__).info(
                "[ProtectionWatchdog] checked=%s repaired=%s renewed=%s errors=%s",
                report["checked_positions"],
                len(report["repaired"]),
                len(report["renewed"]),
                len(report["errors"]),
            )
        return 0
    finally:
        exec_lock.release()
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
