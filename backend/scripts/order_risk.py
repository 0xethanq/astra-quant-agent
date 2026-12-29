"""Shared deterministic safety checks for trade quotes and risk gates.
No state, no price repair. The R:R floor comes from the single source of truth
in scripts/risk_constants.py (configurable via the admin risk-control page / .env).
"""
from __future__ import annotations

import math
from typing import Any, Tuple

try:
    from scripts.risk_constants import MIN_RISK_REWARD_RATIO, MAX_RISK_REWARD_RATIO
except ImportError:  # flat import when scripts/ itself is on sys.path
    from risk_constants import MIN_RISK_REWARD_RATIO, MAX_RISK_REWARD_RATIO

try:
    from scripts.brain.calibration import net_expected_value_r as _net_expected_value_r
except ImportError:
    try:
        from brain.calibration import net_expected_value_r as _net_expected_value_r
    except ImportError:
        _net_expected_value_r = None


def validate_quote_geometry(action: str, entry: Any, tp: Any, sl: Any) -> Tuple[bool, str, float]:
    """Validate executable prices and report gross R:R without a trade-quality threshold."""
    raw_act = str(action or "").upper()
    if raw_act not in {"BUY_LONG", "SELL_SHORT"}:
        return False, f"不支持的开仓方向: {action}", 0.0

    try:
        e = float(entry)
        t = float(tp)
        s = float(sl)
    except (TypeError, ValueError, OverflowError):
        return False, "核心风控拦截：入场价、止盈价、止损价必须是有效数字", 0.0

    if not (math.isfinite(e) and math.isfinite(t) and math.isfinite(s)):
        return False, "核心风控拦截：入场价、止盈价、止损价必须是有限数值 (NaN/Inf 拒绝)", 0.0

    if e <= 0 or t <= 0 or s <= 0:
        return False, "核心风控拦截：入场价、止盈价、止损价必须大于 0", 0.0

    if raw_act == "BUY_LONG":
        if not (s < e < t):
            return False, f"核心风控拦截：买多几何不合法 (须 止损 {s} < 限价 {e} < 止盈 {t})", 0.0
        risk = e - s
        reward = t - e
    else:  # SELL_SHORT
        if not (t < e < s):
            return False, f"核心风控拦截：卖空几何不合法 (须 止盈 {t} < 限价 {e} < 止损 {s})", 0.0
        risk = s - e
        reward = e - t

    if risk <= 0:
        return False, "核心风控拦截：单笔承担风险必须大于 0", 0.0

    rr = reward / risk
    if not math.isfinite(rr):
        return False, "核心风控拦截：盈亏比计算异常", 0.0

    return True, "", rr


def validate_quote_geometry_and_rr(
    action: str,
    entry: Any,
    tp: Any,
    sl: Any,
    enforce_max_rr: bool = False,
    confidence: float = 0.0,
    min_rr_floor: float = 0.0,
    fee_slip_pct: float = 0.0020,
    calibrated_confidence: float | None = None,
) -> Tuple[bool, str, float]:
    """Historical quantitative research policy. Live AI plans use geometry only."""
    valid, reason, rr = validate_quote_geometry(action, entry, tp, sl)
    if not valid:
        return valid, reason, rr
    e = float(entry)
    risk = abs(e - float(sl))
    # 绝对系统安全底线：任何情况下盈亏比不得低于 1.35:1（扣减真实双边手续费与滑点后保留正期望安全垫）
    ABS_MIN_RR = 1.35
    effective_floor = max(ABS_MIN_RR, float(min_rr_floor or 0.0))

    if rr + 1e-4 < MIN_RISK_REWARD_RATIO:
        conf_val = float(calibrated_confidence if calibrated_confidence is not None else (confidence or 0.0))
        # 高置信度动态正期望放行：采用扣减双边手续费+滑点后的净盈亏比与校准置信度判定 E >= +0.35R
        if conf_val >= 82.0 and rr + 1e-4 >= effective_floor:
            p_win = conf_val / 100.0
            fee_slip_r = (max(0.0, float(fee_slip_pct or 0.0)) * e / risk) if risk > 0 else 0.0
            if _net_expected_value_r is not None:
                rr_net, expected_val = _net_expected_value_r(p_win, rr, fee_slip_r=fee_slip_r)
            else:
                rr_net = max(0.0, rr - fee_slip_r)
                expected_val = p_win * rr_net - (1.0 - p_win) * (1.0 + fee_slip_r)
            if rr_net > 0.0 and expected_val >= 0.35:
                pass  # 扣费滑点后动态正期望放行
            else:
                return False, f"核心风控拦截：扣费滑点后净期望不足 {MIN_RISK_REWARD_RATIO:.1f} (毛 R:R={rr:.2f}:1, 净 E={expected_val:+.2f}R)", rr
        else:
            return False, f"核心风控拦截：盈亏比不足 {MIN_RISK_REWARD_RATIO:.1f} (当前 R:R = {rr:.2f}:1，底线 {MIN_RISK_REWARD_RATIO:.1f}:1)", rr

    if enforce_max_rr:
        _cur_max_rr = float(MAX_RISK_REWARD_RATIO or 0.0)
        if _cur_max_rr > 0 and rr > _cur_max_rr + 1e-4:
            return False, f"核心风控拦截：盈亏比超出上限 {_cur_max_rr:.1f}:1 (当前 R:R = {rr:.2f}:1，止盈过远拒单)", rr

    return True, "", rr
