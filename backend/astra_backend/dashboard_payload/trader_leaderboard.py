"""分币种战绩榜构造（纯函数：按 pnl 降序排列，胜率分母保持与 by_inst["trades"] 对齐）。"""
from __future__ import annotations

from typing import Any, Dict, List

__all__ = ["build_inst_leaderboard"]


def build_inst_leaderboard(by_inst: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """`by_inst` → 按盈亏降序的分币种行。

    返回新列表；`by_inst` 不被修改。
    """
    inst_leaderboard: List[Dict[str, Any]] = []
    for inst, s in by_inst.items():
        w_r = round((s["wins"] / s["trades"]) * 100, 1) if s["trades"] > 0 else 0.0
        inst_leaderboard.append({
            "inst": inst,
            "trades": s["trades"],
            "wins": s["wins"],
            "losses": s["losses"],
            "win_rate": w_r,
            "pnl": round(s["pnl"], 2)
        })
    inst_leaderboard.sort(key=lambda x: x["pnl"], reverse=True)
    return inst_leaderboard
