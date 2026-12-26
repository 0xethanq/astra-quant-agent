"""网关存活判据（供看门狗 `gateway` 模式调用）。

通过校验进程存活与调度循环心跳文件新鲜度（`astra_gateway/worker.py::write_heartbeat`）
区分进程存在但主循环卡死的场景。

退出码：
- `0`: 健康（进程在且心跳在容忍窗口内）
- `1`: 进程不存在
- `2`: 心跳停更（stdout 输出已停更秒数）
- `3`: 心跳文件缺失或损坏

用法::

    python3 scripts/gateway_liveness.py                 # 默认路径与 90s 窗口
    python3 scripts/gateway_liveness.py --timeout 120 --heartbeat /app/data/.astra_gateway_heartbeat
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
import logging
_logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from astra_backend.config import env_int, resolve_data_dir

#: 默认心跳文件（与 `astra_gateway/worker.py::HEARTBEAT_FILE` 同址）。
DEFAULT_HEARTBEAT = resolve_data_dir(ROOT) / ".astra_gateway_heartbeat"

#: 进程判据：worker 的命令行里必含这段（`python3 -m astra_gateway.worker`）。
WORKER_CMD_FRAGMENT = "-m astra_gateway.worker"

#: 心跳容忍窗口（秒）。worker 主循环空闲时约 1 秒一轮，`scheduler.tick()` 把作业提交
#: 线程池后立即返回（交易子进程另有 `spec.timeout_seconds` 兜底），故 90s 停更即为真卡死。
DEFAULT_TIMEOUT_SECONDS = 90

EXIT_HEALTHY = 0
EXIT_NO_PROCESS = 1
EXIT_STALE = 2
EXIT_NO_HEARTBEAT = 3


def _owns_instance(entry: Path, heartbeat: Path) -> bool:
    """A worker keeps its instance lock open for its entire scheduling loop."""
    lock = heartbeat.with_name(".astra_gateway.lock")
    try:
        for fd in (entry / "fd").iterdir():
            try:
                if fd.samefile(lock):
                    return True
            except OSError as exc:
                _logger.debug("Gateway descriptor unavailable: %s", type(exc).__name__)
    except OSError as exc:
        _logger.debug("Cannot inspect gateway descriptors: %s", type(exc).__name__)
    return False


def _is_gateway_worker_cmd(args: list[bytes]) -> bool:
    return any(
        args[i : i + 2] == [b"-m", b"astra_gateway.worker"]
        for i in range(1, max(1, len(args) - 1))
    )


def find_worker_pid(fragment: str = WORKER_CMD_FRAGMENT, *, heartbeat: Path = DEFAULT_HEARTBEAT) -> int | None:
    """Limit production probes to the exact module and this data directory."""
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            args = (entry / "cmdline").read_bytes().split(b"\0")
        except OSError as exc:
            _logger.debug("Gateway command unavailable: %s", type(exc).__name__)
            continue
        if fragment != WORKER_CMD_FRAGMENT:
            if fragment in b" ".join(args).decode(errors="replace"):
                return int(entry.name)
        elif _is_gateway_worker_cmd(args) and _owns_instance(entry, heartbeat):
            return int(entry.name)
    return None


def heartbeat_age(path: Path) -> int | None:
    """心跳已停更多少秒；文件缺失/空/非数字时返回 None。"""
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw.isdigit():
        return None
    # 时钟回拨（NTP 校正）时 age 会是负数 —— 视为新鲜，不要因此去杀一个健康的 worker
    return max(0, int(time.time()) - int(raw))


def evaluate(*, heartbeat: Path = DEFAULT_HEARTBEAT, timeout: int = DEFAULT_TIMEOUT_SECONDS,
             fragment: str = WORKER_CMD_FRAGMENT) -> tuple[int, str]:
    """返回 (退出码, 人类可读原因)。"""
    pid = find_worker_pid(fragment, heartbeat=heartbeat)
    if pid is None:
        return EXIT_NO_PROCESS, "进程不存在"
    age = heartbeat_age(heartbeat)
    if age is None:
        return EXIT_NO_HEARTBEAT, f"心跳文件缺失或损坏（{heartbeat}）"
    if age > timeout:
        return EXIT_STALE, f"心跳停更（循环卡死，已 {age} 秒未更新，窗口 {timeout}s）"
    return EXIT_HEALTHY, f"健康（PID={pid}，心跳 {age}s 前）"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ASTRA 网关存活判据（退出码即语义）")
    parser.add_argument("--heartbeat", default=str(DEFAULT_HEARTBEAT))
    parser.add_argument("--timeout", type=int,
                        default=env_int("ASTRA_GATEWAY_LIVENESS_TIMEOUT_SECONDS",
                                        DEFAULT_TIMEOUT_SECONDS))
    parser.add_argument("--fragment", default=WORKER_CMD_FRAGMENT)
    parser.add_argument("--pid-only", action="store_true")
    args = parser.parse_args(argv)
    if args.pid_only:
        pid = find_worker_pid(heartbeat=Path(args.heartbeat))
        if pid is None:
            return EXIT_NO_PROCESS
        sys.stdout.write(f"{pid}\n")
        return EXIT_HEALTHY

    from astra_backend.logging_setup import get_stdout_logger

    code, reason = evaluate(heartbeat=Path(args.heartbeat), timeout=args.timeout,
                            fragment=args.fragment)
    # 原因走 stdout：由看门狗原样抄进日志，便于事后判"是进程死了还是循环卡死了"
    get_stdout_logger(__name__).info("%s", reason)
    return code


if __name__ == "__main__":
    sys.exit(main())
