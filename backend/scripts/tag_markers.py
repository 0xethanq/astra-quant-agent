"""交易所挂单归属标记映射。

维护历史代号 `r20` 与当前代号 `astra` 的保护腿前缀映射（如 `t-r20sl` → `t-astrasl`），
确保更名前创建的存量交易所条件单仍能被识别、续期与清理。
"""
from __future__ import annotations

#: 旧标记 → 新标记（**只做记号级替换**，不做任何语义改写）
LEGACY_MARKER_MAP = (
    ("r20sl", "astrasl"),
    ("r20tp", "astratp"),
    ("r20close", "astraclose"),
)


def normalize_legacy_markers(text: str) -> str:
    """把文本里的**旧归属标记**归一成新标记，让下游的标记判定只需认一套。

    ⚠️ 大小写都替换：`_row_text()` 这类调用方会先 `.lower()`，但
    `cloud_protection` 在同一表达式里既用 `text.lower()` 又用 `text.upper()`
    （`"STOP" in text.upper()`），两种形态都得覆盖。

    未命中时**原样返回**（包括非 str 会被 `str()` 兜住），保证这是纯函数、无副作用。
    """
    out = "" if text is None else str(text)
    for old, new in LEGACY_MARKER_MAP:
        if old in out:
            out = out.replace(old, new)
        upper_old, upper_new = old.upper(), new.upper()
        if upper_old in out:
            out = out.replace(upper_old, upper_new)
    return out
