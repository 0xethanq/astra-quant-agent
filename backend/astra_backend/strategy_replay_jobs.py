"""Persistent replay reports and an exclusive isolated worker process per AstraQuant instance."""
from __future__ import annotations

import argparse
import copy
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
from astra_backend.config import env_snapshot, env_str
from astra_backend.editions import get_edition
from astra_backend.file_locks import NonBlockingFileLock
from astra_backend.policy.io import _atomic_write_json
from astra_backend.strategy_replay import ReplayRequest, run_replay_preflight, run_strategy_replay
from astra_backend.strategy_workbench import ROOT, get_account_risk_overrides, get_version
from astra_backend.strategy_workbench_risk import resolved_suite_version
from astra_backend.trading_settings import config_path

logger = logging.getLogger(__name__)
_ORIG_RUN_STRATEGY_REPLAY = run_strategy_replay


class ReplayBusy(ValueError):
    """A replay job is already using this instance's worker."""


def _dir() -> Path:
    return config_path(ROOT).parent / "strategy_replays"


def _try_lease(root: Path) -> NonBlockingFileLock | None:
    lock = NonBlockingFileLock(root / ".worker.lock")
    if not lock.try_acquire():
        return None
    return lock


def get_replay_job(job_id: str) -> dict:
    row = _read_account_job(job_id, strategy_workbench.account_key())
    if row is None:
        raise ValueError("Replay job not found")
    return {k: v for k, v in row.items()
            if k not in {"risk_snapshot", "account_risk_overrides_snapshot", "pinned_versions"}}


def read_review_job(job_id: str, account: str) -> dict:
    """Read a single owned job without changing abandoned worker state."""
    row = _read_account_job(job_id, account, recover=False)
    if row is None or row.get("id") != job_id:
        raise ValueError("Replay job not found")
    return row


def _read_account_job(job_id: str, account: str, *, recover: bool = True) -> dict | None:
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise ValueError("Replay job not found")
    root = _dir()
    path = root / f"{job_id}.json"
    if not path.is_file():
        raise ValueError("Replay job not found")
    row = json.loads(path.read_text(encoding="utf-8"))
    # Unscoped legacy jobs stay on disk. Never infer ownership from venue alone.
    if not account or row.get("account_scope") != account:
        return None
    if recover and row["status"] == "running" and (lease := _try_lease(root)) is not None:
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
            if row.get("account_scope") != account:
                return None
            if row["status"] == "running":
                row.update(status="interrupted", error="The replay worker stopped before completing this job")
                _atomic_write_json(path, row)
        finally:
            lease.release()
    return row


def list_replay_jobs(*, limit: int = 20) -> list[dict]:
    account = strategy_workbench.account_key()
    paths = sorted(_dir().glob("*.json"), key=lambda path: path.stat().st_mtime, reverse=True)[:100]
    jobs = []
    for path in paths:
        row = _read_account_job(path.stem, account)
        if row is None:
            continue
        jobs.append({
            key: value for key, value in row.items()
            if key not in {"report", "pinned_versions", "risk_snapshot", "account_risk_overrides_snapshot"}
        })
        if len(jobs) >= max(1, min(limit, 20)):
            break
    return jobs


def _risk_snapshot() -> dict:
    from scripts.risk_constants import max_initial_entry_risk_r, trading_parameter as param

    return {
        "min_rr": float(param("ASTRA_MIN_RISK_REWARD")), "max_rr": float(param("ASTRA_MAX_RISK_REWARD")),
        "max_positions": int(param("ASTRA_MAX_CONCURRENT_POSITIONS")),
        "max_direction": int(param("ASTRA_MAX_SAME_DIRECTION_POSITIONS")),
        "max_portfolio_open_r": float(param("ASTRA_MAX_PORTFOLIO_OPEN_RISK_R")),
        "max_initial_entry_r": max_initial_entry_risk_r(),
        "margin_ratio": float(param("ASTRA_MAX_MARGIN_EQUITY_RATIO")),
        "min_leverage": float(param("ASTRA_MIN_LEVERAGE")),
        "leverage": float(param("ASTRA_MAX_LEVERAGE")),
        "risk_usdt": float(param("ASTRA_MAX_RISK_PER_TRADE_USDT")),
    }


def _sanitize_pinned_version(version: dict[str, Any]) -> dict[str, Any]:
    """Deep-copy a version snapshot for replay execution, stripping any secret credentials."""
    snap = copy.deepcopy(version)
    binding = snap.get("model_binding")
    if isinstance(binding, dict):
        for secret_key in ("api_key", "secret", "passphrase", "token"):
            binding.pop(secret_key, None)
    return snap


def _pin_versions_for_account(version_ids: list[str], account: str) -> dict[str, dict[str, Any]]:
    pinned: dict[str, dict[str, Any]] = {}
    for vid in version_ids:
        if vid in pinned:
            continue
        ver = get_version(vid)
        resolved = resolved_suite_version(ver, account) if ver.get("suite") else ver
        pinned[vid] = _sanitize_pinned_version(resolved)
    return pinned


def _invoke_replay(
    request: ReplayRequest,
    *,
    venue: str,
    risk: dict[str, Any],
    progress: Any,
    account_scope: str | None = None,
    pinned_versions: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"venue": venue, "risk": risk, "progress": progress}
    try:
        params = inspect.signature(run_strategy_replay).parameters
    except (TypeError, ValueError):
        params = {}
    if "account_scope" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        kwargs["account_scope"] = account_scope
    if "pinned_versions" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        kwargs["pinned_versions"] = pinned_versions
    return run_strategy_replay(request, **kwargs)


