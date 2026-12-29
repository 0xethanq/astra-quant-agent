"""Cross-venue Shared Signal Bus (Publisher / Subscriber) for AstraQuant.

Allows one primary venue (``ASTRA_SHARED_SIGNAL_ROLE=publisher``) to run LLM
inference and atomically publish an account-free, canonical-base market signal
payload, while follower venues (``ASTRA_SHARED_SIGNAL_ROLE=subscriber``) consume
and adapt that signal with zero LLM calls, local symbol mapping, bounded
cross-venue price re-anchoring, and independent local sizing/risk controls.
"""
from __future__ import annotations

import json
import logging
import math
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from astra_backend.brain.portfolio_v2 import derive_compliant_leverage_and_margin
from astra_backend.brain.shared_signal_hub import (
    SHARED_SIGNAL_HEARTBEAT_SCHEMA,
    build_shared_signal_status,
    effective_shared_signal_config,
    load_shared_signal_control,
    read_subscriber_heartbeats,
    save_shared_signal_control,
    shared_signal_control_path,
    subscriber_heartbeat_path,
    write_subscriber_heartbeat,
)
from astra_backend.config import env_bool, env_float, env_int, env_str
from astra_backend.editions import active_venue, canonical_usdt_base

_logger = logging.getLogger(__name__)

SHARED_SIGNAL_SCHEMA_VERSION = "shared_signal_v1"
_VALID_ROLES = frozenset({"off", "publisher", "subscriber"})
_SIGNAL_DECISION_FIELDS = (
    "action",
    "confidence",
    "playbook",
    "portfolio_rank",
    "risk_weight_r",
    "execution_style",
    "entry_price",
    "stop_loss_price",
    "take_profit_price",
    "breakout_level",
    "leverage",
    "thesis_card",
    "evidence_refs",
    "summary_reason",
    "model_reason",
    "gate_blocked",
    "gate_reason",
    "decision_source",
    "schema_version",
    "original_action",
    "entry_watch_guard",
    "direction_review_evidence",
)
_THOUGHT_FIELDS = ("market_structure", "factor_evidence", "volume_and_oi")

__all__ = [
    "SHARED_SIGNAL_SCHEMA_VERSION",
    "SHARED_SIGNAL_HEARTBEAT_SCHEMA",
    "get_shared_signal_config",
    "shared_signal_control_path",
    "load_shared_signal_control",
    "save_shared_signal_control",
    "effective_shared_signal_config",
    "is_publisher_active",
    "is_subscriber_active",
    "current_slot_15m",
    "inflight_marker_path",
    "subscriber_heartbeat_path",
    "mark_publisher_inflight",
    "clear_publisher_inflight",
    "read_publisher_inflight",
    "publish_shared_signal",
    "read_shared_signal",
    "write_subscriber_heartbeat",
    "read_subscriber_heartbeats",
    "build_shared_signal_status",
    "is_signal_fresh",
    "wait_and_load_shared_signal",
    "adapt_shared_signal_for_subscriber",
]


