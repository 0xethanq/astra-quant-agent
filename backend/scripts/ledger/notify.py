"""台账同步后的新平仓通知。

在多进程调用与分批平仓改写场景下，借助 `data/close_notify_state.json` 做跨进程去重，
并在持仓仍有未结清余仓时暂缓推送部分平仓行；去重集读取失败时按空集处理以避免静音漏发。
"""
from __future__ import annotations

import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator, List, Set

from astra_backend.logging_setup import get_stdout_logger
import logging
_logger = logging.getLogger(__name__)

_out_log = get_stdout_logger(__name__)


def _log_warning(msg: str, *args: Any) -> None:
    _out_log.warning(msg, *args)

# 双模导入：同时兼容 scripts/ 在 sys.path 与仓库根在 sys.path 两种调用环境
try:  # repo 根在 sys.path
    from scripts.local_lock import local_file_lock  # noqa: E402
except ImportError:  # scripts/ 在 sys.path
    try:
        from local_lock import local_file_lock  # noqa: E402
    except ImportError:  # 锁不可用 ⇒ 退化到"不锁但照常通知"，绝不静默
        local_file_lock = None  # type: ignore[assignment]

ROOT = Path(__file__).resolve().parents[2]
#: 已通知过的台账行 id（跨进程/跨重启去重）。落 `data/` 下（`data/*.json` 已忽略）。
CLOSE_NOTIFY_STATE_FILE = ROOT / "data" / "close_notify_state.json"
#: 生产落点快照常量，用于隔离测试重定向与写保护校验。
_PRODUCTION_STATE_FILE = CLOSE_NOTIFY_STATE_FILE
#: 只保留最近 N 条 —— 文件不能无限长；台账本身也只有几百行。
MAX_REMEMBERED = 500


def _load_notified(path: Path | None = None) -> Set[str]:
    """读已通知集合。**缺失**⇒空集（全新环境）；**损坏/不可读**⇒报警 + 空集。

    为什么损坏也返回空集：见模块 docstring —— 静音比重复严重。
    """
    target = Path(path) if path is not None else CLOSE_NOTIFY_STATE_FILE
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set()
    except Exception as exc:
        _out_log.warning(
            "[Ledger Sync Notify Warning] 去重集读不到（%s: %s） ⇒ 本轮按『没有记录』处理：可能重复发一条，但绝不静默漏发平仓",
            type(exc).__name__,
            exc,
        )
        return set()
    ids = raw.get("notified") if isinstance(raw, dict) else raw
    if not isinstance(ids, list):
        _out_log.warning("[Ledger Sync Notify Warning] 去重集结构认不出 ⇒ 按空集处理（同上）")
        return set()
    return {str(x) for x in ids if x}


def _save_notified(ids: Iterable[str], path: Path | None = None) -> None:
    """原子写回（mkstemp + fsync + os.replace）；失败只告警，绝不影响通知主流程。"""
    target = Path(path) if path is not None else CLOSE_NOTIFY_STATE_FILE
    kept: List[str] = list(dict.fromkeys(str(x) for x in ids if x))[-MAX_REMEMBERED:]
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".close-notify-", suffix=".tmp", dir=str(target.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"notified": kept}, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    except Exception as exc:
        _out_log.warning(
            "[Ledger Sync Notify Warning] 去重集写回失败（%s: %s） ⇒ 下一轮可能重发同一条通知（不影响台账）",
            type(exc).__name__,
            exc,
        )


def _notify_lock():
    """通知步骤的跨进程互斥（优先后端可重入锁，退化到本地 flock）。

    锁落在 `data/.close_notify_state.json.lock`（与既有 `.prompt_library.json.lock`
    同款命名，已被 `.gitignore` 的 `data/*.lock` 覆盖）。

    ⚠️ **锁不可用时退化到"不锁、照常通知"，绝不静默**：漏发一笔平仓是比多发一条
    严重得多的失败（本仓红线）。
    """
    if local_file_lock is None:
        return _no_lock()
    try:
        from astra_backend.file_locks import file_lock
        return file_lock(str(CLOSE_NOTIFY_STATE_FILE))
    except Exception:
        try:
            return local_file_lock(str(CLOSE_NOTIFY_STATE_FILE))
        except Exception as exc:                       # 锁文件都建不起来 ⇒ 不锁
            _out_log.warning(
                "[Ledger Sync Notify Warning] 取不到通知互斥锁（%s） ⇒ 本轮不锁照常通知（宁可重发一条，不可漏发）",
                exc,
            )
            return _no_lock()


