"""Confidence calibration (Beta-Binomial shrinkage) & net-of-cost R:R math (Phase 3)."""
from __future__ import annotations

import json
import os
from typing import Any, Dict, Optional, Sequence, Tuple
import logging
_logger = logging.getLogger(__name__)


def _load_ledger_rows(ledger_path: Optional[str]) -> Sequence[Dict[str, Any]]:
    if not ledger_path or not os.path.exists(ledger_path):
        return ()
    try:
        with open(ledger_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else ()
    except Exception:
        return ()


def _match_row(row: Dict[str, Any], *, setup_type: Optional[str], symbol: Optional[str], regime: Optional[str]) -> bool:
    if not isinstance(row, dict) or str(row.get("status") or "").lower() != "closed":
        return False
    if setup_type:
        r_setup = str(row.get("setup_type") or (row.get("thesis_card") or {}).get("setup_type") or "").strip().upper()
        if r_setup != str(setup_type).strip().upper():
            return False
    if regime:
        r_reg = str(row.get("market_regime") or "").strip().upper()
        if r_reg != str(regime).strip().upper():
            return False
    if symbol:
        r_sym = str(row.get("inst") or row.get("name") or row.get("instId") or "").strip().upper()
        target = str(symbol).strip().upper()
        if r_sym and not (r_sym == target or target.startswith(f"{r_sym}-")):
            return False
    return True


def calibrate_confidence(
    raw_conf: Any,
    *,
    setup_type: Optional[str] = None,
    symbol: Optional[str] = None,
    regime: Optional[str] = None,
    ledger_rows: Optional[Sequence[Dict[str, Any]]] = None,
    ledger_path: Optional[str] = None,
    prior_strength: float = 12.0,
) -> float:
    """用历史实盘台账胜率做 Beta-Binomial 经验贝叶斯收缩校准 AI 置信度。

    无历史可比样本时原样返回截断后的 `raw_conf`；随着样本积累平滑收缩至后验胜率：
    ``posterior = (prior_strength * p0 + wins) / (prior_strength + n)``.
    """
    try:
        raw = float(raw_conf or 0.0)
    except (TypeError, ValueError):
        raw = 0.0
    if raw <= 0.0:
        return 0.0
    raw_clamped = max(0.0, min(100.0, raw))
    p0 = max(0.05, min(0.95, raw_clamped / 100.0))

    rows = ledger_rows if ledger_rows is not None else _load_ledger_rows(ledger_path)
    match_scope = "exact"
    if setup_type or symbol:
        matched = [r for r in rows if _match_row(r, setup_type=setup_type, symbol=symbol, regime=regime)]
        min_needed = 3
    else:
        matched = []
        min_needed = 3
    if len(matched) < 3 and regime:
        # 放宽至仅按 regime 作为弱参考
        matched = [r for r in rows if _match_row(r, setup_type=None, symbol=None, regime=regime)]
        min_needed = 5
        match_scope = "regime"
    if len(matched) < min_needed:
        # 全局闭单回退需至少 10 笔有效样本，防止早期极小样本污染新策略置信度
        matched = [r for r in rows if _match_row(r, setup_type=None, symbol=None, regime=None)]
        min_needed = 10
        match_scope = "global"
    if not matched:
        return round(raw_clamped, 1)

    wins = 0.0
    total = 0.0
    for r in matched:
        try:
            pnl = float(r.get("pnl", 0.0) or 0.0)
            gross = float(r.get("gross_pnl", pnl) or pnl)
        except (TypeError, ValueError) as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            continue
        if abs(pnl) < 0.01 and abs(gross) < 0.01:
            continue
        total += 1.0
        if pnl > 0:
            wins += 1.0

    if total < float(min_needed):
        return round(raw_clamped, 1)

    alpha = max(1.0, float(prior_strength or 12.0))
    posterior = (alpha * p0 + wins) / (alpha + total)
    raw_pct = p0 * 100.0
    post_pct = posterior * 100.0
    # 弱回退（regime/global）施加 ±10pp 限幅；精确匹配在小样本（<8 笔）时施加 ±12pp 限幅防止 3-5 连亏永久锁死标的，
    # 样本充足（>=8 笔）时允许完整贝叶斯收缩以熔断经统计验证的持续亏损型态。
    if match_scope != "exact":
        post_pct = max(raw_pct - 10.0, min(raw_pct + 10.0, post_pct))
    elif total < 8.0:
        post_pct = max(raw_pct - 12.0, min(raw_pct + 12.0, post_pct))
    calibrated = max(35.0, min(95.0, post_pct))
    return round(calibrated, 1)


def net_expected_value_r(
    p_win: float,
    rr_gross: float,
    *,
    fee_slip_r: float = 0.0,
    funding_drag_r: float = 0.0,
) -> Tuple[float, float]:
    """扣减双边手续费滑点与持仓资金费率拖拽后的净 R:R 与期望 R 值。"""
    p = max(0.0, min(1.0, float(p_win or 0.0)))
    rr = max(0.0, float(rr_gross or 0.0))
    cost_r = max(0.0, float(fee_slip_r or 0.0)) + float(funding_drag_r or 0.0)
    rr_net = max(0.0, rr - cost_r)
    loss_r = 1.0 + max(0.0, cost_r)
    ev_r = p * rr_net - (1.0 - p) * loss_r
    return rr_net, ev_r


__all__ = ["calibrate_confidence", "net_expected_value_r"]
