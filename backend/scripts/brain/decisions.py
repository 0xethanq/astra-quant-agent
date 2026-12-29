"""大模型决策物理校验与缓存装配（validate_and_filter_decision / assemble_decision_cache）。"""
import json
import os
import time
from typing import Any, Dict, List, Optional


def _canonical_usdt_base(raw: Any) -> str:
    """Extract canonical base coin from standard USDT symbols without colliding with dated/coin-M contracts."""
    try:
        from astra_backend.editions import canonical_usdt_base
        return canonical_usdt_base(raw)
    except Exception:
        text = str(raw or "").strip().upper()
        if not text:
            return ""
        if ":" in text:
            text = text.rsplit(":", 1)[-1].strip()
        if not text or text == "USDT":
            return ""
        for suffix in ("-USDT-SWAP", "_USDT", "-USDT", "/USDT"):
            if text.endswith(suffix):
                base = text[: -len(suffix)]
                return base if base.isalnum() else ""
        if text.endswith("USDT") and len(text) > 4:
            base = text[:-4]
            return base if base.isalnum() else ""
        if text.isalnum() and not text.endswith("USD"):
            return text
        return ""


def validate_and_filter_decision(p: Dict[str, Any], d_item: Dict[str, Any], active_inst_ids: set,
                                 active_position_sides: Dict[str, str], *,
                                 safe_float) -> tuple[str, str, float]:
    """大模型决策落盘前的物理校验（方向合法性、数据完整性、反向持仓冲突与报价几何/R:R）。"""
    d = d_item if isinstance(d_item, dict) else {}
    pkg = p if isinstance(p, dict) else {}

    raw_action = str(d.get("action", "WAIT")).upper()
    if raw_action not in {"BUY_LONG", "SELL_SHORT", "WAIT"}:
        raw_action = "WAIT"

    entry = safe_float(d.get("entry_price"))
    take_profit = safe_float(d.get("take_profit_price"))
    stop_loss = safe_float(d.get("stop_loss_price"))
    confidence = safe_float(d.get("calibrated_confidence") or d.get("confidence"))

    # 遥测用 R:R（与几何判定同一口径；WAIT / 非法报价一律为 0）
    rr = 0.0
    if raw_action == "BUY_LONG" and take_profit > entry > 0 and entry > stop_loss:
        rr = (take_profit - entry) / (entry - stop_loss)
    elif raw_action == "SELL_SHORT" and entry > take_profit > 0 and stop_loss > entry:
        rr = (entry - take_profit) / (stop_loss - entry)

    if raw_action == "WAIT":
        return "WAIT", "", rr

    if pkg.get("data_quality") != "valid":
        return "WAIT", "关键原始行情不完整，安全降级为 WAIT。", 0.0

    inst_id = str(pkg.get("instId") or "")
    if inst_id and inst_id in (active_inst_ids or set()):
        pos_side = (active_position_sides or {}).get(inst_id, "")
        is_same = ((pos_side == "long" and raw_action == "BUY_LONG")
                   or (pos_side == "short" and raw_action == "SELL_SHORT"))
        if not is_same:
            return "WAIT", "已有反向或不兼容持仓，禁止借决策通道反向开仓，安全降级为 WAIT。", 0.0

    from scripts.order_risk import validate_quote_geometry_and_rr
    _raw_min_rr = d_item.get("min_rr_floor")
    if _raw_min_rr is None and d_item.get("schema_version") in {"candidate_portfolio_v3", "quant_pure"}:
        _raw_min_rr = 1.6
    _eff_min_rr = safe_float(_raw_min_rr) if _raw_min_rr is not None else 0.0
    is_valid, reason, rr_val = validate_quote_geometry_and_rr(
        raw_action, entry, take_profit, stop_loss,
        confidence=confidence,
        min_rr_floor=(_eff_min_rr if _eff_min_rr > 0 else None),
    )
    if not is_valid:
        return "WAIT", reason, rr_val
    return raw_action, "", rr_val


