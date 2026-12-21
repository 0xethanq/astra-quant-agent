"""Gateway-owned scheduler running existing jobs in isolated subprocesses."""
from __future__ import annotations
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

from astra_backend.config import env_bool, env_float, env_snapshot

from astra_backend.time_utils import (
    BJ_TZ as _CORE_BJ_TZ,
    get_business_timezone,
    get_business_timezone_name,
    now_business,
    parse_beijing,
    resolve_timezone,
)
from astra_backend.schedule_store import load_schedule
from astra_backend.backup_store import list_jobs as list_backup_jobs
from astra_gateway.store import GatewayStore
import logging
_logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
BJ_TZ = _CORE_BJ_TZ


@dataclass(frozen=True)
class JobSpec:
    name: str
    script: str
    interval_seconds: int | None = None
    timeout_seconds: int = 600
    schedule_key: str = ""
    default_times: tuple[str, ...] = ()
    offset_seconds: int = 0
    args: tuple[str, ...] = ()
    timezone: str = ""


JOBS = (
    # trader 周期超时留足投委会预算与单模型重连裕度
    JobSpec("trader", "ai_factor_trader.py", 15 * 60, 1260),
    JobSpec("protection_watchdog", "protection_watchdog.py", 30, 25),
    JobSpec("event_sentinel", "event_sentinel.py", 60, 50),
    JobSpec("factor_library", "factor_library.py", 60, 55),
    JobSpec("cross_venue_funding", "factors/cross_venue_funding.py", 5 * 60, 60, offset_seconds=90),
    JobSpec("news", "news_sentiment_harvester.py", 10 * 60, 300, offset_seconds=180),
    JobSpec("news_chain_verification", "news/event_sources.py", 60, 30),
    JobSpec("history_ingest", "backtest/ingest_history.py", 6 * 60 * 60, 300, offset_seconds=240,
            args=("--incremental", "--bars", "1m,15m,1H,4H", "--mark-prices", "--oi-history")),
    # OI 数据以 5m 粒度重建，每 6 小时增量回填一次即可保持 30m 鲜度门槛以内
    JobSpec("daily_briefing", "daily_summary_and_backup.py", None, 600, "briefing_times", ("08:00", "20:00")),
    JobSpec("self_improvement", "self_improvement_engine.py", None, 1200, "self_improvement_times", ("02:00", "08:00", "14:00", "20:00")),
    JobSpec("parity_audit", "audit_live_replay_parity.py", None, 300, "parity_audit_times", ("03:15",)),
    JobSpec("copilot_patrol", "copilot_patrol.py", None, 180, "copilot_patrol_times", ("08:30",)),
    JobSpec("ops_alert_check", "ops_alert_check.py", 120, 30),
)

SAFETY_JOBS = frozenset({
    "protection_watchdog",
    "event_sentinel",
    "factor_library",
    "news_chain_verification",
    "ops_alert_check",
})


def _resolve_job_tz_name(spec: JobSpec, schedule: dict[str, Any]) -> str:
    raw = str(spec.timezone or schedule.get("timezone") or "").strip()
    if raw:
        try:
            resolve_timezone(raw)
            return raw
        except ValueError as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
    return get_business_timezone_name()


def backup_job_specs() -> tuple[JobSpec, ...]:
    specs: list[JobSpec] = []
    for index, job in enumerate(list_backup_jobs()):
        if not job.get("enabled"):
            continue
        name = "nightly_backup" if index == 0 or job.get("id") == "nightly-default" else f"backup:{job['id']}"
        specs.append(JobSpec(
            name,
            "nightly_backup_and_clean.py",
            None,
            1800,
            f"backup_job:{job['id']}",
            tuple(job.get("schedule_times", ["02:00"])),
            timezone=str(job.get("timezone") or ""),
        ))
    return tuple(specs)


def current_jobs() -> tuple[JobSpec, ...]:
    return (*JOBS, *backup_job_specs())


def scheduler_snapshot(store: GatewayStore) -> dict[str, Any]:
    schedule = load_schedule()
    now = now_business()
    jobs = []
    for spec in current_jobs():
        tz_name = _resolve_job_tz_name(spec, schedule)
        tz_obj = resolve_timezone(tz_name)
        raw = store.get_state(f"job.last.{spec.name}")
        try:
            parsed = parse_beijing(raw)
            last = parsed.astimezone(tz_obj) if parsed is not None else None
        except ValueError:
            last = None
        value = schedule.get(spec.schedule_key) if spec.schedule_key else None
        times = tuple(str(item) for item in value) if isinstance(value, list) else ((str(value),) if isinstance(value, str) else spec.default_times)
        schedule_text = f"每 {spec.interval_seconds // 60} 分钟 (错峰 +{spec.offset_seconds // 60}m)" if (spec.interval_seconds and spec.offset_seconds) else (f"每 {spec.interval_seconds // 60} 分钟" if spec.interval_seconds else "、".join(times))
        jobs.append({
            "name": spec.name,
            "script": spec.script,
            "last_scheduled_at": last.isoformat() if last else "",
            "schedule": schedule_text,
            "timezone": tz_name,
            "overdue": bool(spec.interval_seconds and last and (now - last).total_seconds() > spec.interval_seconds * 2),
            "offset_seconds": spec.offset_seconds,
        })
    return {"jobs": jobs, "recent_runs": store.job_runs(30)}


