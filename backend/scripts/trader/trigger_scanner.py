"""高频确定性事件触发扫描器（60 秒无 LLM 成本监控快照触发主脑，Phase 3）。"""
from __future__ import annotations

import time
from typing import Any, Dict, Iterable, List, Optional


def _match_invalidation(card: Dict[str, Any], inst_factor: Dict[str, Any]) -> Optional[str]:
    cond = str(card.get("invalidation_condition") or "").strip()
    if not cond:
        return None
    low = cond.lower()
    tm = inst_factor.get("trend_momentum") if isinstance(inst_factor.get("trend_momentum"), dict) else {}
    vc = inst_factor.get("volatility_channel") if isinstance(inst_factor.get("volatility_channel"), dict) else {}
    regime = str(inst_factor.get("market_regime") or "").upper()
    macro_4h = str(tm.get("macro_4h_regime") or "").upper()
    px = float(inst_factor.get("price") or 0.0)

    if ("4h" in low and "bear" in low and macro_4h == "BEAR") or ("4h空" in cond and macro_4h == "BEAR"):
        return f"4H 结构转 BEAR 触发失效条件 ({cond[:48]})"
    if ("4h" in low and "bull" in low and macro_4h == "BULL") or ("4h多" in cond and macro_4h == "BULL"):
        return f"4H 结构转 BULL 触发失效条件 ({cond[:48]})"
    if regime == "VOL_SHOCK_CHAOS" and ("shock" in low or "chaos" in low or "波动" in cond):
        return f"市场进入 {regime}"
    # 支持阈值表达式 hint，如 "below_vwap" / "atr_1h>4%"
    if "atr" in low and ">" in low and float(vc.get("atr_1h_pct") or 0.0) >= 4.0:
        return f"1H ATR%={vc.get('atr_1h_pct')}% 触发高波动失效"
    _ = px
    return None


