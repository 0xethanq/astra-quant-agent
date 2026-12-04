"""LLM 客户端凭据解析单一入口。

解析优先级：
1. 运行时激活模型（`get_active_llm_runtime()`）；
2. 调用方传入的 `standalone_settings`；
3. 环境变量（`LLM_BASE_URL` → `OPENAI_BASE_URL`、`LLM_API_KEY` → `OPENAI_API_KEY`，
   默认地址 `https://api.openai.com/v1`）。

后台配置库不可用时静默回退至下级来源，以确保交易进程正常启动。
"""

from __future__ import annotations

import os
from typing import Any, Optional, Tuple

__all__ = ["get_cpa_client_config"]


def get_cpa_client_config(standalone_settings: Optional[Any] = None) -> Tuple[str, str]:
    """解析 LLM base_url 与 api_key。

    回落顺序（**业务语义，勿改**）：
    运行时激活模型 → `standalone_settings` → 环境变量 → OpenAI 默认。

    `standalone_settings` 由调用方在**调用时**传入自己模块的全局
    （勿在本模块 import 期绑定任何门面全局）。
    """
    try:
        from astra_backend.llm_manager import get_active_llm_runtime
        active_llm = get_active_llm_runtime()
        if active_llm.get("base_url"):
            return active_llm["base_url"], active_llm.get("api_key", "")
    except Exception:
        pass
    if standalone_settings:
        return standalone_settings.llm_base_url, standalone_settings.llm_api_key
    return (
        os.getenv("LLM_BASE_URL") or os.getenv("OPENAI_BASE_URL") or "https://api.openai.com/v1",
        os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY") or "",
    )
