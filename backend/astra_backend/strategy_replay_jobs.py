"""Persistent replay reports and an exclusive worker lease per AstraQuant instance."""
from __future__ import annotations

import fcntl
import json
import logging
import os
from pathlib import Path
import re
from threading import Thread
import time
from uuid import uuid4

from astra_backend.editions import get_edition
from astra_backend.policy.io import _atomic_write_json
from astra_backend.strategy_replay import ReplayRequest, run_strategy_replay
from astra_backend.strategy_workbench import ROOT, get_version
from astra_backend.trading_settings import config_path

logger = logging.getLogger(__name__)


class ReplayBusy(ValueError):
    """A replay job is already using this instance's worker."""


def _dir() -> Path:
    return config_path(ROOT).parent / "strategy_replays"


def _try_lease(root: Path) -> int | None:
    root.mkdir(parents=True, exist_ok=True)
    fd = os.open(root / ".worker.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except OSError:
        os.close(fd)
        raise
    return fd


def get_replay_job(job_id: str) -> dict:
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise ValueError("Replay job not found")
    root = _dir()
    path = root / f"{job_id}.json"
    if not path.is_file():
        raise ValueError("Replay job not found")
    row = json.loads(path.read_text(encoding="utf-8"))
    if row["status"] == "running" and (lease := _try_lease(root)) is not None:
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
            if row["status"] == "running":
                row.update(status="interrupted", error="The replay worker stopped before completing this job")
                _atomic_write_json(path, row)
        finally:
            os.close(lease)
    return row


def list_replay_jobs() -> list[dict]:
    paths = sorted(_dir().glob("*.json"), key=lambda path: path.stat().st_mtime, reverse=True)[:20]
    return [{key: value for key, value in get_replay_job(path.stem).items() if key != "report"} for path in paths]


def _risk_snapshot() -> dict:
    from scripts.risk_constants import max_initial_entry_risk_r, trading_parameter as param

    return {
        "min_rr": float(param("ASTRA_MIN_RISK_REWARD")), "max_rr": float(param("ASTRA_MAX_RISK_REWARD")),
        "max_positions": int(param("ASTRA_MAX_CONCURRENT_POSITIONS")),
        "max_direction": int(param("ASTRA_MAX_SAME_DIRECTION_POSITIONS")),
        "max_portfolio_open_r": float(param("ASTRA_MAX_PORTFOLIO_OPEN_RISK_R")),
        "max_initial_entry_r": max_initial_entry_risk_r(),
        "margin_ratio": float(param("ASTRA_MAX_MARGIN_EQUITY_RATIO")),
        "leverage": float(param("ASTRA_MAX_LEVERAGE")),
        "risk_usdt": float(param("ASTRA_MAX_RISK_PER_TRADE_USDT")),
    }


def start_replay_job(request: ReplayRequest) -> dict:
    for version_id in request.version_ids:
        get_version(version_id)
    venue = get_edition().venue
    risk = _risk_snapshot()
    root = _dir()
    job_id = uuid4().hex
    path = root / f"{job_id}.json"
    row = {"id": job_id, "status": "running", "request": request.model_dump(mode="json"),
           "venue": venue, "created_at": int(time.time()), "steps": 0}
    lease = _try_lease(root)
    if lease is None:
        raise ReplayBusy("Another replay is already running")

    def worker():
        def progress(step):
            row["steps"] = step
            _atomic_write_json(path, row)

        try:
            report = run_strategy_replay(request, venue=venue, risk=risk, progress=progress)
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
                os.close(lease)

    try:
        _atomic_write_json(path, row)
        initial = dict(row)
        Thread(target=worker, name="astra-strategy-replay", daemon=True).start()
    except Exception:
        os.close(lease)
        raise
    return initial
