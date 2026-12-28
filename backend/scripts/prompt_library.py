"""Versioned prompt profile library used directly by Python trading processes.

采用基线与本地双文件模型：`BASELINE_FILE`（`data/prompt_library.json`）随代码交付并保持只读，
`LOCAL_FILE`（`data/prompt_library.local.json`）仅保存用户自定义差异；加载时按本地优先合并，
避免运行时修改污染仓库工作区。
"""
from __future__ import annotations
import copy
import functools
import hashlib
import json
import os
import tempfile
import uuid
from pathlib import Path
from typing import Any

# 模板编译簇外提到 `scripts/prompt_templates.py`。
# ⚠️ 双模导入：本模块既可能以裸名 `prompt_library` 导入（`scripts/` 在
# sys.path），也可能以 `scripts.prompt_library` 导入（repo 根在 sys.path）——
# 后一种情况下裸名 `prompt_templates` **不在** sys.path。
try:  # repo 根在 sys.path
    from scripts.prompt_templates import (
        stable_base_module_id as _tpl_stable_base_module_id,
        _module as _tpl_module,
        text_to_modules as _tpl_text_to_modules,
        compile_modules as _tpl_compile_modules,
        base_template_modules as _tpl_base_template_modules,
        base_template_text as _tpl_base_template_text,
        align_pipeline_sources as _tpl_align_pipeline_sources,
        normalize_base_modules as _tpl_normalize_base_modules,
        demote_edited_base_modules as _tpl_demote_edited_base_modules,
        _inherit_module_tags as _tpl__inherit_module_tags,
        pipeline_view as _tpl_pipeline_view,
        append_layer as _tpl_append_layer,
    )
except ImportError:  # scripts/ 在 sys.path
    from prompt_templates import (
        stable_base_module_id as _tpl_stable_base_module_id,
        _module as _tpl_module,
        text_to_modules as _tpl_text_to_modules,
        compile_modules as _tpl_compile_modules,
        base_template_modules as _tpl_base_template_modules,
        base_template_text as _tpl_base_template_text,
        align_pipeline_sources as _tpl_align_pipeline_sources,
        normalize_base_modules as _tpl_normalize_base_modules,
        demote_edited_base_modules as _tpl_demote_edited_base_modules,
        _inherit_module_tags as _tpl__inherit_module_tags,
        pipeline_view as _tpl_pipeline_view,
        append_layer as _tpl_append_layer,
    )
# 本地锁兜底外提到 `scripts/local_lock.py`。
# ⚠️ 双模导入：本模块既可能以裸名 `prompt_library` 导入（`scripts/` 在 sys.path），
# 也可能以 `scripts.prompt_library` 导入（repo 根在 sys.path）——
# 后一种情况下裸名 `local_lock` **不在** sys.path，直接 import 会
# `ModuleNotFoundError`（实测被 tests/test_dashboard_bills_extraction 抓到）。
try:  # repo 根在 sys.path
    from scripts.local_lock import local_file_lock  # noqa: E402
except ImportError:  # scripts/ 在 sys.path
    from local_lock import local_file_lock  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
#: 镜像只读代码层内的出厂基线（位于 /app/backend/data 挂载卷之外，防止宿主机旧文件遮蔽）。
SHIPPED_BASELINE_FILE = ROOT / "astra_backend" / "defaults" / "prompt_library.json"
#: 出厂基线：随发版更新，运行时只读。优先读容器只读代码层，回退至仓库 data/prompt_library.json。
BASELINE_FILE = SHIPPED_BASELINE_FILE if SHIPPED_BASELINE_FILE.is_file() else (ROOT / "data" / "prompt_library.json")
#: 用户改动：本地配置差异唯一写入目标，不纳入版本控制。
LOCAL_FILE = ROOT / "data" / "prompt_library.local.json"


def baseline_fingerprint() -> str:
    """Return a short SHA-256 fingerprint of the active shipped prompt baseline."""
    try:
        raw = BASELINE_FILE.read_bytes()
        return hashlib.sha256(raw).hexdigest()[:12]
    except OSError:
        return ""
