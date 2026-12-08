"""Position sizing, risk budgeting, and margin constraints."""
from __future__ import annotations
import math
from typing import Optional

from scripts import risk_constants as rc
from scripts.risk_constants import (
    # 这两条 min 口径曾在本文件与 ai_factor_trader 各存一份拷贝，
    # 而提示词构建器根本没做 min()（模型看到 1496.82U/日亏 −249.47U，引擎实际 600U/−150U）。
    # 现统一从 risk_constants 复用同一函数对象，任何改动全链路同步。
    effective_daily_loss_limit,
    effective_single_asset_margin,
)


def effective_risk_per_trade(pool_risk_usd: float = 0.0, usdt_available: Optional[float] = None) -> float:
    """单笔基准风险额 = min(绝对封顶, 可用余额 × 比例)；0=不设绝对硬顶，纯按比例。"""
    ratio_cap = max(round(float(usdt_available or 0.0) * rc.RISK_PER_TRADE_EQUITY_RATIO, 4), 0.05) if (usdt_available and usdt_available > 0) else 0.0
    caps = [c for c in (float(pool_risk_usd or 0.0), float(getattr(rc, "MAX_RISK_PER_TRADE_USDT", 0.0) or 0.0)) if c > 0]
    if ratio_cap > 0:
        return round(min(min(caps), ratio_cap), 4) if caps else ratio_cap
    return min(caps) if caps else 0.0


def quantize_size(raw_sz: float, min_sz: float) -> float:
    """按交易所最小下单步长(minSz)向下量化张数。低于最小步长返回 0.0。"""
    step = float(min_sz or 0) or 1.0
    try:
        raw = float(raw_sz or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if raw <= 0:
        return 0.0
    return round(math.floor(raw / step + 1e-9) * step, 10)


def max_size_within_margin(usdt_available: Optional[float], leverage: float, price: float, ct_val: float, min_sz: float) -> float:
    """可用余额硬顶：单笔保证金不得超过可用余额的 MAX_MARGIN_EQUITY_RATIO，超出部分直接砍掉。"""
    if usdt_available is None or price <= 0 or ct_val <= 0:
        return float("inf")
    if float(usdt_available) <= 0:
        return 0.0
    max_margin = float(usdt_available) * rc.MAX_MARGIN_EQUITY_RATIO
    raw = (max_margin * max(1.0, float(leverage or 1.0))) / (float(price) * float(ct_val))
    return quantize_size(raw, min_sz)
