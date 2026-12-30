"""Persistent, account-scoped async job queue for AI Attribution Lab runs."""
from __future__ import annotations

import argparse
import copy
import hashlib
import inspect
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
from threading import Thread
import time
from typing import Any
from uuid import uuid4

from astra_backend import strategy_workbench
from astra_backend.attribution.lab import AIAttributionLabRequest, run_ai_attribution_lab
from astra_backend.config import env_snapshot, env_str
from astra_backend.editions import get_edition
from astra_backend.file_locks import NonBlockingFileLock
from astra_backend.policy.io import _atomic_write_json
from astra_backend.strategy_models import ONLINE_STRATEGY_MODE
from astra_backend.strategy_replay_jobs import _risk_snapshot
from astra_backend.strategy_workbench import ROOT, get_version
from astra_backend.strategy_workbench_risk import resolved_suite_version
from astra_backend.trading_settings import config_path

logger = logging.getLogger(__name__)
_ORIG_RUN_LAB = run_ai_attribution_lab


class LabBusy(ValueError):
    """Another AI Attribution Lab job is already running on this instance."""


def _dir() -> Path:
    return config_path(ROOT).parent / "ai_attribution_jobs"


def _try_lease(root: Path) -> NonBlockingFileLock | None:
    lock = NonBlockingFileLock(root / ".lab.lock")
    if not lock.try_acquire():
        return None
    return lock


def _sanitize_version(version: dict[str, Any]) -> dict[str, Any]:
    snap = copy.deepcopy(version)
    binding = snap.get("model_binding")
    if isinstance(binding, dict):
        for secret_key in ("api_key", "secret", "passphrase", "token"):
            binding.pop(secret_key, None)
    return snap


def _read_account_job(job_id: str, account: str, *, recover: bool = True) -> dict[str, Any] | None:
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise ValueError("AI attribution job not found")
    root = _dir()
    path = root / f"{job_id}.json"
    if not path.is_file():
        raise ValueError("AI attribution job not found")
    row = json.loads(path.read_text(encoding="utf-8"))
    if not account or row.get("account_scope") != account:
        return None
    if recover and row.get("status") == "running" and (lease := _try_lease(root)) is not None:
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
            if row.get("account_scope") != account:
                return None
            if row.get("status") == "running":
                row.update(status="interrupted", error="The AI attribution worker stopped before completing this job")
                _atomic_write_json(path, row)
        finally:
            lease.release()
    return row


def get_ai_lab_job(job_id: str) -> dict[str, Any]:
    row = _read_account_job(job_id, strategy_workbench.account_key())
    if row is None:
        raise ValueError("AI attribution job not found")
    return {k: v for k, v in row.items() if k not in {"pinned_version", "risk_snapshot"}}


def read_review_lab_job(job_id: str, account: str) -> dict[str, Any]:
    row = _read_account_job(job_id, account, recover=False)
    if row is None or row.get("id") != job_id:
        raise ValueError("AI attribution job not found")
    return row


def list_ai_lab_jobs(*, limit: int = 20) -> list[dict[str, Any]]:
    account = strategy_workbench.account_key()
    root = _dir()
    if not root.is_dir():
        return []
    paths = sorted(root.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:100]
    out: list[dict[str, Any]] = []
    for p in paths:
        row = _read_account_job(p.stem, account)
        if row is None:
            continue
        out.append({
            k: v for k, v in row.items()
            if k not in {"report", "pinned_version", "risk_snapshot"}
        })
        if len(out) >= max(1, min(limit, 20)):
            break
    return out


def _invoke_lab(
    request: AIAttributionLabRequest,
    *,
    venue: str,
    risk: dict[str, Any],
    account_scope: str | None,
    pinned_version: dict[str, Any] | None,
    progress_cb: Any = None,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"venue": venue, "risk": risk, "account_scope": account_scope}
    try:
        params = inspect.signature(run_ai_attribution_lab).parameters
    except (TypeError, ValueError):
        params = {}
    if "pinned_version" in params:
        kwargs["pinned_version"] = pinned_version
    if "progress_cb" in params and callable(progress_cb):
        kwargs["progress_cb"] = progress_cb
    return run_ai_attribution_lab(request, **kwargs)


