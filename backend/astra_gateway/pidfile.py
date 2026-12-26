"""网关进程 PID 文件定义与原子读取助手（read_pid / process_running；无权限按未运行处理）。"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Union

ROOT = Path(__file__).resolve().parents[1]
try:
    from astra_backend.data_paths import resolve_data_dir as _resolve_data_dir
    PID_FILE = _resolve_data_dir(ROOT) / "astra_gateway.pid"
except Exception:
    PID_FILE = ROOT / "data" / "astra_gateway.pid"
_REAL_OS_KILL = os.kill

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _STILL_ACTIVE = 259
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=False)
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

__all__ = ["PID_FILE", "read_pid", "process_running"]


def read_pid(path: Union[str, Path, None] = None) -> int:
    """读取 pid；任何失败都返回 0（只读一次，无 TOCTOU 窗口）。"""
    target = PID_FILE if path is None else path
    try:
        text = Path(target).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError, ValueError):
        return 0
    return int(text) if text.isdigit() else 0


def _win32_process_running(pid: int) -> bool:
    """Windows 探活：避免 `os.kill(pid, 0)` 误发 `CTRL_C_EVENT` 中断整个控制台。"""
    if pid <= 0:
        return False
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        exit_code = wintypes.DWORD()
        if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return exit_code.value == _STILL_ACTIVE
    finally:
        _kernel32.CloseHandle(handle)


def process_running(pid: int) -> bool:
    """`os.kill(pid, 0)` 探活；pid 为 0 或信号失败（含无权限）一律 False。"""
    if not pid:
        return False
    if sys.platform == "win32" and os.kill is _REAL_OS_KILL:
        return _win32_process_running(pid)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False
