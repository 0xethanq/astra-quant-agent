"""60-second zero-LLM-cost event sentinel daemon (Phase 2B).

Scans the deterministic factor snapshot, active position trackers, and fresh
post-close ``reversal_watch.json`` entries via ``scan_factor_triggers``. It also
reads fresh news evidence revisions when news wakeups are enabled. When a
wake trigger fires inside an active ``full`` session (and outside trading pause,
cooldown, hourly rate cap, and trader lock), spawns ``ai_factor_trader.py`` with
``ASTRA_SESSION_FORCE=1`` and ``ASTRA_EVENT_WAKEUP_REASON``.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
import logging
_logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from astra_backend.config import env_bool, env_int, env_snapshot, env_str, resolve_data_dir, resolve_db_path
from astra_backend.editions import active_venue
from astra_backend.file_locks import NonBlockingFileLock
from scripts.news.events import NewsEventStore, WAKE_MS, assets_for_instruments, qualifying_wakeups
from scripts.trader.trigger_scanner import scan_factor_triggers

DATA_DIR = resolve_data_dir(ROOT)
SENTINEL_LOCK_FILE = DATA_DIR / ".event_sentinel.lock"
TRADER_LOCK_FILE = DATA_DIR / ".ai_factor_trader.lock"
SENTINEL_STATE_FILE = DATA_DIR / "event_sentinel_state.json"
SNAPSHOT_FILE = DATA_DIR / "factor_library_snapshot.json"
POSITION_TRACKER_FILE = DATA_DIR / "position_trackers.json"
REVERSAL_WATCH_FILE = DATA_DIR / "reversal_watch.json"
TRADER_SCRIPT = ROOT / "scripts" / "ai_factor_trader.py"
TRADER_LOG = ROOT / "logs" / "astra_trader.log"

__all__ = [
    "SENTINEL_LOCK_FILE",
    "TRADER_LOCK_FILE",
    "SENTINEL_STATE_FILE",
    "SNAPSHOT_FILE",
    "POSITION_TRACKER_FILE",
    "REVERSAL_WATCH_FILE",
    "run_event_sentinel",
    "main",
]


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + "-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
        raise


def _load_json_any(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _filter_unconsumed_watches(raw_watch: Any) -> Any:
    if isinstance(raw_watch, dict):
        return {
            k: v
            for k, v in raw_watch.items()
            if isinstance(v, dict) and not v.get("reeval_done")
        }
    if isinstance(raw_watch, list):
        return [
            w for w in raw_watch if isinstance(w, dict) and not w.get("reeval_done")
        ]
    return []


def _synthesize_positions_and_trackers(
    trackers: Dict[str, Any],
) -> tuple[List[Dict[str, Any]], Dict[str, Any]]:
    positions: List[Dict[str, Any]] = []
    normalized_trackers: Dict[str, Any] = dict(trackers)
    for key, row in trackers.items():
        if not isinstance(row, dict):
            continue
        inst_id = str(row.get("instId") or "").strip()
        side = str(row.get("posSide") or row.get("side") or "").strip().lower()
        if not inst_id:
            if key.endswith("_long") or key.endswith(":long"):
                inst_id = key[:-5]
                side = side or "long"
            elif key.endswith("_short") or key.endswith(":short"):
                inst_id = key[:-6]
                side = side or "short"
            else:
                inst_id = key
        if side not in ("long", "short"):
            side = "long"
        positions.append({"instId": inst_id, "posSide": side, "side": side})
        alias_key = f"{inst_id}_{side}"
        if alias_key not in normalized_trackers:
            normalized_trackers[alias_key] = row
    return positions, normalized_trackers


def _signal_already_consumed_in_cache(cache_path: Path, signal_id: str) -> bool:
    if not signal_id or not cache_path.exists():
        return False
    raw = _load_json_any(cache_path, {})
    if not isinstance(raw, dict):
        return False
    for row in raw.values():
        if not isinstance(row, dict):
            continue
        dec = row.get("decision") if isinstance(row.get("decision"), dict) else {}
        meta = dec.get("shared_signal") if isinstance(dec.get("shared_signal"), dict) else {}
        if str(meta.get("signal_id") or "") == signal_id:
            return True
    return False


def _run_subscriber_event_sentinel(
    *,
    shared_cfg: Dict[str, Any],
    prev_state: Dict[str, Any],
    st_p: Path,
    tlock_p: Path,
    now_ts: float,
    max_per_hour: int,
    spawn_trader_fn: Optional[Callable[[str, Dict[str, str]], Any]],
    state_path: Optional[str | Path],
) -> Dict[str, Any]:
    """In subscriber mode, watch publisher's shared signal_id instead of local factor noise."""
    from astra_backend.brain.shared_signal import is_signal_fresh, read_shared_signal

    wakeup_history = [
        float(t)
        for t in (prev_state.get("wakeup_history") or [])
        if (now_ts - float(t)) < 3600.0 and float(t) <= now_ts
    ]
    last_wakeup_ts = prev_state.get("last_wakeup_ts")
    last_shared_signal_id = str(prev_state.get("last_shared_signal_id") or "")

    def _save_sub_state(extra: Dict[str, Any]) -> None:
        payload = {
            "last_regimes": dict(prev_state.get("last_regimes") or {}),
            "last_macro_4h": dict(prev_state.get("last_macro_4h") or {}),
            "last_structure_1h": dict(prev_state.get("last_structure_1h") or {}),
            "last_fired": dict(prev_state.get("last_fired") or {}),
            "wakeup_history": wakeup_history,
            "last_wakeup_ts": last_wakeup_ts,
            "last_scan_ts": now_ts,
            "last_shared_signal_id": last_shared_signal_id,
            **extra,
        }
        _atomic_write_json(st_p, payload)

    sig = read_shared_signal(shared_cfg["signal_file"])
    if sig is None or not is_signal_fresh(
        sig, max_age_seconds=int(shared_cfg.get("max_age_seconds", 600)), now_s=now_ts,
    ):
        _save_sub_state({"last_result": "shared_signal_idle"})
        return {"woken": False, "skipped_reason": "shared_signal_idle", "triggers": []}

    sig_id = str(sig.get("signal_id") or "").strip()
    if not sig_id or sig_id == last_shared_signal_id:
        _save_sub_state({"last_result": "shared_signal_already_seen"})
        return {"woken": False, "skipped_reason": "shared_signal_already_seen", "triggers": []}

    if _signal_already_consumed_in_cache(st_p.parent / "ai_brain_decisions.json", sig_id):
        last_shared_signal_id = sig_id
        _save_sub_state({"last_result": "shared_signal_already_consumed"})
        return {"woken": False, "skipped_reason": "shared_signal_already_consumed", "triggers": []}

    triggers = [{"instId": "SHARED_BUS", "type": "shared_signal", "severity": "high", "signal_id": sig_id}]
    if len(wakeup_history) >= max_per_hour:
        _save_sub_state({"last_result": "hourly_cap_reached"})
        return {"woken": False, "skipped_reason": "hourly_cap_reached", "triggers": triggers}

    trader_lock = NonBlockingFileLock(tlock_p)
    if not trader_lock.try_acquire():
        _save_sub_state({"last_result": "trader_busy"})
        return {"woken": False, "skipped_reason": "trader_busy", "triggers": triggers}
    trader_lock.release()

    reason = f"shared_signal:{sig_id}"
    child_env = {
        **env_snapshot(),
        "ASTRA_SESSION_FORCE": "1",
        "ASTRA_EVENT_WAKEUP_REASON": reason,
    }
    if spawn_trader_fn is not None:
        spawn_trader_fn(reason, child_env)
    else:
        from astra_gateway.store import GatewayStore

        gw_db = (
            (st_p.parent / "astra_gateway.db")
            if state_path is not None
            else resolve_db_path("ASTRA_GATEWAY_DB", "astra_gateway.db", root=ROOT)
        )
        wakeup_payload = {"reason": reason, "news_revisions": "", "requested_at": now_ts}
        GatewayStore(gw_db).set_state("wakeup.trader.pending", json.dumps(wakeup_payload, ensure_ascii=False))

    wakeup_history.append(now_ts)
    last_wakeup_ts = now_ts
    last_shared_signal_id = sig_id
    _save_sub_state({"last_result": "woken", "last_reason": reason})
    return {"woken": True, "reason": reason, "triggers": triggers, "skipped_reason": None}