@contextmanager
def _no_lock() -> Iterator[None]:
    yield


def _still_open(row: dict[str, Any], open_rows: List[dict[str, Any]]) -> bool:
    """判断该平仓记录是否对应仍在持仓中的同一笔分批交易（若仍在途则暂缓推送卡片）。"""
    inst = row.get("inst")
    side = row.get("side")
    open_time = str(row.get("open_time") or "")
    open_px = float(row.get("open_px") or 0.0)
    for other in open_rows:
        if other.get("inst") != inst or other.get("side") != side:
            continue
        if open_time and str(other.get("open_time") or "") == open_time:
            return True
        # 退回按开仓均价判定（时刻字符串若被 OKX 改写/时区漂移仍能配上）
        try:
            other_px = float(other.get("open_px") or 0.0)
        except (TypeError, ValueError) as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            continue
        if open_px > 0 and other_px > 0 and abs(other_px - open_px) <= max(1e-9, open_px * 1e-4):
            return True
    return False


def pending_notifications(*, existing_closed_ids, trades_lifecycle,
                          state_file: Path | None = None) -> List[dict[str, Any]]:
    """挑出**确实该发**的平仓行（纯判定，不发通知）—— 便于单测与自检。"""
    notified = _load_notified(state_file)
    rows = list(trades_lifecycle or [])
    open_rows = [t for t in rows if t.get("status") == "holding"]
    out: List[dict[str, Any]] = []
    seen: Set[str] = set()
    for t in rows:
        tid = str(t.get("id") or "")
        if not tid or tid in seen:
            continue
        if tid in existing_closed_ids or tid in notified:
            continue
        if t.get("status") != "closed":
            continue
        if _still_open(t, open_rows):
            continue
        seen.add(tid)
        out.append(t)
    return out


def notify_newly_closed_trades(*,
        existing_closed_ids,
        trades_lifecycle):
    """按"台账行 id 未通知过"逐条发通知，并把本轮发过的 id 持久化记下。"""
    try:
        with _notify_lock():
            fresh = pending_notifications(existing_closed_ids=existing_closed_ids,
                                          trades_lifecycle=trades_lifecycle)
            if not fresh:
                return
            from qq_notifier import notify_trade_close
            sent = []
            for t in fresh:
                _kw = dict(
                    inst=t.get("inst", "CRYPTO"),
                    pnl=float(t.get("pnl", 0.0) or 0.0),
                    stage=t.get("exit_reason", "平仓结清"),
                    exit_px=float(t.get("close_px", 0.0) or 0.0),
                    roi_pct=float(t.get("roi_pct", 0.0) or 0.0),
                    duration_str=str(t.get("duration", "")),
                )
                if t.get("venue"):
                    _kw["venue"] = str(t["venue"]).lower()
                if t.get("side") or t.get("action"):
                    _kw["side"] = str(t.get("side") or t.get("action"))
                if t.get("open_px"):
                    _kw["entry_px"] = float(t["open_px"])
                if t.get("fee") is not None:
                    _kw["fee"] = float(t["fee"])
                if t.get("net_pnl") is not None:
                    _kw["net_pnl"] = float(t["net_pnl"])
                if t.get("is_partial") is not None:
                    _kw["is_partial"] = bool(t["is_partial"])
                notify_trade_close(**_kw)
                sent.append(str(t["id"]))
            # 只有**真的发出去**的才记下（发布抛错 ⇒ 不记 ⇒ 下一轮重试，
            # 不能让一次通道故障把这一笔永久吃掉）。
            _save_notified(_load_notified() | set(sent))
    except Exception as e:
        _log_warning("[Ledger Sync Notify Warning] %s", e)
