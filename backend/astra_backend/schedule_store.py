"""Persistent configurable schedules shared by the admin plane and scheduler."""
from __future__ import annotations
import json
import os
import tempfile
from pathlib import Path
from typing import Any

try:
    from astra_backend.time_utils import DEFAULT_BUSINESS_TIMEZONE, get_business_timezone_name, validate_timezone_name
except ModuleNotFoundError:  # pragma: no cover - standalone scripts import
    from time_utils import DEFAULT_BUSINESS_TIMEZONE, get_business_timezone_name, validate_timezone_name

ROOT = Path(__file__).resolve().parents[1]
SCHEDULE_FILE = ROOT / "data" / "notification_schedule.json"
DEFAULT_SCHEDULE = {
    "timezone": DEFAULT_BUSINESS_TIMEZONE,
    "briefing_times": ["08:00", "20:00"],
    "self_improvement_times": ["02:00", "08:00", "14:00", "20:00"],
    "self_improvement_time": "20:00",  # backward compatibility fallback
    "parity_audit_times": ["03:15"],
    "copilot_patrol_times": ["08:30"],
    "backup_time": "02:00",
}


def load_schedule() -> dict[str, Any]:
    base = {**DEFAULT_SCHEDULE, "timezone": get_business_timezone_name()}
    if not SCHEDULE_FILE.exists():
        return base
    try:
        payload = json.loads(SCHEDULE_FILE.read_text(encoding="utf-8"))
        merged = {**base, **payload}
        tz_raw = merged.get("timezone")
        if tz_raw:
            try:
                merged["timezone"] = validate_timezone_name(tz_raw)
            except ValueError:
                merged["timezone"] = get_business_timezone_name()
        else:
            merged["timezone"] = get_business_timezone_name()
        return merged
    except (OSError, json.JSONDecodeError):
        return base


def save_schedule(schedule: dict[str, Any]) -> None:
    SCHEDULE_FILE.parent.mkdir(parents=True, exist_ok=True)
    to_save = dict(schedule)
    if "timezone" in to_save:
        to_save["timezone"] = validate_timezone_name(to_save["timezone"]) if to_save["timezone"] else get_business_timezone_name()
    fd, temp_path = tempfile.mkstemp(prefix=".notification-schedule-", suffix=".tmp", dir=SCHEDULE_FILE.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(to_save, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, SCHEDULE_FILE)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)
