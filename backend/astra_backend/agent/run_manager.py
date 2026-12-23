"""Server-side independent background run manager for Agent chat sessions.

Decouples LLM inference from the HTTP connection lifecycle so tab switches,
page reloads, and transient network drops can reconnect to a running stream.
Supports concurrent runs across different sessions and clean cancellation.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

_logger = logging.getLogger(__name__)

HEARTBEAT_INTERVAL_SECONDS = 15.0
MAX_RETAINED_RUNS = 64
MAX_EVENTS_PER_RUN = 1500
RUN_RETENTION_SECONDS = 600.0


@dataclass
class AgentRun:
    run_id: str
    session_id: str
    actor: str
    status: str = "running"  # running | completed | cancelled | error
    started_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None
    error: str = ""
    events: List[Dict[str, Any]] = field(default_factory=list)
    subscribers: List[asyncio.Queue[Optional[Dict[str, Any]]]] = field(default_factory=list)
    task: Optional[asyncio.Task[None]] = None
    cancel_requested: bool = False
    seq: int = 0

    def public_meta(self) -> Dict[str, Any]:
        return {
            "run_id": self.run_id,
            "session_id": self.session_id,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "error": self.error,
            "seq": self.seq,
            "cancel_requested": self.cancel_requested,
        }


class AgentRunManager:
    """In-process async coordinator for detached Agent chat runs."""

    def __init__(self) -> None:
        self._runs: Dict[str, AgentRun] = {}
        self._active_by_session: Dict[str, str] = {}
        self._latest_by_session: Dict[str, str] = {}

    def _prune_old_runs(self) -> None:
        now = time.time()
        removable = [
            rid
            for rid, run in self._runs.items()
            if run.status != "running"
            and run.finished_at is not None
            and (now - run.finished_at) > RUN_RETENTION_SECONDS
        ]
        for rid in removable:
            run = self._runs.pop(rid, None)
            if run and self._latest_by_session.get(run.session_id) == rid:
                self._latest_by_session.pop(run.session_id, None)

        if len(self._runs) > MAX_RETAINED_RUNS:
            finished = sorted(
                (r for r in self._runs.values() if r.status != "running"),
                key=lambda r: r.finished_at or r.started_at,
            )
            for run in finished[: max(0, len(self._runs) - MAX_RETAINED_RUNS)]:
                self._runs.pop(run.run_id, None)
                if self._latest_by_session.get(run.session_id) == run.run_id:
                    self._latest_by_session.pop(run.session_id, None)

    def get_active_run(self, session_id: str) -> Optional[AgentRun]:
        rid = self._active_by_session.get(session_id)
        if not rid:
            return None
        run = self._runs.get(rid)
        if run and run.status == "running":
            return run
        self._active_by_session.pop(session_id, None)
        return None

    def get_latest_run(self, session_id: str) -> Optional[AgentRun]:
        active = self.get_active_run(session_id)
        if active:
            return active
        rid = self._latest_by_session.get(session_id)
        return self._runs.get(rid) if rid else None

    def active_session_ids(self) -> Dict[str, str]:
        out: Dict[str, str] = {}
        for sid, rid in list(self._active_by_session.items()):
            run = self._runs.get(rid)
            if run and run.status == "running":
                out[sid] = rid
            else:
                self._active_by_session.pop(sid, None)
        return out

    def _emit(self, run: AgentRun, event: Dict[str, Any]) -> None:
        run.seq += 1
        stamped = {**event, "_seq": run.seq, "run_id": run.run_id}
        if len(run.events) < MAX_EVENTS_PER_RUN:
            run.events.append(stamped)
        for q in list(run.subscribers):
            try:
                q.put_nowait(stamped)
            except asyncio.QueueFull:
                _logger.debug("Dropped live SSE event for slow subscriber on run %s", run.run_id)

    def _finish_subscribers(self, run: AgentRun) -> None:
        for q in list(run.subscribers):
            try:
                q.put_nowait(None)
            except asyncio.QueueFull:
                _logger.debug("Subscriber queue full while closing run %s", run.run_id)

    def start_run(
        self,
        session_id: str,
        actor: str,
        coro_factory: Callable[[], AsyncIterator[Dict[str, Any]]],
    ) -> AgentRun:
        self._prune_old_runs()
        existing = self.get_active_run(session_id)
        if existing is not None:
            return existing

        run_id = f"run_{uuid.uuid4().hex[:12]}"
        run = AgentRun(run_id=run_id, session_id=session_id, actor=actor)
        self._runs[run_id] = run
        self._active_by_session[session_id] = run_id
        self._latest_by_session[session_id] = run_id

        async def _runner() -> None:
            self._emit(run, {"type": "run_started", "run": run.public_meta()})
            saw_error = False
            try:
                async for ev in coro_factory():
                    if ev.get("type") == "error":
                        saw_error = True
                        run.error = str(ev.get("error") or "")
                    self._emit(run, ev)
                run.status = "cancelled" if run.cancel_requested else ("error" if saw_error else "completed")
            except asyncio.CancelledError:
                run.cancel_requested = True
                run.status = "cancelled"
                _logger.info("Agent run %s for session %s cancelled", run.run_id, run.session_id)
            except Exception as exc:
                run.status = "error"
                run.error = str(exc)
                _logger.warning("Agent run %s failed: %s", run.run_id, exc)
                self._emit(run, {"type": "error", "error": str(exc)})
            finally:
                run.finished_at = time.time()
                if self._active_by_session.get(run.session_id) == run.run_id:
                    self._active_by_session.pop(run.session_id, None)
                self._emit(run, {"type": "run_finished", "run": run.public_meta()})
                self._finish_subscribers(run)

        run.task = asyncio.create_task(_runner(), name=f"agent-run-{run_id}")
        return run

    async def cancel_run(self, session_id: str) -> Optional[Dict[str, Any]]:
        run = self.get_active_run(session_id)
        if run is None:
            return None
        run.cancel_requested = True
        if run.task is not None and not run.task.done():
            run.task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(run.task), timeout=5.0)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                _logger.debug("Wait for cancelled run %s timed out or cancelled", run.run_id)
        return run.public_meta()

    async def subscribe(
        self,
        run: AgentRun,
        *,
        after_seq: int = 0,
        heartbeat_interval: float = HEARTBEAT_INTERVAL_SECONDS,
    ) -> AsyncIterator[Dict[str, Any]]:
        queue: asyncio.Queue[Optional[Dict[str, Any]]] = asyncio.Queue(maxsize=512)
        # Register before replaying so no event is missed between replay and live tail
        run.subscribers.append(queue)
        replayed_seq = after_seq
        try:
            for ev in list(run.events):
                ev_seq = int(ev.get("_seq") or 0)
                if ev_seq > after_seq:
                    replayed_seq = max(replayed_seq, ev_seq)
                    yield ev
            if run.status != "running":
                return
            while True:
                try:
                    ev = await asyncio.wait_for(queue.get(), timeout=heartbeat_interval)
                except asyncio.TimeoutError:
                    yield {"type": "heartbeat", "ts": time.time(), "run_id": run.run_id}
                    if run.status != "running":
                        break
                    continue
                if ev is None:
                    break
                ev_seq = int(ev.get("_seq") or 0)
                if ev_seq <= replayed_seq:
                    continue
                replayed_seq = ev_seq
                yield ev
        finally:
            if queue in run.subscribers:
                run.subscribers.remove(queue)


_GLOBAL_RUN_MANAGER = AgentRunManager()


def get_run_manager() -> AgentRunManager:
    return _GLOBAL_RUN_MANAGER
