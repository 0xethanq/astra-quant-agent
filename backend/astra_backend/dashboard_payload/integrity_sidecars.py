"""数据完整性旁车合并至 source_errors（仅本地只读；新鲜度窗口 2700s，AI 连续失败阈值 >= 2）。"""
from __future__ import annotations

import json
import logging
import os
from typing import List

__all__ = ["merge_ledger_sync_status", "merge_ai_health_failures",
           "LEDGER_STALE_SECONDS", "AI_CONSECUTIVE_FAILURE_THRESHOLD",
           "REASON_TRUNCATE"]
_logger = logging.getLogger(__name__)

#: 台账同步状态旁车的新鲜度窗口：45 分钟。过旧则整段跳过。
LEDGER_STALE_SECONDS = 2700
#: AI 连续失败阈值：**≥2** 才降 PARTIAL（单次是瞬时抖动）
AI_CONSECUTIVE_FAILURE_THRESHOLD = 2
#: 失败原因串截断长度，防止整段异常正文灌进载荷
REASON_TRUNCATE = 120


def merge_ledger_sync_status(source_errors: List[str], data_dir, *, datetime) -> None:
    """把 `ledger_sync_status.json` 的失败/截断状态并进 `source_errors`（原地）。

    - 文件不存在 / 解析失败 / 结构不符 → 静默跳过；
    - `generated_at` 解析失败或超过 2700 秒 → 静默跳过；
    - OKX 的 `status == "failed"` → 追加一条；否则若 `truncated`/`truncated_at`
      存在 → 追加"分页未取尽"（两者是 **elif**，不重复报）。
      `venues` 形状仍按兼容读取，但当前只会出现 `okx`。
    """
    try:
        _lss = os.path.join(data_dir, "ledger_sync_status.json")
        if os.path.exists(_lss):
            with open(_lss, "r", encoding="utf-8") as _f:
                _ls = json.load(_f)
            if not isinstance(_ls, dict):
                return
            _fresh = True
            try:
                _gen = datetime.datetime.fromisoformat(str(_ls.get("generated_at") or ""))
                _fresh = (datetime.datetime.now(_gen.tzinfo) - _gen).total_seconds() <= LEDGER_STALE_SECONDS
            except Exception:
                _fresh = False
            if _fresh:
                for _v, _d in (_ls.get("venues") or {}).items():
                    if isinstance(_d, dict) and _d.get("status") == "failed":
                        source_errors.append(f"ledger-{_v}: 台账同步失败({str(_d.get('reason') or '')[:REASON_TRUNCATE]})，所盈亏/日亏数据不全")
                    elif isinstance(_d, dict) and (_d.get("truncated") or _d.get("truncated_at")):
                        # 分页化后该标记仅在「历史分页未取尽且仍停在基线窗口之内」时出现
                        # （早期版本按单页 len>=100 反推，会把「已覆盖在册窗口」误报成截断）。
                        source_errors.append(f"ledger-{_v}: 历史分页未取尽（仍在基线窗口内），可能存在截断")
                # 上报未在准入清单、未计入台账的在持仓位，避免风险敞口脱管不可见
                _unm = _ls.get("unmanaged_positions")
                if isinstance(_unm, dict) and int(_unm.get("count") or 0) > 0:
                    _items = [i for i in (_unm.get("items") or []) if isinstance(i, dict)]
                    _desc = ", ".join(
                        f"{i.get('instId')} {i.get('size')}" if i.get("size") is not None
                        else str(i.get("instId") or "?") for i in _items[:3])
                    _more = (f" 等 {int(_unm.get('count'))} 笔"
                             if int(_unm.get("count")) > len(_items[:3]) else "")
                    source_errors.append(
                        f"ledger: {int(_unm.get('count'))} 个活动持仓不在准入清单、未进台账"
                        f"（风险界面看不到，可能无人管理）: {_desc}{_more}")
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        _logger.debug("Skipped ledger_sync_status sidecar merge: %s", exc)


def merge_ai_health_failures(source_errors: List[str], data_dir) -> None:
    """把 `ai_health.json` 的连续失败并进 `source_errors`（原地）。

    阈值 `>= 2`：单次失败不降 PARTIAL（瞬时抖动），连续 2 轮才报。
    """
    try:
        _ah_path = os.path.join(data_dir, "ai_health.json")
        if os.path.exists(_ah_path):
            with open(_ah_path, "r", encoding="utf-8") as _f:
                _ah = json.load(_f)
            if not isinstance(_ah, dict):
                return
            _cf = int(_ah.get("consecutive_failures", 0) or 0)
            if _cf >= AI_CONSECUTIVE_FAILURE_THRESHOLD:
                source_errors.append(f"ai-inference: AI决策链连续{_cf}轮失败({str(_ah.get('last_error') or '')[:REASON_TRUNCATE]})，本轮无新指令")
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        _logger.debug("Skipped ai_health sidecar merge: %s", exc)


def merge_all_integrity_sidecars(source_errors: List[str], data_dir, *, datetime) -> None:
    """两段一起跑（门面按原顺序调用，保持 `source_errors` 里的条目顺序）。"""
    merge_ledger_sync_status(source_errors, data_dir, datetime=datetime)
    merge_ai_health_failures(source_errors, data_dir)
