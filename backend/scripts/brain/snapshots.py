"""主脑周期的本地快照落盘。

包含 `update_factor_library_snapshot`（因子库自更新）与 `write_prompt_snapshot`
（原子替换实时提示词快照），全部外部依赖由调用方通过 kw-only 参数注入。
"""
from __future__ import annotations


def update_factor_library_snapshot(*,
        WORKSPACE_DIR,
        os,
        sys):
    from astra_backend.env_loader import env_value
    try:
        import time as _time
        snap_file = os.path.join(WORKSPACE_DIR, "data", "factor_library_snapshot.json")
        try:
            fresh_ttl = float(env_value("ASTRA_FACTOR_SNAPSHOT_FRESH_SECONDS", "180", source=os) or 180)
        except (TypeError, ValueError):
            fresh_ttl = 180.0
        if fresh_ttl > 0 and os.path.exists(snap_file):
            try:
                if os.path.getsize(snap_file) > 50:
                    age_s = _time.time() - os.path.getmtime(snap_file)
                    if 0 <= age_s < fresh_ttl:
                        from astra_backend.logging_setup import get_stdout_logger

                        get_stdout_logger(__name__).info(
                            "[AI Brain Batch] 复用新鲜因子库快照（age=%.0fs < %.0fs），跳过重复同步刷新",
                            age_s,
                            fresh_ttl,
                        )
                        return
            except OSError as exc:
                import logging

                logging.getLogger(__name__).debug("Factor snapshot freshness check skipped: %s", exc)
        sys.path.append(os.path.join(WORKSPACE_DIR, "scripts"))
        import factor_library
        factor_library.update_factor_library()
    except Exception as e:
        from astra_backend.logging_setup import get_stdout_logger

        get_stdout_logger(__name__).warning("[AI Brain Batch] Factor Library update warning: %s", e)


def write_prompt_snapshot(*,
        AI_LAST_PROMPT_FILE,
        _build_effective_prompt_text,
        effective_system_prompt,
        os,
        prompt,
        time_str):
    try:
        tmp_prompt = AI_LAST_PROMPT_FILE + ".tmp"
        with open(tmp_prompt, "w", encoding="utf-8") as f:
            f.write(_build_effective_prompt_text(
                effective_system_prompt=effective_system_prompt, policy_version="",
                time_str=time_str, prompt=prompt))
        os.replace(tmp_prompt, AI_LAST_PROMPT_FILE)
    except OSError as exc:
        import logging

        logging.getLogger(__name__).warning("Failed to write prompt snapshot %s: %s", AI_LAST_PROMPT_FILE, exc)

