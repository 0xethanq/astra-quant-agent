"""Single-owner process supervisor for the ASTRA Gateway worker."""
from __future__ import annotations
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
import logging
_logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
from astra_gateway.pidfile import PID_FILE, process_running  # noqa: E402  (唯一定义处：pidfile.py)
try:
    from astra_backend.data_paths import resolve_data_dir as _resolve_data_dir
    LOCK_FILE = _resolve_data_dir(ROOT) / ".astra_gateway.lock"
except Exception:
    LOCK_FILE = ROOT / "data" / ".astra_gateway.lock"
LOG_FILE = ROOT / "logs" / "astra_gateway_supervisor.log"
_REAL_OS_KILL = os.kill
_stop = threading.Event()
_thread: threading.Thread | None = None
_owned_pid = 0
_owned_proc: subprocess.Popen | None = None


def _alive(pid: int) -> bool:
    if pid <= 0: return False
    if sys.platform == "win32" and os.kill is _REAL_OS_KILL:
        return process_running(pid)
    try: os.kill(pid, 0); return True
    except OSError: return False


def _is_gateway_worker(pid: int) -> bool:
    if not _alive(pid): return False
    try:
        cmdline=(Path("/proc")/str(pid)/"cmdline").read_bytes().replace(b"\0",b" ").decode(errors="replace")
    except OSError: return False
    if "astra_gateway.worker" not in cmdline: return False
    try:
        return (Path("/proc")/str(pid)/"cwd").resolve() == ROOT.resolve()
    except OSError:
        # 跨进程 readlink /proc/pid/cwd 在非 ptrace 权限下 EACCES（沙箱继承/
        # 跨用户）——降级 cmdline-only 判定：flock 单持有者保证收养/探活语义
        # 安全（本主机单 checkout，不存在同名他仓 worker 歧义）。
        return True


def current_pid() -> int:
    try: pid=int(PID_FILE.read_text(encoding="utf-8").strip())
    except (OSError,ValueError): return 0
    if _is_gateway_worker(pid): return pid
    try: PID_FILE.unlink(missing_ok=True)
    except OSError as exc:
        _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
    return 0


def _lock_held() -> bool:
    """进程锁探针：锁与持锁进程同生共死，是唯一的「有没有活体 worker」真相
    （PID 文件只是缓存提示，可能漂移）。能拿到 NB 锁 = 无活体持有者。"""
    if not LOCK_FILE.exists():
        return False
    try:
        probe = LOCK_FILE.open("a", encoding="utf-8")
    except OSError:
        return False
    try:
        try:
            import fcntl
        except ImportError:
            fcntl = None  # type: ignore[assignment]
        if fcntl is not None:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return False
            except BlockingIOError:
                return True
            finally:
                try:
                    fcntl.flock(probe, fcntl.LOCK_UN)
                except OSError as exc:
                    _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
        else:
            from astra_backend.file_locks import _lock_fd, _unlock_fd
            if not _lock_fd(probe.fileno(), blocking=False):
                return True
            try:
                _unlock_fd(probe.fileno())
            except OSError as exc:
                _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            return False
    finally:
        probe.close()


def _find_live_worker_pid() -> int:
    """扫 /proc 收养活体 worker 真身（取启动最早者，排除刚 spawn 的将死子进程）。"""
    best_pid, best_start = 0, None
    try:
        entries = os.listdir("/proc")
    except OSError:
        return 0
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == os.getpid() or not _is_gateway_worker(pid):
            continue
        try:
            stat_raw = (Path("/proc")/entry/"stat").read_text()
            fields = stat_raw.rsplit(")", 1)[-1].split()
            start = int(fields[19])  # starttime（jiffies）：越小越老=真身
        except (OSError, IndexError, ValueError) as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            continue
        if best_start is None or start < best_start:
            best_pid, best_start = pid, start
    return best_pid


def ensure_worker() -> int:
    global _owned_pid, _owned_proc
    if _owned_proc is not None and _owned_proc.poll() is not None:
        _owned_proc = None
        _owned_pid = 0
    pid = current_pid()
    if pid: return pid
    if _owned_pid and _is_gateway_worker(_owned_pid):
        return _owned_pid  # 亲生子已活但尚未写完自注册：不重复 spawn
    # 以文件锁作为唯一真相：锁被持有则收养 /proc 中真实 Worker，否则 spawn 并由子进程自登记 PID
    if _lock_held():
        live = _find_live_worker_pid()
        if live:
            try:
                PID_FILE.write_text(str(live), encoding="utf-8")
                os.chmod(PID_FILE, 0o600)
            except OSError as exc:
                _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            _owned_pid = 0  # 非本 supervisor 亲生子：不接管、不杀掉
            return live
        return 0  # 锁被占但真身不可辨（临界窗口）：本轮不动，下 tick 再探
    LOG_FILE.parent.mkdir(parents=True,exist_ok=True)
    with LOG_FILE.open("a",encoding="utf-8") as log:
        process=subprocess.Popen([sys.executable,"-m","astra_gateway.worker"],cwd=ROOT,stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT)
    _owned_proc=process
    _owned_pid=process.pid
    return process.pid


def _run() -> None:
    backoff = 10.0
    while not _stop.is_set():
        try:
            prev_pid = _owned_pid
            pid = ensure_worker()
            # 正常存活（PID 未变）则复位退避；反复崩溃拉起则指数退避防重启风暴
            if pid and pid == prev_pid:
                backoff = 10.0
            elif pid and prev_pid and pid != prev_pid:
                backoff = min(60.0, backoff * 1.5)
        except Exception as exc:
            _logger.warning("Gateway supervisor ensure_worker failed: %s", exc)
            backoff = min(60.0, backoff * 1.5)
        _stop.wait(backoff)


def start_supervisor() -> None:
    global _thread
    if _thread and _thread.is_alive(): return
    _stop.clear(); ensure_worker(); _thread=threading.Thread(target=_run,name="astra-gateway-supervisor",daemon=True); _thread.start()


def stop_supervisor() -> None:
    global _owned_pid, _owned_proc
    _stop.set()
    pid=_owned_pid
    proc=_owned_proc
    if pid and _is_gateway_worker(pid):
        try: os.kill(pid,signal.SIGTERM)
        except OSError as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
        if proc is not None and proc.pid == pid:
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=3)
                except OSError as exc:
                    _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
        else:
            deadline=time.time()+8
            while _alive(pid) and time.time()<deadline: time.sleep(.1)
            if _alive(pid):
                try: os.kill(pid, signal.SIGKILL)
                except OSError as exc:
                    _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
    elif proc is not None:
        try:
            proc.poll()
        except OSError as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
    if pid and not _alive(pid):
        try: PID_FILE.unlink(missing_ok=True)
        except OSError as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
    _owned_pid=0
    _owned_proc=None