def _sf(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def get_shared_signal_config() -> Dict[str, Any]:
    """Read shared-signal bus configuration dynamically from environment."""
    raw_role = env_str("ASTRA_SHARED_SIGNAL_ROLE", "off").strip().lower()
    role = raw_role if raw_role in _VALID_ROLES else "off"
    signal_file = env_str("ASTRA_SHARED_SIGNAL_FILE", "").strip()
    max_age_seconds = max(30, env_int("ASTRA_SHARED_SIGNAL_MAX_AGE_SECONDS", 600))
    wait_seconds = max(0, env_int("ASTRA_SHARED_SIGNAL_WAIT_SECONDS", 180))
    raw_fallback = env_str("ASTRA_SHARED_SIGNAL_FALLBACK", "skip").strip().lower()
    fallback = "local" if raw_fallback == "local" else "skip"
    max_price_drift_pct = max(0.001, env_float("ASTRA_SHARED_SIGNAL_MAX_PRICE_DRIFT_PCT", 0.02))
    sync_closes = env_bool("ASTRA_SHARED_SIGNAL_SYNC_CLOSES", True)
    return {
        "role": role,
        "signal_file": signal_file,
        "max_age_seconds": max_age_seconds,
        "wait_seconds": wait_seconds,
        "fallback": fallback,
        "max_price_drift_pct": max_price_drift_pct,
        "sync_closes": sync_closes,
    }


def is_publisher_active(cfg: Optional[Dict[str, Any]] = None) -> bool:
    c = cfg if isinstance(cfg, dict) else get_shared_signal_config()
    return c.get("role") == "publisher" and bool(str(c.get("signal_file") or "").strip())


def is_subscriber_active(cfg: Optional[Dict[str, Any]] = None) -> bool:
    c = cfg if isinstance(cfg, dict) else get_shared_signal_config()
    return c.get("role") == "subscriber" and bool(str(c.get("signal_file") or "").strip())


def current_slot_15m(now_s: Optional[float] = None) -> int:
    ts = float(now_s if now_s is not None else time.time())
    return int(ts // 900)


def inflight_marker_path(signal_file: str | Path) -> Path:
    return Path(signal_file).with_name(".inflight.json")


def _atomic_write_shared_json(path: Path, payload: Any, *, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="." + path.name + "-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError as exc:
                _logger.debug("Cleanup temp shared signal file failed (%s): %s", tmp_name, exc)


def mark_publisher_inflight(
    signal_file: str | Path,
    *,
    slot_15m: Optional[int] = None,
    publisher_venue: Optional[str] = None,
    now_s: Optional[float] = None,
) -> Path:
    """Atomically write an inflight marker so subscribers wait for the active cycle."""
    now = float(now_s if now_s is not None else time.time())
    marker = inflight_marker_path(signal_file)
    payload = {
        "schema_version": SHARED_SIGNAL_SCHEMA_VERSION,
        "publisher_venue": str(publisher_venue or active_venue()),
        "slot_15m": int(slot_15m if slot_15m is not None else current_slot_15m(now)),
        "started_at_ms": int(now * 1000),
        "pid": os.getpid(),
    }
    _atomic_write_shared_json(marker, payload, mode=0o644)
    return marker


def clear_publisher_inflight(signal_file: str | Path) -> None:
    """Remove the inflight marker after publisher inference finishes or fails."""
    marker = inflight_marker_path(signal_file)
    try:
        marker.unlink()
    except FileNotFoundError:
        _logger.debug("Shared signal inflight marker already absent: %s", marker)
    except OSError as exc:
        _logger.warning("Failed to remove shared signal inflight marker %s: %s", marker, exc)


def read_publisher_inflight(signal_file: str | Path) -> Optional[Dict[str, Any]]:
    marker = inflight_marker_path(signal_file)
    if not marker.exists():
        return None
    try:
        raw = json.loads(marker.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    except (OSError, ValueError, TypeError) as exc:
        _logger.debug("Failed to read shared signal inflight marker %s: %s", marker, exc)
        return None


def _sanitize_decision_entry(
    inst_id: str,
    row: Dict[str, Any],
    pkg: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    dec = row.get("decision") if isinstance(row.get("decision"), dict) else {}
    mkt = row.get("market_context") if isinstance(row.get("market_context"), dict) else {}
    thought = row.get("thought_process") if isinstance(row.get("thought_process"), dict) else {}

    out: Dict[str, Any] = {}
    for key in _SIGNAL_DECISION_FIELDS:
        if key in dec and dec[key] is not None:
            out[key] = dec[key]
    out.setdefault("action", "WAIT")
    out["action"] = str(out.get("action") or "WAIT").upper()
    out["confidence"] = max(0.0, min(100.0, _sf(out.get("confidence"))))
    out["thought_process"] = {
        k: str(thought.get(k) or "")[:300]
        for k in _THOUGHT_FIELDS
        if thought.get(k) is not None
    }
    ref_px = (
        _sf(mkt.get("price"))
        or _sf((pkg or {}).get("price"))
        or _sf(dec.get("entry_price"))
    )
    out["publisher_ref_price"] = ref_px
    out["publisher_inst_id"] = str(inst_id)
    return out


def _resolve_position_side(
    inst_id: str,
    item: Dict[str, Any],
    active_position_sides: Optional[Dict[str, str]],
) -> str:
    raw = str(item.get("posSide") or item.get("side") or "").strip().lower()
    if raw in ("long", "short"):
        return raw
    sides = active_position_sides if isinstance(active_position_sides, dict) else {}
    direct = str(sides.get(inst_id) or "").strip().lower()
    if direct in ("long", "short"):
        return direct
    target_base = canonical_usdt_base(inst_id)
    if target_base:
        for k, v in sides.items():
            if canonical_usdt_base(k) == target_base:
                sv = str(v or "").strip().lower()
                if sv in ("long", "short"):
                    return sv
    return ""


def publish_shared_signal(
    signal_file: str | Path,
    *,
    standard_cache: Dict[str, Any],
    packages: Sequence[Dict[str, Any]],
    pos_mgmt_list: Optional[Sequence[Dict[str, Any]]] = None,
    active_position_sides: Optional[Dict[str, str]] = None,
    macro_summary: str = "",
    policy_version: str = "",
    policy_hash: str = "",
    time_str: str = "",
    publisher_venue: Optional[str] = None,
    cycle_id: Optional[str] = None,
    cycle_llm_cost_usd: float = 0.0,
    publisher_health: Optional[Dict[str, Any]] = None,
    now_s: Optional[float] = None,
    experiment_arm: Optional[str] = None,
) -> Dict[str, Any]:
    """Extract account-free canonical signals from publisher cache and atomically write to bus."""
    from astra_backend.direction_review.guard import direction_experiment_arm

    eff_arm = str(experiment_arm if experiment_arm is not None else direction_experiment_arm()).strip()
    target_path = Path(signal_file)
    if eff_arm:
        lower_name = target_path.name.lower()
        if "experiment" not in lower_name and eff_arm.lower() not in lower_name:
            raise ValueError(
                f"Refusing to publish experimental signal (arm={eff_arm!r}) to non-experimental shared bus: {target_path}"
            )
    now = float(now_s if now_s is not None else time.time())
    now_ms = int(now * 1000)
    slot = current_slot_15m(now)
    venue = str(publisher_venue or active_venue())

    pkg_by_inst = {
        str(p.get("instId") or ""): p
        for p in (packages or ())
        if isinstance(p, dict) and p.get("instId")
    }

    decisions_by_base: Dict[str, Dict[str, Any]] = {}
    for inst_id, row in (standard_cache or {}).items():
        if not isinstance(row, dict):
            continue
        base = canonical_usdt_base(inst_id)
        if not base or base in decisions_by_base:
            continue
        decisions_by_base[base] = _sanitize_decision_entry(
            str(inst_id), row, pkg_by_inst.get(str(inst_id)),
        )

    close_signals_by_base: Dict[str, Dict[str, Any]] = {}
    for item in (pos_mgmt_list or ()):
        if not isinstance(item, dict):
            continue
        if str(item.get("action") or "").upper() != "CLOSE_MARKET":
            continue
        if not bool(item.get("invalidation_triggered")):
            continue
        inst_id = str(item.get("instId") or "")
        base = canonical_usdt_base(inst_id)
        if not base:
            continue
        pos_side = _resolve_position_side(inst_id, item, active_position_sides)
        close_signals_by_base[base] = {
            "action": "CLOSE_MARKET",
            "invalidation_triggered": True,
            "pos_side": pos_side,
            "confidence": max(0.0, min(100.0, _sf(item.get("confidence")))),
            "reason": str(item.get("reason") or "主站逻辑失效平仓")[:120],
        }

    signal_id = f"{venue}-{slot}-{now_ms}"
    if cycle_id:
        signal_id = f"{venue}-{slot}-{str(cycle_id)[:24]}"

    safe_cost = max(0.0, _sf(cycle_llm_cost_usd, 0.0))
    safe_health: Dict[str, Any] = {}
    if isinstance(publisher_health, dict):
        for hk in ("ws_ok", "watchdog_ok", "ok"):
            if hk in publisher_health and isinstance(publisher_health[hk], bool):
                safe_health[hk] = publisher_health[hk]

    payload = {
        "schema_version": SHARED_SIGNAL_SCHEMA_VERSION,
        "signal_id": signal_id,
        "publisher_venue": venue,
        "slot_15m": slot,
        "published_at_ms": now_ms,
        "published_at": str(time_str or ""),
        "policy_version": str(policy_version or ""),
        "policy_hash": str(policy_hash or ""),
        "macro_assessment": str(macro_summary or "宏观中性震荡")[:160],
        "cycle_llm_cost_usd": round(safe_cost, 6),
        "publisher_health": safe_health,
        "decisions_by_base": decisions_by_base,
        "close_signals_by_base": close_signals_by_base,
        **({"experiment_arm": eff_arm} if eff_arm else {}),
    }
    _atomic_write_shared_json(target_path, payload, mode=0o644)
    return payload


def read_shared_signal(signal_file: str | Path) -> Optional[Dict[str, Any]]:
    path = Path(signal_file)
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        _logger.debug("Failed to read shared signal file %s: %s", path, exc)
        return None
    if not isinstance(raw, dict):
        return None
    if raw.get("schema_version") != SHARED_SIGNAL_SCHEMA_VERSION:
        return None
    if not isinstance(raw.get("decisions_by_base"), dict):
        return None
    return raw


def is_signal_fresh(
    payload: Optional[Dict[str, Any]],
    *,
    max_age_seconds: int = 600,
    now_s: Optional[float] = None,
) -> bool:
    if not isinstance(payload, dict):
        return False
    pub_ms = int(_sf(payload.get("published_at_ms")))
    if pub_ms <= 0:
        return False
    now = float(now_s if now_s is not None else time.time())
    age = now - (pub_ms / 1000.0)
    return -30.0 <= age <= float(max_age_seconds)


def wait_and_load_shared_signal(
    signal_file: str | Path,
    *,
    current_slot: Optional[int] = None,
    expected_signal_id: str = "",
    wait_seconds: int = 180,
    max_age_seconds: int = 600,
    poll_interval: float = 3.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    time_fn: Callable[[], float] = time.time,
) -> Optional[Dict[str, Any]]:
    """Bounded poll for the current slot's published signal without busy-spinning."""
    start_now = float(time_fn())
    target_slot = int(current_slot if current_slot is not None else current_slot_15m(start_now))
    deadline = start_now + max(0.0, float(wait_seconds))
    step = max(0.05, float(poll_interval))
    exp_id = str(expected_signal_id or "").strip()

    while True:
        now = float(time_fn())
        sig = read_shared_signal(signal_file)
        if sig is not None and is_signal_fresh(sig, max_age_seconds=max_age_seconds, now_s=now):
            sig_slot = int(_sf(sig.get("slot_15m")))
            sig_id = str(sig.get("signal_id") or "")
            if (exp_id and sig_id == exp_id) or sig_slot >= target_slot:
                return sig

        remaining = deadline - now
        if remaining <= 0.0:
            if sig is not None and is_signal_fresh(sig, max_age_seconds=max_age_seconds, now_s=now):
                return sig
            return None
        sleep_fn(min(step, remaining))


def adapt_shared_signal_for_subscriber(
    signal_payload: Dict[str, Any],
    *,
    packages: Sequence[Dict[str, Any]],
    active_inst_ids: set,
    active_position_sides: Dict[str, str],
    usdt_available: Optional[float],
    min_leverage: int = 2,
    max_leverage: int = 5,
    max_price_drift_pct: float = 0.02,
    sync_closes: bool = True,
    risk_per_trade_ratio: float = 0.02,
    max_margin_equity_ratio: float = 0.20,
    local_direction_recheck: Optional[bool] = None,
    now_ms: Optional[int] = None,
    venue: str = "",
    account_key: str = "",
    environment: str = "",
    strategy_version_id: str = "",
    data_dir: Optional[str] = None,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], str]:
    """Map canonical publisher decisions to local venue symbols, prices, and independent sizing."""
    from astra_backend.direction_review.evidence import CORE, SIDES, build_direction_evidence_token
    from astra_backend.direction_review.guard import (
        annotate_and_apply_direction_guard,
        build_pool_from_packages,
        direction_experiment_arm,
        direction_pause_enabled,
        pullback_breadth_no_ioc_enabled,
    )

    decisions_by_base = (
        signal_payload.get("decisions_by_base")
        if isinstance(signal_payload.get("decisions_by_base"), dict)
        else {}
    )
    close_signals_by_base = (
        signal_payload.get("close_signals_by_base")
        if isinstance(signal_payload.get("close_signals_by_base"), dict)
        else {}
    )
    publisher_venue = str(signal_payload.get("publisher_venue") or "publisher")
    signal_id = str(signal_payload.get("signal_id") or "")
    macro_summary = str(signal_payload.get("macro_assessment") or "宏观中性震荡")[:120]
    pub_arm = str(signal_payload.get("experiment_arm") or "").strip()
    local_arm = direction_experiment_arm()
    arm_mismatch = pub_arm != local_arm
    do_local_dir = (
        bool(local_direction_recheck)
        if local_direction_recheck is not None
        else (direction_pause_enabled() or pullback_breadth_no_ioc_enabled() or bool(pub_arm) or bool(local_arm))
    )
    local_pool = build_pool_from_packages(packages) if do_local_dir else {}
    recheck_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    persist_dir_pause = bool(do_local_dir and direction_pause_enabled() and (venue or data_dir is not None))

    decisions_dict: Dict[str, Any] = {}
    for pkg in (packages or ()):
        if not isinstance(pkg, dict):
            continue
        inst_id = str(pkg.get("instId") or "").strip()
        if not inst_id:
            continue
        base = canonical_usdt_base(inst_id)
        src = decisions_by_base.get(base) if base else None
        if not isinstance(src, dict):
            continue

        adapted: Dict[str, Any] = {}
        for key in _SIGNAL_DECISION_FIELDS:
            if key in src and src[key] is not None:
                adapted[key] = src[key]

        thought = src.get("thought_process") if isinstance(src.get("thought_process"), dict) else {}
        for tkey in _THOUGHT_FIELDS:
            if thought.get(tkey):
                adapted[tkey] = thought[tkey]

        # Never inherit publisher account margin; subscriber always sizes from its own equity.
        adapted["margin_usdt"] = 0.0
        adapted["shared_signal_source"] = {
            "publisher_venue": publisher_venue,
            "signal_id": signal_id,
        }

        action = str(adapted.get("action") or "WAIT").upper()
        adapted["action"] = action

        if do_local_dir:
            # Subscriber never inherits publisher watch confirmation prices or direction evidence blindly.
            adapted.pop("entry_watch_guard", None)
            adapted.pop("direction_review_evidence", None)

        if action in ("BUY_LONG", "SELL_SHORT") and arm_mismatch:
            adapted["action"] = "WAIT"
            adapted["original_action"] = action
            adapted["gate_blocked"] = True
            adapted["gate_reason"] = "shared_signal_experiment_arm_mismatch"
            adapted["summary_reason"] = "共享信号实验通道不匹配，安全降级 WAIT"
            adapted["entry_price"] = 0.0
            adapted["stop_loss_price"] = 0.0
            adapted["take_profit_price"] = 0.0
            adapted.pop("breakout_level", None)
            action = "WAIT"

        if do_local_dir and action in ("BUY_LONG", "SELL_SHORT") and base in CORE:
            pub_gate = str(src.get("gate_reason") or "")
            local_side = SIDES.get(action, "")
            as_of_local = int(_sf(pkg.get("as_of_ms"), float(recheck_ms)))
            eff_strategy_id = str(strategy_version_id or signal_payload.get("policy_version") or "")
            local_token = build_direction_evidence_token(
                local_pool, base, local_side,
                as_of_ms=as_of_local, completed_ms=recheck_ms,
                strategy_version_id=eff_strategy_id,
            )
            adapted["direction_review_evidence"] = local_token
            block_why = ""
            if pub_gate.startswith("direction_pause:"):
                block_why = f"subscriber_publisher_paused:{pub_gate}"
            elif not persist_dir_pause and (direction_pause_enabled() or bool(pub_arm) or bool(local_arm)):
                if local_token.get("issue"):
                    block_why = f"subscriber_local_direction_issue:{local_token['issue']}"
                elif local_token.get("group") == "both":
                    block_why = "subscriber_local_direction_both_conflict"
            if block_why:
                adapted["action"] = "WAIT"
                adapted["original_action"] = action
                adapted["gate_blocked"] = True
                adapted["gate_reason"] = block_why
                adapted["summary_reason"] = f"从站本地方向复核阻断({block_why})"
                adapted["entry_price"] = 0.0
                adapted["stop_loss_price"] = 0.0
                adapted["take_profit_price"] = 0.0
                adapted.pop("breakout_level", None)
                action = "WAIT"

        if action in ("BUY_LONG", "SELL_SHORT"):
            local_px = _sf(pkg.get("price"))
            pub_px = _sf(src.get("publisher_ref_price"))
            raw_prec = pkg.get("precision")
            precision = max(0, min(8, int(_sf(raw_prec, 4.0))))

            if local_px > 0 and pub_px > 0:
                drift = abs(local_px - pub_px) / pub_px
                if drift > float(max_price_drift_pct):
                    reason = (
                        f"跨所价差超限({drift * 100:.2f}% > {float(max_price_drift_pct) * 100:.2f}%)，"
                        "安全降级为 WAIT"
                    )
                    adapted["action"] = "WAIT"
                    adapted["gate_blocked"] = True
                    adapted["gate_reason"] = reason
                    adapted["summary_reason"] = reason
                    adapted["entry_price"] = 0.0
                    adapted["stop_loss_price"] = 0.0
                    adapted["take_profit_price"] = 0.0
                    adapted.pop("breakout_level", None)
                else:
                    scale = local_px / pub_px
                    for pkey in ("entry_price", "stop_loss_price", "take_profit_price", "breakout_level"):
                        val = _sf(adapted.get(pkey))
                        if val > 0:
                            adapted[pkey] = round(val * scale, precision)

            if adapted["action"] in ("BUY_LONG", "SELL_SHORT"):
                ep = _sf(adapted.get("entry_price"))
                sl = _sf(adapted.get("stop_loss_price"))
                avail = _sf(usdt_available)
                if ep > 0 and sl > 0 and avail > 0:
                    lev, margin = derive_compliant_leverage_and_margin(
                        entry_px=ep,
                        sl_px=sl,
                        usdt_available=avail,
                        risk_weight_r=_sf(adapted.get("risk_weight_r"), 0.75),
                        risk_per_trade_ratio=risk_per_trade_ratio,
                        min_leverage=min_leverage,
                        max_leverage=max_leverage,
                        max_margin_equity_ratio=max_margin_equity_ratio,
                    )
                    adapted["leverage"] = lev
                    adapted["margin_usdt"] = margin

        decisions_dict[inst_id] = adapted

    if persist_dir_pause:
        eff_strategy_id = str(strategy_version_id or signal_payload.get("policy_version") or "")
        as_of_vals = [
            int(_sf(p.get("as_of_ms"), 0.0))
            for p in (packages or ())
            if isinstance(p, dict) and _sf(p.get("as_of_ms"), 0.0) > 0
        ]
        guard_as_of_ms = min(as_of_vals) if as_of_vals else recheck_ms
        annotate_and_apply_direction_guard(
            plan={"decisions": decisions_dict},
            packages=packages or (),
            venue=venue,
            account_key=account_key,
            environment=environment,
            strategy_version_id=eff_strategy_id,
            as_of_ms=guard_as_of_ms,
            completed_ms=recheck_ms,
            data_dir=data_dir,
        )
        for dec in decisions_dict.values():
            if isinstance(dec, dict) and str(dec.get("gate_reason") or "").startswith("direction_pause:"):
                dec["entry_price"] = 0.0
                dec["stop_loss_price"] = 0.0
                dec["take_profit_price"] = 0.0
                dec.pop("breakout_level", None)

    pos_mgmt_list: List[Dict[str, Any]] = []
    for inst_id in sorted(active_inst_ids or set()):
        base = canonical_usdt_base(inst_id)
        local_side = str((active_position_sides or {}).get(inst_id) or "").strip().lower()
        close_sig = close_signals_by_base.get(base) if (sync_closes and base) else None
        if (
            isinstance(close_sig, dict)
            and str(close_sig.get("action") or "").upper() == "CLOSE_MARKET"
            and bool(close_sig.get("invalidation_triggered"))
        ):
            sig_side = str(close_sig.get("pos_side") or "").strip().lower()
            if sig_side in ("long", "short") and local_side == sig_side:
                pos_mgmt_list.append({
                    "instId": inst_id,
                    "action": "CLOSE_MARKET",
                    "suggested_sl_price": 0.0,
                    "suggested_tp1_price": 0.0,
                    "suggested_tp2_price": 0.0,
                    "confidence": max(0.0, min(100.0, _sf(close_sig.get("confidence"), 75.0))),
                    "invalidation_triggered": True,
                    "reason": f"[共享信号:{publisher_venue}] {str(close_sig.get('reason') or '主站逻辑失效平仓')[:96]}",
                })
                continue
        pos_mgmt_list.append({
            "instId": inst_id,
            "action": "HOLD",
            "suggested_sl_price": 0.0,
            "suggested_tp1_price": 0.0,
            "suggested_tp2_price": 0.0,
            "confidence": 0.0,
            "reason": "共享信号从站：保持本所机械风控独立管仓",
        })

    return decisions_dict, pos_mgmt_list, macro_summary
