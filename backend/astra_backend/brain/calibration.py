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


GLOBAL_FALLBACK_WINDOW = 60

_REGIME_ALIASES = {
    "BULL_TREND": "TREND",
    "STRONG_TREND_BULL": "TREND",
    "BEAR_TREND": "TREND",
    "STRONG_TREND_BEAR": "TREND",
    "TREND_EXPANSION": "TREND",
    "TREND_PULLBACK": "TREND",
    "TREND": "TREND",
    "CHOP": "CHOP",
    "CHOP_RANGE": "CHOP",
    "CHOP_MEAN_REVERSION": "CHOP",
    "SQUEEZE_BREAKOUT": "BREAKOUT",
    "BREAKOUT": "BREAKOUT",
    "EXPANSION_BREAKOUT": "BREAKOUT",
    "HIGH_VOL_SHOCK": "SHOCK",
    "SHOCK": "SHOCK",
    "VOLATILE_SHOCK": "SHOCK",
}


def _canonical_regime(value: Any) -> str:
    text = str(value or "").strip().upper()
    if not text:
        return ""
    return _REGIME_ALIASES.get(text, text)


def _row_setups(row: Dict[str, Any]) -> set[str]:
    thesis = row.get("thesis_card")
    candidates = (
        row.get("setup_type"),
        row.get("playbook"),
        row.get("entry_playbook"),
        thesis.get("setup_type") if isinstance(thesis, dict) else None,
    )
    return {
        norm
        for c in candidates
        if (norm := str(c or "").strip().upper()) and norm not in {"GENERAL", "NONE", "UNKNOWN"}
    }


