"""账户权益聚合与组合风险计算引擎。

设计原则：
1. 严格隔离环境：demo 与 live 物理隔离，严禁跨环境相加。
2. 未知 ≠ 0：非 ready 或缺失数据的交易所不计入聚合分母，并在 reporting_venues 中显式标示。
3. 纯函数无锁无 IO，便于多端点复用与单元测试。
"""
from __future__ import annotations

from typing import Any, Dict, List


def aggregate_venue_accounts(venues_dict: Dict[str, Any], environment: str) -> Dict[str, Any]:
    """按资金环境聚合账户权益与组合风险（OKX 专用）。

    入参：
    - venues_dict: {"okx": {...}} 各所只读卡片
    - environment: "demo" | "live"
    """
    from .editions import get_edition

    edition = get_edition()
    allowed_envs = edition.env_modes
    env = str(environment or "").strip().lower()
    if env not in allowed_envs:
        allowed_text = " / ".join(repr(m) for m in allowed_envs)
        raise ValueError(f"environment 必须为 {allowed_text}，收到: {environment!r}")

    total_equity = 0.0
    total_available = 0.0
    total_positions = 0
    total_open_orders = 0
    active_venues: List[str] = []
    venue_equities: Dict[str, float] = {}

    target_venues = (edition.venue,)
    for v in target_venues:
        card = venues_dict.get(v)
        if not isinstance(card, dict):
            continue
        # 仅当状态为 ready 且具有有效数值时计入聚合
        if card.get("status") == "ready":
            eq = card.get("equity")
            avail = card.get("available")
            # 对称门限：仅当权益有效时才将账户卡计入聚合与可用余额，防止可用余额污染未入账的权益分母
            if eq is not None and isinstance(eq, (int, float)) and eq >= 0:
                eq_val = float(eq)
                total_equity += eq_val
                venue_equities[v] = eq_val
                active_venues.append(v)
                if avail is not None and isinstance(avail, (int, float)) and avail >= 0:
                    total_available += float(avail)
            pos_cnt = card.get("positions_count")
            if isinstance(pos_cnt, int) and pos_cnt >= 0:
                total_positions += pos_cnt
            ord_cnt = card.get("open_orders_count")
            if isinstance(ord_cnt, int) and ord_cnt >= 0:
                total_open_orders += ord_cnt

    total_equity = round(total_equity, 2)
    total_available = round(total_available, 2)
    margin_used = round(max(0.0, total_equity - total_available), 2)
    utilization_pct = round((margin_used / total_equity) * 100.0, 2) if total_equity > 0 else 0.0

    # 风险等级判定
    if utilization_pct > 70.0:
        risk_level = "HIGH"
    elif utilization_pct > 30.0:
        risk_level = "MEDIUM"
    else:
        risk_level = "LOW"

    # 资产分布百分比
    distribution: Dict[str, Dict[str, float]] = {}
    for v in target_venues:
        v_eq = venue_equities.get(v, 0.0)
        share = round((v_eq / total_equity) * 100.0, 2) if total_equity > 0 else 0.0
        distribution[v] = {
            "equity": round(v_eq, 2),
            "share_pct": share,
        }

    return {
        "environment": env,
        "total_equity": total_equity,
        "total_available": total_available,
        "margin_used": margin_used,
        "utilization_pct": utilization_pct,
        "risk_level": risk_level,
        "positions_count": total_positions,
        "open_orders_count": total_open_orders,
        "active_venues_count": len(active_venues),
        "reporting_venues": active_venues,
        "asset_distribution": distribution,
    }
