"""提示词模板编译与管线布局转换工具（文本 ⇄ 模块 ⇄ 管线布局）。

依赖 `MAX_TEMPLATE_CHARS`、`_BASE_TEMPLATE_SOURCES` 与可变缓存 `_BASE_TEMPLATE_CACHE`
均由调用方显式传入，避免模块级全局绑定造成状态分叉。
"""

from __future__ import annotations

import copy
import hashlib
import importlib
import logging
import re

_logger = logging.getLogger(__name__)
import sys
import uuid
from typing import Any, Callable

# 分节标题解析（纯正则、无路径常量）。支持 `【...】`、`=== [...] ===` 与 `## ...`。
_SECTION_RE = re.compile(r"(?m)(?=^(?:={0,30}\s*(?:【[^\n】]+】|\[[^\n\]]+\])[^\n]*|##\s+[^\n#][^\n]*)$)")

#: 语义变量插槽的语法（与 `scripts/prompt_library.py::_VAR_RE` **同形**：
#: 门面那份带 `ALLOWED_VARIABLES` 校验，本模块只做"这段文本带不带插槽"的结构判定，
#: 故不引入门面的白名单（否则纯模块反向依赖配置面）。
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


def _base_module_id(module: dict[str, Any]) -> str:
    """基座模块的 id：有就用，没有就按**标题**确定性派生（与 `_module` 同一派生器）。"""
    return str(module.get("id") or stable_base_module_id(str(module.get("title") or "")))


def _base_index(out: list[dict[str, Any]], title: str) -> int:
    """在已排好的模块序列中定位指定标题基座模块的下标（保持模块级函数以便 AST 独立分析）。"""
    return next(i for i, m in enumerate(out)
                if str(m.get("title") or "") == title
                and str(m.get("source") or "") == "base")


def overlay_module_id(title: str, content: str) -> str:
    """由标题与正文确定性派生 `legacy` 覆盖层 ID，避免与回插的基座模块 ID 冲突。"""
    digest = hashlib.sha1(f"astra-overlay::{title}::{content}".encode("utf-8")).hexdigest()[:10]
    return f"module-overlay-{digest}"


def _carries_unique_slot(stored: str, canonical: str) -> bool:
    """判断存档文本是否包含基座说明文本中不存在的动态变量插槽，防止插槽载体被说明文本覆盖。"""
    stored_slots = set(_PLACEHOLDER_RE.findall(str(stored or "")))
    if not stored_slots:
        return False
    return bool(stored_slots - set(_PLACEHOLDER_RE.findall(str(canonical or ""))))


def stable_base_module_id(title: str) -> str:
    """基座模块的**确定性** id（由标题派生）。"""
    # 种子已由历史前缀 `r20-base-module::` 迁至 `astra-base-module::`：
    # 出厂基线不持久化 `module-base-*` ID，合并对齐按标题匹配，种子仅作内部哈希输入。
    digest = hashlib.sha1(f"astra-base-module::{title}".encode("utf-8")).hexdigest()[:10]
    return f"module-base-{digest}"

def _module(module: dict[str, Any], index: int = 0, *,
            max_template_chars: int) -> dict[str, Any]:
    title = str(module.get("title") or f"模块 {index+1}").strip()[:100]
    source = str(module.get("source") or "custom")[:40]
    fallback_id = stable_base_module_id(title) if source == "base" else f"module-{uuid.uuid4().hex[:10]}"
    return {"id":str(module.get("id") or fallback_id)[:80],"title":title,"content":str(module.get("content") or "").strip()[:max_template_chars],"enabled":bool(module.get("enabled",True)),"locked":bool(module.get("locked",False)),"source":source}

def _extract_section_title(first_line: str, fallback: str) -> str:
    m_zh = re.search(r"【([^】]+)】", first_line)
    if m_zh:
        return m_zh.group(1)
    m_en = re.match(r"^={0,30}\s*\[([^\]]+)\]", first_line)
    if m_en:
        return m_en.group(1).strip()
    m_md = re.match(r"^##\s+(.+?)\s*$", first_line)
    if m_md:
        return m_md.group(1).strip()
    return first_line or fallback


def text_to_modules(text: str, source: str = "legacy", locked: bool = False, *,
                    max_template_chars: int) -> list[dict[str, Any]]:
    chunks=[chunk.strip() for chunk in _SECTION_RE.split(str(text or "")) if chunk.strip()]
    if not chunks and str(text or "").strip(): chunks=[str(text).strip()]
    result=[]
    for i,chunk in enumerate(chunks):
        first=chunk.splitlines()[0].strip(" =") if chunk.splitlines() else f"模块 {i+1}"
        title=_extract_section_title(first, f"模块 {i+1}")[:100]
        result.append(_module({"title":title,"content":chunk,"locked":locked,"source":source},i,
                          max_template_chars=max_template_chars))
    return result