class GatewayScheduler:
    def __init__(self, store: GatewayStore, max_workers: int = 5):
        self.store = store
        self.executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="astra-batch")
        self.safety_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="astra-safety")
        self.running: dict[str, Future[None]] = {}

    def _last_at(self, name: str, state_cache: dict[str, str] | None = None) -> datetime | None:
        key = f"job.last.{name}"
        raw = state_cache.get(key) if state_cache is not None else self.store.get_state(key)
        try:
            return parse_beijing(raw)
        except ValueError:
            return None

    def initialize_migration_baseline(self, now: datetime | None = None) -> None:
        now = now or now_business()
        for spec in current_jobs():
            if not self.store.get_state(f"job.last.{spec.name}"):
                self.store.set_state(f"job.last.{spec.name}", now.isoformat())

    def _scheduled_times(self, spec: JobSpec, schedule: dict[str, Any]) -> tuple[str, ...]:
        if spec.schedule_key.startswith("backup_job:"):
            return spec.default_times
        value = schedule.get(spec.schedule_key)
        # Also check fallback keys if list key not found
        if value is None and spec.schedule_key == "self_improvement_times":
            value = schedule.get("self_improvement_time")
        if isinstance(value, list):
            return tuple(str(item) for item in value)
        if isinstance(value, str):
            return (value,)
        return spec.default_times

    def due(self, spec: JobSpec, now: datetime, schedule: dict[str, Any], state_cache: dict[str, str] | None = None) -> bool:
        last = self._last_at(spec.name, state_cache=state_cache)
        if spec.interval_seconds:
            if spec.name == "trader":
                slot = int(now.timestamp()) // spec.interval_seconds
                last_slot = int(last.timestamp()) // spec.interval_seconds if last else -1
                return slot > last_slot and int(now.timestamp()) % spec.interval_seconds < 600
            if spec.offset_seconds:
                # Staggered execution aligned to clock with offset to prevent resource collisions
                ts = int(now.timestamp())
                slot = (ts - spec.offset_seconds) // spec.interval_seconds
                last_slot = (int(last.timestamp()) - spec.offset_seconds) // spec.interval_seconds if last else -1
                sec_in_slot = (ts - spec.offset_seconds) % spec.interval_seconds
                return slot > last_slot and sec_in_slot < 30
            return not last or (now - last).total_seconds() >= spec.interval_seconds
        explicit_tz = str(spec.timezone or schedule.get("timezone") or "").strip()
        if explicit_tz:
            try:
                target_tz = resolve_timezone(explicit_tz)
            except ValueError:
                target_tz = get_business_timezone()
        else:
            target_tz = now.tzinfo or get_business_timezone()
        job_now = now.astimezone(target_tz) if now.tzinfo is not None else now.replace(tzinfo=target_tz)
        job_last = last.astimezone(target_tz) if (last and last.tzinfo is not None) else last
        minute = job_now.strftime("%H:%M")
        if minute not in self._scheduled_times(spec, schedule):
            return False
        return not job_last or job_last.date() != job_now.date() or job_last.strftime("%H:%M") != minute

    def _execute(self, spec: JobSpec, extra_env: dict[str, str] | None = None) -> None:
        run_id = self.store.begin_job(spec.name)
        try:
            command = [sys.executable, str(SCRIPTS / spec.script), *spec.args]
            if spec.schedule_key.startswith("backup_job:"):
                command.extend(["--job-id", spec.schedule_key.split(":", 1)[1]])
            run_kwargs: dict[str, Any] = {
                "cwd": ROOT,
                "text": True,
                "capture_output": True,
                "timeout": spec.timeout_seconds,
            }
            if extra_env:
                run_kwargs["env"] = {**env_snapshot(), **extra_env}
            result = subprocess.run(command, **run_kwargs)
            detail = (result.stderr if result.returncode else result.stdout)[-2000:]
            if spec.name == "trader":
                from astra_gateway.decision_outcome import PREFIX, read_decision_outcome

                decision = read_decision_outcome(result.stdout)
                if decision:
                    detail = PREFIX + json.dumps(decision, ensure_ascii=False) + "\n" + detail[-1700:]
            self.store.finish_job(run_id, result.returncode, detail)
        except subprocess.TimeoutExpired as exc:
            self.store.finish_job(run_id, 124, f"timeout after {spec.timeout_seconds}s: {exc}")
        except Exception as exc:
            self.store.finish_job(run_id, 1, f"{type(exc).__name__}: {exc}")

    def _submit_job(self, spec: JobSpec, extra_env: dict[str, str] | None = None) -> Future[None]:
        pool = self.safety_executor if spec.name in SAFETY_JOBS else self.executor
        if extra_env:
            return pool.submit(self._execute, spec, extra_env)
        return pool.submit(self._execute, spec)

    def _consume_pending_wakeup(self, now: datetime) -> dict[str, str] | None:
        raw = self.store.get_state("wakeup.trader.pending")
        if not raw:
            return None
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            self.store.set_state("wakeup.trader.pending", "")
            return None
        if not isinstance(payload, dict):
            self.store.set_state("wakeup.trader.pending", "")
            return None
        requested_at = payload.get("requested_at")
        try:
            age_s = now.timestamp() - float(requested_at)
        except (TypeError, ValueError):
            self.store.set_state("wakeup.trader.pending", "")
            return None
        if age_s > 600.0 or age_s < -60.0:
            self.store.set_state("wakeup.trader.pending", "")
            return None
        if "trader" in self.running:
            return None
        self.store.set_state("wakeup.trader.pending", "")
        env = {
            "ASTRA_SESSION_FORCE": "1",
            "ASTRA_EVENT_WAKEUP_REASON": str(payload.get("reason") or "event_sentinel"),
        }
        revs = str(payload.get("news_revisions") or "").strip()
        if revs:
            env["ASTRA_NEWS_WAKE_REVISIONS"] = revs
        return env

    def _check_ws_watchdog_wakeup(self, now: datetime) -> bool:
        """WS 实时价逼近持仓 SL/TP 边界时，在防抖保护下提前唤醒标准 REST 看门狗。"""
        if not env_bool("ASTRA_WS_SIDECAR_ENABLED", False):
            return False
        if "protection_watchdog" in self.running:
            return False
        last = self._last_at("protection_watchdog")
        if last is not None and (now - last).total_seconds() < 10.0:
            return False
        try:
            from astra_backend.config import resolve_data_dir
            from scripts.market_stream import read_fresh_stream_prices
            from scripts.protection_watchdog import check_ws_protection_proximity

            data_dir = resolve_data_dir(ROOT)
            tr_path = data_dir / "position_trackers.json"
            if not tr_path.exists():
                return False
            trackers = json.loads(tr_path.read_text(encoding="utf-8"))
            if not isinstance(trackers, dict) or not trackers:
                return False
            ws_prices = read_fresh_stream_prices(
                max_age_s=30.0,
                path=str(data_dir / "market_stream_health.json"),
                now_ms=int(now.timestamp() * 1000),
            )
            if not ws_prices:
                return False
            thresh = env_float("ASTRA_WS_WATCHDOG_PROXIMITY_PCT", 0.35)
            return bool(check_ws_protection_proximity(trackers, ws_prices, threshold_pct=thresh))
        except Exception as exc:
            _logger.debug("WS watchdog proximity check skipped: %s", exc)
            return False

    def tick(self, now: datetime | None = None) -> list[str]:
        now = now or now_business()
        self.running = {name: future for name, future in self.running.items() if not future.done()}
        schedule = load_schedule()
        launched: list[str] = []
        wakeup_env = self._consume_pending_wakeup(now)
        watchdog_early = self._check_ws_watchdog_wakeup(now)
        job_states = (
            self.store.get_states_by_prefix("job.last.")
            if hasattr(self.store, "get_states_by_prefix")
            else None
        )
        for spec in current_jobs():
            if spec.name in self.running:
                continue
            extra_env = wakeup_env if spec.name == "trader" and wakeup_env else None
            force_watchdog = spec.name == "protection_watchdog" and watchdog_early
            if extra_env is None and not force_watchdog and not self.due(spec, now, schedule, state_cache=job_states):
                continue
            self.store.set_state(f"job.last.{spec.name}", now.isoformat())
            if isinstance(job_states, dict):
                job_states[f"job.last.{spec.name}"] = now.isoformat()
            self.running[spec.name] = self._submit_job(spec, extra_env)
            launched.append(spec.name)
        return launched

    def status(self) -> dict[str, Any]:
        schedule = load_schedule()
        result = []
        now = now_business()
        for spec in current_jobs():
            tz_name = _resolve_job_tz_name(spec, schedule)
            tz_obj = resolve_timezone(tz_name)
            parsed = self._last_at(spec.name)
            last = parsed.astimezone(tz_obj) if parsed is not None else None
            schedule_text = f"每 {spec.interval_seconds // 60} 分钟 (错峰 +{spec.offset_seconds // 60}m)" if (spec.interval_seconds and spec.offset_seconds) else (f"每 {spec.interval_seconds // 60} 分钟" if spec.interval_seconds else "、".join(self._scheduled_times(spec, schedule)))
            result.append({
                "name": spec.name,
                "script": spec.script,
                "running": spec.name in self.running and not self.running[spec.name].done(),
                "last_scheduled_at": last.isoformat() if last else "",
                "schedule": schedule_text,
                "timezone": tz_name,
                "overdue": bool(spec.interval_seconds and last and (now - last).total_seconds() > spec.interval_seconds * 2),
                "offset_seconds": spec.offset_seconds,
            })
        return {"jobs": result, "recent_runs": self.store.job_runs(30)}

    def shutdown(self) -> None:
        self.executor.shutdown(wait=False, cancel_futures=False)
        self.safety_executor.shutdown(wait=False, cancel_futures=False)