def _execute_lab_job_on_disk(job_path: Path) -> None:
    row = json.loads(job_path.read_text(encoding="utf-8"))
    request = AIAttributionLabRequest.model_validate(row["request"])
    venue = str(row.get("venue") or get_edition().venue)
    risk = row.get("risk_snapshot") or _risk_snapshot()
    account_scope = row.get("account_scope")
    pinned_version = row.get("pinned_version") if isinstance(row.get("pinned_version"), dict) else None

    def on_progress(info: dict[str, Any]) -> None:
        total = max(1, int(info.get("total_arms") or 1))
        pct = min(99, int(info.get("completed_arms") or 0) * 100 // total)
        row["progress"] = {"pct": pct, **info}
        _atomic_write_json(job_path, row)

    try:
        report = _invoke_lab(
            request,
            venue=venue,
            risk=risk,
            account_scope=account_scope,
            pinned_version=pinned_version,
            progress_cb=on_progress,
        )
        row.update(status="completed", report=report, progress={"stage": "completed", "pct": 100})
    except ValueError as exc:
        row.update(status="failed", error=str(exc))
    except Exception:
        logger.exception("AI attribution lab job %s failed", row.get("id"))
        row.update(status="failed", error="AI attribution worker failed. See backend logs.")
    finally:
        row["finished_at"] = int(time.time())
        _atomic_write_json(job_path, row)


def _should_run_in_subprocess() -> bool:
    return run_ai_attribution_lab is _ORIG_RUN_LAB and env_str("ASTRA_LAB_INPROCESS") != "1" and env_str("ASTRA_REPLAY_INPROCESS") != "1"


def preflight_ai_lab(request: AIAttributionLabRequest) -> dict[str, Any]:
    from astra_backend.replay.loader import ReplayRequest
    from astra_backend.replay.preflight import run_replay_preflight

    account = strategy_workbench.account_key()
    venue = get_edition().venue
    if not account or account.partition(":")[0] != venue:
        raise ValueError("Replay account unavailable for this edition")
    config = request.model_dump(mode="json")
    v_ids = [request.version_id]
    if request.baseline_version_id:
        v_ids.append(request.baseline_version_id)
    replay = ReplayRequest(version_ids=v_ids, **{
        k: v for k, v in config.items() if k in ReplayRequest.model_fields
    })
    risk = _risk_snapshot()
    result = run_replay_preflight(replay, venue=venue, risk=risk, account_scope=account,
                                  lab_modes=list(request.modes))
    binding = json.dumps([config, risk, result], sort_keys=True, allow_nan=False)
    result["budget_confirmation"] = hashlib.sha256(binding.encode()).hexdigest()
    return result


def confirm_ai_lab(request: AIAttributionLabRequest, confirmation: str) -> str:
    result = preflight_ai_lab(request)
    if not result["ready"] or result["budget_confirmation"] != confirmation:
        raise ValueError("Budget confirmation expired or exceeds limits. Run preflight again.")
    return result["account_scope"]


def start_ai_lab_job(request: AIAttributionLabRequest, *, actor: str = "", expected_account: str | None = None) -> dict[str, Any]:
    account = strategy_workbench.account_key()
    venue = get_edition().venue
    if not account or account.partition(":")[0] != venue:
        raise ValueError("Replay account unavailable for this edition")
    if expected_account is not None and account != expected_account:
        raise ValueError("Active account changed. Run preflight again.")
    ver = get_version(request.version_id)
    if str(ver.get("mode") or "") != ONLINE_STRATEGY_MODE:
        raise ValueError("AI Replay Lab requires a Pure-AI strategy version")
    if request.baseline_version_id:
        base_ver = get_version(request.baseline_version_id)
        if str(base_ver.get("mode") or "") != ONLINE_STRATEGY_MODE:
            raise ValueError("Baseline strategy version must be a Pure-AI strategy version")
    resolved = resolved_suite_version(ver, account) if ver.get("suite") else ver
    pinned_version = _sanitize_version(resolved)
    risk = _risk_snapshot()

    root = _dir()
    root.mkdir(parents=True, exist_ok=True)
    job_id = uuid4().hex
    path = root / f"{job_id}.json"
    total_arms = len(list(request.modes))
    row: dict[str, Any] = {
        "id": job_id,
        "account_scope": account,
        "actor": str(actor or ""),
        "status": "running",
        "request": request.model_dump(mode="json"),
        "venue": venue,
        "version_id": ver["id"],
        "version_name": ver.get("name") or ver["id"],
        "risk_snapshot": risk,
        "pinned_version": pinned_version,
        "progress": {"stage": "queued", "completed_arms": 0, "total_arms": total_arms},
        "created_at": int(time.time()),
        "worker_mode": "subprocess" if _should_run_in_subprocess() else "inprocess",
    }
    lease = _try_lease(root)
    if lease is None:
        raise LabBusy("Another AI attribution lab job is already running")

    def inprocess_worker() -> None:
        try:
            _execute_lab_job_on_disk(path)
        finally:
            lease.release()

    def subprocess_reaper(proc: subprocess.Popen[str]) -> None:
        try:
            rc = proc.wait()
            if rc != 0:
                try:
                    cur = json.loads(path.read_text(encoding="utf-8"))
                    if cur.get("status") == "running":
                        cur.update(
                            status="failed",
                            error=f"AI attribution subprocess exited with code {rc}",
                            finished_at=int(time.time()),
                        )
                        _atomic_write_json(path, cur)
                except Exception:
                    logger.exception("Failed updating crashed AI lab job %s", job_id)
        finally:
            lease.release()

    try:
        _atomic_write_json(path, row)
        initial = {k: v for k, v in row.items() if k not in {"risk_snapshot", "pinned_version"}}
        if _should_run_in_subprocess():
            child_env = env_snapshot()
            backend_root = str(ROOT)
            scripts_root = str(ROOT / "scripts")
            existing_pp = child_env.get("PYTHONPATH", "")
            child_env["PYTHONPATH"] = os.pathsep.join([p for p in (backend_root, scripts_root, existing_pp) if p])
            proc = subprocess.Popen(
                [sys.executable, "-m", "astra_backend.attribution.jobs", "--job-file", str(path)],
                cwd=backend_root,
                env=child_env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            # Once launched, only the worker owns the job file. A second
            # "queued" write can otherwise overwrite a fast terminal result.
            initial["worker_pid"] = proc.pid
            Thread(target=subprocess_reaper, args=(proc,), name="astra-ai-lab-reaper", daemon=True).start()
        else:
            Thread(target=inprocess_worker, name="astra-ai-lab-worker", daemon=True).start()
    except Exception:
        lease.release()
        raise
    return initial


def _main() -> int:
    parser = argparse.ArgumentParser(description="Isolated AstraQuant AI Attribution Lab worker")
    parser.add_argument("--job-file", required=True)
    args = parser.parse_args()
    _execute_lab_job_on_disk(Path(args.job_file))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
