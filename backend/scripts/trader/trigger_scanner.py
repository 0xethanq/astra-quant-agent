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


def _sf(val: Any, default: float = 0.0) -> float:
    try:
        out = float(val)
        return default if out != out else out
    except (TypeError, ValueError):
        return default


def _load_compute_thesis_drift():
    try:
        from scripts.brain.snapshot_builder import compute_thesis_drift
        return compute_thesis_drift
    except ImportError:
        try:
            from brain.snapshot_builder import compute_thesis_drift
            return compute_thesis_drift
        except ImportError:
            return None


def scan_factor_triggers(
    snapshot: Optional[Dict[str, Any]],
    active_positions: Optional[Iterable[Dict[str, Any]]] = None,
    *,
    trackers: Optional[Dict[str, Any]] = None,
    prev_state: Optional[Dict[str, Any]] = None,
    now_ts: Optional[float] = None,
    cooldown_s: float = 300.0,
    ws_prices: Optional[Dict[str, Dict[str, Any]]] = None,
    ws_alerts: Optional[Iterable[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """扫描最新 `factor_library_snapshot.json`，识别值得立即唤醒 AI 主脑的事件。

    纯确定性、带防抖冷却：相同 `(instId, trigger_type)` 在 `cooldown_s` 内只唤醒一次。
    """
    ts = float(now_ts if now_ts is not None else time.time())
    _black_swan_only = False
    try:
        from scripts.risk_constants import trading_parameter as _trig_tp
        _black_swan_only = int(_trig_tp("ASTRA_AI_DECISION_INTERVAL_MINUTES") or 0) >= 240
    except Exception:
        _black_swan_only = False
    state: Dict[str, Any] = {
        "last_regimes": dict((prev_state or {}).get("last_regimes") or {}),
        "last_macro_4h": dict((prev_state or {}).get("last_macro_4h") or {}),
        "last_structure_1h": dict((prev_state or {}).get("last_structure_1h") or {}),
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
    held_inst_ids = {
        str(p.get("instId") or "")
        for p in (active_positions or ())
        if isinstance(p, dict) and p.get("instId")
    }
    triggers: List[Dict[str, Any]] = []

    def _emit(inst_id: str, ttype: str, detail: str, severity: str = "medium") -> None:
        if _black_swan_only and ttype not in (
            "btc_volatility_spike",
            "thesis_invalidation",
            "shock_move_detected",
            "position_stagnation",
            "adverse_reversal_warning",
            "profit_giveback_warning",
            "ws_stream_alert",
        ):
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
        score = _sf(it.get("composite_alpha_score") or qf.get("composite_alpha_score"))

        macro_4h_raw = str(tm.get("macro_4h_regime") or it.get("macro_4h") or it.get("trend_4h") or "").upper()
        macro_4h_dir = "BULL" if "BULL" in macro_4h_raw else ("BEAR" if "BEAR" in macro_4h_raw else "")
        prev_m4 = state["last_macro_4h"].get(inst_id)
        if macro_4h_dir in ("BULL", "BEAR"):
            if prev_m4 in ("BULL", "BEAR") and macro_4h_dir != prev_m4:
                _emit(inst_id, "macro_4h_flip", f"4H趋势反转 {prev_m4} → {macro_4h_dir}", "high")
            state["last_macro_4h"][inst_id] = macro_4h_dir

        struct_1h_raw = str(it.get("structure_1h") or tm.get("structure_1h") or "").upper()
        if any(tok in struct_1h_raw for tok in ("BULL", "HH_HL", "UP")):
            struct_1h_dir = "BULL"
        elif any(tok in struct_1h_raw for tok in ("BEAR", "LH_LL", "DOWN")):
            struct_1h_dir = "BEAR"
        else:
            struct_1h_dir = ""
        prev_s1 = state["last_structure_1h"].get(inst_id)
        if struct_1h_dir in ("BULL", "BEAR"):
            if prev_s1 in ("BULL", "BEAR") and struct_1h_dir != prev_s1:
                sev_s1 = "high" if (inst_id in held_inst_ids or inst_id.startswith("BTC")) else "medium"
                _emit(inst_id, "structure_1h_flip", f"1H结构反转 {prev_s1} → {struct_1h_dir}", sev_s1)
            state["last_structure_1h"][inst_id] = struct_1h_dir

        def _first_present(*vals: Any) -> Optional[float]:
            for v in vals:
                if v is not None and v != "":
                    return _sf(v)
            return None

        ret_1h_opt = _first_present(
            it.get("ret_1h_pct"), tm.get("ret_1h_pct"), it.get("chg_1h_pct"), tm.get("chg_1h_pct"),
        )
        if ret_1h_opt is None:
            bars_1h = it.get("bars_1h") or ()
            if isinstance(bars_1h, (list, tuple)) and len(bars_1h) >= 1:
                last_b = bars_1h[-1]
                if isinstance(last_b, (list, tuple)) and len(last_b) >= 5:
                    b_open, b_close = _sf(last_b[1]), _sf(last_b[4])
                    if b_open > 0:
                        ret_1h_opt = (b_close - b_open) / b_open * 100.0
        ret_1h = float(ret_1h_opt or 0.0)

        chg_15m_opt = _first_present(
            it.get("chg_15m_pct"), tm.get("chg_15m_pct"), it.get("ret_15m_pct"), tm.get("ret_15m_pct"),
            it.get("change_15m_pct"),
        )
        if chg_15m_opt is None:
            bars_15m = it.get("range_bars_15m") or ()
            if isinstance(bars_15m, (list, tuple)) and len(bars_15m) >= 1:
                last_b15 = bars_15m[-1]
                if isinstance(last_b15, (list, tuple)) and len(last_b15) >= 5:
                    b15_open, b15_close = _sf(last_b15[1]), _sf(last_b15[4])
                    if b15_open > 0:
                        chg_15m_opt = (b15_close - b15_open) / b15_open * 100.0
        chg_15m = float(chg_15m_opt or 0.0)
        atr_1h_pct = _sf(vc.get("atr_1h_pct"))
        shock_1h_thresh = max(3.0, 2.0 * atr_1h_pct) if atr_1h_pct > 0 else 3.0
        shock_15m_thresh = max(2.2, 1.5 * atr_1h_pct) if atr_1h_pct > 0 else 2.2
        if abs(ret_1h) >= shock_1h_thresh or abs(chg_15m) >= shock_15m_thresh or (inst_id in held_inst_ids and atr_1h_pct >= 4.0):
            _emit(
                inst_id,
                "shock_move_detected",
                f"急变冲击(1H={ret_1h:+.2f}%, 15M={chg_15m:+.2f}%, ATR1H={atr_1h_pct:.2f}%)",
                "high",
            )
        # WS 旁车亚分钟急变补充（仅只读辅助触发；不替代 REST 下单定价）
        if isinstance(ws_prices, dict) and inst_id in ws_prices:
            ws_row = ws_prices.get(inst_id) or {}
            ws_px = _sf(ws_row.get("last"))
            rest_px = _sf(it.get("price"))
            if ws_px > 0 and rest_px > 0:
                ws_jump_pct = ((ws_px - rest_px) / rest_px) * 100.0
                ws_jump_thresh = max(2.0, 1.5 * atr_1h_pct) if atr_1h_pct > 0 else 2.0
                if abs(ws_jump_pct) >= ws_jump_thresh:
                    _emit(
                        inst_id,
                        "shock_move_detected",
                        f"WS实时亚分钟急变({ws_jump_pct:+.2f}%, ws={ws_px:g} vs rest={rest_px:g})",
                        "high",
                    )

        if regime == "SQUEEZE_BREAKOUT" and abs(score) >= 40.0:
            _emit(inst_id, "squeeze_breakout", f"压缩突破 score={score:+.1f}", "high")
        if str(vp.get("vwap_extreme_band") or "") in ("UPPER_EXTREME", "LOWER_EXTREME") and str(mf.get("cvd_divergence") or "") in ("BULLISH", "BEARISH"):
            _emit(inst_id, "vwap_cvd_extremes", f"{vp.get('vwap_extreme_band')} + CVD {mf.get('cvd_divergence')}", "medium")
        if (inst_id.startswith("BTC-") or inst_id.startswith("BTC_") or inst_id == "BTCUSDT") and atr_1h_pct >= 4.0:
            _emit(inst_id, "btc_volatility_spike", f"BTC 1H ATR%={vc.get('atr_1h_pct')}", "high")

        # 顺 4H 大势回踩/反抽黄金区进入唤醒：解决 30m/60m 节流槽内错过最佳回踩/反抽买点
        macro_4h = macro_4h_raw
        rsi_zone = str(tm.get("rsi_zone") or "").upper()
        px = _sf(it.get("price"))
        atr_1h = _sf(it.get("atr_1h") or it.get("atr"))
        vwap = _sf(vp.get("vwap_24h"))
        near_vwap = (px > 0 and atr_1h > 0 and vwap > 0 and abs(px - vwap) <= 0.75 * atr_1h)
        if ("BULL" in macro_4h and rsi_zone == "BULL_PULLBACK_BUY" and (near_vwap or score >= 25.0)):
            _emit(inst_id, "pullback_zone_entered", f"4H多头1H回踩低吸区(score={score:+.1f})", "medium")
        elif ("BEAR" in macro_4h and rsi_zone == "BEAR_RALLY_SELL" and (near_vwap or score <= -25.0)):
            _emit(inst_id, "pullback_zone_entered", f"4H空头1H反抽高空区(score={score:+.1f})", "medium")

    drift_fn = _load_compute_thesis_drift()
    # 在途仓位假设失效 & 浮盈回吐告警检查
    for pos in active_positions or ():
        if not isinstance(pos, dict):
            continue
        pos_sz_raw = _sf(pos.get("pos") or pos.get("size") or pos.get("amount"), 0.0)
        if "pos" in pos and abs(pos_sz_raw) <= 1e-12:
            continue
        inst_id = str(pos.get("instId") or "")
        raw_side = str(pos.get("side") or pos.get("posSide") or "").lower()
        if raw_side in ("long", "short"):
            side = raw_side
        elif pos_sz_raw > 0:
            side = "long"
        elif pos_sz_raw < 0:
            side = "short"
        else:
            side = raw_side
        t_row = (trackers or {}).get(f"{inst_id}_{side}") or {}
        card = pos.get("thesis_card") or t_row.get("thesis_card")
        if isinstance(card, dict) and inst_id in by_inst:
            hit = _match_invalidation(card, by_inst[inst_id])
            if hit:
                _emit(inst_id, "thesis_invalidation", hit, "high")
        if callable(drift_fn) and inst_id in by_inst:
            merged_pos = {**t_row, **pos}
            drift = drift_fn(merged_pos, by_inst[inst_id], as_of_ms=int(ts * 1000))
            if drift.get("drift_severity") == "INVALIDATED":
                _emit(
                    inst_id,
                    "thesis_invalidation",
                    (
                        f"假设漂移失效(1H反转={drift.get('structure_1h_flipped')}, "
                        f"CVD反转={drift.get('cvd_flipped')}, 距止损={drift.get('dist_to_stop_atr')}ATR)"
                    ),
                    "high",
                )
            elif drift.get("regime_migrated"):
                _emit(
                    inst_id,
                    "position_regime_migrated",
                    f"持仓体制迁移 {drift.get('entry_regime')}→{drift.get('current_regime')}",
                    "high",
                )
            if drift.get("position_stagnation"):
                _emit(inst_id, "position_stagnation",
                      f"持仓 {drift.get('hold_hours')}h 无推进，超时线 {drift['max_hold_hours']:g}h", "high")
            if drift.get("adverse_reversal_warning"):
                _emit(inst_id, "adverse_reversal_warning", f"持仓已回撤至 {drift['unrealized_r']:+.2f}R", "high")
            if drift.get("profit_giveback_warning"):
                _emit(inst_id, "profit_giveback_warning",
                      f"盈利峰值 {drift['mfe_r']:+.2f}R 回吐至 {drift['unrealized_r']:+.2f}R",
                      "high" if drift["unrealized_r"] <= 0.25 else "medium")

    watches_raw = (prev_state or {}).get("reversal_watch")
    watch_items: List[Dict[str, Any]] = []
    if isinstance(watches_raw, list):
        watch_items = [w for w in watches_raw if isinstance(w, dict)]
    elif isinstance(watches_raw, dict):
        for k_iid, v in watches_raw.items():
            if isinstance(v, dict):
                watch_items.append({"instId": k_iid, **v})
    for w in watch_items:
        w_iid = str(w.get("instId") or "")
        w_ts = _sf(w.get("ts"))
        w_ttl = _sf(w.get("ttl_s"), 1800.0)
        if w_iid and w_ts > 0 and 0.0 <= (ts - w_ts) <= w_ttl:
            _emit(
                w_iid,
                "reversal_watch_followup",
                f"反转平仓观察窗内跟进评估({w.get('closed_side') or '--'})",
                "high",
            )

    for al in ws_alerts or ():
        if not isinstance(al, dict):
            continue
        al_type = str(al.get("type") or "ws_alert").strip()
        al_sym = str(al.get("symbol") or "MARKET").strip()
        al_detail = str(al.get("detail") or al_type).strip()
        _emit(al_sym, "ws_stream_alert", f"WS实时预警({al_type}): {al_detail}", "high")

    return {
        "should_wake": any(t["severity"] == "high" for t in triggers) or len(triggers) >= 2,
        "triggers": triggers,
        "state": state,
    }


__all__ = ["scan_factor_triggers"]
