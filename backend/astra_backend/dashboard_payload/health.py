"""AI 健康度、交易心法渲染与行情/健康快照装配（路径常量由调用方注入）。"""
from __future__ import annotations

import json
import logging
import os
import time

__all__ = ["load_trading_memory_md", "_memory_freshness_note",
           "build_ai_health", "_load_cross_venue_data"]
_logger = logging.getLogger(__name__)


def load_trading_memory_md(memory_file: str | os.PathLike[str], data_dir: str | os.PathLike[str], ) -> str:
    """Render the live heuristic memory library.

    The structured store (data/structured_trading_memory.json) is the single
    authority written by the self-evolution engine; the legacy markdown file is
    only a fallback. Reading the file alone freezes the homepage panel on the
    last hand-edited snapshot while the engine keeps revising lessons.
    """
    rendered = ""
    try:
        from scripts.evolution_shield import render_trading_memory
        rendered = render_trading_memory(memory_file, os.path.join(data_dir, "ai_trading_memory.json")) or ""
    except Exception:
        rendered = ""
    if rendered.strip():
        return rendered + _memory_freshness_note(data_dir)
    if os.path.exists(memory_file):
        try:
            with open(memory_file, "r", encoding="utf-8") as f:
                return f.read()
        except Exception:
            return ""
    return ""


def _memory_freshness_note(data_dir: str | os.PathLike[str], ) -> str:
    """One-line provenance footer so the panel visibly tracks engine revisions."""
    structured = os.path.join(data_dir, "structured_trading_memory.json")
    try:
        with open(structured, "r", encoding="utf-8") as f:
            store = json.load(f)
        lessons = store.get("lessons") or []
        stamps = [i.get("created_at") for i in lessons if i.get("created_at")]
        if stamps:
            from astra_backend.time_utils import get_business_timezone, parse_instant, timezone_offset_label
            tz_biz = get_business_timezone()
            newest = max(
                stamps,
                key=lambda s: ((p.timestamp() if (p := parse_instant(s)) is not None else float("-inf")), str(s)),
            )
            parsed = parse_instant(newest)
            tz_label = f"UTC{timezone_offset_label(dt=parsed, tz_name=tz_biz)}"
            if parsed is not None:
                local = parsed.astimezone(tz_biz).strftime("%Y-%m-%d %H:%M:%S")
            else:
                local = str(newest)[:19]
            return (
                f"\n\n> 权威来源: structured_trading_memory.json"
                f" | 修订 {str(store.get('revision'))[:8]} | 共 {len(lessons)} 条心法"
                f" | 最近更新 {local} ({tz_label})"
            )
        return f"\n\n> 权威来源: structured_trading_memory.json | 共 {len(lessons)} 条心法"
    except Exception:
        return ""


def build_ai_health(data_dir: str | os.PathLike[str], ai_history_list):
    """汇总决策缓存年龄、委员会开关状态与最近周期执行结果，供前端推演页展示。"""
    out: dict = {}
    try:
        _dec_file = os.path.join(data_dir, "ai_brain_decisions.json")
        if os.path.exists(_dec_file):
            with open(_dec_file, "r", encoding="utf-8") as f:
                _dec = json.load(f)
            _ts = [int(v.get("timestamp") or 0) for v in _dec.values() if isinstance(v, dict)]
            if _ts:
                out["decision_age_seconds"] = max(0, int(time.time() - max(_ts)))
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        _logger.debug("Failed to read ai_brain_decisions in build_ai_health: %s", exc)
    try:
        with open(os.path.join(data_dir, "council_config.json"), "r", encoding="utf-8") as f:
            _cc = json.load(f)
        out["council_enabled"] = bool(_cc.get("enabled"))
        out["council_timeout"] = _cc.get("timeout_seconds")
    except (OSError, json.JSONDecodeError, AttributeError, TypeError, ValueError) as exc:
        _logger.debug("Failed to read council_config in build_ai_health: %s", exc)
    if ai_history_list:
        out["last_cycle_time"] = ai_history_list[0].get("time")
        _cs = ai_history_list[0].get("council_status")
        out["last_council_status"] = _cs if isinstance(_cs, dict) else None
    return out


def _load_cross_venue_data(data_dir: str | os.PathLike[str], decisions_file: str | os.PathLike[str], ) -> dict:
    """只读聚合本地 venue_health.json 与 ai_brain_decisions.json，生成行情与健康快照（任一路异常独立降级）。"""
    out = {"updated_utc": "", "package_count": 0, "venues": {}, "symbols": {}, "by_asset": {}}

    sym_rows = {}
    try:
        with open(os.path.join(data_dir, "venue_health.json"), "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            out["updated_utc"] = str(raw.get("updated_utc") or "")
            out["package_count"] = int(raw.get("package_count") or 0)
            venues = raw.get("venues")
            out["venues"] = venues if isinstance(venues, dict) else {}
            symbols = raw.get("symbols")
            if isinstance(symbols, dict):
                sym_rows = {str(k).upper(): v for k, v in symbols.items() if isinstance(v, dict)}
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        _logger.debug("Failed to read venue_health.json: %s", exc)
    out["symbols"] = sym_rows

    # 决策缓存侧素材：asset -> okx_last
    src = {}
    try:
        with open(decisions_file, "r", encoding="utf-8") as f:
            cache = json.load(f)
        if isinstance(cache, dict):
            for inst_id, entry in cache.items():
                if not isinstance(entry, dict):
                    continue
                asset = str(entry.get("name") or str(inst_id).split("-")[0]).upper().strip()
                if not asset:
                    continue
                rt = entry.get("raw_ticker")
                src[asset] = {"okx_last": (rt.get("last") if isinstance(rt, dict) else None) or ""}
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        _logger.debug("Failed to read decisions_file in _load_cross_venue_data: %s", exc)

    for asset in src.keys() | sym_rows.keys():
        sym = sym_rows.get(asset) or {}
        okx = sym.get("okx") or src.get(asset, {}).get("okx_last") or ""
        out["by_asset"][asset] = {"okx_last": okx}
    return out
