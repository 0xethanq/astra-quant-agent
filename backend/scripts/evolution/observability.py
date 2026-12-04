"""开仓快照可观测性审计与离场归因覆盖率统计。

提供 `DYNAMICS_FIELDS`（7 梯队因子字段）、`RETIRED_DYNAMICS_FIELDS`（兼容历史旧字段）、
`DYNAMICS_OBSERVED_MIN`（由字段数按比例推导）、逐单分类与全局覆盖率审计。
"""

from __future__ import annotations

import datetime
from typing import Dict, List, Optional

from astra_backend.time_utils import parse_beijing

__all__ = [
    "DYNAMICS_FIELDS",
    "RETIRED_DYNAMICS_FIELDS",
    "DYNAMICS_OBSERVED_MIN",
    "classify_snapshot_observability",
    "prune_snapshot",
    "audit_snapshot_observability",
    "render_observability_brief",
]

DYNAMICS_FIELDS = (
    # 7 梯队因子证据链（开仓时刻可观测字段）
    "macd_hist", "macd_accel", "macd_momentum_state",
    "rsi_1h", "rsi_zone",
    "cvd_5m_usd", "cvd_1h_usd", "taker_buy_sell_ratio",
    "obi_pct", "bid_ask_depth_ratio", "spread_bps",
    "vwap_bias_pct", "value_area_position", "vpvr_poc",
    "funding_rate_pct", "oi_chg_1h_pct", "oi_price_quadrant",
    "elite_divergence",
)
#: 已退场的历史字段清单，保留用于旧快照兼容对照。
RETIRED_DYNAMICS_FIELDS = (
    "velocity", "acceleration", "jerk", "impulse", "curvature", "power",
    "power_regime", "regime", "dynamics_quality",
    "continuation_prob_pct", "breakdown_prob_pct", "var_95_pct", "cvar_95_pct",
    "prob_regime", "is_fat_tail", "energy_integral", "deviation_area_integral",
)
# 动力学链视为「可观测」的最低非空字段数（88% 容差：允许个别外部观测缺失）
DYNAMICS_OBSERVED_MIN = max(1, int(len(DYNAMICS_FIELDS) * 0.85) + 1)


def _parse_bj(ts) -> Optional[datetime.datetime]:
    dt = parse_beijing(ts)
    # Existing join callers use naive Beijing values; normalize BEFORE removing tz.
    return dt.replace(tzinfo=None) if dt else None


def classify_snapshot_observability(snap) -> str:
    """逐单分类：DYNAMICS_OBSERVED / PARTIAL / PRICE_ONLY / NONE。

    只按 DYNAMICS_FIELDS 的真实非空计数；price/atr/adx/funding 等属于普通观测，
    不算动力学链。全 null 空壳不再是「有快照」，杜绝表面可观测、实际不可归因。
    """
    if not isinstance(snap, dict) or not snap:
        return "NONE"
    n = sum(1 for k in DYNAMICS_FIELDS if snap.get(k) is not None)
    if n == 0:
        return "PRICE_ONLY"
    if n >= DYNAMICS_OBSERVED_MIN:
        return "DYNAMICS_OBSERVED"
    return "PARTIAL"


def prune_snapshot(snap):
    """剔除值为 null 的字段；可观测性判定由 snapshot_observability 标签承载，
    不再让模型在 22 个 null 里自行数证据。"""
    if not isinstance(snap, dict):
        return None
    pruned = {k: v for k, v in snap.items() if v is not None}
    return pruned or None


def audit_snapshot_observability(closed_trades) -> Dict[str, int]:
    """统计开仓侧快照可观测性及离场侧归因来源（机制确认 / 推断 / 未标记）覆盖率。"""
    total = len(closed_trades)
    counts = {"DYNAMICS_OBSERVED": 0, "PARTIAL": 0, "PRICE_ONLY": 0, "NONE": 0,
              "entry_snapshot_present": 0, "exit_mechanism": 0,
              "exit_inferred": 0, "exit_unlabeled": 0}
    for t in closed_trades:
        tag = str(t.get("snapshot_observability") or "NONE")
        counts[tag] = counts.get(tag, 0) + 1
        snap = t.get("entry_snapshot")
        if isinstance(snap, dict) and snap:
            counts["entry_snapshot_present"] += 1
        source = str(t.get("exit_reason_source") or "").strip()
        if source == "mechanism":
            counts["exit_mechanism"] += 1
        elif source == "inferred":
            counts["exit_inferred"] += 1
        else:
            counts["exit_unlabeled"] += 1
    counts["total"] = total
    counts["math_observable"] = counts["DYNAMICS_OBSERVED"] + counts["PARTIAL"]
    return counts


def render_observability_brief(audit) -> str:
    return (
        f"已平仓 {audit['total']} 笔 | 开仓时刻数理快照：完全可观测 {audit['DYNAMICS_OBSERVED']} / "
        f"部分可观测 {audit['PARTIAL']} / 仅价格与普通观测 {audit['PRICE_ONLY']} / 无快照 {audit['NONE']}"
    )
