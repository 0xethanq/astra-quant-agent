"""Atomic account performance baseline storage shared by admin and dashboard."""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timedelta
from typing import Any

from .config import ROOT, env_str
from .time_utils import BJ_TZ as _CORE_BJ_TZ, get_business_timezone, now_business_iso, parse_instant
import logging
_logger = logging.getLogger(__name__)

BASELINE_FILE = ROOT / "data" / "account_initial_state.json"
BJ_TZ = _CORE_BJ_TZ
DEFAULT_CAPITAL = 10_000.0
MIN_CAPITAL = 1.0
MAX_CAPITAL = 1_000_000_000.0


def _number(value: Any, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def load_account_baseline() -> dict[str, Any]:
    data: dict[str, Any] = {}
    if BASELINE_FILE.exists():
        try:
            loaded = json.loads(BASELINE_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, json.JSONDecodeError):
            data = {}
    env_default = _number(env_str("INITIAL_CAPITAL"), DEFAULT_CAPITAL)
    capital = _number(data.get("initial_capital"), env_default)
    env_evo_start = env_str("ASTRA_EVOLUTION_START_TIME", "").strip()
    evo_start = env_evo_start or str(data.get("evolution_start_time") or data.get("reset_time") or "2026-09-01 00:00:00")
    return {
        **data,
        "initial_capital": round(capital, 2),
        "reset_time": str(data.get("reset_time") or "1970-01-01 00:00:00"),
        "evolution_start_time": evo_start,
    }


def update_initial_capital(initial_capital: float) -> dict[str, Any]:
    capital = round(float(initial_capital), 2)
    if not MIN_CAPITAL <= capital <= MAX_CAPITAL:
        raise ValueError(f"初始本金必须在 {MIN_CAPITAL:.2f} 到 {MAX_CAPITAL:.2f} USDT 之间")
    from astra_backend.file_locks import file_lock

    with file_lock(BASELINE_FILE):
        return _write_baseline(capital)


def _normalize_baseline_dt(raw: Any) -> datetime:
    """Parse YYYY-MM-DD, naive wall clock (attached to business TZ), or explicit-offset ISO-8601."""
    st = str(raw or "").strip()
    if not st:
        raise ValueError("empty timestamp")
    if len(st) == 10 and st[4:5] == "-" and st[7:8] == "-":
        st = f"{st} 00:00:00"
    biz_tz = get_business_timezone()
    parsed = parse_instant(st, naive_tz=biz_tz)
    if parsed is not None:
        return parsed.astimezone(biz_tz)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(st, fmt).replace(tzinfo=biz_tz)
        except ValueError as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            continue
    raise ValueError(f"invalid timestamp: {raw}")


def _write_baseline(capital: float) -> dict[str, Any]:
    """锁内完成 load → merge → 原子替换。"""
    previous = load_account_baseline()
    updated = {
        **previous,
        "initial_capital": capital,
        "capital_updated_at": now_business_iso(),
    }
    BASELINE_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".account-baseline-", suffix=".json", dir=BASELINE_FILE.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(updated, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, BASELINE_FILE)
        os.chmod(BASELINE_FILE, 0o600)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)
    return {
        "previous_initial_capital": previous["initial_capital"],
        **updated,
    }


def update_evolution_start_time(start_time: str) -> dict[str, Any]:
    """更新自进化复盘起始时间（过滤更早的人工历史交易）。"""
    st = str(start_time or "").strip()
    if not st:
        st = "2026-09-01 00:00:00"
    try:
        iso_st = _normalize_baseline_dt(st).isoformat(timespec="seconds")
    except ValueError:
        if len(st) == 10:
            st = f"{st} 00:00:00"
        iso_st = st
    from astra_backend.file_locks import file_lock

    with file_lock(BASELINE_FILE):
        previous = load_account_baseline()
        updated = {
            **previous,
            "evolution_start_time": iso_st,
            "evolution_start_updated_at": now_business_iso(),
        }
        BASELINE_FILE.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(prefix=".account-baseline-", suffix=".json", dir=BASELINE_FILE.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(updated, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temp_path, 0o600)
            os.replace(temp_path, BASELINE_FILE)
            os.chmod(BASELINE_FILE, 0o600)
        finally:
            if os.path.exists(temp_path):
                os.unlink(temp_path)
        return updated


def update_reset_time(reset_time: str) -> dict[str, Any]:
    """更新台账起算基线时刻（过滤更早的人工历史交易与前朝旧单）。"""
    st = str(reset_time or "").strip()
    if not st:
        raise ValueError("台账起算时间不能为空")
    try:
        parsed_dt = _normalize_baseline_dt(st)
    except ValueError as exc:
        raise ValueError(f"时间格式不合法：{reset_time}，请使用 YYYY-MM-DD HH:MM:SS") from exc

    biz_tz = get_business_timezone()
    iso_st = parsed_dt.isoformat(timespec="seconds")
    floor_dt = datetime(2026, 1, 1, 0, 0, 0, tzinfo=biz_tz)
    if parsed_dt < floor_dt:
        raise ValueError(f"台账起算时间不得早于 {floor_dt.isoformat(timespec='seconds')}：{iso_st}")
    now_biz = datetime.now(biz_tz)
    if parsed_dt > now_biz + timedelta(days=1):
        raise ValueError(f"台账起算时间不得晚于未来时间：{iso_st}")

    from astra_backend.file_locks import file_lock

    with file_lock(BASELINE_FILE):
        previous = load_account_baseline()
        updated = {
            **previous,
            "reset_time": iso_st,
            "reset_time_updated_at": now_business_iso(),
        }
        BASELINE_FILE.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(prefix=".account-baseline-", suffix=".json", dir=BASELINE_FILE.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(updated, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temp_path, 0o600)
            os.replace(temp_path, BASELINE_FILE)
            os.chmod(BASELINE_FILE, 0o600)
        finally:
            if os.path.exists(temp_path):
                os.unlink(temp_path)
        return {
            "previous_reset_time": previous.get("reset_time"),
            **updated,
        }
