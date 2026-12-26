"""Project instrument coverage and quote freshness."""
from __future__ import annotations

from typing import Any

#: 行情快照可容忍年龄（秒）。超过即视为"未核实" —— 展示面**绝不**把读不到升级成绿。
#: 取值 = 一个完整交易巡检周期（15 分钟）：周期内写下的行情都算新鲜。
MARKET_SNAPSHOT_MAX_AGE_S = 900.0


def _base_symbol(raw: Any) -> str:
    label = str(raw or "").strip().upper()
    for sep in ("-", "_", "/"):
        if sep in label:
            label = label.split(sep, 1)[0].strip().upper()
            break
    if label.endswith("USDT") and len(label) > 4:
        label = label[:-4]
    return label


def project_pool_health(roster: list[Any], cache: Any) -> dict[str, Any]:
    """从当前标的池与实时缓存快照投影生成交易所健康状态（ok/failed/unknown）。"""
    names: list[str] = []
    for item in roster or []:
        if not isinstance(item, dict):
            continue
        label = str(item.get("name") or "").strip().upper()
        if not label:
            label = _base_symbol(item.get("instId"))
        if label:
            names.append(label)
    if not names:
        return {"ok": [], "failed": [], "unknown": [], "total": 0,
                "source": "instrument_pool", "note": "标的池不可信（缺失/损坏/为空）⇒ 不展示任何健康名单"}

    ages = None
    rows: dict[str, dict[str, Any]] = {}
    if isinstance(cache, dict):
        health_block = cache.get("data_health") if isinstance(cache.get("data_health"), dict) else {}
        ages = health_block.get("cache_age_seconds")
        for row in (cache.get("factors") or []):
            if not isinstance(row, dict):
                continue
            key = _base_symbol(row.get("name") or row.get("instId"))
            if key:
                rows[key] = row

    def _stale(age: Any) -> bool:
        if not isinstance(age, (int, float)):
            return True                      # 读不到年龄 ⇒ 不可判定 ⇒ 按过期处理
        return float(age) > MARKET_SNAPSHOT_MAX_AGE_S

    if not rows or _stale(ages):
        return {"ok": [], "failed": [], "unknown": names, "total": len(names),
                "source": "pool+dashboard_cache",
                "note": f"行情快照{'缺失' if not rows else '已过期'}（cache_age_seconds={ages!r}）⇒ 全部标的未核实"}

    ok: list[str] = []
    failed: list[str] = []
    for label in names:
        row = rows.get(label)
        try:
            price = float((row or {}).get("price") or 0.0)
        except (TypeError, ValueError):
            price = 0.0
        (ok if price > 0 else failed).append(label)
    return {"ok": ok, "failed": failed, "unknown": [], "total": len(names),
            "source": "pool+dashboard_cache", "observed_age_s": ages}
