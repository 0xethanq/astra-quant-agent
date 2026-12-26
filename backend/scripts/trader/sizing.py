"""按 AI 决策推导下单张数。

`size_for_decision` 按固定五步链路计算合法张数，返回 `0` 表示低于最小下单量或余额不足：
1. `planned_notional = ai_margin * ai_lever` → `quantize_size`；
2. 施加自适应基准仓位 0.5x 下限与 2.0x 上限；
3. 按可用余额 `max_size_within_margin` 单向封顶（只减不增）；
4. 末尾按交易所最小步长二次量化。
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple


def size_for_decision(*, ai_margin, ai_lever, price, ct_val, step_sz, base_sz,
                      usdt_available, actual_sz, quantize_size,
                      max_size_within_margin, min_sz: float = 0.0,
                      allow_zero_base: bool = False):
    """返回本笔应下的张数（`0` 表示不可交易）。

    参数全部入参：
    - `quantize_size` / `max_size_within_margin` 由调用点注入 —— 它们是
      `astra_backend.execution.sizing` 里的共享函数，测试会 `patch.object` 门面，
      import 期绑定会绕过这些接缝（`astra_backend/README.md` §5）。
    - `base_sz` 是自适应基准仓位（门面里的 `f["sz"]`）。
    - `actual_sz` 是当前值（门面里的 `actual_sz`）；块未生效时原样返回。
    """
    # If AI planned margin & leverage, calculate custom contract size
    if not (ai_margin > 0 and ai_lever >= 1.0 and price > 0 and ct_val > 0):
        return 0.0 if (min_sz > 0 and 0 < actual_sz < min_sz) else actual_sz

    planned_notional = ai_margin * ai_lever
    calculated_sz = quantize_size(planned_notional / (price * ct_val), step_sz)
    if calculated_sz > 0:
        if allow_zero_base and not (base_sz and base_sz > 0):
            actual_sz = calculated_sz
        else:
            # 风险钳制：围绕自适应基准仓位的 0.5x~2.0x（按交易所最小步长量化，不再强制整数）
            min_allowed_sz = max(step_sz, quantize_size(base_sz * 0.5, step_sz))
            max_allowed_sz = max(min_allowed_sz, quantize_size(base_sz * 2.0, step_sz))
            actual_sz = max(min_allowed_sz, min(max_allowed_sz, calculated_sz))
        # 可用余额硬顶：单笔保证金不得超过风控页配置的余额占比，付不起则直接归零跳过而非放大
        afford_sz = max_size_within_margin(usdt_available, ai_lever, price, ct_val, step_sz)
        if afford_sz is not None and afford_sz < float("inf"):
            actual_sz = min(actual_sz, afford_sz)
        actual_sz = quantize_size(actual_sz, step_sz)

    if min_sz > 0 and 0 < actual_sz < min_sz:
        return 0.0
    return actual_sz


def size_for_stop_risk(
    *,
    equity_usdt: float,
    entry_px: float,
    stop_px: float,
    ct_val: float,
    leverage: float,
    step_sz: float,
    min_sz: float,
    max_margin_usdt: float,
    risk_per_trade_ratio: float,
    max_risk_per_trade_usdt: float,
    risk_scale: float = 1.0,
    ai_margin_cap: float = 0.0,
) -> Tuple[float, float, float]:
    """按真实止损距离（1R = equity × risk_ratio）反推等风险仓位张数。

    返回 `(final_sz, actual_risk_usdt, actual_margin_usdt)`；无法满足最小手数时全 0。
    """
    eq = float(equity_usdt or 0.0)
    entry = float(entry_px or 0.0)
    stop = float(stop_px or 0.0)
    cv = float(ct_val or 0.0)
    lev = float(leverage or 0.0)
    stop_dist = abs(entry - stop)
    if eq <= 0 or entry <= 0 or stop <= 0 or cv <= 0 or lev <= 0 or stop_dist <= 0:
        return 0.0, 0.0, 0.0

    ratio_r = eq * float(risk_per_trade_ratio or 0.0)
    cap_r = float(max_risk_per_trade_usdt or 0.0)
    one_r = min(ratio_r, cap_r) if cap_r > 0 else ratio_r
    if one_r <= 0:
        return 0.0, 0.0, 0.0
    scale = max(0.0, float(risk_scale if risk_scale is not None else 1.0))
    risk_budget_usdt = one_r * scale
    risk_based_sz = risk_budget_usdt / (stop_dist * cv)

    m_cap = float(max_margin_usdt or 0.0)
    if float(ai_margin_cap or 0.0) > 0:
        m_cap = min(m_cap, float(ai_margin_cap)) if m_cap > 0 else float(ai_margin_cap)
    margin_based_sz = (m_cap * lev) / (entry * cv) if m_cap > 0 else float("inf")
    raw_sz = min(risk_based_sz, margin_based_sz)

    step = float(step_sz or 0.0)
    if step > 0:
        final_sz = round(math.floor(raw_sz / step + 1e-9) * step, 8)
    else:
        final_sz = round(raw_sz, 8)

    if final_sz <= 0 or final_sz < float(min_sz or 0.0):
        return 0.0, 0.0, 0.0

    actual_risk_usdt = round(final_sz * stop_dist * cv, 4)
    actual_margin_usdt = round((final_sz * entry * cv) / lev, 4)
    return float(final_sz), actual_risk_usdt, actual_margin_usdt


def resolve_account_equity_usdt(
    usdt_available: float,
    *,
    all_factors: Optional[List[Dict[str, Any]]] = None,
) -> float:
    """解析用于 1R 定仓与组合风险分母的账户总权益（U）。

    优先读取最近一次 `okx_rest.balances()` 缓存的 `totalEq` / USDT `eq`；
    若无近期缓存，则以 `usdt_available + 在途持仓占用保证金` 作为近似总权益，
    确保不会把被占用的保证金当成"账户缩水"。
    """
    avail = max(0.0, float(usdt_available or 0.0))
    try:
        try:
            from scripts import okx_rest as _okx_rest
        except ImportError:
            import okx_rest as _okx_rest
        snap = _okx_rest.last_balance_equity() if hasattr(_okx_rest, "last_balance_equity") else None
        if isinstance(snap, dict):
            eq = float(snap.get("total_eq") or snap.get("usdt_eq") or 0.0)
            if eq > 0:
                return max(eq, avail)
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning("Failed to read cached balance equity, falling back to available + open margin: %s", exc)
    # P1-2: add back committed position margin when cached totalEq is unavailable.
    open_margin = 0.0
    for f in all_factors or ():
        if not isinstance(f, dict):
            continue
        pos = f.get("position")
        if not isinstance(pos, dict):
            continue
        try:
            m_val = float(pos.get("margin") or pos.get("imr") or pos.get("initialMargin") or 0.0)
        except (TypeError, ValueError):
            m_val = 0.0
        if m_val > 0:
            open_margin += m_val
    return avail + open_margin


def estimate_portfolio_open_risk_r(
    *,
    all_factors: Optional[List[Dict[str, Any]]],
    trackers: Optional[Dict[str, Any]],
    equity_usdt: float,
    risk_per_trade_ratio: float,
    max_risk_per_trade_usdt: float,
    pending_inst_ids: Optional[Any] = None,
    in_cycle_open_risk_r: float = 0.0,
) -> float:
    """估算组合当前在途总下行风险（以 1R 为单位）；已保本/锁利仓位贡献 0R。

    若传入 `pending_inst_ids`（尚无持仓的在途开仓挂单）或 `in_cycle_open_risk_r`
    （同一轮扫描前面已提交的订单），一并计入组合在途风险，防止并发突破 R 上限。
    """
    eq = float(equity_usdt or 0.0)
    ratio_r = eq * float(risk_per_trade_ratio or 0.0)
    cap_r = float(max_risk_per_trade_usdt or 0.0)
    one_r = min(ratio_r, cap_r) if cap_r > 0 else ratio_r
    if eq <= 0 or one_r <= 0:
        return 0.0

    total_risk_usdt = 0.0
    active_pos_insts = set()
    trackers = trackers or {}
    for f in all_factors or []:
        if not isinstance(f, dict):
            continue
        pos = f.get("position")
        if not isinstance(pos, dict):
            continue
        pos_sz = abs(float(pos.get("pos") or 0.0))
        if pos_sz <= 0:
            continue
        side = str(pos.get("side") or pos.get("posSide", "net") or "").lower()
        if side not in ("long", "short"):
            continue
        inst_id = str(f.get("instId") or "")
        if inst_id:
            active_pos_insts.add(inst_id)
        entry_px = float(pos.get("avgPx") or pos.get("entryPx") or f.get("price") or 0.0)
        ct_val = float(f.get("ctVal") or pos.get("ctVal") or 1.0)
        tr = trackers.get(f"{inst_id}_{side}")
        sl_px = 0.0
        if isinstance(tr, dict):
            sl_px = float(tr.get("trailingStopPx") or tr.get("initialStopPx") or 0.0)
        if sl_px <= 0:
            sl_px = float(pos.get("trailingStopPx") or 0.0)
        if sl_px <= 0 or entry_px <= 0:
            total_risk_usdt += one_r
            continue
        downside = max(0.0, entry_px - sl_px) if side == "long" else max(0.0, sl_px - entry_px)
        total_risk_usdt += downside * pos_sz * ct_val

    for p_inst in (pending_inst_ids or ()):
        if p_inst and str(p_inst) not in active_pos_insts:
            total_risk_usdt += one_r

    total_risk_usdt += max(0.0, float(in_cycle_open_risk_r or 0.0)) * one_r
    return round(total_risk_usdt / one_r, 3)
