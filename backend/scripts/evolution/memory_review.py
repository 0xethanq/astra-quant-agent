"""进化复盘的心法合并与发布（`scripts/evolution/` 部件，从门面搬出）。

承载**宪法级保护**（基准心法不得被进化输出物理删除）与"发布失败即保留既有权威"逻辑 ——
见函数 docstring。
"""

from __future__ import annotations

from typing import Any, Dict, List


def apply_memory_review(*,
        change_status,
        log_msg,
        long_term_memory,
        memory_service,
        memory_snapshot,
        merge_lesson_texts,
        preserve_existing_memory,
        retired_lessons,
        total_trades):
    """合并复盘心法、记录停用存档并发布到记忆服务。

    `retired_lessons` 与 `preserve_existing_memory` 采用 in-out 参数传递以跨分支保留原值；
    未获复述的启用心法转为 `enabled=False` 停用存档保留。
    """
    if not preserve_existing_memory:
        # Safe extraction: convert potential dicts {"rule_text": "..."} to string safely
        safe_long_term = []
        for item in long_term_memory:
            if isinstance(item, dict):
                val = str(item.get("rule_text") or item.get("text") or item.get("lesson") or "").strip()
            else:
                val = str(item or "").strip()
            if val:
                safe_long_term.append(val)
        safe_long_term = merge_lesson_texts(
            change_status, safe_long_term, memory_snapshot.get("lessons") or [])
        # 模型未复述的启用心法保留为停用存档
        _already = {t.strip() for t in safe_long_term}
        _dropped = [str(l.get("rule_text") or "").strip() for l in (memory_snapshot.get("lessons") or [])
                    if l.get("enabled")
                    and str(l.get("rule_text") or "").strip() and str(l.get("rule_text") or "").strip() not in _already]
        if _dropped:
            retired_lessons = _dropped
            log_msg(f"📦 {len(_dropped)} 条既学心法本轮未被复述：已按停用存档保留（不注入提示词，可在面板复核恢复）")

        try:
            published = memory_service.publish_review(
                safe_long_term, expected_version=memory_snapshot["version"],
                sample_size=total_trades, change_status=change_status)
            preserve_existing_memory = not published
        except Exception as exc:
            preserve_existing_memory = True
            log_msg(f"Memory publication rejected; retaining authority: {exc}")
    return (preserve_existing_memory, retired_lessons)