def run_event_sentinel(
    *,
    snapshot_path: Optional[str | Path] = None,
    trackers_path: Optional[str | Path] = None,
    state_path: Optional[str | Path] = None,
    watch_path: Optional[str | Path] = None,
    trader_lock_path: Optional[str | Path] = None,
    spawn_trader_fn: Optional[Callable[[str, Dict[str, str]], Any]] = None,
    now_s: Optional[float] = None,
    session_state_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    strategy: Optional[Dict[str, Any]] = None,
    positions_fn: Optional[Callable[[], List[Dict[str, Any]]]] = None,
    news_store: Optional[NewsEventStore] = None,
    news_account: str = "",
    stream_health_path: Optional[str | Path] = None,
    shared_signal_path: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """Scan deterministic triggers and wake ``ai_factor_trader`` only when permitted."""
    from astra_backend import trading_settings

    key = "ASTRA_TRADING_PAUSED"
    try:
        overrides = trading_settings.read(trading_settings.config_path(ROOT))
    except (OSError, ValueError):
        return {"woken": False, "skipped_reason": "trading_settings_unavailable", "triggers": []}
    paused = overrides.get(key, env_str(key)) or ""
    if paused.strip().lower() in ("1", "true", "yes", "on"):
        return {"woken": False, "skipped_reason": "trading_paused", "triggers": []}

    if session_state_fn is not None:
        sess = session_state_fn() or {}
    else:
        from astra_backend.trading_session_store import load_trading_session
        from scripts.trader.session import resolve_session

        sess = resolve_session(load_trading_session(), force=False)
    if str(sess.get("mode") or "") != "full":
        return {
            "woken": False,
            "skipped_reason": f"session_{sess.get('mode') or 'inactive'}",
            "triggers": [],
        }

    strat = strategy
    if strat is None:
        try:
            from astra_backend.strategy_workbench import account_key, online_strategy
            news_account = news_account or account_key()
            strat = online_strategy(news_account)
        except (OSError, ValueError, KeyError, TypeError):
            return {"woken": False, "skipped_reason": "invalid_online_strategy", "triggers": []}
    wp = (
        strat.get("wakeup_policy")
        if isinstance(strat, dict) and isinstance(strat.get("wakeup_policy"), dict)
        else {}
    )
    if wp.get("enabled") is False:
        return {"woken": False, "skipped_reason": "wakeup_disabled", "triggers": []}

    raw_cd = wp.get("cooldown_seconds")
    if raw_cd is None:
        raw_cd = wp.get("cooldown_s")
    cooldown_s = float(raw_cd) if raw_cd is not None else 1200.0

    raw_cap = wp.get("max_per_hour")
    if raw_cap is not None:
        max_per_hour = int(raw_cap)
    else:
        max_per_hour = env_int("ASTRA_EVENT_SENTINEL_MAX_PER_HOUR", 2) or 2

    now_ts = float(now_s if now_s is not None else time.time())
    snap_p = Path(snapshot_path) if snapshot_path else SNAPSHOT_FILE
    trk_p = Path(trackers_path) if trackers_path else POSITION_TRACKER_FILE
    st_p = Path(state_path) if state_path else SENTINEL_STATE_FILE
    w_p = Path(watch_path) if watch_path else REVERSAL_WATCH_FILE
    tlock_p = Path(trader_lock_path) if trader_lock_path else TRADER_LOCK_FILE

    prev_state_raw = _load_json_any(st_p, {})
    prev_state = prev_state_raw if isinstance(prev_state_raw, dict) else {}

    from astra_backend.brain.shared_signal import get_shared_signal_config, is_subscriber_active

    shared_cfg = get_shared_signal_config()
    if shared_signal_path is not None:
        shared_cfg = {**shared_cfg, "role": "subscriber", "signal_file": str(shared_signal_path)}
    if is_subscriber_active(shared_cfg):
        return _run_subscriber_event_sentinel(
            shared_cfg=shared_cfg,
            prev_state=prev_state,
            st_p=st_p,
            tlock_p=tlock_p,
            now_ts=now_ts,
            max_per_hour=max(int(max_per_hour), 4),
            spawn_trader_fn=spawn_trader_fn,
            state_path=state_path,
        )

    snapshot = _load_json_any(snap_p, None)
    trackers_raw = _load_json_any(trk_p, {})
    trackers = trackers_raw if isinstance(trackers_raw, dict) else {}
    raw_watch = _load_json_any(w_p, [])

    synthesized_positions, scan_trackers = _synthesize_positions_and_trackers(trackers)
    active_positions = positions_fn() if positions_fn is not None else synthesized_positions

    scan_prev_state = dict(prev_state)
    scan_prev_state["reversal_watch"] = _filter_unconsumed_watches(raw_watch)

    ws_prices: Dict[str, Dict[str, Any]] = {}
    ws_alerts: List[Dict[str, Any]] = []
    try:
        from scripts.market_stream import read_fresh_stream_alerts, read_fresh_stream_prices
        ws_p = str(stream_health_path) if stream_health_path is not None else str(snap_p.parent / "market_stream_health.json")
        now_ms = int(now_ts * 1000)
        ws_prices = read_fresh_stream_prices(max_age_s=30.0, path=ws_p, now_ms=now_ms)
        ws_alerts = read_fresh_stream_alerts(max_age_s=180.0, path=ws_p, now_ms=now_ms)
    except Exception:
        ws_prices = {}
        ws_alerts = []

    scan_res = scan_factor_triggers(
        snapshot if isinstance(snapshot, dict) else None,
        active_positions=active_positions,
        trackers=scan_trackers,
        prev_state=scan_prev_state,
        now_ts=now_ts,
        cooldown_s=cooldown_s,
        ws_prices=ws_prices,
        ws_alerts=ws_alerts,
    )

    wakeup_history = [
        float(t)
        for t in (prev_state.get("wakeup_history") or [])
        if (now_ts - float(t)) < 3600.0 and float(t) <= now_ts
    ]
    last_wakeup_ts = prev_state.get("last_wakeup_ts")

    def _save_state(extra: Dict[str, Any], *, commit_scan_state: bool = True) -> None:
        base_scan = dict(scan_res.get("state") or {}) if commit_scan_state else {
            "last_regimes": dict(prev_state.get("last_regimes") or {}),
            "last_macro_4h": dict(prev_state.get("last_macro_4h") or {}),
            "last_structure_1h": dict(prev_state.get("last_structure_1h") or {}),
            "last_fired": dict(prev_state.get("last_fired") or {}),
        }
        state_payload = {
            **base_scan,
            "wakeup_history": wakeup_history,
            "last_wakeup_ts": last_wakeup_ts,
            "last_scan_ts": now_ts,
            **extra,
        }
        _atomic_write_json(st_p, state_payload)

    triggers = list(scan_res.get("triggers") or [])
    news_events = []
    if env_bool("ASTRA_NEWS_EVENT_WAKEUP", False):
        try:
            from astra_backend.strategy_workbench import account_key

            store = news_store or NewsEventStore()
            snapshot_age = now_ts - float((snapshot or {}).get("timestamp") or 0) if isinstance(snapshot, dict) else float("inf")
            instruments = (snapshot.get("instruments") or []) if isinstance(snapshot, dict) else []
            events = store.current(
                as_of_ms=int(now_ts * 1000), venue=active_venue(),
                assets=assets_for_instruments(instruments) or None, limit=24, lookback_ms=WAKE_MS,
                account=news_account or account_key(),
            )
            shock_triggers = [row for row in triggers if row.get("severity") == "high"] if 0 <= snapshot_age <= 180 else []
            news_events = qualifying_wakeups(
                events, as_of_ms=int(now_ts * 1000), shocked_assets=assets_for_instruments(shock_triggers),
            )[:3]
            triggers.extend({"instId": event["evidence_ref"], "type": "news_event", "severity": "high"}
                            for event in news_events)
        except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
            from astra_backend.logging_setup import get_stdout_logger

            get_stdout_logger(__name__).warning("[NewsEvents] wakeup read failed: %s", type(exc).__name__)
    if not scan_res.get("should_wake") and not news_events:
        _save_state({"last_result": "no_triggers"})
        return {"woken": False, "skipped_reason": "no_triggers", "triggers": triggers}

    if last_wakeup_ts is not None and (now_ts - float(last_wakeup_ts)) < cooldown_s:
        _save_state({"last_result": "global_cooldown"}, commit_scan_state=False)
        return {"woken": False, "skipped_reason": "global_cooldown", "triggers": triggers}

    if len(wakeup_history) >= max_per_hour:
        _save_state({"last_result": "hourly_cap_reached"}, commit_scan_state=False)
        return {"woken": False, "skipped_reason": "hourly_cap_reached", "triggers": triggers}

    trader_lock = NonBlockingFileLock(tlock_p)
    if not trader_lock.try_acquire():
        _save_state({"last_result": "trader_busy"}, commit_scan_state=False)
        return {"woken": False, "skipped_reason": "trader_busy", "triggers": triggers}
    trader_lock.release()

    reason = "; ".join(f"{t['instId']}:{t['type']}" for t in sorted(triggers, key=lambda t: t["type"] != "news_event")[:3])
    child_env = {
        **env_snapshot(),
        "ASTRA_SESSION_FORCE": "1",
        "ASTRA_EVENT_WAKEUP_REASON": reason,
    }
    if news_events:
        child_env["ASTRA_NEWS_WAKE_REVISIONS"] = ",".join(str(event["revision"]) for event in news_events)

    if spawn_trader_fn is not None:
        spawn_trader_fn(reason, child_env)
    else:
        from astra_gateway.store import GatewayStore

        gw_db = (
            (st_p.parent / "astra_gateway.db")
            if state_path is not None
            else resolve_db_path("ASTRA_GATEWAY_DB", "astra_gateway.db", root=ROOT)
        )
        wakeup_payload = {
            "reason": reason,
            "news_revisions": child_env.get("ASTRA_NEWS_WAKE_REVISIONS", ""),
            "requested_at": now_ts,
        }
        GatewayStore(gw_db).set_state("wakeup.trader.pending", json.dumps(wakeup_payload, ensure_ascii=False))
    wakeup_history.append(now_ts)
    last_wakeup_ts = now_ts
    _save_state({"last_result": "woken", "last_reason": reason})

    return {
        "woken": True,
        "reason": reason,
        "triggers": triggers,
        "skipped_reason": None,
    }


def main() -> int:
    lock = NonBlockingFileLock(SENTINEL_LOCK_FILE)
    if not lock.try_acquire():
        return 0
    try:
        from astra_backend.logging_setup import get_stdout_logger

        res = run_event_sentinel()
        if res.get("woken"):
            get_stdout_logger(__name__).info("[EventSentinel] wakeup triggered: %s", res.get("reason"))
        return 0
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
