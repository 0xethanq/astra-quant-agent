"""主脑周期的前置解析（策略快照冻结与 LLM 运行时解析）。

`policy_snapshot` 与 `api_key`/`base_url` 采用 in-out 传递语义，未触发覆盖分支时
保留调用方传入的当前值，全部外部依赖通过 kw-only 参数注入。
"""
from __future__ import annotations



def capture_policy_snapshot(*,
        _get_system_version_tag,
        policy_snapshot):
    if policy_snapshot is None:
        try:
            from policy_snapshot import generate_policy_snapshot
            policy_snapshot = generate_policy_snapshot()
        except Exception:
            try:
                from astra_backend.policy_snapshot import generate_policy_snapshot
                policy_snapshot = generate_policy_snapshot()
            except Exception as exc:
                from astra_backend.logging_setup import get_stdout_logger

                get_stdout_logger(__name__).warning("[AI Brain Batch] Policy snapshot warning: %s", exc)
                policy_snapshot = {
                    "policy_version": f"{_get_system_version_tag()}@unknown",
                    "policy_hash": "unknown",
                    "summary": "policy_snapshot_fallback",
                    "units": {},
                }
    policy_version = policy_snapshot.get("policy_version", f"{_get_system_version_tag()}@unknown")
    policy_hash = policy_snapshot.get("policy_hash", "unknown")
    policy_summary = policy_snapshot.get("summary", "")
    return (policy_hash, policy_snapshot, policy_summary, policy_version)


def resolve_llm_runtime(*,
        api_key,
        base_url,
        os):
    from astra_backend.env_loader import env_mapping
    env = env_mapping(os)
    model_name = env.get("LLM_MODEL") or ""
    effort = env.get("LLM_REASONING_EFFORT") or "high"
    api_format = "openai_chat"
    thinking_timeout = float(env.get("LLM_THINKING_TIMEOUT", env.get("LLM_TIMEOUT_SECONDS", 120.0)))
    try:
        from astra_backend.llm_manager import get_active_llm_runtime, execute_llm_request
        active_llm = get_active_llm_runtime()
        model_name = env.get("LLM_MODEL") or active_llm.get("model") or model_name
        effort = env.get("LLM_REASONING_EFFORT") or active_llm.get("reasoning_effort") or effort
        api_format = active_llm.get("api_format", "openai_chat")
        base_url = active_llm.get("base_url") or base_url
        api_key = active_llm.get("api_key") or api_key
        thinking_timeout = float(active_llm.get("thinking_timeout") or thinking_timeout)
    except Exception:
        execute_llm_request = None
    return (api_format, api_key, base_url, effort, execute_llm_request, model_name, thinking_timeout)