def scan_factor_triggers(
    snapshot: Optional[Dict[str, Any]],
    active_positions: Optional[Iterable[Dict[str, Any]]] = None,
    *,
    trackers: Optional[Dict[str, Any]] = None,
    prev_state: Optional[Dict[str, Any]] = None,
    now_ts: Optional[float] = None,
    cooldown_s: float = 300.0,
) -> Dict[str, Any]:
    """扫描最新 `factor_library_snapshot.json`，识别值得立即唤醒 AI 主脑的事件。

    纯确定性、带防抖冷却：相同 `(instId, trigger_type)` 在 `cooldown_s` 内只唤醒一次。
    """
    ts = float(now_ts if now_ts is not None else time.time())
    _black_swan_only = False
    try:
        from scripts.risk_constants import trading_parameter as _trig_tp
        _black_swan_only = (
            bool(int(_trig_tp("ASTRA_QUANT_VETO_ENABLED") or 0))
            or int(_trig_tp("ASTRA_AI_DECISION_INTERVAL_MINUTES") or 0) >= 240
        )
    except Exception:
        _black_swan_only = False
    state: Dict[str, Any] = {
        "last_regimes": dict((prev_state or {}).get("last_regimes") or {}),
        "last_fired": dict((prev_state or {}).get("last_fired") or {}),
    }
    if not isinstance(snapshot, dict):
        return {"should_wake": False, "triggers": [], "state": state}

    # 支持 {instId: factor_dict} 或 {"instruments": [...]} / {"factors": {...}} 多种快照形态
    items: List[Dict[str, Any]] = []
    if isinstance(snapshot.get("instruments"), list):
        items = [x for x in snapshot["instruments"] if isinstance(x, dict)]
    elif isinstance(snapshot.get("factors"), dict):
        items = [x for x in snapshot["factors"].values() if isinstance(x, dict)]
    else:
        items = [v for k, v in snapshot.items() if isinstance(v, dict) and ("instId" in v or "trend_momentum" in v)]

    by_inst = {str(it.get("instId") or ""): it for it in items if it.get("instId")}
    triggers: List[Dict[str, Any]] = []

    def _emit(inst_id: str, ttype: str, detail: str, severity: str = "medium") -> None:
        if _black_swan_only and ttype not in ("btc_volatility_spike", "thesis_invalidation"):
            return
        key = f"{inst_id}:{ttype}"
        prev_t = float(state["last_fired"].get(key) or 0.0)
        if (ts - prev_t) < max(0.0, float(cooldown_s)):
            return
        state["last_fired"][key] = ts
        triggers.append({
            "instId": inst_id,
            "type": ttype,
            "severity": severity,
            "detail": detail,
            "ts": ts,
        })

    for inst_id, it in by_inst.items():
        qf = it.get("quant_factors") if isinstance(it.get("quant_factors"), dict) else {}
        regime = str(it.get("market_regime") or qf.get("market_regime") or "")
        prev_regime = state["last_regimes"].get(inst_id)
        if regime and prev_regime and regime != prev_regime:
            sev = "high" if regime == "VOL_SHOCK_CHAOS" else "medium"
            _emit(inst_id, "regime_shift", f"{prev_regime} → {regime}", sev)
        if regime:
            state["last_regimes"][inst_id] = regime

        tm = (it.get("trend_momentum") if isinstance(it.get("trend_momentum"), dict) else None) or (
            qf.get("trend_momentum") if isinstance(qf.get("trend_momentum"), dict) else {}
        )
        vc = (it.get("volatility_channel") if isinstance(it.get("volatility_channel"), dict) else None) or (
            qf.get("volatility_channel") if isinstance(qf.get("volatility_channel"), dict) else {}
        )
        mf = (it.get("volume_money_flow") if isinstance(it.get("volume_money_flow"), dict) else None) or (
            qf.get("volume_money_flow") if isinstance(qf.get("volume_money_flow"), dict) else {}
        )
        vp = (it.get("volume_profile") if isinstance(it.get("volume_profile"), dict) else None) or (
            qf.get("volume_profile") if isinstance(qf.get("volume_profile"), dict) else {}
        )
        score = float(it.get("composite_alpha_score") or qf.get("composite_alpha_score") or 0.0)

        if regime == "SQUEEZE_BREAKOUT" and abs(score) >= 40.0:
            _emit(inst_id, "squeeze_breakout", f"压缩突破 score={score:+.1f}", "high")
        if str(vp.get("vwap_extreme_band") or "") in ("UPPER_EXTREME", "LOWER_EXTREME") and str(mf.get("cvd_divergence") or "") in ("BULLISH", "BEARISH"):
            _emit(inst_id, "vwap_cvd_extremes", f"{vp.get('vwap_extreme_band')} + CVD {mf.get('cvd_divergence')}", "medium")
        if (inst_id.startswith("BTC-") or inst_id.startswith("BTC_") or inst_id == "BTCUSDT") and float(vc.get("atr_1h_pct") or 0.0) >= 4.0:
            _emit(inst_id, "btc_volatility_spike", f"BTC 1H ATR%={vc.get('atr_1h_pct')}", "high")

        # 顺 4H 大势回踩/反抽黄金区进入唤醒：解决 30m/60m 节流槽内错过最佳回踩/反抽买点
        macro_4h = str(tm.get("macro_4h_regime") or it.get("trend_4h") or "").upper()
        rsi_zone = str(tm.get("rsi_zone") or "").upper()
        px = float(it.get("price") or 0.0)
        atr_1h = float(it.get("atr_1h") or it.get("atr") or 0.0)
        vwap = float(vp.get("vwap_24h") or 0.0)
        near_vwap = (px > 0 and atr_1h > 0 and vwap > 0 and abs(px - vwap) <= 0.75 * atr_1h)
        if ("BULL" in macro_4h and rsi_zone == "BULL_PULLBACK_BUY" and (near_vwap or score >= 25.0)):
            _emit(inst_id, "pullback_zone_entered", f"4H多头1H回踩低吸区(score={score:+.1f})", "high")
        elif ("BEAR" in macro_4h and rsi_zone == "BEAR_RALLY_SELL" and (near_vwap or score <= -25.0)):
            _emit(inst_id, "pullback_zone_entered", f"4H空头1H反抽高空区(score={score:+.1f})", "high")

    # 在途仓位假设失效 & 浮盈回吐告警检查
    for pos in active_positions or ():
        if not isinstance(pos, dict):
            continue
        inst_id = str(pos.get("instId") or "")
        side = str(pos.get("side") or pos.get("posSide") or "").lower()
        t_row = (trackers or {}).get(f"{inst_id}_{side}") or {}
        card = pos.get("thesis_card") or t_row.get("thesis_card")
        if isinstance(card, dict) and inst_id in by_inst:
            hit = _match_invalidation(card, by_inst[inst_id])
            if hit:
                _emit(inst_id, "thesis_invalidation", hit, "high")
        # 盈利回吐告警：MFE >= 0.70R 且已从峰值回吐 >= 0.35R 时唤醒主脑动态止盈/紧跟止损
        if isinstance(t_row, dict) and inst_id in by_inst:
            ep = float(t_row.get("entryPx") or pos.get("avgPx") or 0.0)
            isl = float(t_row.get("initialStopPx") or 0.0)
            cur_px = float(by_inst[inst_id].get("price") or pos.get("markPx") or 0.0)
            r_den = abs(ep - isl) if (ep > 0 and isl > 0) else 0.0
            if r_den > 0 and cur_px > 0:
                is_long = "long" in side
                hwm = float(t_row.get("highWaterMark") or ep)
                lwm = float(t_row.get("lowWaterMark") or ep)
                peak_r = ((hwm - ep) if is_long else (ep - lwm)) / r_den
                cur_r = ((cur_px - ep) if is_long else (ep - cur_px)) / r_den
                if peak_r >= 0.70 and (peak_r - cur_r) >= 0.35 and cur_r > 0.15:
                    _emit(
                        inst_id,
                        "profit_giveback_warning",
                        f"盈利峰值+{peak_r:.2f}R回吐至+{cur_r:.2f}R，唤醒评估落袋/锁利",
                        "high",
                    )

    return {
        "should_wake": any(t["severity"] == "high" for t in triggers) or len(triggers) >= 2,
        "triggers": triggers,
        "state": state,
    }


__all__ = ["scan_factor_triggers"]