try:  # repo 根在 sys.path
    from scripts.prompt_schema import (  # noqa: F401
        ALLOWED_VARIABLES,
        BJ_TZ,
        EXPORT_FORMAT,
        EXPORT_VERSION,
        MAX_MODULES_PER_PIPELINE,
        MAX_PROFILE_CHARS,
        MAX_REVISIONS,
        MAX_TEMPLATE_CHARS,
        TEMPLATE_KEYS,
        TEMPLATE_VARIABLES_METADATA,
        _BENIGN_PREFIX,
        _FORBIDDEN,
        _IMPORT_FORMAT_HINT,
        _VAR_RE,
        apply_module_layout_impl,
        _default,
        _now,
        _profile_fingerprint,
        _get_en_trading_schema,
        _is_english_trading_profile,
        _normalize_import_source,
        _read_json_dict,
        _trading_user_parent_groups,
        _unknown_variable_errors,
        clean_pipelines_impl,
        clean_profile_impl,
        migrate_impl,
        render_variables,
        resolve_profile_impl,
        scan_forbidden,
        validate_profile_impl,
    )
except ImportError:  # scripts/ 在 sys.path
    from prompt_schema import (  # noqa: F401
        ALLOWED_VARIABLES,
        BJ_TZ,
        EXPORT_FORMAT,
        EXPORT_VERSION,
        MAX_MODULES_PER_PIPELINE,
        MAX_PROFILE_CHARS,
        MAX_REVISIONS,
        MAX_TEMPLATE_CHARS,
        TEMPLATE_KEYS,
        TEMPLATE_VARIABLES_METADATA,
        _BENIGN_PREFIX,
        _FORBIDDEN,
        _IMPORT_FORMAT_HINT,
        _VAR_RE,
        apply_module_layout_impl,
        _default,
        _now,
        _profile_fingerprint,
        _get_en_trading_schema,
        _is_english_trading_profile,
        _normalize_import_source,
        _read_json_dict,
        _trading_user_parent_groups,
        _unknown_variable_errors,
        clean_pipelines_impl,
        clean_profile_impl,
        migrate_impl,
        render_variables,
        resolve_profile_impl,
        scan_forbidden,
        validate_profile_impl,
    )

def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=f".{path.stem}-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n"); handle.flush(); os.fsync(handle.fileno())
        os.replace(temp_path, path)
        os.chmod(path, 0o600)
    finally:
        if os.path.exists(temp_path): os.unlink(temp_path)


def stable_base_module_id(title: str) -> str:
    return _tpl_stable_base_module_id(title)


def _module(module: dict[str, Any], index: int=0) -> dict[str, Any]:
    return _tpl_module(module, index, max_template_chars=MAX_TEMPLATE_CHARS)


# 管线 → 代码基座文本
# 旧行为：用扁平文本更新管线时无条件 `text_to_modules(text, "legacy")`——即使提交文本
# 与代码基座**逐字相同**，8 个模块也会全变成 legacy；下一轮 apply_module_layout 判定
# "无 base 模块"就把基座整段前置 → 线上提示词翻倍（实测 6454 → 12910 字符）。
# 管线 → 基座文本注册表：按已导入模块优先 → 点号路径 → 裸名顺序解析，兼容双模导入。
_BASE_TEMPLATE_SOURCES: dict[str, tuple[str, tuple[str, ...]]] = {
    # 仅保留交易输出 JSON Schema 为代码侧只读基座；其余正文由 data/prompt_library.json 维护。
    "trading_system": ("READONLY_OUTPUT_SCHEMA",
                       ("scripts.ai_brain_trader", "ai_brain_trader")),
}
_BASE_TEMPLATE_CACHE: dict[str, str] = {}


def _base_text_resolver(pipeline: str) -> str:
    """在**调用时**把门面的 `_BASE_TEMPLATE_SOURCES` / `_BASE_TEMPLATE_CACHE`
    交给 `scripts/prompt_templates.py`。

    ⚠️ 这两个名字都留在门面：前者是"管线 → 基座来源"注册表（配置面），
    后者是**可变**缓存（门面的 `register_base_template()` 会往里写）。
    子模块若在 import 期绑一份，登记的基座就永远读不到 —— 两处状态分叉。
    故用这个 resolver 在每次调用时现读门面全局。
    """
    return _tpl_base_template_text(
        pipeline,
        sources=_BASE_TEMPLATE_SOURCES,
        cache=_BASE_TEMPLATE_CACHE,
    )


def register_base_template(pipeline: str, text: str) -> None:
    """显式登记某条管线的代码基座文本（懒加载失败时的兜底入口）。"""
    if pipeline in TEMPLATE_KEYS:
        _BASE_TEMPLATE_CACHE[pipeline] = str(text or "")


