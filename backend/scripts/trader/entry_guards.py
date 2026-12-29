"""Entry risk guards, 4H/macro counter-trend filters, and correlated portfolio sizing.

Extracted from ``scripts/trader/entry_execution.py`` with runtime config and monkeypatch-
sensitive functions injected at call time from the facade.
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Optional, Tuple

_logger = logging.getLogger(__name__)

from astra_backend.exchanges.base import canonical_base
from astra_backend.execution.cooldowns import (
    is_direction_in_streak_cooldown as _dir_streak_cd_check,
    is_in_stop_cooldown as _cd_check,
)
from astra_backend.execution import portfolio_risk as _portfolio_risk
from astra_backend.math_utils import safe_float


def is_counter_4h(is_long: bool, f: Dict[str, Any]) -> bool:
    """判定开仓方向是否逆 4H 宏观趋势（兼顾 factors.py 布尔字段与文本字段）。"""
    if is_long:
        if f.get("trend_4h_bearish") is True and not f.get("trend_4h_bullish"):
            return True
    else:
        if f.get("trend_4h_bullish") is True and not f.get("trend_4h_bearish"):
            return True
    macro = str(f.get("trend_4h") or f.get("macro_4h") or "").upper()
    if is_long and "BEAR" in macro:
        return True
    if not is_long and "BULL" in macro:
        return True
    return False


def factor_4h_bias(item: Dict[str, Any]) -> str:
    """返回单个因子字典的 4H 方向 ('bull' | 'bear' | 'neutral')。"""
    if not isinstance(item, dict):
        return "neutral"
    if item.get("trend_4h_bearish") is True and not item.get("trend_4h_bullish"):
        return "bear"
    if item.get("trend_4h_bullish") is True and not item.get("trend_4h_bearish"):
        return "bull"
    macro = str(item.get("trend_4h") or item.get("macro_4h") or "").upper()
    if "BEAR" in macro:
        return "bear"
    if "BULL" in macro:
        return "bull"
    return "neutral"


def is_macro_leader_counter_trend(
    is_long: bool,
    f: Dict[str, Any],
    all_factors: Optional[List[Dict[str, Any]]],
    *,
    macro_counter_enabled: bool,
) -> Tuple[bool, str]:
    """联动 BTC/ETH 大盘 4H 方向：防山寨币因局部 4H 滞后在大盘单边熊市里逆势群多。"""
    if not macro_counter_enabled or not all_factors:
        return False, ""
    inst_id = str((f or {}).get("instId") or "").upper()
    if canonical_base(inst_id) in ("BTC", "ETH"):
        return False, ""
    biases: Dict[str, str] = {}
    for row in all_factors:
        if not isinstance(row, dict):
            continue
        rbase = canonical_base(str(row.get("instId") or ""))
        if rbase in ("BTC", "ETH"):
            biases[rbase] = factor_4h_bias(row)
    btc_bias = biases.get("BTC", "neutral")
    eth_bias = biases.get("ETH", "neutral")
    if is_long and btc_bias == "bear" and eth_bias != "bull":
        return True, "大盘BTC/ETH处于4H空头压制"
    if not is_long and btc_bias == "bull" and eth_bias != "bear":
        return True, "大盘BTC/ETH处于4H多头格局"
    return False, ""


def is_in_whipsaw_reverse_cooldown(
    inst_id: str,
    is_long: bool,
    *,
    rev_minutes: int,
    cooldown_file: Optional[str],
    environment: str = "",
) -> Tuple[bool, int]:
    """判定同标的反向是否在止损后防打脸冷却期内。"""
    if rev_minutes <= 0 or not inst_id or not cooldown_file:
        return False, 0
    try:
        opp_side = "short" if is_long else "long"
        if _cd_check(inst_id, opp_side, cooldown_file, rev_minutes * 60, environment=environment or None):
            return True, rev_minutes
    except Exception as exc:
        _logger.warning("Whipsaw reverse cooldown check failed for %s; fail-closed: %s", inst_id, exc)
        fallback_mins = int(rev_minutes)
        return True, fallback_mins if fallback_mins > 0 else 1
    return False, 0


def is_direction_stop_streak_active(
    is_long: bool,
    *,
    cooldown_file: Optional[str],
    environment: str = "",
    min_stops: int = 3,
    window_seconds: int = 6 * 3600,
    cooldown_seconds: int = 2 * 3600,
    cluster_window_seconds: int = 900,
) -> Tuple[bool, int]:
    """Anti-squeeze guard: block opening new entries in a direction after >=3 distinct stop waves."""
    if not cooldown_file:
        return False, 0
    try:
        side = "long" if is_long else "short"
        return _dir_streak_cd_check(
            side,
            cooldown_file,
            min_stops=min_stops,
            window_seconds=window_seconds,
            cooldown_seconds=cooldown_seconds,
            cluster_window_seconds=cluster_window_seconds,
            environment=environment or None,
        )
    except Exception as exc:
        _logger.warning("Direction stop-streak cooldown check failed (is_long=%s); fail-closed: %s", is_long, exc)
        fallback_mins = int(cooldown_seconds // 60)
        return True, fallback_mins if fallback_mins > 0 else 1


def extract_btc_beta(f: Optional[Dict[str, Any]]) -> float:
    if not isinstance(f, dict):
        return 1.0
    rs = f.get("relative_strength") if isinstance(f.get("relative_strength"), dict) else {}
    mc = f.get("macro_cross") if isinstance(f.get("macro_cross"), dict) else {}
    raw = rs.get("btc_beta") if rs.get("btc_beta") is not None else mc.get("btc_beta_72h")
    try:
        val = float(raw)
        return val if val > 0 and val == val else 1.0
    except (TypeError, ValueError):
        return 1.0


def collect_open_risk_legs(
    *,
    all_factors: Optional[List[Dict[str, Any]]],
    trackers: Optional[Dict[str, Any]],
    equity_usdt: float,
    risk_per_trade_ratio: float,
    max_risk_per_trade_usdt: float,
    pending_inst_ids: Any = None,
    cycle_budget: Optional[Dict[str, Any]] = None,
) -> Tuple[List[float], List[float], List[float]]:
    budget = cycle_budget if isinstance(cycle_budget, dict) else {}
    ratio_r = float(equity_usdt or 0.0) * float(risk_per_trade_ratio or 0.0)
    cap_r = float(max_risk_per_trade_usdt or 0.0)
    one_r = min(ratio_r, cap_r) if cap_r > 0 else ratio_r
    if equity_usdt <= 0 or one_r <= 0:
        return [], [], []
    r_vals: List[float] = []
    dir_vals: List[float] = []
    beta_vals: List[float] = []
    active_insts = set()
    trackers = trackers or {}
    for item in all_factors or []:
        if not isinstance(item, dict):
            continue
        pos = item.get("position")
        if not isinstance(pos, dict):
            continue
        pos_sz = abs(float(pos.get("pos") or 0.0))
        if pos_sz <= 0:
            continue
        side = str(pos.get("side") or pos.get("posSide", "net") or "").lower()
        if side not in ("long", "short"):
            continue
        iid = str(item.get("instId") or "")
        if iid:
            active_insts.add(iid)
        ep = float(pos.get("avgPx") or pos.get("entryPx") or item.get("price") or 0.0)
        cv = float(item.get("ctVal") or pos.get("ctVal") or 1.0)
        tr = trackers.get(f"{iid}_{side}")
        sl_p = 0.0
        if isinstance(tr, dict):
            sl_p = float(tr.get("trailingStopPx") or tr.get("initialStopPx") or 0.0)
        if sl_p <= 0:
            sl_p = float(pos.get("trailingStopPx") or 0.0)
        if sl_p <= 0 or ep <= 0:
            risk_r = 1.0
        else:
            downside = max(0.0, ep - sl_p) if side == "long" else max(0.0, sl_p - ep)
            risk_r = (downside * pos_sz * cv) / one_r
            if risk_r <= 0 and abs(sl_p - ep) / ep <= 0.005:
                risk_r = 0.20
        if risk_r > 0:
            r_vals.append(risk_r)
            dir_vals.append(1.0 if side == "long" else -1.0)
            beta_vals.append(extract_btc_beta(item))
    pending_sides = budget.get("pending_order_sides") or {}
    for p_inst in (pending_inst_ids or ()):
        if p_inst and str(p_inst) not in active_insts:
            r_vals.append(1.0)
            p_side = str(pending_sides.get(str(p_inst)) or "").lower()
            dir_vals.append(-1.0 if p_side == "short" else 1.0)
            beta_vals.append(1.0)
    for leg in (budget.get("_legs") or ()):
        if isinstance(leg, tuple) and len(leg) == 3 and leg[0] > 0:
            r_vals.append(float(leg[0]))
            dir_vals.append(float(leg[1]))
            beta_vals.append(float(leg[2]))
    return r_vals, dir_vals, beta_vals


def apply_phase2b_entry_risk_controls_impl(
    *,
    is_long: bool,
    f: Dict[str, Any],
    ai_conf: float,
    limit_px: float,
    sl_px: float,
    actual_sz: float,
    ai_margin: float,
    ai_lever: float,
    ct_val: float,
    step_sz: float,
    min_sz: float,
    usdt_available: float,
    asset_margin_cap: float,
    all_factors: Optional[List[Dict[str, Any]]],
    trackers: Optional[Dict[str, Any]],
    is_scale_in: bool = False,
    ai_decision: Optional[Dict[str, Any]] = None,
    cycle_budget: Dict[str, Any],
    counter_4h_min_confidence: float,
    counter_4h_risk_scale: float,
    max_portfolio_open_risk_r: float,
    risk_per_trade_equity_ratio: float,
    max_risk_per_trade_usdt: float,
    corr_cap: float,
    min_sl_mult: float,
    macro_counter_enabled: bool,
    macro_counter_min_conf: float,
    max_initial_entry_r: float,
    atr_floor_ratio: float,
    apply_confidence_tier_fn: Callable[..., Any],
    resolve_equity_fn: Callable[..., float],
    estimate_open_risk_fn: Callable[..., float],
    size_for_stop_risk_fn: Callable[..., Tuple[float, float, float]],
    collect_legs_fn: Callable[..., Tuple[List[float], List[float], List[float]]],
) -> Tuple[bool, float, float, str]:
    """Bound the requested risk by available capital and portfolio exposure."""
    risk_scale = min(1.0, safe_float((ai_decision or {}).get("risk_weight_r", 1.0)))
    if risk_scale <= 0:
        return False, 0.0, 0.0, "无效风险权重"
    if not is_scale_in:
        risk_scale *= max_initial_entry_r

    eq = resolve_equity_fn(float(usdt_available or 0.0), all_factors=all_factors)
    avail_rem = max(0.0, float(usdt_available or 0.0) - float(cycle_budget.get("used_margin") or 0.0))
    if eq <= 0 or float(limit_px or 0.0) <= 0 or float(sl_px or 0.0) <= 0 or float(ct_val or 0.0) <= 0:
        return False, 0.0, 0.0, "entry_risk_budget_unavailable"

    open_risk_r = estimate_open_risk_fn(
        all_factors=all_factors,
        trackers=trackers,
        equity_usdt=eq,
        risk_per_trade_ratio=risk_per_trade_equity_ratio,
        max_risk_per_trade_usdt=max_risk_per_trade_usdt,
        pending_inst_ids=cycle_budget.get("pending_inst_ids"),
        in_cycle_open_risk_r=float(cycle_budget.get("open_risk_r") or 0.0),
    )
    rem_r = float(max_portfolio_open_risk_r) - open_risk_r
    if rem_r <= 0.15:
        return (
            False, 0.0, 0.0,
            f"组合在途风险已近上限 ({open_risk_r:.2f}R / {max_portfolio_open_risk_r:g}R)",
        )

    effective_scale = min(risk_scale, rem_r)
    cand_dir = 1.0 if is_long else -1.0
    cand_beta = extract_btc_beta(f)
    try:
        r_vals, dir_vals, beta_vals = collect_legs_fn(
            all_factors=all_factors,
            trackers=trackers,
            equity_usdt=eq,
            risk_per_trade_ratio=risk_per_trade_equity_ratio,
            max_risk_per_trade_usdt=max_risk_per_trade_usdt,
            pending_inst_ids=cycle_budget.get("pending_inst_ids"),
        )
        if r_vals and corr_cap > 0:
            projected_corr = _portfolio_risk.portfolio_correlated_risk_r(
                [*r_vals, effective_scale],
                directions=[*dir_vals, cand_dir],
                btc_betas=[*beta_vals, cand_beta],
            )
            if projected_corr > corr_cap + 1e-6:
                lo, hi = 0.0, effective_scale
                for _ in range(16):
                    mid = (lo + hi) * 0.5
                    test_corr = _portfolio_risk.portfolio_correlated_risk_r(
                        [*r_vals, mid],
                        directions=[*dir_vals, cand_dir],
                        btc_betas=[*beta_vals, cand_beta],
                    )
                    if test_corr <= corr_cap + 1e-6:
                        lo = mid
                    else:
                        hi = mid
                if lo < 0.15:
                    return (
                        False, 0.0, 0.0,
                        f"组合相关性联合在险风险超限 ({projected_corr:.2f}R > {corr_cap:g}R)",
                    )
                effective_scale = lo
    except Exception as corr_exc:
        return False, 0.0, 0.0, f"相关性风险核算失败（fail-closed）: {corr_exc}"

    m_cap = float(asset_margin_cap or 0.0)
    if avail_rem > 0:
        m_cap = min(m_cap, avail_rem) if m_cap > 0 else avail_rem
    elif float(usdt_available or 0.0) > 0:
        return False, 0.0, 0.0, "本周期前序开仓已耗尽可用保证金"
    _scale_margin_cap = float(ai_margin or 0.0) if is_scale_in else 0.0
    if _scale_margin_cap > 0:
        m_cap = min(m_cap, _scale_margin_cap) if m_cap > 0 else _scale_margin_cap

    sized_sz, _risk_usd, sized_margin = size_for_stop_risk_fn(
        equity_usdt=eq,
        entry_px=float(limit_px),
        stop_px=float(sl_px),
        ct_val=float(ct_val),
        leverage=max(1.0, float(ai_lever or 1.0)),
        step_sz=float(step_sz or 0.0),
        min_sz=float(min_sz or 0.0),
        max_margin_usdt=m_cap,
        risk_per_trade_ratio=risk_per_trade_equity_ratio,
        max_risk_per_trade_usdt=max_risk_per_trade_usdt,
        risk_scale=effective_scale,
        ai_margin_cap=_scale_margin_cap,
    )
    if sized_sz <= 0:
        return False, 0.0, 0.0, "按风险预算与止损距离定仓后低于最小下单手数"
    if is_scale_in:
        capped_sz = min(float(actual_sz), sized_sz) if float(actual_sz or 0.0) > 0 else sized_sz
        out_margin = min(float(ai_margin), sized_margin) if float(ai_margin or 0.0) > 0 else sized_margin
    else:
        capped_sz = sized_sz
        out_margin = sized_margin
    _ratio_r = eq * float(risk_per_trade_equity_ratio or 0.0)
    _cap_r = float(max_risk_per_trade_usdt or 0.0)
    _one_r = min(_ratio_r, _cap_r) if _cap_r > 0 else _ratio_r
    _inst_key = str((f or {}).get("instId") or "")
    if _inst_key and _one_r > 0:
        _alloc_r = round(float(_risk_usd or 0.0) / _one_r, 4)
        cycle_budget.setdefault("_pending_r", {})[_inst_key] = _alloc_r
        cycle_budget.setdefault("_pending_m", {})[_inst_key] = float(out_margin or 0.0)
        cycle_budget.setdefault("_pending_legs", {})[_inst_key] = (_alloc_r, cand_dir, cand_beta)
    return True, capped_sz, out_margin, ""
