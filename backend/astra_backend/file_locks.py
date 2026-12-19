"""跨进程文件锁。

多进程 RMW（读-改-写）同一个小 JSON 时，即使每次写都原子（mkstemp+replace），
「读最新→改→写最新」仍会互相覆盖丢更新（经典 lost update）。本模块提供与
scripts/evolution_shield._memory_lock、gateway worker 同路数的 flock 互斥，
锁文件与被保护文件同目录（.名字.lock），锁随内核自动释放，进程崩溃不留死锁。

用法（写者必须包整个 RMW，不能只包写那一半）：
from astra_backend.file_locks import file_lock
with file_lock(TARGET_JSON_PATH):
data = load(...)
...merge...
atomic_save(...)

可重入：同一线程重复进入同一目标文件**不会**死锁
（`flock` 对同一进程的不同 fd 也会互斥，嵌套调用会自锁）。层数计数归零才真正解锁，
因此「外层包装整个 RMW、内层 save 再包一次」是安全的。
"""
from __future__ import annotations

import errno
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, Iterator, Optional, Tuple
import logging
_logger = logging.getLogger(__name__)

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

_STATE = threading.local()
_WIN_LOCK_OFFSET = 1 << 20
_WIN_CONTENTION_ERRNOS = frozenset({errno.EACCES, errno.EDEADLK, 13, 36})
_PROCESS_LOCKS_GUARD = threading.Lock()
_PROCESS_LOCKS: Dict[str, threading.Lock] = {}


def _thread_gate(key: str) -> threading.Lock:
    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PROCESS_LOCKS[key] = lock
        return lock


def _lock_fd(fd: int, *, blocking: bool) -> bool:
    if fcntl is not None:
        flag = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            fcntl.flock(fd, flag)
            return True
        except BlockingIOError:
            return False
    if msvcrt is not None:
        while True:
            try:
                os.lseek(fd, _WIN_LOCK_OFFSET, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return True
            except OSError as exc:
                if not blocking and (isinstance(exc, PermissionError) or exc.errno in _WIN_CONTENTION_ERRNOS):
                    return False
                if blocking and (isinstance(exc, PermissionError) or exc.errno in _WIN_CONTENTION_ERRNOS):
                    time.sleep(0.01)
                    continue
                raise
    return True


def _unlock_fd(fd: int) -> None:
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return
    if msvcrt is not None:
        os.lseek(fd, _WIN_LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


def _held() -> Dict[str, int]:
    held = getattr(_STATE, "held", None)
    if held is None:
        held = {}
        _STATE.held = held
    return held


def _lock_path(target_file: str | os.PathLike[str]) -> Tuple[Path, str]:
    p = Path(str(target_file))
    lock_path = p.with_name("." + p.name + ".lock")
    return lock_path, str(lock_path)


class NonBlockingFileLock:
    """Cross-platform non-blocking exclusive file lock (POSIX flock / Windows msvcrt)."""

    def __init__(self, lock_path: str | os.PathLike[str], *, mode: int = 0o600) -> None:
        self.lock_path = Path(str(lock_path))
        self.mode = mode
        self._fd: Optional[int] = None

    @property
    def acquired(self) -> bool:
        return self._fd is not None

    def try_acquire(self) -> bool:
        if self._fd is not None:
            return True
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_RDWR | os.O_CREAT, self.mode)
        try:
            if not _lock_fd(fd, blocking=False):
                os.close(fd)
                return False
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd
        return True

    def write_text(self, text: str) -> None:
        if self._fd is None:
            raise RuntimeError("Cannot write PID/metadata to an unacquired lock")
        os.lseek(self._fd, 0, os.SEEK_SET)
        os.ftruncate(self._fd, 0)
        os.write(self._fd, text.encode("utf-8"))
        try:
            os.fsync(self._fd)
        except OSError as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)

    def release(self) -> None:
        fd = self._fd
        self._fd = None
        if fd is None:
            return
        try:
            _unlock_fd(fd)
        except OSError as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
        try:
            os.close(fd)
        except OSError as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)

    def __enter__(self) -> "NonBlockingFileLock":
        return self

    def __exit__(self, *args: object) -> None:
        self.release()


@contextmanager
def try_file_lock(lock_path: str | os.PathLike[str], *, mode: int = 0o600) -> Iterator[Optional[NonBlockingFileLock]]:
    """Context manager attempting a non-blocking exclusive lock; yields lock object or None."""
    lock = NonBlockingFileLock(lock_path, mode=mode)
    if not lock.try_acquire():
        yield None
        return
    try:
        yield lock
    finally:
        lock.release()


def is_file_locked(lock_path: str | os.PathLike[str]) -> bool:
    """Probe whether another process/handle currently holds an exclusive lock on `lock_path`."""
    p = Path(str(lock_path))
    if not p.exists():
        return False
    try:
        probe = NonBlockingFileLock(p)
        if probe.try_acquire():
            probe.release()
            return False
        return True
    except OSError:
        return False


@contextmanager
def file_lock(target_file: str | os.PathLike[str]) -> Iterator[None]:
    """对 target_file 的 RMW 取进程间互斥锁（阻塞式、同线程可重入）。"""
    lock_path, key = _lock_path(target_file)
    held = _held()
    if held.get(key):
        # 已持有：只加层数，不再加锁（否则同一线程二次加锁会阻塞自己）
        held[key] += 1
        try:
            yield
        finally:
            held[key] -= 1
        return
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    gate = _thread_gate(key)
    with gate:
        fd = os.open(key, os.O_RDWR | os.O_CREAT, 0o600)
        held[key] = 1
        try:
            _lock_fd(fd, blocking=True)
            try:
                yield
            finally:
                try:
                    _unlock_fd(fd)
                except OSError as exc:
                    _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
        finally:
            held.pop(key, None)
            try:
                os.close(fd)
            except OSError as exc:
                _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)


def lock_is_held(target_file: str | os.PathLike[str]) -> bool:
    """当前线程是否已持有该目标文件的锁（测试与断言用）。"""
    _, key = _lock_path(target_file)
    return bool(_held().get(key))