def base_template_text(pipeline: str) -> str:
    return _tpl_base_template_text(
        pipeline,
        sources=_BASE_TEMPLATE_SOURCES,
        cache=_BASE_TEMPLATE_CACHE,
    )


def align_pipeline_sources(modules: list[dict[str, Any]], pipeline: str) -> list[dict[str, Any]]:
    return _tpl_align_pipeline_sources(modules, pipeline,
                                       max_template_chars=MAX_TEMPLATE_CHARS,
                                       base_text_resolver=_base_text_resolver)


def text_to_modules(text: str, source: str='legacy', locked: bool=False) -> list[dict[str, Any]]:
    return _tpl_text_to_modules(text, source, locked,
                                max_template_chars=MAX_TEMPLATE_CHARS)


def compile_modules(modules: list[dict[str, Any]]) -> str:
    return _tpl_compile_modules(modules)


def base_template_modules(text: str, pipeline: str) -> list[dict[str, Any]]:
    return _tpl_base_template_modules(text, pipeline,
                                      max_template_chars=MAX_TEMPLATE_CHARS,
                                      base_text_resolver=_base_text_resolver)


def _inherit_module_tags(submitted: list[Any], stored: Any) -> list[Any]:
    return _tpl__inherit_module_tags(submitted, stored)


