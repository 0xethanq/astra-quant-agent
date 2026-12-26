"""Position sizing, risk budgeting, and margin constraints."""
from __future__ import annotations
from decimal import Decimal, InvalidOperation, ROUND_DOWN
import math
from typing import Optional

from scripts import risk_constants as rc
from scripts.risk_constants import (
    effective_daily_loss_limit,
    effective_single_asset_margin,
)

__all__ = [
    "effective_daily_loss_limit",
    "effective_risk_per_trade",
    "effective_single_asset_margin",
    "format_decimal_plain",
    "max_size_within_margin",
    "quantize_size",
]


def format_decimal_plain(val) -> str:
    """将数值转为无科学计数法、无 6 位有效数字截断的定点十进制字符串。"""
    if val is None or isinstance(val, bool):
        return "0"
    if isinstance(val, int):
        return str(val)
    s = str(val).strip()
    if not s:
        return "0"
    try:
        d = Decimal(s)
    except InvalidOperation:
        return s
    if not d.is_finite():
        return "0"
    norm = format(d.normalize(), "f")
    if "." in norm:
        norm = norm.rstrip("0").rstrip(".")
    return "0" if norm in ("", "-0") else norm


def effective_risk_per_trade(pool_risk_usd: float = 0.0, usdt_available: Optional[float] = None) -> float:
    """单笔基准风险额 = min(绝对封顶, 可用余额 × 比例)；0=不设绝对硬顶，纯按比例。"""
    ratio_cap = max(round(float(usdt_available or 0.0) * rc.RISK_PER_TRADE_EQUITY_RATIO, 4), 0.05) if (usdt_available and usdt_available > 0) else 0.0
    caps = [c for c in (float(pool_risk_usd or 0.0), float(getattr(rc, "MAX_RISK_PER_TRADE_USDT", 0.0) or 0.0)) if c > 0]
    if ratio_cap > 0:
        return round(min(min(caps), ratio_cap), 4) if caps else ratio_cap
    return min(caps) if caps else 0.0


def quantize_size(raw_sz: float, min_sz: float) -> float:
    """按交易所最小下单步长(minSz)向下量化张数（Decimal 精确截断）。低于最小步长返回 0.0。"""
    try:
        raw_f = float(raw_sz or 0.0)
        step_f = float(min_sz or 0.0) or 1.0
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(raw_f) or not math.isfinite(step_f) or raw_f <= 0 or step_f <= 0:
        return 0.0
    try:
        d_raw = Decimal(str(raw_f))
        d_step = Decimal(str(step_f))
        steps = (d_raw / d_step).to_integral_value(rounding=ROUND_DOWN)
        return float((steps * d_step).normalize()) if steps > 0 else 0.0
    except (InvalidOperation, ZeroDivisionError):
        return 0.0


def max_size_within_margin(usdt_available: Optional[float], leverage: float, price: float, ct_val: float, min_sz: float) -> float:
    """可用余额硬顶：单笔保证金不得超过可用余额的 MAX_MARGIN_EQUITY_RATIO，超出部分直接砍掉。"""
    if usdt_available is None or price <= 0 or ct_val <= 0:
        return float("inf")
    if float(usdt_available) <= 0:
        return 0.0
    d_avail = Decimal(str(float(usdt_available)))
    d_ratio = Decimal(str(float(rc.MAX_MARGIN_EQUITY_RATIO)))
    d_lev = Decimal(str(max(1.0, float(leverage or 1.0))))
    d_denom = Decimal(str(float(price))) * Decimal(str(float(ct_val)))
    if d_denom <= 0:
        return 0.0
    d_raw = (d_avail * d_ratio * d_lev) / d_denom
    return quantize_size(float(d_raw), min_sz)
