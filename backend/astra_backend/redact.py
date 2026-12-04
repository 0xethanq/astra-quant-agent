"""凭证脱敏单一实现（仅依赖标准库；保留首尾 visible 位，中段固定 MASK_STARS 个星号以配合 is_masked 判定）。"""

from __future__ import annotations

__all__ = ["mask", "MASK_STARS"]

#: 脱敏串中段的固定星号数 —— 与 `settings_store.is_masked()` 的识别规则**成对**
MASK_STARS = 8


def mask(value: str, visible: int = 4) -> str:
    """凭证脱敏：保留首尾各 `visible` 位，中段固定 `MASK_STARS` 个星。

    ⚠️ 语义与边界见模块文档；`astra_backend.settings_store.mask` 与
    `astra_backend.llm.util.mask_secret` 都指到本函数（同一个对象）。
    """
    if not value:
        return ""
    if len(value) <= visible * 2:
        return "*" * len(value)
    return f"{value[:visible]}{'*' * MASK_STARS}{value[-visible:]}"