def normalize_base_modules(modules: list[dict[str, Any]], base_text: str, pipeline: str,
                           canonical_modules: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """基座模块归一化转发（调用期传入 MAX_TEMPLATE_CHARS）。"""
    return _tpl_normalize_base_modules(modules, base_text, pipeline,
                                       max_template_chars=MAX_TEMPLATE_CHARS,
                                       canonical_modules=canonical_modules)


def demote_edited_base_modules(modules: list[dict[str, Any]], base_text: str, pipeline: str) -> list[dict[str, Any]]:
    """将已修改的基座模块降级为 legacy 覆盖层，确保改动生效。"""
    return _tpl_demote_edited_base_modules(modules, base_text, pipeline,
                                           max_template_chars=MAX_TEMPLATE_CHARS)


def _preset_stub(
    pid: str,
    name: str,
    description: str,
    *,
    participation: str = "balanced",
    evidence: str = "strict",
    risk_budget: str = "middle",
) -> dict[str, Any]:
    return {
        "id": pid,
        "name": name,
        "description": description,
        "editable": True,
        "enabled": True,
        "editor_mode": "modules",
        "simple_policy": {
            "strategy": "",
            "review_focus": "",
            "participation": participation,
            "evidence": evidence,
            "risk_budget": risk_budget,
        },
        "trading_system": "",
        "trading_user": "",
        "evolution_system": "",
        "evolution_user": "",
        "pipelines": {key: [] for key in TEMPLATE_KEYS},
    }


# 代码侧预设仅保留方案 ID 与元数据骨架，提示词正文统一保存在 data/prompt_library.json。
PRESETS: dict[str, dict[str, Any]] = {
    "allpattern_swing": _preset_stub(
        "allpattern_swing",
        "全形态波段策略",
        "面向全形态的波段样板：招式由模型自选，但每单必须自证三件套（形态命名 · 触发条件 · 失效位）。提示词正文见 data/prompt_library.json。",
    ),
    "allpattern_swing_en": _preset_stub(
        "allpattern_swing_en",
        "All-Pattern Swing Strategy (EN)",
        "Expectancy-first multi-setup swing baseline aligned with 4H macro trend pullbacks, "
        "structure limit ambushes, cloud OCO, and tiered scaling.",
    ),
    "high_risk_momentum": _preset_stub(
        "high_risk_momentum",
        "高弹性趋势突破与滚仓（高风险·高回报）",
        "面向高风险高回报趋势进攻的专属策略：放行量价/CVD/OI 共振突破市价或智能入场，"
        "聚焦龙头标的、放大右尾止盈（3.0R~6.0R）并配合 4H 吊灯追踪与保本后金字塔滚仓。提示词正文见 data/prompt_library.json。",
        participation="active",
        evidence="balanced",
        risk_budget="high",
    ),
    "high_risk_momentum_en": _preset_stub(
        "high_risk_momentum_en",
        "High-Risk Momentum Breakout & Pyramiding (EN)",
        "High-risk high-reward trend breakout and breakeven pyramiding strategy: allows CVD/OI-confirmed "
        "breakout smart/market entries, concentrates risk in leaders, unlocks 3.0R-6.0R right-tail targets "
        "with 4H chandelier trailing and up to 3x scale-ins.",
        participation="active",
        evidence="balanced",
        risk_budget="high",
    ),
}
EMPTY_CUSTOM = {
    "id": "custom-default", "name": "自定义方案", "description": "用自然语言调整策略，硬风控始终由系统锁定。", "editable": True,
    "enabled": True, "created_at": "", "updated_at": "", "editor_mode": "simple",
    "simple_policy": {"strategy": "", "review_focus": "", "participation": "balanced", "evidence": "strict", "risk_budget": "middle"},
    "trading_system": "", "trading_user": "", "evolution_system": "", "evolution_user": "",
}


def _clean_pipelines(raw: Any, legacy: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    return clean_pipelines_impl(
        raw,
        legacy,
        inherit_module_tags_fn=_inherit_module_tags,
        align_pipeline_sources_fn=align_pipeline_sources,
        text_to_modules_fn=text_to_modules,
        module_fn=_module,
    )


def _clean_profile(raw: dict[str, Any], profile_id: str | None = None) -> dict[str, Any]:
    return clean_profile_impl(
        raw,
        profile_id,
        empty_custom=EMPTY_CUSTOM,
        clean_pipelines_fn=_clean_pipelines,
        compile_modules_fn=compile_modules,
    )


def _migrate(raw: dict[str, Any]) -> dict[str, Any]:
    return migrate_impl(raw, clean_profile_fn=_clean_profile, presets=PRESETS)


def _shipped_profiles(baseline: dict[str, Any]) -> dict[str, Any]:
    """"出厂"方案的权威内容 = 代码预设 ⊕ 基线文件（**基线优先**）。

    为什么基线优先：基线是发版交付的那份**完整**预设，而代码 `PRESETS` 只是
    基线缺失时的兜底 —— 实测二者并不相同（`evolution_system` 基线 1049 字符、
    兜底只有 92），所以基线在时必须盖住兜底。
    """
    shipped = {pid: _clean_profile(copy.deepcopy(PRESETS[pid]), pid) for pid in PRESETS}
    # 对基线方案同样执行 _clean_profile 规范化，确保与待校验载荷口径一致
    for pid, prof in (baseline.get("profiles") or {}).items():
        if isinstance(prof, dict):
            shipped[str(pid)] = _clean_profile(copy.deepcopy(prof), str(pid))
    return shipped


def _is_user_owned(profile_id: str, profile: dict[str, Any],
                   shipped: dict[str, Any]) -> bool:
    """这条方案该不该落进**本地**文件？

    只有两种情况该落：①基线里根本没有它（用户自建）；②基线里有、但内容与出厂不同
    （用户改过）。**与出厂逐字相同的不落** —— 这正是"没改过的预设能自动跟随发版
    改进"的实现：本地不留副本，读取时自然由基线供给。
    """
    if profile_id not in shipped:
        return True
    return _profile_fingerprint(profile) != _profile_fingerprint(shipped[profile_id])


def _merge_libraries(baseline_raw: dict[str, Any] | None,
                     local_raw: dict[str, Any] | None) -> dict[str, Any]:
    """基线 ⊕ 本地（**本地优先**）。

    - `profiles`：按 id 合并且本地覆盖基线；
    - `active_profile_id`：本地显式设过才覆盖（否则沿用基线）；
    - `revisions`：两边**按 id 去重**后合并（见下）。
    """
    baseline = _migrate(baseline_raw) if baseline_raw else _default()
    if not local_raw:
        return baseline
    local = _migrate(local_raw)
    merged = copy.deepcopy(baseline)
    merged["profiles"].update(copy.deepcopy(local["profiles"]))
    if local_raw.get("active_profile_id"):
        merged["active_profile_id"] = local["active_profile_id"]
    # 修订按 **id 去重**后合并：本地文件里存的是"合并后的历史"（save 时整体写入），
    # 若这里只做简单相加，基线的旧修订会在每次 load 时被重新前置 ⇒ 历史无限膨胀。
    seen: dict[str, dict[str, Any]] = {}
    for item in [*(baseline.get("revisions") or []), *(local.get("revisions") or [])]:
        if isinstance(item, dict) and item.get("id"):
            seen[str(item["id"])] = item
    if seen:
        merged["revisions"] = list(seen.values())[-MAX_REVISIONS:]
    return merged


def active_ai_locale() -> str:
    """Resolve prompt profile language from ASTRA_AI_LOCALE (default ``en-US`` for new installs)."""
    try:
        from astra_backend.config import env_str
        raw = env_str("ASTRA_AI_LOCALE").strip().lower()
    except ImportError:
        from astra_backend.env_loader import env_value
        raw = (env_value("ASTRA_AI_LOCALE") or "").strip().lower()
    if raw.startswith("zh"):
        return "zh-CN"
    return "en-US"


def load_library() -> dict[str, Any]:
    """读方案库 = `BASELINE_FILE`（出厂基线）⊕ `LOCAL_FILE`（用户改动，本地优先）。

    两个文件都在时以本地为准；本地不在（用户还没改过任何东西）时**就等于基线**，
    行为与双文件改造前逐位相同。
    """
    local_exists = LOCAL_FILE.exists()
    local_raw = _read_json_dict(LOCAL_FILE)
    payload = _merge_libraries(_read_json_dict(BASELINE_FILE), local_raw)
    active = str(payload.get("active_profile_id") or "allpattern_swing")
    if (
        not local_exists
        and active == "allpattern_swing"
        and active_ai_locale() == "en-US"
        and "allpattern_swing_en" in (payload.get("profiles") or {})
    ):
        active = "allpattern_swing_en"
    if active not in PRESETS and active not in payload["profiles"]:
        active = "allpattern_swing"
    payload["active_profile_id"] = active
    # Backward compatibility for old API/tests.
    payload["active_style"] = active if active in PRESETS else "custom"
    payload["custom"] = copy.deepcopy(payload["profiles"].get(active) or payload["profiles"].get("custom-default") or EMPTY_CUSTOM)
    return payload


def _library_lock():
    """提示词方案库跨进程互斥锁（优先使用可重入后端文件锁，不可用时回退至 LOCAL_FILE 本地 flock）。"""
    try:
        from astra_backend.file_locks import file_lock
        return file_lock(LOCAL_FILE)
    except Exception:
        return local_file_lock(LOCAL_FILE)


def _locked_library(fn):
    """装饰器：整个 load→改→save 期间持锁（可重入，嵌套 save_library 不会自锁）。"""
    @functools.wraps(fn)
    def _wrapper(*args, **kwargs):
        with _library_lock():
            return fn(*args, **kwargs)
    return _wrapper


@_locked_library
def save_library(payload: dict[str, Any]) -> None:
    # Accept the v1 shape used by older admin clients. If a caller changed only
    # active_style/custom while active_profile_id still equals the persisted value,
    # treat it as an intentional legacy update.
    legacy_update = "profiles" not in payload
    if not legacy_update and "active_style" in payload:
        try:
            persisted_active = load_library().get("active_profile_id", "stable")
        except (OSError, json.JSONDecodeError, ValueError):
            persisted_active = "stable"
        requested_style = str(payload.get("active_style") or "stable")
        mapped_active = requested_style if requested_style in PRESETS else "custom"
        current_mapped = payload.get("active_profile_id") if payload.get("active_profile_id") in PRESETS else "custom"
        legacy_update = payload.get("active_profile_id", "stable") == persisted_active and mapped_active != current_mapped
    if legacy_update:
        existing = load_library()
        legacy_custom = copy.deepcopy(payload.get("custom") or existing.get("custom") or {})
        if any(legacy_custom.get(key) for key in TEMPLATE_KEYS): legacy_custom["editor_mode"] = "advanced"
        custom = _clean_profile(legacy_custom, "custom-default")
        existing["profiles"][custom["id"]] = custom
        style = str(payload.get("active_style") or "stable")
        existing["active_profile_id"] = style if style in PRESETS else custom["id"]
        payload = existing
    normalized = _migrate(payload)
    normalized.pop("active_style", None); normalized.pop("custom", None)
    # ⚠️ 只写**本地**文件，且只写"真差异"（见 `_is_user_owned`）。
    # 基线是出厂交付物，应用**永不写它** —— 写它就等于把用户改动塞回 git 跟踪的文件，
    # 又会把工作区弄脏（那正是本次要消除的形态）。
    shipped = _shipped_profiles(_read_json_dict(BASELINE_FILE) or {})
    local = {
        "version": 2,
        "active_profile_id": normalized.get("active_profile_id", "stable"),
        "profiles": {pid: prof for pid, prof in normalized["profiles"].items()
                     if _is_user_owned(pid, prof, shipped)},
        "revisions": list(normalized.get("revisions") or [])[-MAX_REVISIONS:],
    }
    _atomic_write(LOCAL_FILE, local)


def resolve_profile(profile: dict[str, Any]) -> dict[str, Any]:
    """Compile ordered module pipelines while preserving V2 simple-profile compatibility."""
    return resolve_profile_impl(profile, compile_modules_fn=compile_modules)


def _resolve_profile_base(base: str, profile: dict[str, Any] | None, pipeline: str) -> str:
    """英文交易方案在传入默认中文基座 `SYSTEM_PROMPT` 时自动切换到英文只读 Schema 基座。"""
    if pipeline != "trading_system" or not _is_english_trading_profile(profile):
        return base
    _, en_schema = _get_en_trading_schema()
    if not en_schema.strip():
        return base
    zh_base = base_template_text("trading_system")
    if not str(base or "").strip() or str(base).strip() == str(zh_base or "").strip():
        return en_schema
    return base


def _canonical_locked_modules(pipeline: str) -> dict[str, str]:
    """代码基座里**只读**模块的 `{标题: 逐字正文}`（当前 = 中/英文输出 JSON Schema）。

    只读的判据是"由代码基座文本解析出来"，而不是方案里自称的 `locked` 字段 ——
    否则用户把任意模块标个 `locked` 就能免检。
    """
    locked_map: dict[str, str] = {}
    text = base_template_text(pipeline)
    if str(text or "").strip():
        locked_map.update({
            str(m["title"]): str(m["content"])
            for m in text_to_modules(text, "base", locked=True)
        })
    if pipeline == "trading_system":
        _, en_text = _get_en_trading_schema()
        if en_text.strip():
            locked_map.update({
                str(m["title"]): str(m["content"])
                for m in text_to_modules(en_text, "base", locked=True)
            })
    return locked_map


def validate_profile(profile: dict[str, Any]) -> dict[str, Any]:
    """Validate a prompt profile against variable, size, guardrail, and readonly-schema contracts."""
    return validate_profile_impl(profile, canonical_locked_fn=_canonical_locked_modules)


def _revision(profile: dict[str, Any], action: str, note: str = "") -> dict[str, Any]:
    return {"id": f"rev-{uuid.uuid4().hex[:12]}", "profile_id": profile["id"], "action": action, "note": str(note)[:240], "created_at": _now(), "snapshot": copy.deepcopy(profile)}


@_locked_library
def create_profile(name: str, description: str = "", source_id: str = "allpattern_swing", note: str = "创建方案") -> dict[str, Any]:
    library = load_library()
    source = get_profile(source_id)
    profile_data = copy.deepcopy(source)
    profile_data.update({
        "id": f"custom-{uuid.uuid4().hex[:10]}",
        "name": name,
        "description": description,
        "created_at": _now(),
        "updated_at": _now(),
    })
    profile = _clean_profile(profile_data)
    check = validate_profile(profile)
    if not check["valid"]:
        raise ValueError("；".join(check["errors"]))
    library["profiles"][profile["id"]] = profile
    library["revisions"].append(_revision(profile, "create", note))
    library["revisions"] = library["revisions"][-MAX_REVISIONS:]
    save_library(library)
    return profile


@_locked_library
def update_profile(profile_id: str, changes: dict[str, Any], note: str = "更新方案") -> dict[str, Any]:
    library = load_library()
    if profile_id in PRESETS and profile_id not in library["profiles"]:
        # 出厂预设需先经 _clean_profile 归一化，保证与已保存管线结构口径一致
        current = _clean_profile(copy.deepcopy(PRESETS[profile_id]), profile_id)
        current["editable"] = True
    elif profile_id in library["profiles"]:
        current = library["profiles"][profile_id]
    else:
        raise ValueError("提示词方案不存在")
    accepted = {k: v for k, v in changes.items() if k in {"name", "description", "enabled", "editor_mode", "simple_policy", "pipelines", *TEMPLATE_KEYS}}
    # 调用方仅提交部分管线时，先与已存管线逐键合并再归一化，防止未提交管线退化为 legacy 导致重复前置 base
    submitted_keys = {k for k in TEMPLATE_KEYS if isinstance((changes.get("pipelines") or {}).get(k), list)}
    if submitted_keys:
        stored_pipelines = current.get("pipelines") if isinstance(current.get("pipelines"), dict) else {}
        merged = copy.deepcopy(stored_pipelines)
        for key in submitted_keys:
            # 提交里漏了 source/locked 时从已存同 id/同标题模块继承（见 _inherit_module_tags）
            submitted = _inherit_module_tags(accepted["pipelines"][key], stored_pipelines.get(key))
            # 被用户修改的基座模块须降级为 legacy 覆盖层，避免读路径归一化时被现网基座覆盖
            merged[key] = demote_edited_base_modules(submitted, _base_text_resolver(key), key)
        accepted["pipelines"] = merged
    flat_updates = [key for key in TEMPLATE_KEYS if key in accepted]
    submitted_keys |= set(flat_updates)
    if "pipelines" not in accepted and flat_updates:
        accepted["pipelines"] = copy.deepcopy(current.get("pipelines") or {})
        for key in flat_updates:
            # 不再无条件标 legacy——与基座逐字相同的模块保留 source=base，
            # 否则下一次渲染会把基座整段前置（提示词翻倍）。
            accepted["pipelines"][key] = align_pipeline_sources(
                text_to_modules(str(accepted[key] or ""), "legacy"), key)
        accepted["editor_mode"] = "modules"
    elif "editor_mode" not in accepted and any(str(accepted.get(key) or "").strip() for key in TEMPLATE_KEYS): accepted["editor_mode"] = "advanced"
    updated = _clean_profile({**current, **accepted, "updated_at": _now()}, profile_id)
    check = validate_profile(updated)
    if not check["valid"]: raise ValueError("；".join(check["errors"]))
    # 硬闸：未提交管线的渲染文本在保存前后必须保持一致（submitted_keys 取自原始请求）
    for key in TEMPLATE_KEYS:
        if key in submitted_keys: continue
        before = compile_modules((current.get("pipelines") or {}).get(key) or [])
        after = compile_modules((updated.get("pipelines") or {}).get(key) or [])
        if before.strip() != after.strip():
            raise ValueError(f"内部一致性错误：本次未提交 {key}，但其内容在保存过程中被改变（禁止静默改写其他管线）")
    library["profiles"][profile_id] = updated
    library["revisions"].append(_revision(updated, "update", note))
    library["revisions"] = library["revisions"][-MAX_REVISIONS:]
    save_library(library)
    return updated


@_locked_library
def delete_profile(profile_id: str) -> None:
    if profile_id in PRESETS:
        raise ValueError("内置预设不可删除")
    library = load_library()
    if profile_id == library["active_profile_id"]:
        raise ValueError("当前启用方案不能删除，请先切换方案")
    if profile_id in library["profiles"]:
        del library["profiles"][profile_id]
        save_library(library)
    else:
        raise ValueError("提示词方案不存在")


@_locked_library
def activate_profile(profile_id: str) -> dict[str, Any]:
    library = load_library()
    profile = get_profile(profile_id)
    if not profile.get("enabled", True): raise ValueError("该方案已停用")
    library["active_profile_id"] = profile_id
    save_library(library)
    return profile


def get_profile(profile_id: str) -> dict[str, Any]:
    library = load_library()
    if profile_id in library["profiles"]:
        return copy.deepcopy(library["profiles"][profile_id])
    if profile_id in PRESETS:
        preset = _clean_profile(copy.deepcopy(PRESETS[profile_id]), profile_id)
        preset["editable"] = True
        return preset
    raise ValueError("提示词方案不存在")


def profile_history(profile_id: str) -> list[dict[str, Any]]:
    return [copy.deepcopy(x) for x in reversed(load_library()["revisions"]) if x.get("profile_id") == profile_id]


@_locked_library
def rollback_profile(profile_id: str, revision_id: str) -> dict[str, Any]:
    library = load_library()
    revision = next((x for x in library["revisions"] if x.get("id") == revision_id and x.get("profile_id") == profile_id), None)
    if not revision:
        raise ValueError("历史版本不存在")
    restored = _clean_profile({**revision["snapshot"], "updated_at": _now()}, profile_id)
    check = validate_profile(restored)
    if not check["valid"]:
        raise ValueError("；".join(check["errors"]))
    library["profiles"][profile_id] = restored
    library["revisions"].append(_revision(restored, "rollback", f"回滚到 {revision_id}"))
    library["revisions"] = library["revisions"][-MAX_REVISIONS:]
    save_library(library)
    return restored


def export_profile(profile_id: str) -> dict[str, Any]:
    """Self-describing profile export: one JSON file is enough to restore an
    equivalent profile on any system of the same version, including the list of
    template variables the file is allowed to reference."""
    profile = get_profile(profile_id)
    payload = {k: profile.get(k) for k in ("name", "description", "editor_mode", "pipelines", "simple_policy", *TEMPLATE_KEYS)}
    return {
        "format": EXPORT_FORMAT,
        "version": EXPORT_VERSION,
        "exported_at": _now(),
        "profile_id": profile_id,
        "profile": payload,
        "variables": copy.deepcopy(TEMPLATE_VARIABLES_METADATA),
        "allowed_variables": sorted(ALLOWED_VARIABLES),
    }


@_locked_library
def import_profile(payload: dict[str, Any], name_override: str = "") -> dict[str, Any]:
    source, origin = _normalize_import_source(payload)
    library = load_library()
    profile_id = f"custom-{uuid.uuid4().hex[:10]}"
    profile_data = copy.deepcopy(source)
    profile_data["id"] = profile_id
    original_name = str(profile_data.get("name") or "").strip()
    if name_override:
        profile_data["name"] = name_override
    elif original_name:
        profile_data["name"] = f"{original_name}（导入）"[:60]
    else:
        profile_data["name"] = "导入方案"
    profile_data["created_at"] = _now()
    profile_data["updated_at"] = _now()
    profile = _clean_profile(profile_data, profile_id)
    check = validate_profile(profile)
    if not check["valid"]:
        unknown = _unknown_variable_errors(check["errors"])
        if unknown:
            raise ValueError("导入文件包含未知变量，请对照导出文件中的 allowed_variables 清单修正：\n- " + "\n- ".join(unknown))
        raise ValueError("；".join(check["errors"]))
    library["profiles"][profile["id"]] = profile
    origin_label = {"wrapped": "标准导出包", "library": "整库导出文件", "bare": "裸方案对象"}.get(origin, "未知来源")
    library["revisions"].append(_revision(profile, "import", f"导入方案（{origin_label}）"))
    library["revisions"] = library["revisions"][-MAX_REVISIONS:]
    save_library(library)
    return profile


def _import_with_templates(source: dict[str, Any], name_override: str) -> dict[str, Any]:
    return import_profile({"format": EXPORT_FORMAT, "version": EXPORT_VERSION, "profile": source}, name_override)


def active_profile() -> dict[str, Any]:
    return resolve_profile(get_profile(load_library()["active_profile_id"]))


# Backward-compatible aliases for policy snapshot & external modules
load_active_profile = active_profile
load_prompt_config = load_library
save_prompt_config = save_library


def all_profiles() -> list[dict[str, Any]]:
    library = load_library()
    profiles_map = copy.deepcopy(library["profiles"])
    result = []
    for pid in ("allpattern_swing",):
        if pid in profiles_map:
            result.append(profiles_map.pop(pid))
        elif pid in PRESETS:
            preset = _clean_profile(copy.deepcopy(PRESETS[pid]), pid)
            preset["editable"] = True
            result.append(preset)
    result.extend(profiles_map.values())
    return result


def apply_module_layout(base: str, profile: dict[str, Any], pipeline: str, label: str, context: dict[str, Any] | None = None) -> str:
    """Build a real message from base sections plus ordered profile modules."""
    return apply_module_layout_impl(
        base,
        profile,
        pipeline,
        label,
        context,
        resolve_profile_base_fn=_resolve_profile_base,
        base_template_modules_fn=base_template_modules,
        normalize_base_modules_fn=normalize_base_modules,
        text_to_modules_fn=text_to_modules,
        compile_modules_fn=compile_modules,
        render_variables_fn=render_variables,
    )


def pipeline_view(base: str, profile: dict[str, Any], pipeline: str) -> list[dict[str, Any]]:
    return _tpl_pipeline_view(_resolve_profile_base(base, profile, pipeline), profile, pipeline,
                              max_template_chars=MAX_TEMPLATE_CHARS,
                              base_text_resolver=_base_text_resolver)


def append_layer(base: str, layer: str, label: str) -> str:
    return _tpl_append_layer(base, layer, label)