def _canonical_side(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text in {"buy_long", "long", "buy", "多", "做多"}:
        return "long"
    if text in {"sell_short", "short", "sell", "空", "做空"}:
        return "short"
    return ""


def _match_row(
    row: Dict[str, Any],
    *,
    setup_type: Optional[str],
    symbol: Optional[str],
    regime: Optional[str],
    side: Optional[str] = None,
) -> bool:
    if not isinstance(row, dict) or str(row.get("status") or "").lower() != "closed":
        return False
    if side:
        target_side = _canonical_side(side)
        row_side = _canonical_side(row.get("side_code") or row.get("side") or row.get("pos_side"))
        if target_side and row_side != target_side:
            return False
    if setup_type:
        target_setup = str(setup_type).strip().upper()
        if target_setup not in _row_setups(row):
            return False
    if regime:
        r_reg = str(row.get("market_regime") or "").strip().upper()
        target_reg = str(regime).strip().upper()
        if r_reg != target_reg and _canonical_regime(r_reg) != _canonical_regime(target_reg):
            return False
    if symbol:
        r_sym = str(row.get("inst") or row.get("name") or row.get("instId") or "").strip().upper()
        target = str(symbol).strip().upper()
        if not r_sym:
            return False
        try:
            from astra_backend.editions import canonical_usdt_base
            r_base = canonical_usdt_base(r_sym)
            t_base = canonical_usdt_base(target)
        except Exception:
            r_base = r_sym.split("-")[0].split("_")[0]
            t_base = target.split("-")[0].split("_")[0]
        if not (
            r_sym == target
            or (r_base and t_base and r_base == t_base)
            or target.startswith(f"{r_sym}-")
            or target.startswith(f"{r_sym}_")
        ):
            return False
    return True


def calibrate_confidence(
    raw_conf: Any,
    *,
    setup_type: Optional[str] = None,
    symbol: Optional[str] = None,
    regime: Optional[str] = None,
    side: Optional[str] = None,
    ledger_rows: Optional[Sequence[Dict[str, Any]]] = None,
    ledger_path: Optional[str] = None,
    prior_strength: float = 12.0,
    min_entry_floor: Optional[float] = None,
    evidence: Optional[dict] = None,
) -> float:
    """用历史实盘台账的盈亏比感知胜率做 Beta-Binomial 经验贝叶斯收缩校准 AI 置信度。

    使用缩尾（3×median(|pnl|)）后的盈利质量占比 ``p_eff = win_mass / (win_mass + loss_mass)``
    （等价于 ``PF / (1 + PF)``，等额盈亏下退化为原始胜率），并兼容新旧 regime 枚举及
    ``playbook`` / ``setup_type`` 键名。当 ``match_scope == "global"`` 且全局 ``PF >= 1.0`` 时
    禁止向下压低置信度，避免健康高盈亏比策略因原始胜率约 50% 被全局误杀。
    """
    if evidence is not None:
        evidence.clear()
    try:
        raw = float(raw_conf or 0.0)
    except (TypeError, ValueError):
        raw = 0.0
    if raw <= 0.0:
        return 0.0
    raw_clamped = max(0.0, min(100.0, raw))
    p0 = max(0.05, min(0.95, raw_clamped / 100.0))

    norm_setup = str(setup_type or "").strip().upper()
    effective_setup = None if norm_setup in {"", "GENERAL", "NONE", "UNKNOWN"} else norm_setup

    norm_side = _canonical_side(side)
    rows = ledger_rows if ledger_rows is not None else _load_ledger_rows(ledger_path)
    match_scope = "exact"
    if effective_setup or symbol:
        matched = [
            r for r in rows
            if _match_row(r, setup_type=effective_setup, symbol=symbol, regime=regime, side=norm_side or None)
        ]
        min_needed = 3
    else:
        matched = []
        min_needed = 3
    exact_count = len(matched)
    if len(matched) < 3 and regime and norm_side:
        matched = [r for r in rows if _match_row(r, setup_type=None, symbol=None, regime=regime, side=norm_side)]
        min_needed = 5
        match_scope = "regime_side"
    if len(matched) < min_needed and norm_side:
        matched = [r for r in rows if _match_row(r, setup_type=None, symbol=None, regime=None, side=norm_side)]
        min_needed = 8
        match_scope = "side"
    if len(matched) < min_needed and regime:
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

    samples: list[Tuple[str, float]] = []
    for r in matched:
        try:
            pnl = float(r.get("pnl", 0.0) or 0.0)
            gross = float(r.get("gross_pnl", pnl) or pnl)
        except (TypeError, ValueError) as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            continue
        if abs(pnl) < 0.01 and abs(gross) < 0.01:
            continue
        ts = str(r.get("close_time") or r.get("closed_at") or r.get("evidence_closed_at") or r.get("time") or "").strip()
        samples.append((ts, pnl))

    if match_scope in ("global", "regime", "regime_side", "side") and len(samples) > GLOBAL_FALLBACK_WINDOW:
        if any(ts for ts, _ in samples):
            samples.sort(key=lambda item: item[0], reverse=True)
            samples = samples[:GLOBAL_FALLBACK_WINDOW]
        else:
            samples = samples[-GLOBAL_FALLBACK_WINDOW:]

    total = float(len(samples))
    if total < float(min_needed):
        return round(raw_clamped, 1)

    pnls = [p for _, p in samples]
    abs_pnls = sorted(abs(p) for p in pnls)
    mid = len(abs_pnls) // 2
    med = abs_pnls[mid] if len(abs_pnls) % 2 == 1 else (abs_pnls[mid - 1] + abs_pnls[mid]) / 2.0
    cap = 3.0 * med if med > 0.0 else None

    win_mass = 0.0
    loss_mass = 0.0
    wins = 0.0
    for p in pnls:
        mag = min(abs(p), cap) if cap is not None else abs(p)
        if p > 0:
            win_mass += mag
            wins += 1.0
        elif p < 0:
            loss_mass += mag

    mass_total = win_mass + loss_mass
    p_eff = (win_mass / mass_total) if mass_total > 0.0 else (wins / total)

    alpha = max(1.0, float(prior_strength or 12.0))
    posterior = (alpha * p0 + total * p_eff) / (alpha + total)
    raw_pct = p0 * 100.0
    post_pct = posterior * 100.0
    # 弱回退（global / regime）且近期窗口 PF >= 1.0 时禁止向下惩罚健康盈利策略；
    # 弱回退亏损时施加 ±10pp 限幅；精确匹配小样本（<8 笔）施加 ±12pp 限幅，
    # 样本充足（>=8 笔）时允许完整贝叶斯收缩以熔断经统计验证的持续亏损型态。
    if match_scope in ("global", "regime", "regime_side", "side") and mass_total > 0.0 and win_mass >= loss_mass:
        post_pct = max(raw_pct, min(raw_pct + 10.0, post_pct))
    elif match_scope in ("global", "regime"):
        post_pct = max(raw_pct - 10.0, min(raw_pct + 10.0, post_pct))
    elif match_scope in ("regime_side", "side"):
        # Direction-specific shrinkage: allow stronger dampening when a direction (e.g. long) is persistently losing.
        post_pct = max(raw_pct - 12.0, min(raw_pct + 10.0, post_pct))
    elif total < 8.0:
        post_pct = max(raw_pct - 12.0, min(raw_pct + 12.0, post_pct))
    # 防止弱回退或小样本校准将已达入场线的试探信号打穿门槛形成 0 开单死锁（仍允许降档缩仓）。
    if (
        min_entry_floor is not None
        and float(min_entry_floor) > 0.0
        and raw_clamped >= float(min_entry_floor)
        and (match_scope not in ("exact", "side", "regime_side") or total < 8.0)
    ):
        post_pct = max(post_pct, float(min_entry_floor))
    if evidence is not None:
        evidence.update(scope=match_scope, exact=exact_count, samples=len(samples))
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