def preflight_replay_request(request: ReplayRequest) -> dict[str, Any]:
    """Run zero-token replay preflight bound to the current active account."""
    account = strategy_workbench.account_key()
    venue = get_edition().venue
    if not account or account.partition(":")[0] != venue:
        raise ValueError("Replay account unavailable for this edition")
    risk = _risk_snapshot()
    return run_replay_preflight(request, venue=venue, risk=risk, account_scope=account)


def _execute_job_on_disk(job_path: Path) -> None:
    """Execute one persisted replay job JSON payload inside the current process."""
    row = json.loads(job_path.read_text(encoding="utf-8"))
    request = ReplayRequest.model_validate(row["request"])
    venue = str(row.get("venue") or get_edition().venue)
    risk = row.get("risk_snapshot") or _risk_snapshot()
    account_scope = row.get("account_scope")
    pinned_versions = row.get("pinned_versions") if isinstance(row.get("pinned_versions"), dict) else None

    def progress(step: int) -> None:
        row["steps"] = step
        _atomic_write_json(job_path, row)

    try:
        report = _invoke_replay(
            request,
            venue=venue,
            risk=risk,
            progress=progress,
            account_scope=account_scope,
            pinned_versions=pinned_versions,
        )
        row.update(status="completed", report=report)
    except ValueError as exc:
        row.update(status="failed", error=str(exc))
    except Exception:
        logger.exception("Strategy replay %s failed", row.get("id"))
        row.update(status="failed", error="Replay worker failed. See backend logs.")
    finally:
        row["finished_at"] = int(time.time())
        _atomic_write_json(job_path, row)


def _should_run_in_subprocess() -> bool:
    """Use isolated child process unless unit tests monkeypatched run_strategy_replay or opted into in-process."""
    return run_strategy_replay is _ORIG_RUN_STRATEGY_REPLAY and env_str("ASTRA_REPLAY_INPROCESS") != "1"


def start_replay_job(request: ReplayRequest, *, actor: str = "") -> dict:
    account = strategy_workbench.account_key()
    venue = get_edition().venue
    if not account or account.partition(":")[0] != venue:
        raise ValueError("Replay account unavailable for this edition")
    pinned_versions = _pin_versions_for_account(request.version_ids, account)
    request.validate_news_versions([pinned_versions[vid] for vid in request.version_ids])
    risk = _risk_snapshot()
    account_overrides = get_account_risk_overrides(account)
    root = _dir()
    job_id = uuid4().hex
    path = root / f"{job_id}.json"
    row = {
        "id": job_id,
        "account_scope": account,
        "actor": str(actor or ""),
        "status": "running",
        "request": request.model_dump(mode="json"),
        "venue": venue,
        "risk_snapshot": risk,
        "account_risk_overrides_snapshot": account_overrides,
        "pinned_versions": pinned_versions,
        "created_at": int(time.time()),
        "steps": 0,
        "worker_mode": "subprocess" if _should_run_in_subprocess() else "inprocess",
    }
    lease = _try_lease(root)
    if lease is None:
        raise ReplayBusy("Another replay is already running")

    def inprocess_worker() -> None:
        def progress(step):
            row["steps"] = step
            _atomic_write_json(path, row)

        try:
            report = _invoke_replay(
                request,
                venue=venue,
                risk=risk,
                progress=progress,
                account_scope=account,
                pinned_versions=pinned_versions,
            )
            row.update(status="completed", report=report)
        except ValueError as exc:
            row.update(status="failed", error=str(exc))
        except Exception:
            logger.exception("Strategy replay %s failed", job_id)
            row.update(status="failed", error="Replay worker failed. See backend logs.")
        finally:
            try:
                row["finished_at"] = int(time.time())
                _atomic_write_json(path, row)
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
                            error=f"Replay subprocess exited with code {rc}",
                            finished_at=int(time.time()),
                        )
                        _atomic_write_json(path, cur)
                except Exception:
                    logger.exception("Failed updating crashed replay job %s", job_id)
        finally:
            lease.release()

    try:
        _atomic_write_json(path, row)
        initial = {
            k: v for k, v in row.items()
            if k not in {"risk_snapshot", "account_risk_overrides_snapshot", "pinned_versions"}
        }
        if _should_run_in_subprocess():
            child_env = env_snapshot()
            backend_root = str(ROOT)
            scripts_root = str(ROOT / "scripts")
            existing_pp = child_env.get("PYTHONPATH", "")
            parts = [p for p in (backend_root, scripts_root, existing_pp) if p]
            child_env["PYTHONPATH"] = os.pathsep.join(parts)
            proc = subprocess.Popen(
                [sys.executable, "-m", "astra_backend.strategy_replay_jobs", "--job-file", str(path)],
                cwd=backend_root,
                env=child_env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            row["worker_pid"] = proc.pid
            initial["worker_pid"] = proc.pid
            _atomic_write_json(path, row)
            Thread(target=subprocess_reaper, args=(proc,), name="astra-strategy-replay-reaper", daemon=True).start()
        else:
            Thread(target=inprocess_worker, name="astra-strategy-replay", daemon=True).start()
    except Exception:
        lease.release()
        raise
    return initial


def _main() -> int:
    parser = argparse.ArgumentParser(description="Isolated AstraQuant replay worker")
    parser.add_argument("--job-file", required=True)
    args = parser.parse_args()
    _execute_job_on_disk(Path(args.job_file))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
