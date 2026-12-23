"""Shared Signal Bus runtime control overrides, follower heartbeats, and status aggregation.

Keeps ``role`` and ``signal_file`` strictly env-only while allowing operators to
persist safe follower overrides (``paused``, ``fallback_override``) and inspect
sanitized three-venue sync lag, drift-skip counts, and estimated LLM savings.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from astra_backend.editions import active_venue
from astra_backend.file_locks import file_lock
from astra_backend.trading_settings import config_path

_logger = logging.getLogger(__name__)

SHARED_SIGNAL_HEARTBEAT_SCHEMA = "shared_signal_heartbeat_v1"
_VALID_FALLBACKS = frozenset({"skip", "local"})
_SAFE_VENUE_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
_ROOT = Path(__file__).resolve().parents[2]

__all__ = [
    "SHARED_SIGNAL_HEARTBEAT_SCHEMA",
    "shared_signal_control_path",
    "load_shared_signal_control",
    "save_shared_signal_control",
    "effective_shared_signal_config",
    "subscriber_heartbeat_path",
    "write_subscriber_heartbeat",
    "read_subscriber_heartbeats",
    "build_shared_signal_status",
]


def _sf(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _safe_venue_token(venue: Optional[str]) -> str:
    raw = str(venue or active_venue() or "unknown").strip().lower()
    return raw if _SAFE_VENUE_RE.match(raw) else "unknown"


def _atomic_write_json(path: Path, payload: Any, *, mode: int = 0o644) -> None:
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
                _logger.debug("Cleanup temp shared signal hub file failed (%s): %s", tmp_name, exc)


def shared_signal_control_path(root: Optional[Path] = None) -> Path:
    """Path to the local runtime control override file (never stores role or signal_file)."""
    return config_path(root or _ROOT, use_data_dir=(root is None)).with_name("shared_signal_control.json")


def load_shared_signal_control(root: Optional[Path] = None) -> Dict[str, Any]:
    path = shared_signal_control_path(root)
    default: Dict[str, Any] = {
        "paused": False,
        "fallback_override": "",
        "updated_at": "",
        "updated_by": "",
    }
    if not path.is_file():
        return default
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        _logger.debug("Failed to read shared signal control %s: %s", path, exc)
        return default
    if not isinstance(raw, dict):
        return default
    fb = str(raw.get("fallback_override") or "").strip().lower()
    return {
        "paused": bool(raw.get("paused", False)),
        "fallback_override": fb if fb in _VALID_FALLBACKS else "",
        "updated_at": str(raw.get("updated_at") or ""),
        "updated_by": str(raw.get("updated_by") or ""),
    }


def save_shared_signal_control(
    *,
    paused: Optional[bool] = None,
    fallback_override: Optional[str] = None,
    actor: str = "admin",
    root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Persist runtime-safe follower controls (paused / fallback_override) with file locking."""
    path = shared_signal_control_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(path):
        cur = load_shared_signal_control(root)
        if paused is not None:
            cur["paused"] = bool(paused)
        if fallback_override is not None:
            fb = str(fallback_override or "").strip().lower()
            if fb not in ("", "skip", "local"):
                raise ValueError(f"Unsupported fallback_override: {fallback_override}")
            cur["fallback_override"] = fb
        cur["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        cur["updated_by"] = str(actor or "admin")[:64]
        _atomic_write_json(path, cur, mode=0o600)
        return cur


def effective_shared_signal_config(
    cfg: Optional[Dict[str, Any]] = None,
    *,
    root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Merge read-only env config with local runtime follower overrides."""
    from astra_backend.brain.shared_signal import get_shared_signal_config

    base = dict(cfg if isinstance(cfg, dict) else get_shared_signal_config())
    ctrl = load_shared_signal_control(root)
    env_fb = str(base.get("fallback") or "skip").strip().lower()
    override_fb = str(ctrl.get("fallback_override") or "").strip().lower()
    base["env_fallback"] = env_fb if env_fb in _VALID_FALLBACKS else "skip"
    base["fallback_override"] = override_fb if override_fb in _VALID_FALLBACKS else ""
    base["fallback"] = base["fallback_override"] or base["env_fallback"]
    base["paused"] = bool(ctrl.get("paused", False))
    base["control_updated_at"] = str(ctrl.get("updated_at") or "")
    base["control_updated_by"] = str(ctrl.get("updated_by") or "")
    return base


def subscriber_heartbeat_path(signal_file: str | Path, venue: Optional[str] = None) -> Path:
    return Path(signal_file).with_name(f".subscriber.{_safe_venue_token(venue)}.json")


def write_subscriber_heartbeat(
    signal_file: str | Path,
    *,
    venue: Optional[str] = None,
    status: str = "synced",
    slot_15m: Optional[int] = None,
    signal_id: str = "",
    published_at_ms: int = 0,
    lag_seconds: Optional[float] = None,
    adapted_count: int = 0,
    drift_skip_count: int = 0,
    close_sync_count: int = 0,
    fallback_mode: str = "skip",
    paused: bool = False,
    llm_calls: int = 0,
    saved_cost_usd_delta: float = 0.0,
    health: Optional[Dict[str, Any]] = None,
    now_s: Optional[float] = None,
) -> Dict[str, Any]:
    """Atomically write an account-free follower heartbeat beside the shared signal file."""
    from astra_backend.brain.shared_signal import current_slot_15m

    now = float(now_s if now_s is not None else time.time())
    now_ms = int(now * 1000)
    safe_venue = _safe_venue_token(venue)
    hb_path = subscriber_heartbeat_path(signal_file, safe_venue)
    hb_path.parent.mkdir(parents=True, exist_ok=True)
    safe_status = str(status or "synced").strip().lower()[:32]
    safe_saved = max(0.0, _sf(saved_cost_usd_delta, 0.0))
    safe_health = {
        hk: health[hk]
        for hk in ("ws_ok", "watchdog_ok", "ok")
        if isinstance(health, dict) and hk in health and isinstance(health[hk], bool)
    }

    with file_lock(hb_path):
        prev: Dict[str, Any] = {}
        if hb_path.is_file():
            try:
                loaded = json.loads(hb_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    prev = loaded
            except (OSError, ValueError, TypeError) as exc:
                _logger.debug("Previous heartbeat unreadable (%s): %s", hb_path, exc)

        prev_sig = str(prev.get("last_signal_id") or "")
        is_new_signal = bool(signal_id) and signal_id != prev_sig
        saved_total = round(
            max(0.0, _sf(prev.get("estimated_saved_usd_total"), 0.0))
            + (safe_saved if (safe_status == "synced" and is_new_signal) else 0.0),
            6,
        )
        payload = {
            "schema_version": SHARED_SIGNAL_HEARTBEAT_SCHEMA,
            "venue": safe_venue,
            "status": safe_status,
            "paused": bool(paused),
            "fallback_mode": fallback_mode if fallback_mode in _VALID_FALLBACKS else "skip",
            "slot_15m": int(slot_15m if slot_15m is not None else current_slot_15m(now)),
            "last_signal_id": str(signal_id or prev_sig),
            "published_at_ms": int(published_at_ms or _sf(prev.get("published_at_ms"), 0)),
            "consumed_at_ms": now_ms,
            "lag_seconds": round(max(0.0, float(lag_seconds)), 2) if lag_seconds is not None else None,
            "last_adapted_count": max(0, int(adapted_count)),
            "last_drift_skip_count": max(0, int(drift_skip_count)),
            "last_close_sync_count": max(0, int(close_sync_count)),
            "last_llm_calls": max(0, int(llm_calls)),
            "cycles_consumed": int(_sf(prev.get("cycles_consumed"), 0)) + (1 if safe_status == "synced" else 0),
            "drift_skips_total": int(_sf(prev.get("drift_skips_total"), 0)) + max(0, int(drift_skip_count)),
            "fallback_local_total": int(_sf(prev.get("fallback_local_total"), 0)) + (
                1 if safe_status == "timeout_fallback_local" else 0
            ),
            "estimated_saved_usd_total": saved_total,
            "health": safe_health,
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        _atomic_write_json(hb_path, payload, mode=0o644)
        return payload


def read_subscriber_heartbeats(
    signal_file: str | Path,
    *,
    max_age_seconds: int = 600,
    now_s: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Read all sanitized follower heartbeats located beside ``signal_file``."""
    parent = Path(signal_file).parent
    if not parent.is_dir():
        return []
    now = float(now_s if now_s is not None else time.time())
    stale_after = max(60.0, float(max_age_seconds) * 2.0)
    rows: List[Dict[str, Any]] = []
    for hb_file in sorted(parent.glob(".subscriber.*.json")):
        try:
            raw = json.loads(hb_file.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError) as exc:
            _logger.debug("Skipping unreadable subscriber heartbeat %s: %s", hb_file, exc)
            continue
        if not isinstance(raw, dict) or raw.get("schema_version") != SHARED_SIGNAL_HEARTBEAT_SCHEMA:
            continue
        consumed_ms = _sf(raw.get("consumed_at_ms"), 0.0)
        age_s = round(max(0.0, now - consumed_ms / 1000.0), 1) if consumed_ms > 0 else None
        is_paused = bool(raw.get("paused", False))
        rows.append({**raw, "age_seconds": age_s, "stale": (not is_paused) and (age_s is None or age_s > stale_after)})
    return rows


def build_shared_signal_status(
    cfg: Optional[Dict[str, Any]] = None,
    *,
    now_s: Optional[float] = None,
    include_topology: bool = True,
    root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Build a public-minimal or admin-full status summary for the Shared Signal Bus."""
    from astra_backend.brain.shared_signal import is_signal_fresh, read_publisher_inflight, read_shared_signal

    eff = effective_shared_signal_config(cfg, root=root)
    role = str(eff.get("role") or "off")
    signal_file = str(eff.get("signal_file") or "").strip()
    active = role in ("publisher", "subscriber") and bool(signal_file)
    now = float(now_s if now_s is not None else time.time())
    max_age = int(eff.get("max_age_seconds") or 600)

    sig = read_shared_signal(signal_file) if (active and signal_file) else None
    pub_ms = _sf((sig or {}).get("published_at_ms"), 0.0)
    sig_age = round(max(0.0, now - pub_ms / 1000.0), 1) if pub_ms > 0 else None
    sig_fresh = is_signal_fresh(sig, max_age_seconds=max_age, now_s=now) if sig is not None else False

    if not active:
        sync_status = "off"
    elif role == "subscriber" and eff.get("paused"):
        sync_status = "paused"
    elif sig_fresh:
        sync_status = "synced"
    else:
        sync_status = "stale"

    if not include_topology:
        return {"active": active, "role": role, "sync_status": sync_status}

    subscribers = read_subscriber_heartbeats(signal_file, max_age_seconds=max_age, now_s=now) if active else []
    inflight = read_publisher_inflight(signal_file) if active else None
    total_saved = round(sum(max(0.0, _sf(s.get("estimated_saved_usd_total"), 0.0)) for s in subscribers), 4)
    return {
        "active": active,
        "role": role,
        "local_venue": active_venue(),
        "sync_status": sync_status,
        "signal_file_configured": bool(signal_file),
        "max_age_seconds": max_age,
        "wait_seconds": int(eff.get("wait_seconds") or 180),
        "max_price_drift_pct": float(eff.get("max_price_drift_pct") or 0.02),
        "sync_closes": bool(eff.get("sync_closes", True)),
        "env_fallback": eff.get("env_fallback", "skip"),
        "fallback_override": eff.get("fallback_override", ""),
        "effective_fallback": eff.get("fallback", "skip"),
        "paused": bool(eff.get("paused", False)),
        "control_updated_at": eff.get("control_updated_at", ""),
        "control_updated_by": eff.get("control_updated_by", ""),
        "signal_fresh": sig_fresh,
        "signal_age_seconds": sig_age,
        "last_signal_id": str((sig or {}).get("signal_id") or ""),
        "last_published_at": str((sig or {}).get("published_at") or ""),
        "publisher_venue": str((sig or {}).get("publisher_venue") or (active_venue() if role == "publisher" else "")),
        "publisher_cycle_cost_usd": round(max(0.0, _sf((sig or {}).get("cycle_llm_cost_usd"), 0.0)), 6),
        "publisher_health": (sig or {}).get("publisher_health") if isinstance((sig or {}).get("publisher_health"), dict) else {},
        "inflight": bool(inflight),
        "subscribers": subscribers,
        "subscriber_count": len(subscribers),
        "synced_subscriber_count": sum(1 for s in subscribers if not s.get("stale") and not s.get("paused")),
        "stale_subscriber_count": sum(1 for s in subscribers if s.get("stale")),
        "total_estimated_saved_usd": total_saved,
    }