def compile_modules(modules: list[dict[str, Any]]) -> str:
    return "\n\n".join(
        str(item.get("content") or "")
        for item in modules
        if isinstance(item, dict) and item.get("enabled", True) and str(item.get("content") or "").strip()
    ).strip()

def base_template_modules(text: str, pipeline: str, *,
                          max_template_chars: int,
                          base_text_resolver: Callable[[str], str]) -> list[dict[str, Any]]:
    modules = text_to_modules(text, "base", locked=False,
                  max_template_chars=max_template_chars)
    for module in modules:
        module["locked"] = False
    return modules

def normalize_base_modules(modules: list[dict[str, Any]], base_text: str, pipeline: str, *,
                           max_template_chars: int,
                           canonical_modules: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """将方案中的基座模块与现网基座定义对齐（幂等操作）。

    - `source=="base"` 且标题或正文命中现网基座：同步为现网基座内容并保留启用状态；
    - 标题已失效且正文无法匹配：降级为 `legacy` 保留用户内容；
    - 缺失的现网基座模块按规范顺序插回对应相对位置。
    """
    if not isinstance(modules, list):
        return []
    items = [m for m in modules if isinstance(m, dict)]
    if not items or not str(base_text or "").strip():
        return items
    # `canonical_modules` 快路径：`apply_module_layout` / `pipeline_view` 已经算过同一份
    # 基座模块，直接复用可省掉每个交易周期两次 9.7k 字符的正则切分。
    canonical = canonical_modules if isinstance(canonical_modules, list) and canonical_modules else \
        text_to_modules(base_text, "base", locked=False, max_template_chars=max_template_chars)
    if not canonical:
        return items
    by_title = {str(m.get("title") or ""): m for m in canonical}
    by_content: dict[str, dict[str, Any]] = {}
    for module in canonical:
        by_content.setdefault(str(module.get("content") or ""), module)

    kept: list[dict[str, Any]] = []
    for item in items:
        title = str(item.get("title") or "")
        if str(item.get("source") or "") != "base":
            kept.append(item)
            continue
        live = by_title.get(title)
        if live is None:
            # 标题对不上：先按**内容**认亲（改标题不改正文的基座升级）
            live = by_content.get(str(item.get("content") or ""))
        if live is not None:
            stored_content = str(item.get("content") or "")
            # ⚠️ 基座模块的 `id` 一律用 `_base_module_id` 兜底，**不得**直接索引 `live["id"]`：
            # `canonical_modules` 是调用方传进来的（门面传 `base_template_modules` 的结果，
            # 但测试替身/未来调用点可能给的是**裸 dict**）。实测 `KeyError: 'id'` 让
            # `tests/core/test_apply_module_layout_main.py` 连红 12 例 —— 单元测试的价值所在。
            live_id = _base_module_id(live)
            if _carries_unique_slot(stored_content, str(live.get("content") or "")):
                # 插槽载体（如 {{trading_memory}}）：基座文本只是说明版，不得覆盖
                kept.append({**item, "source": "base",
                             "id": str(item.get("id") or live_id),
                             "enabled": bool(item.get("enabled", True))})
            else:
                kept.append({**live,
                             "id": str(item.get("id") or live_id),
                             "enabled": bool(item.get("enabled", True))})
        else:
            kept.append({**item, "source": "legacy",
                         "id": overlay_module_id(title, str(item.get("content") or ""))})

    out = list(kept)
    present = {str(m.get("title") or "") for m in out
               if str(m.get("source") or "") == "base"}

    for idx, live in enumerate(canonical):
        title = str(live.get("title") or "")
        if title in present:
            continue
        later = next((str(m.get("title") or "") for m in canonical[idx + 1:]
                      if str(m.get("title") or "") in present), None)
        if later is not None:
            pos = _base_index(out, later)
        else:
            earlier = next((str(m.get("title") or "") for m in reversed(canonical[:idx])
                            if str(m.get("title") or "") in present), None)
            pos = 0 if earlier is None else _base_index(out, earlier) + 1
        out.insert(pos, {**live, "id": _base_module_id(live), "enabled": True})
        present.add(title)
    return out


def demote_edited_base_modules(modules: list[dict[str, Any]], base_text: str, pipeline: str, *,
                               max_template_chars: int) -> list[dict[str, Any]]:
    """保存路径：将内容已偏离现网基座（且不含独有变量插槽）的模块降级为 `legacy` 覆盖层。"""
    if not isinstance(modules, list):
        return []
    items = [m for m in modules if isinstance(m, dict)]
    if not items or not str(base_text or "").strip():
        return items
    canonical = text_to_modules(base_text, "base", locked=False,
                                max_template_chars=max_template_chars)
    if not canonical:
        return items
    by_title = {str(m["title"]): m for m in canonical}
    out: list[dict[str, Any]] = []
    for item in items:
        if str(item.get("source") or "") != "base":
            out.append(item)
            continue
        live = by_title.get(str(item.get("title") or ""))
        content = str(item.get("content") or "")
        if (live is not None
                and content != str(live.get("content") or "")
                and not _carries_unique_slot(content, str(live.get("content") or ""))):
            out.append({**item, "source": "legacy",
                        "id": overlay_module_id(str(item.get("title") or ""), content)})
        else:
            out.append(item)
    return out


def base_template_text(pipeline: str, *,
                       sources: dict[str, Any],
                       cache: dict[str, str]) -> str:
    """取代码基座文本；取不到时返回空串（调用方必须退化为"不改来源"，绝不臆造）。"""
    if pipeline in cache:
        return cache[pipeline]
    entry = sources.get(pipeline)
    if not entry:
        return ""
    attribute, candidates = entry
    module = next((sys.modules[name] for name in candidates if name in sys.modules), None)
    if module is None:
        for name in candidates:
            try:
                module = importlib.import_module(name)
                break
            except Exception:
                _logger.debug("Optional prompt template module %s unavailable", name)
                continue
    if module is None:
        return ""
    text = str(getattr(module, attribute, "") or "")
    if text:
        cache[pipeline] = text
    return text

def align_pipeline_sources(modules: list[dict[str, Any]], pipeline: str, *,
                           max_template_chars: int,
                           base_text_resolver: Callable[[str], str]) -> list[dict[str, Any]]:
    """把重建出来的模块与代码基座对齐（只按**逐字相同**判定，避免误认亲）。"""
    base_text = base_text_resolver(pipeline)
    if not base_text or not modules:
        return modules
    base_by_title = {m["title"]: m for m in text_to_modules(base_text, "base",
                                                max_template_chars=max_template_chars)}
    aligned: list[dict[str, Any]] = []
    for module in modules:
        candidate = base_by_title.get(str(module.get("title") or ""))
        if candidate and candidate.get("content") == module.get("content"):
            aligned.append({**candidate, "enabled": bool(module.get("enabled", True))})
        else:
            aligned.append(module)
    return aligned

def _inherit_module_tags(submitted: list[Any], stored: Any) -> list[Any]:
    """提交的模块缺 source/locked 时，从同 id（或同标题）的已存模块继承。

    避免前端提交缺失 `source="base"` 标签时被 `apply_module_layout` 误判为无基座模块而重复前置；
    显式传入的值永远优先。
    """
    if not isinstance(stored, list) or not stored:
        return submitted
    by_id = {str(m.get("id")): m for m in stored if isinstance(m, dict) and m.get("id")}
    by_title = {str(m.get("title")): m for m in stored if isinstance(m, dict) and m.get("title")}
    out: list[Any] = []
    for item in submitted:
        if not isinstance(item, dict):
            out.append(item)
            continue
        ref = by_id.get(str(item.get("id"))) or by_title.get(str(item.get("title")))
        if isinstance(ref, dict):
            merged = dict(item)
            for field in ("source", "locked"):
                if field not in item and field in ref:
                    merged[field] = ref[field]
            out.append(merged)
        else:
            out.append(item)
    return out

def pipeline_view(base: str, profile: dict[str, Any], pipeline: str, *,
                  max_template_chars: int,
                  base_text_resolver: Callable[[str], str]) -> list[dict[str, Any]]:
    base_modules = base_template_modules(base, pipeline,
                                        max_template_chars=max_template_chars,
                                        base_text_resolver=base_text_resolver)
    current = ((profile.get("pipelines") or {}).get(pipeline) if isinstance(profile.get("pipelines"), dict) else [])
    if isinstance(current, list) and current:
        # 预览侧同步执行基座归一化，确保工坊视图与渲染输出一致
        view = normalize_base_modules(copy.deepcopy(current), base, pipeline,
                                      max_template_chars=max_template_chars,
                                      canonical_modules=base_modules)
        for m in view:
            m["locked"] = False
        return view
    return base_modules + (text_to_modules(str(profile.get(pipeline) or ""), "custom",
                               max_template_chars=max_template_chars) if profile.get(pipeline) else [])

def append_layer(base: str, layer: str, label: str) -> str:
    layer = (layer or "").strip()
    return base if not layer else f"{base.rstrip()}\n\n======================= 【{label}】 =======================\n{layer}"
