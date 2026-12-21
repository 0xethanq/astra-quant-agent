"""Cross-process file-locked TTL cache and IP-level Rubik rate-limit gate.

Eliminates two production races across concurrent subprocesses (`factor_library`,
`news_sentiment_harvester`, `ai_brain_trader`):
1. Last-writer-wins corruption/lost-updates on `/tmp/astra_okx_public_ttl_cache.json`.
2. Overlapping subprocesses colliding on OKX Rubik's IP-wide 5 req / 2s quota.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

from astra_backend.file_locks import file_lock

_logger = logging.getLogger(__name__)


def _lock_target_for(path: str) -> str:
    """Place the cross-process lockfile in tempdir keyed by path hash (keeps cache dir clean)."""
    digest = hashlib.sha256(os.path.abspath(path).encode("utf-8")).hexdigest()[:16]
    return os.path.join(tempfile.gettempdir(), f"astra_ttl_cache_{digest}")


def load_ttl_cache_locked(path: str, *, max_ttl: float = 3600.0, now: Optional[float] = None) -> Dict[str, Tuple[float, Any]]:
    """Read a cross-process TTL cache JSON under ``file_lock`` returning valid ``{key: (ts, val)}``."""
    if not path or not os.path.exists(path):
        return {}
    ts_now = float(now if now is not None else time.time())
    out: Dict[str, Tuple[float, Any]] = {}
    try:
        with file_lock(_lock_target_for(path)):
            if not os.path.exists(path):
                return {}
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
    except Exception as exc:
        _logger.debug("TTL cache read skipped for %s: %s", path, exc)
        return {}
    if not isinstance(raw, dict):
        return {}
    for key, entry in raw.items():
        if not isinstance(entry, (list, tuple)) or len(entry) != 2:
            continue
        try:
            entry_ts = float(entry[0])
        except (TypeError, ValueError) as exc:
            _logger.debug("Skipping malformed TTL entry %s: %s", key, exc)
            continue
        if ts_now - entry_ts > max_ttl or entry_ts > ts_now + 60.0:
            continue
        out[str(key)] = (entry_ts, entry[1])
    return out


def merge_and_save_ttl_cache_locked(
    path: str,
    updates: Dict[str, Tuple[float, Any]],
    *,
    max_ttl: float = 3600.0,
    now: Optional[float] = None,
) -> bool:
    """Merge ``updates`` into on-disk TTL cache atomically under ``file_lock`` (no lost updates)."""
    if not path:
        return False
    ts_now = float(now if now is not None else time.time())
    directory = os.path.dirname(os.path.abspath(path)) or tempfile.gettempdir()
    os.makedirs(directory, exist_ok=True)
    try:
        with file_lock(_lock_target_for(path)):
            merged: Dict[str, List[Any]] = {}
            if os.path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8") as fh:
                        disk_raw = json.load(fh)
                    if isinstance(disk_raw, dict):
                        for k, entry in disk_raw.items():
                            if isinstance(entry, (list, tuple)) and len(entry) == 2:
                                try:
                                    ets = float(entry[0])
                                except (TypeError, ValueError) as exc:
                                    _logger.debug("Skipping malformed disk TTL entry %s: %s", k, exc)
                                    continue
                                if ts_now - ets <= max_ttl and ets <= ts_now + 60.0:
                                    merged[str(k)] = [ets, entry[1]]
                except Exception as exc:
                    _logger.debug("Existing TTL cache unreadable during merge %s: %s", path, exc)
            for k, (uts, uval) in updates.items():
                if ts_now - uts > max_ttl:
                    continue
                prev = merged.get(k)
                if prev is None or uts >= float(prev[0]):
                    merged[str(k)] = [float(uts), uval]

            fd, tmp_path = tempfile.mkstemp(prefix=".ttl-cache-", suffix=".tmp", dir=directory)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(merged, fh, ensure_ascii=False)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp_path, path)
            finally:
                if os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError as exc:
                        _logger.debug("Cleanup temp TTL cache failed: %s", exc)
        return True
    except Exception as exc:
        _logger.debug("TTL cache save skipped for %s: %s", path, exc)
        return False


def acquire_cross_process_rate_slot(
    state_file: str,
    *,
    min_interval_s: float = 0.42,
    sleep_fn=time.sleep,
    now_fn=time.time,
) -> float:
    """Reserve the next rate-limited slot across OS processes using ``file_lock``.

    Returns the wait duration slept (seconds). Releases the file lock BEFORE sleeping
    so sibling processes can reserve subsequent slots without serializing on sleep.
    """
    interval = max(0.0, float(min_interval_s or 0.0))
    if interval <= 0.0 or not state_file:
        return 0.0
    directory = os.path.dirname(os.path.abspath(state_file)) or tempfile.gettempdir()
    os.makedirs(directory, exist_ok=True)
    wait_s = 0.0
    try:
        with file_lock(_lock_target_for(state_file)):
            now = float(now_fn())
            next_slot = now
            if os.path.exists(state_file):
                try:
                    with open(state_file, "r", encoding="utf-8") as fh:
                        raw = json.load(fh)
                    if isinstance(raw, dict):
                        stored = float(raw.get("next_slot") or 0.0)
                        if stored > now:
                            next_slot = stored
                except Exception as exc:
                    _logger.debug("Rate slot state unreadable (%s): %s", state_file, exc)
            wait_s = max(0.0, next_slot - now)
            reserved_next = next_slot + interval
            fd, tmp_path = tempfile.mkstemp(prefix=".rate-slot-", suffix=".tmp", dir=directory)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump({"next_slot": reserved_next}, fh)
                os.replace(tmp_path, state_file)
            finally:
                if os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError as exc:
                        _logger.debug("Rate slot tmp cleanup failed: %s", exc)
    except Exception as exc:
        _logger.debug("Cross-process rate slot skipped (%s): %s", state_file, exc)
        return 0.0
    if wait_s > 0.0:
        sleep_fn(wait_s)
    return wait_s
