"""组合相关性风险估算、MTM 日内回撤与资金费率成本工具（Phase 3）。"""
from __future__ import annotations

import math
from typing import Any, Iterable, Mapping, Optional, Sequence


def portfolio_correlated_risk_r(
    position_risks: Sequence[float] | Mapping[str, float],
    *,
    directions: Optional[Sequence[float] | Mapping[str, float]] = None,
    btc_betas: Optional[Sequence[float] | Mapping[str, float]] = None,
    avg_corr: float = 0.65,
) -> float:
    """用近似相关矩阵计算组合真实联合在险风险 ``sqrt(r^T Sigma r)``（单位：R）。

    - 同向敞口且对 BTC Beta 同号时，按两两相关系数 ``rho`` 叠加相关性惩罚；
    - 反向对冲仓位（长短配对）相关项为负，允许反映自然对冲后的净组合风险；
    - 退化为单一仓位时逐位等于 ``abs(r_0)``。
    """
    if isinstance(position_risks, Mapping):
        keys = list(position_risks.keys())
        r_vals = [max(0.0, float(position_risks[k] or 0.0)) for k in keys]
        dirs = [
            float(directions.get(k, 1.0)) if isinstance(directions, Mapping) else 1.0
            for k in keys
        ]
        betas = [
            float(btc_betas.get(k, 1.0)) if isinstance(btc_betas, Mapping) else 1.0
            for k in keys
        ]
    else:
        r_vals = [max(0.0, float(x or 0.0)) for x in (position_risks or ())]
        dirs = (
            [float(x or 1.0) for x in directions]
            if isinstance(directions, Sequence)
            else [1.0] * len(r_vals)
        )
        betas = (
            [float(x or 1.0) for x in btc_betas]
            if isinstance(btc_betas, Sequence)
            else [1.0] * len(r_vals)
        )

    n = len(r_vals)
    if n == 0:
        return 0.0
    if n == 1:
        return round(r_vals[0], 4)

    base_corr = max(0.0, min(0.95, float(avg_corr)))
    var_sum = 0.0
    for i in range(n):
        ri = r_vals[i]
        var_sum += ri * ri
        di = 1.0 if (i < len(dirs) and dirs[i] >= 0) else -1.0
        bi = betas[i] if i < len(betas) else 1.0
        for j in range(i + 1, n):
            rj = r_vals[j]
            dj = 1.0 if (j < len(dirs) and dirs[j] >= 0) else -1.0
            bj = betas[j] if j < len(betas) else 1.0
            # Beta 越接近且同号，相关性越接近 avg_corr；反向仓位带来负协同对冲项
            beta_sim = max(0.2, min(1.0, min(abs(bi), abs(bj)) / max(abs(bi), abs(bj), 1e-6)))
            rho = max(-0.90, min(0.95, di * dj * base_corr * (0.5 + 0.5 * beta_sim)))
            var_sum += 2.0 * rho * ri * rj
    return round(math.sqrt(max(0.0, var_sum)), 4)


def compute_mtm_daily_drawdown_usdt(
    realized_pnl_today: float,
    open_positions: Optional[Iterable[Mapping[str, Any]]] = None,
    *,
    accrued_funding_usdt: float = 0.0,
) -> float:
    """按全盯市（Mark-to-Market）口径计算当日净盈亏（已平仓 + 浮盈亏 + 已计提资金费）。"""
    realized = float(realized_pnl_today or 0.0)
    unrealized = 0.0
    for pos in open_positions or ():
        if not isinstance(pos, Mapping):
            continue
        try:
            upl = float(pos.get("upl", pos.get("unrealizedPnl", 0.0)) or 0.0)
        except (TypeError, ValueError):
            upl = 0.0
        if math.isfinite(upl):
            unrealized += upl
    return round(realized + unrealized + float(accrued_funding_usdt or 0.0), 4)


def funding_drag_pct(funding_rate_8h: float, hold_hours: float, *, is_long: bool) -> float:
    """估计持仓期间累计资金费率拖拽比例（正值=净支出成本，负值=净吃息收入）。"""
    fr = float(funding_rate_8h or 0.0)
    hrs = max(0.0, float(hold_hours or 0.0))
    cycles = hrs / 8.0
    signed_fr = fr if is_long else -fr
    return signed_fr * cycles


def funding_aware_breakeven_pct(
    roundtrip_fee_pct: float,
    funding_rate_8h: float,
    expected_hold_hours: float,
    *,
    is_long: bool,
) -> float:
    """结合持仓时长与资金费率方向，计算真实保本所需最小有利价格变动比例。"""
    base = max(0.0, float(roundtrip_fee_pct or 0.0))
    drag = funding_drag_pct(funding_rate_8h, expected_hold_hours, is_long=is_long)
    return max(0.0005, round(base + drag, 6))


__all__ = [
    "portfolio_correlated_risk_r",
    "compute_mtm_daily_drawdown_usdt",
    "funding_drag_pct",
    "funding_aware_breakeven_pct",
]
