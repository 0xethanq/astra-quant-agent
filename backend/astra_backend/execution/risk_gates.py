"""下单前风控闸门（纯函数与可注入 IO）：杠杆钳制 clamp_leverage、保证金上限 clamp_margin 与同向敞口检查 check_total_exposure。"""

from __future__ import annotations

import math
from typing import Any, Callable, Dict, List, Optional, Tuple

from astra_backend.logging_setup import get_stdout_logger

_out_log = get_stdout_logger(__name__)

__all__ = [
    "clamp_leverage",
    "clamp_margin",
    "check_total_exposure",
]


def clamp_leverage(
    *,
    venue: str,
    asset: str,
    decision: Dict[str, Any],
    leverage: float,
    min_leverage: Any,
    max_leverage: Any,
) -> Tuple[float, Dict[str, Any]]:
    """把杠杆夹到 `[min_leverage, min(max_leverage, 决策自带 max_leverage)]`。

    返回 `(夹取后的 leverage, 可能被改写过的 decision)`。

    ⚠️ `MIN_LEVERAGE or leverage` / `MAX_LEVERAGE or leverage`：配置为 0/None 时
    **退化为不夹**（用原值），而不是退化为 0。
    """
    leverage_before_clamp = leverage
    try:
        _inst_cap = float(decision.get("max_leverage") or 0.0)
    except (TypeError, ValueError):
        _inst_cap = 0.0
    if not math.isfinite(float(leverage)):
        leverage = float(min_leverage or 0.0) or 1.0
    _upper = float(max_leverage or 0.0) or leverage
    if _inst_cap > 0:
        _upper = min(_upper, _inst_cap)  # 池内单标的硬上限（tier 派生），比全局更严时生效
    leverage = min(max(leverage, float(min_leverage or 0.0) or leverage), _upper)
    if abs(leverage - leverage_before_clamp) > 1e-9:
        decision = {**decision, "leverage": leverage}
        _out_log.warning(
            "[杠杆闸门] %s %s 杠杆 %gx 超出配置区间 [%gx, %gx]，已夹至 %gx",
            venue.upper(),
            asset,
            leverage_before_clamp,
            float(min_leverage or 0),
            float(max_leverage or 0),
            leverage,
        )
    return leverage, decision


def clamp_margin(
    *,
    venue: str,
    asset: str,
    decision: Dict[str, Any],
    margin: float,
    max_margin_usdt: Any,
    max_single_asset_margin: Any,
    max_margin_equity_ratio: Any,
    pool: Optional[Dict[str, Any]],
) -> Tuple[float, Dict[str, Any], float]:
    """把单笔保证金夹到三道上限的**最小值**。

    返回 `(夹取后的 margin, 可能被改写过的 decision, 夹取前的值或 0.0)`。

    ⚠️ 只取 `> 0` 且**有限**的上限（`0` = 该上限不可用，不参与求最小，
    否则会把保证金夹成 0）。
    """
    margin_clamped_from = 0.0
    _caps = [float(max_single_asset_margin or 0.0),
             float(max_margin_usdt or decision.get("max_margin_usdt") or 0.0)]
    # 语义：pool 为空 dict = 池配置读不到（加固层不可用）→ 不阻拦；有池则逐条落实。
    if pool:
        _caps.append(float(pool.get("margin_per_trade_usdt") or 0.0))
    _margin_caps = [c for c in _caps if math.isfinite(c) and c > 0]
    if _margin_caps and margin > min(_margin_caps):
        margin_clamped_from = round(margin, 4)
        margin = round(min(_margin_caps), 4)
        decision = {**decision, "margin_usdt": margin}
        _out_log.warning(
            "[保证金闸门] %s %s 单笔保证金 %sU 超上限 %sU（权益占比 %.0f%% / 单标的封顶 %.0fU / 该所预算 %.0fU），已夹至上限",
            venue.upper(),
            asset,
            margin_clamped_from,
            margin,
            max_margin_equity_ratio * 100.0,
            float(max_single_asset_margin or 0),
            float((pool or {}).get("margin_per_trade_usdt") or 0),
        )
    return margin, decision, margin_clamped_from


def check_total_exposure(
    *,
    venue: str,
    asset: str,
    action: str,
    margin: float,
    leverage: float,
    total_exposure_cap: Any,
    all_positions: Optional[List[Dict[str, Any]]],
    positions_reader: Callable[[], List[Dict[str, Any]]],
    fail_factory: Callable[..., Any],
) -> Optional[Any]:
    """同向**合并**敞口超限则返回拒开结果；否则返回 `None`（表示放行）。

    ⚠️ 超限是**拒**不是**夹** —— 敞口超限意味着不该再开，静默缩量会让
    "为什么只开了一半"无从解释。

    `all_positions` 为 `None` 时用 `positions_reader()` 现取；取数抛异常 →
    返回 `fail_factory("exposure", ...)`（**不是** fail-open）。
    """
    exposure_cap = float(total_exposure_cap or 0.0)
    if exposure_cap <= 0:
        return None
    try:
        positions = all_positions if all_positions is not None else (positions_reader() or [])
    except Exception as exc:
        return fail_factory("exposure", f"无法读取持仓以核算跨所敞口: {exc}", venue=venue)
    same_side = 0.0
    #: 记录实际贡献同向敞口的场所集合，供风控拒单原因明细展示。
    contributing: List[str] = []
    _target_asset = str(asset or "").strip().upper()
    for row in positions:
        if str(row.get("base") or "").strip().upper() != _target_asset:
            continue
        row_side = str(row.get("side") or "").lower()
        row_action = "buy" if row_side in ("long", "buy") else "sell" if row_side in ("short", "sell") else ""
        # 将决策动作与持仓方向统一归一为 buy/sell 后比较，保留原始 action 供下游使用
        _a = str(action or "").lower()
        _want = "buy" if _a in ("buy_long", "buy", "long") else "sell" if _a in ("sell_short", "sell", "short") else ""
        if not _want or row_action != _want:
            continue
        _row_venue = str(row.get("venue") or "").strip().lower()
        if _row_venue and _row_venue not in contributing:
            contributing.append(_row_venue)
        _notional_row = abs(float(row.get("notional") or row.get("notionalUsd") or 0.0))
        if _notional_row > 0:
            same_side += _notional_row
        else:
            _ct_row = float(row.get("ct_val") or row.get("ctVal") or 1.0) or 1.0
            same_side += (
                abs(float(row.get("size_signed") or 0))
                * _ct_row
                * float(row.get("mark_price") or row.get("entry_price") or 0)
            )
    projected = same_side + margin * leverage
    if projected > exposure_cap:
        _src = f"（同向来自 {'/'.join(contributing)}）" if contributing else ""
        return fail_factory("exposure",
                            f"跨所同向敞口将达 {projected:.0f}U，超上限 {exposure_cap:.0f}U"
                            f"（已持有同向 {same_side:.0f}U{_src} + 本单名义 {margin * leverage:.0f}U）",
                            venue=venue, projected_exposure=round(projected, 2),
                            cap=exposure_cap, contributing_venues=list(contributing))
    return None
