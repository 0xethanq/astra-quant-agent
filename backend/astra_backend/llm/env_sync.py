"""生效模型与 .env 同步配置装配（纯函数；IO 与密钥写入由调用方注入）。"""
def resolve_effective_endpoint(*,
        config,
        os,
        target_model):
    base_url = target_model.get("base_url", "")
    api_key = target_model.get("api_key", "")
    m_pid = target_model.get("provider_id")
    if m_pid:
        prov = next((p for p in config.get("providers", []) if p.get("id") == m_pid), None)
        if prov:
            if not api_key:
                api_key = prov.get("api_key", "")
            if not base_url:
                base_url = prov.get("base_url", "")

    from astra_backend.env_loader import env_value
    base_url = (base_url or env_value("LLM_BASE_URL", source=os) or env_value("OPENAI_BASE_URL", source=os) or "https://api.openai.com/v1").rstrip("/")
    return (base_url, api_key)


def build_env_values(*,
        api_key,
        base_url,
        effort,
        model_id,
        save_secrets,
        thinking_timeout):
    env_values = {
        "LLM_BASE_URL": base_url,
        "LLM_MODEL": model_id,
        "LLM_REASONING_EFFORT": effort,
    }
    if thinking_timeout is not None:
        timeout_val = max(5.0, min(float(thinking_timeout), 1800.0))
        env_values["LLM_THINKING_TIMEOUT"] = str(int(timeout_val) if timeout_val.is_integer() else timeout_val)
    if api_key:
        env_values["LLM_API_KEY"] = api_key
        if save_secrets:
            save_secrets({"LLM_API_KEY": api_key})
    return (env_values)

