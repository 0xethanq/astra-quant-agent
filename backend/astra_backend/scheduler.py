"""Standalone process scheduler for ASTRA maintenance jobs.

It owns scheduling but deliberately invokes existing scripts as isolated processes,
which preserves each script's file lock and fail-closed behavior.
"""
from __future__ import annotations
import logging
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

try:
    from astra_backend.schedule_store import load_schedule
    from astra_backend.time_utils import BJ_TZ, get_business_timezone, now_business, resolve_timezone, timezone_offset_label
except ModuleNotFoundError:
    from schedule_store import load_schedule
    from time_utils import BJ_TZ, get_business_timezone, now_business, resolve_timezone, timezone_offset_label

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
DATA = ROOT / "data"
LOGS = ROOT / "logs"
_BJ = BJ_TZ
logger = logging.getLogger(__name__)


class BusinessTzFormatter(logging.Formatter):
    """Convert each record's creation epoch to the configured business timezone."""

    @staticmethod
    def converter(timestamp):
        return datetime.fromtimestamp(timestamp, get_business_timezone()).timetuple()

    def format(self, record):
        try:
            record.tz_offset = timezone_offset_label(
                datetime.fromtimestamp(record.created, get_business_timezone())
            )
        except TypeError:
            record.tz_offset = timezone_offset_label()
        except Exception:
            record.tz_offset = ""
        return super().format(record)


class BeijingFormatter(logging.Formatter):
    """Convert each record's creation epoch, never the formatting wall clock."""

    @staticmethod
    def converter(timestamp):
        return datetime.fromtimestamp(timestamp, _BJ).timetuple()


def configure_logging() -> None:
    # Only this scheduler's handler uses business time; leave global logging alone.
    LOGS.mkdir(exist_ok=True)
    if not logger.handlers:
        handler = logging.FileHandler(LOGS / "astra_scheduler.log")
        handler.setFormatter(BusinessTzFormatter(
            "%(asctime)s %(tz_offset)s %(levelname)s %(message)s"
        ))
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False

JOBS = {
    "trader": ("ai_factor_trader.py", 15 * 60),
    "factor_library": ("factor_library.py", 60),
    "news": ("news_sentiment_harvester.py", 10 * 60),
    "daily_briefing": ("daily_summary_and_backup.py", None),
    "self_improvement": ("self_improvement_engine.py", None),
    "nightly_backup": ("nightly_backup_and_clean.py", None),
}


def run_script(name: str) -> None:
    script = SCRIPTS / JOBS[name][0]
    result = subprocess.run([sys.executable, str(script)], cwd=ROOT, text=True, capture_output=True, timeout=600)
    if result.returncode:
        logger.error("job=%s rc=%s stderr=%s", name, result.returncode, result.stderr[-1000:])
    else:
        logger.info("job=%s completed stdout=%s", name, result.stdout[-500:])


def due_daily(now: datetime, schedule_time: str, last_run: datetime | None) -> bool:
    try:
        hour, minute = [int(part) for part in schedule_time.split(":", 1)]
    except (TypeError, ValueError):
        return False
    if (now.hour, now.minute) != (hour, minute):
        return False
    return not last_run or last_run.date() != now.date() or (last_run.hour, last_run.minute) != (hour, minute)


def main() -> None:
    configure_logging()
    DATA.mkdir(exist_ok=True)
    lock_path = DATA / ".astra_scheduler.lock"
    lock_fp = None
    lock_guard = None
    if fcntl is not None:
        lock_fp = lock_path.open("w", encoding="utf-8")
        try:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            lock_fp.close()
            raise SystemExit("ASTRA standalone scheduler already running") from exc
    else:
        from astra_backend.file_locks import NonBlockingFileLock

        lock_guard = NonBlockingFileLock(lock_path)
        if not lock_guard.try_acquire():
            raise SystemExit("ASTRA standalone scheduler already running")
    try:
        last: dict[str, datetime | None] = {key: None for key in JOBS}
        logger.info("ASTRA standalone scheduler v6.6.2 started")
        while True:
            schedule = load_schedule()
            tz_raw = schedule.get("timezone") if isinstance(schedule, dict) else None
            try:
                tz = resolve_timezone(tz_raw) if tz_raw else get_business_timezone()
            except ValueError:
                tz = get_business_timezone()
            now = datetime.now(tz).replace(second=0, microsecond=0)
            current = datetime.now(tz)
            if not last["trader"] or (current - last["trader"]).total_seconds() >= 15 * 60:
                run_script("trader")
                last["trader"] = datetime.now(tz)
            if not last["factor_library"] or (current - last["factor_library"]).total_seconds() >= 60:
                run_script("factor_library")
                last["factor_library"] = datetime.now(tz)
            if not last["news"] or (current - last["news"]).total_seconds() >= 10 * 60:
                run_script("news")
                last["news"] = datetime.now(tz)
            briefing_times = schedule.get("briefing_times", ["08:00", "20:00"])
            if any(due_daily(now, schedule_time, last["daily_briefing"]) for schedule_time in briefing_times):
                run_script("daily_briefing")
                last["daily_briefing"] = now
            if due_daily(now, schedule.get("self_improvement_time", "20:00"), last["self_improvement"]):
                run_script("self_improvement")
                last["self_improvement"] = now
            if due_daily(now, schedule.get("backup_time", "02:00"), last["nightly_backup"]):
                run_script("nightly_backup")
                last["nightly_backup"] = now
            time.sleep(5)
    finally:
        if lock_guard is not None:
            lock_guard.release()
        if lock_fp is not None:
            lock_fp.close()


if __name__ == "__main__":
    main()
