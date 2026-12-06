"""可重入本地文件锁兜底实现（仅依赖标准库，供独立脚本兜底使用）。"""

from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

__all__ = ["local_file_lock", "lock_is_held"]

_STATE = threading.local()
_FALLBACK_GUARD = threading.Lock()
_FALLBACK_LOCKS: Dict[str, threading.Lock] = {}


def _held() -> Dict[str, int]:
    held = getattr(_STATE, "held", None)
    if held is None:
        held = {}
        _STATE.held = held
    return held


def _lock_path(target_file) -> str:
    p = Path(str(target_file))
    return str(p.with_name("." + p.name + ".lock"))


def _thread_gate(key: str) -> threading.Lock:
    with _FALLBACK_GUARD:
        lock = _FALLBACK_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _FALLBACK_LOCKS[key] = lock
        return lock


@contextmanager
def local_file_lock(target_file) -> Iterator[None]:
    """对 `target_file` 的 RMW 取**进程内 + 跨进程**互斥（阻塞式、同线程可重入）。

    ⚠️ 语义必须与 `astra_backend.file_locks.file_lock` 保持一致 ——
    调用方在两者之间无条件切换（后者 import 失败就退到本函数），
    任何语义差异都会让"退化路径"变成另一种行为。
    """
    key = _lock_path(target_file)
    held = _held()
    if held.get(key):
        # 已持有：只加层数，不再加锁（否则同一线程二次加锁会阻塞自己）
        held[key] += 1
        try:
            yield
        finally:
            held[key] -= 1
        return
    lock_dir = os.path.dirname(key)
    if lock_dir:
        os.makedirs(lock_dir, exist_ok=True)
    gate = _thread_gate(key)
    with gate:
        fd = os.open(key, os.O_RDWR | os.O_CREAT, 0o600)
        held[key] = 1
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            held.pop(key, None)
            os.close(fd)


def lock_is_held(target_file) -> bool:
    """当前线程是否已持有该目标文件的锁（测试与断言用）。"""
    return bool(_held().get(_lock_path(target_file)))
