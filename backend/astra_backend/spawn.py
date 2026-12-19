"""使用当前 Python 解释器（sys.executable）运行子脚本并在非零退出时记录日志。"""
from __future__ import annotations

import subprocess
import sys
from typing import Any, Optional

from astra_backend.logging_setup import get_stdout_logger

_out_log = get_stdout_logger(__name__)


def run_script(script: Any, *, timeout: int = 20, label: Optional[str] = None,
               env: Optional[dict] = None) -> subprocess.CompletedProcess:
    """执行一个 Python 脚本并返回 CompletedProcess（可显式传入 env 快照以避免后台线程竞态）。"""
    cp = subprocess.run([sys.executable, str(script)],
                        capture_output=True, text=True, timeout=timeout, env=env)
    if cp.returncode != 0:
        err = (cp.stderr or cp.stdout or "").strip().replace("\n", " / ")[:200]
        _out_log.warning("[spawn] %s 退出码 %s：%s", label or script, cp.returncode, err or "无输出")
    return cp