def assemble_decision_cache(
    packages: List[Dict[str, Any]],
    decisions_dict: Dict[str, Any],
    active_inst_ids: set,
    active_position_sides: Dict[str, str],
    time_str: str,
    macro_summary: str,
    policy_snapshot: Optional[Dict[str, Any]] = None,
    council_status: Optional[Dict[str, Any]] = None,
    *,
    data_dir,
    max_leverage,
    min_leverage,
    safe_float,
    get_system_version_tag,
    validate,
) -> Dict[str, Any]:
    """Pure assembly of validated decisions into the standard cache contract, bound to policy snapshot.

    每条 entry 的 `decision` 带**三态可观测性字段**：`decision_source`
    （`model` = 模型给出裁决 / `omitted` = 该标的未出现在模型响应里）、
    `gate_blocked` + `gate_reason`（物理层是否拦单及原文）、`model_reason`（模型原文）。
    `summary_reason` 仍按旧优先级（拦单原文 > 模型原文 > 占位）作**展示用摘要**。
    """
    policy_snapshot = policy_snapshot or {}
    p_ver = policy_snapshot.get("policy_version", f"{get_system_version_tag()}@unknown")
    p_hash = policy_snapshot.get("policy_hash", "unknown")
    p_summary = policy_snapshot.get("summary", "")

    standard_cache = {}
    pkg_id_set = {p["instId"] for p in packages}
    _base_counts: Dict[str, int] = {}
    _base_first: Dict[str, str] = {}
    for p in packages:
        _b = _canonical_usdt_base(p.get("instId"))
        if _b:
            _base_counts[_b] = _base_counts.get(_b, 0) + 1
            _base_first.setdefault(_b, p["instId"])
    _unique_base_to_inst = {
        _b: _iid for _b, _iid in _base_first.items() if _base_counts.get(_b, 0) == 1
    }

    resolved_decisions: Dict[str, Any] = {}
    for _k, _v in decisions_dict.items():
        if _k in pkg_id_set:
            resolved_decisions[_k] = _v
    for _k, _v in decisions_dict.items():
        if _k in pkg_id_set:
            continue
        _target = _unique_base_to_inst.get(_canonical_usdt_base(_k))
        if _target and _target not in resolved_decisions:
            resolved_decisions[_target] = _v

    # 「模型漏答」的标的：按契约（JSON Schema「decisions 只包含有明确结论的标的」）
    # 模型可以省略标的；省略后本函数会给出 WAIT 兜底。**必须**把"省略"与"模型判 WAIT"
    # 区分开 —— 否则看板上两者长得一模一样（都是"观望"），
    # 实测近 50 个周期 300 个槽位里有 85 个（28%）是省略而非裁决。
    omitted_inst_ids = pkg_id_set - set(resolved_decisions)
    # Load dynamic asset multipliers from self-improvement review if present
    asset_multipliers = {}
    try:
        mult_file = os.path.join(data_dir, "asset_multipliers.json")
        if os.path.isfile(mult_file):
            with open(mult_file, "r", encoding="utf-8") as f:
                mult_data = json.load(f)
            asset_multipliers = mult_data.get("multipliers") or {}
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        import logging

        logging.getLogger(__name__).debug("asset_multipliers.json not applied: %s", exc)

    # Preload trading_ledger.json once per cycle instead of N times inside the per-instrument loop.
    _preloaded_ledger_rows = None
    try:
        try:
            from scripts.brain.calibration import _load_ledger_rows as _load_cal_ledger
        except ImportError:
            from brain.calibration import _load_ledger_rows as _load_cal_ledger
        _ledger_path = os.path.join(str(data_dir), "trading_ledger.json") if data_dir else None
        _preloaded_ledger_rows = _load_cal_ledger(_ledger_path)
    except Exception as _led_exc:
        import logging

        logging.getLogger(__name__).debug("Preload calibration ledger skipped: %s", _led_exc)
        _preloaded_ledger_rows = None

    for p in packages:
        inst_id = p["instId"]
        d_item = resolved_decisions.get(inst_id, {})
        if not isinstance(d_item, dict):
            d_item = {}
        # Smooth field alias normalization (support both standard contract and council desk outputs)
        entry = safe_float(d_item.get("entry_price") or d_item.get("limit_price"))
        take_profit = safe_float(d_item.get("take_profit_price") or d_item.get("take_profit"))
        stop_loss = safe_float(d_item.get("stop_loss_price") or d_item.get("stop_loss"))
        confidence = max(0.0, min(100.0, safe_float(d_item.get("confidence"))))
        # 杠杆钳制与运行期风控区间 [MIN_LEVERAGE, MAX_LEVERAGE] 保持一致
        lev_hi = max(1, int(round(max_leverage)))
        lev_lo = max(1, min(int(round(min_leverage)), lev_hi))
        ai_leverage = int(max(lev_lo, min(lev_hi, round(safe_float(d_item.get("leverage", lev_lo))))))
        raw_margin = safe_float(d_item.get("margin_usdt") or d_item.get("margin_usd", 0.0))

        raw_tc = d_item.get("thesis_card")
        thesis_card = None
        if isinstance(raw_tc, dict):
            thesis_card = {
                "setup_type": str(raw_tc.get("setup_type") or "GENERAL").strip().upper()[:48],
                "thesis": str(raw_tc.get("thesis") or d_item.get("summary_reason") or "").strip()[:160],
                "invalidation_condition": str(raw_tc.get("invalidation_condition") or "").strip()[:160],
                "expected_horizon_hours": max(0.0, safe_float(raw_tc.get("expected_horizon_hours"), 0.0)),
            }

        _is_v3_or_pure = str(
            d_item.get("strategy_mode") or d_item.get("schema_version") or ""
        ).strip().lower() in {"candidate_portfolio_v3", "quant_pure"}

        if _is_v3_or_pure or d_item.get("dual_engine_setup"):
            calibrated_conf = confidence
            ai_margin = round(raw_margin, 2) if raw_margin > 0 else 0.0
        else:
            try:
                try:
                    from scripts.brain.calibration import calibrate_confidence as _calibrate_conf
                except ImportError:
                    from brain.calibration import calibrate_confidence as _calibrate_conf
                _ledger_path = os.path.join(str(data_dir), "trading_ledger.json") if data_dir else None
                _raw_setup = (thesis_card or {}).get("setup_type")
                _effective_setup = (
                    d_item.get("playbook")
                    or (_raw_setup if _raw_setup and _raw_setup != "GENERAL" else None)
                )
                _min_entry_floor = None
                try:
                    from scripts.risk_constants import trading_parameter as _tp_conf
                    _min_entry_floor = float(_tp_conf("ASTRA_MIN_ENTRY_CONFIDENCE") or 0.0) or None
                except Exception as _floor_exc:
                    logging.getLogger(__name__).debug("Min entry floor lookup skipped for %s: %s", inst_id, _floor_exc)
                    _min_entry_floor = None
                calibrated_conf = _calibrate_conf(
                    confidence,
                    setup_type=_effective_setup,
                    symbol=inst_id,
                    regime=p.get("market_regime"),
                    side=d_item.get("action"),
                    ledger_rows=_preloaded_ledger_rows,
                    ledger_path=_ledger_path if _preloaded_ledger_rows is None else None,
                    min_entry_floor=_min_entry_floor,
                )
            except Exception as _cal_exc:
                logging.getLogger(__name__).debug("Confidence calibration fallback for %s: %s", inst_id, _cal_exc)
                calibrated_conf = confidence

            # Dynamically apply self-improvement asset multiplier (e.g. BTC 1.2x, DOGE 0.8x)
            sym_key = _canonical_usdt_base(inst_id) or (inst_id.split("-")[0] if "-" in inst_id else inst_id)
            mult = float(asset_multipliers.get(sym_key, asset_multipliers.get(inst_id, 1.0)))
            mult = max(0.5, min(1.5, mult))
            ai_margin = round(raw_margin * mult, 2) if raw_margin > 0 else 0.0

        # 归一化字段：物理校验与执行层都按这套键读价（别名兼容在上方已折叠）
        normalized_d_item = dict(d_item)
        normalized_d_item["entry_price"] = entry
        normalized_d_item["take_profit_price"] = take_profit
        normalized_d_item["stop_loss_price"] = stop_loss
        normalized_d_item["margin_usdt"] = ai_margin
        normalized_d_item["leverage"] = ai_leverage
        normalized_d_item["calibrated_confidence"] = calibrated_conf
        if thesis_card:
            normalized_d_item["thesis_card"] = thesis_card

        # `validate` 的契约固定为 4 个位置参数（与本模块的同名函数一致）——
        # 调用方（门面）负责把 `safe_float` curry 进去。这样既保持了
        # `validate_and_filter_decision` 的公开签名不变，也让本函数无需知道
        # 校验内部怎么取数。
        if normalized_d_item.get("schema_version") == "llm_portfolio_v2":
            from scripts.trader.confidence_sizing import apply_confidence_tier

            normalized_d_item.update(apply_confidence_tier(
                normalized_d_item, instrument_cap=safe_float(p.get("max_leverage")),
            ))
        final_action, rejection_reason, rr = validate(
            p, normalized_d_item, active_inst_ids, active_position_sides,
        )
        if not rejection_reason and normalized_d_item.get("gate_blocked") and normalized_d_item.get("gate_reason"):
            rejection_reason = str(normalized_d_item.get("gate_reason"))

        final_entry = normalized_d_item.get("entry_price", entry)
        final_leverage = normalized_d_item.get("leverage", ai_leverage)
        final_margin = normalized_d_item.get("margin_usdt", ai_margin)
        final_tp = normalized_d_item.get("take_profit_price", take_profit)
        final_sl = normalized_d_item.get("stop_loss_price", stop_loss)
        is_omitted = inst_id in omitted_inst_ids
        raw_model_reason = str(
            d_item.get("summary_reason")
            or d_item.get("reasoning")
            or ("" if is_omitted else (d_item.get("market_structure") or d_item.get("factor_evidence") or ""))
        ).strip()

        standard_cache[inst_id] = {
            "instId": inst_id,
            "name": p["name"],
            "timestamp": int(time.time()),
            "time_str": time_str,
            "policy_version": p_ver,
            "policy_hash": p_hash,
            "market_context": {
                "price": p.get("price"),
                "atr": p.get("atr_1h") or p.get("atr"),
                "market_regime": p.get("market_regime"),
                "composite_alpha_score": (p.get("quant_factors") or {}).get("composite_alpha_score"),
                "structural_anchors": p.get("structural_anchors"),
                "range_setup_15m": p.get("range_setup_15m"),
                "relative_strength": p.get("relative_strength"),
            },
            "policy_snapshot": {
                "policy_version": p_ver,
                "policy_hash": p_hash,
                "summary": p_summary,
            },
            "macro_assessment": macro_summary,
            # 投委会溯源（运行状态与 CIO 采纳席位）
            "council": {
                **(council_status or {"ran": False}),
                "adopted_role": (d_item or {}).get("adopted_role"),
            },
            "thought_process": {
                "market_structure": d_item.get("market_structure", "多周期结构中性"),
                "factor_evidence": d_item.get(
                    "factor_evidence",
                    "模型未提供具体因子证据（MACD/RSI/CVD/OBI/VWAP）"),
                "volume_and_oi": d_item.get("volume_and_oi", f"OI: {p.get('oiUsd', '--')}, Taker: {p.get('takerNetUsd', '--')}"),
                "risk_reward_evaluation": "目标盈亏比与硬底线以【本周期风险预算】为准"
            },
            "smart_money": p.get("smart_money", {}),
            "adx_1h": p.get("adx_1h", "--"),
            "decision": {
                "action": final_action,
                "confidence": confidence,
                "calibrated_confidence": calibrated_conf,
                "leverage": final_leverage,
                "margin_usdt": final_margin,
                "entry_price": final_entry,
                "take_profit_price": final_tp,
                "stop_loss_price": final_sl,
                "risk_reward_ratio": f"{rr:.2f} : 1" if rr > 0 else "--",
                **({"thesis_card": thesis_card} if thesis_card else {}),
                "summary_reason": (rejection_reason or raw_model_reason or "全市场矩阵综合评估中")[:120],
                **{
                    _dk: normalized_d_item[_dk]
                    for _dk in (
                        "dual_engine_setup", "trail_atr_mult", "atr_4h", "veto_verdict", "veto_risk_scale",
                        "initial_tp_plan", "initial_tp", "entry_guard", "reclaim_guard",
                        "playbook", "candidate_id", "portfolio_rank", "risk_weight_r", "execution_style", "suite_quote",
                        "confidence_tier", "requested_leverage", "requested_execution_style",
                        "net_rr_after_cost", "edge_cost_multiple", "evidence_refs",
                        "original_action", "entry_watch_guard", "direction_review_evidence", "breakout_level",
                        "schema_version", "cycle_id", "min_rr_floor",
                        "strategy_version", "strategy_mode", "strategy_exit_policy",
                        "position_handoff", "counter_4h_policy",
                    )
                    if normalized_d_item.get(_dk) is not None
                },
                # 显式拆分决策来源与风控拦截状态，summary_reason 保留作为兼容展示摘要
                "decision_source": "omitted" if is_omitted else "model",
                "gate_blocked": bool(rejection_reason),
                "gate_reason": rejection_reason,
                "model_reason": raw_model_reason[:120],
            },
            "data_quality": p.get("data_quality", "invalid"),
            "raw_ticker": {
                "last": p.get("price"),
                "bidPx": p.get("bidPx"),
                "askPx": p.get("askPx"),
                "chg24h": p.get("chg24h"),
                "vol24h": p.get("vol24h", 0.0)
            },
            "raw_funding_rate": (
                "--" if (
                    p.get("fundingRate") in (None, "", "--", "N/A")
                    or (p.get("fundingRate") in (0, 0.0) and not p.get("funding_rate_available"))
                )
                else (str(p["fundingRate"]) if str(p["fundingRate"]).endswith("%") else f"{p['fundingRate']}%")
            ),
            "raw_oi": p.get('oiUsd') or "--",
            "raw_taker_vol": p.get('takerNetUsd') or "--",
            "raw_ls_ratio": str(p.get('lsRatio')) if p.get('lsRatio') is not None else "--",
        }

    return standard_cache
