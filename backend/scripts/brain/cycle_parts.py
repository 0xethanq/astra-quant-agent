"""主脑周期内的纯组装助手：持仓指令白名单归一、审计历史载荷装配与完整提示词拼接。"""


def _canonical_usdt_base(raw) -> str:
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


def normalize_position_management(pos_mgmt_list, active_inst_ids, *, safe_float):
    """把 AI 的 `position_management` 归一并补齐遗漏持仓，返回新的列表。

    语义见模块 docstring（7 条，逐条照搬自原门面内联实现）。
    """
    if not isinstance(pos_mgmt_list, list):
        pos_mgmt_list = []

    _base_counts = {}
    _base_first = {}
    for _aid in active_inst_ids or ():
        _b = _canonical_usdt_base(_aid)
        if _b:
            _base_counts[_b] = _base_counts.get(_b, 0) + 1
            _base_first.setdefault(_b, _aid)
    _unique_base_to_active = {
        _b: _aid for _b, _aid in _base_first.items() if _base_counts.get(_b, 0) == 1
    }

    validated = []
    seen_positions = set()
    for item in pos_mgmt_list:
        if not isinstance(item, dict):
            continue
        raw_id = str(item.get("instId", ""))
        if raw_id in active_inst_ids:
            inst_id = raw_id
        else:
            inst_id = _unique_base_to_active.get(_canonical_usdt_base(raw_id), "")
            if not inst_id:
                continue
        if inst_id in seen_positions:
            continue
        seen_positions.add(inst_id)
        action = str(item.get("action", "HOLD")).upper()
        if action not in {"HOLD", "CLOSE_MARKET", "REDUCE_PARTIAL", "UPDATE_SL", "UPDATE_TP", "UPDATE_SL_TP"}:
            action = "HOLD"
        confidence = max(0.0, min(100.0, safe_float(item.get("confidence"))))
        suggested_sl = safe_float(item.get("suggested_sl_price"))
        if action not in {"UPDATE_SL", "UPDATE_SL_TP"}:
            suggested_sl = 0.0
        suggested_tp1 = safe_float(item.get("suggested_tp1_price"))
        suggested_tp2 = safe_float(item.get("suggested_tp2_price"))
        if action not in {"UPDATE_TP", "UPDATE_SL_TP"}:
            suggested_tp1 = 0.0
            suggested_tp2 = 0.0
        entry = {
            "instId": inst_id,
            "action": action,
            "suggested_sl_price": suggested_sl,
            "suggested_tp1_price": suggested_tp1,
            "suggested_tp2_price": suggested_tp2,
            "confidence": confidence,
            "reason": str(item.get("reason", "模型未提供持仓理由"))[:120]
        }
        if action == "REDUCE_PARTIAL":
            rp_val = safe_float(item.get("reduce_pct"))
            if rp_val <= 0.0:
                rp_val = 0.50
            entry["reduce_pct"] = round(max(0.25, min(0.75, rp_val)), 2)
        if action == "CLOSE_MARKET" and bool(item.get("reversal_watch")):
            entry["reversal_watch"] = True
        if bool(item.get("invalidation_triggered")):
            entry["invalidation_triggered"] = True
        validated.append(entry)

    for inst_id in sorted(active_inst_ids - seen_positions):
        validated.append({
            "instId": inst_id,
            "action": "HOLD",
            "suggested_sl_price": 0.0,
            "suggested_tp1_price": 0.0,
            "suggested_tp2_price": 0.0,
            "confidence": 0.0,
            "reason": "模型遗漏该持仓，安全降级为 HOLD"
        })
    return validated


def build_effective_prompt_text(*, effective_system_prompt, policy_version, time_str, prompt):
    """SYSTEM + 分隔线 + USER 的全文（原门面 2 处逐字相同的 f-string）。

    两处用途不同（一处存「最近提示词」快照、一处进历史记录），格式也必须一致，
    故收成一个函数 —— 否则以后改格式要改两遍，容易只改一处。

    **`policy_version` 为空串时标签不带括号**（`【SYSTEM PROMPT】：`），这是
    原快照那处的历史格式（它当时写的是无版本标签）。调用方直接传 `""` 即可，
    不需要在外面做字符串替换 —— 那样做等于把格式知识散回调用点。
    """
    label = f"【SYSTEM PROMPT ({policy_version})】：" if policy_version else "【SYSTEM PROMPT】："
    return (
        f"{label}\n{effective_system_prompt.strip()}"
        f"\n\n{'=' * 70}\n【USER PROMPT ({time_str})】：\n{prompt.strip()}"
    )


def _calculate_scale_out_tp(entry_price, action, atr, precision=2):
    try:
        from scripts.risk_constants import SCALE_OUT_ENABLED, SCALE_OUT_TRIGGER_ATR
        if not SCALE_OUT_ENABLED:
            return None
        ep = float(entry_price or 0.0)
        atr_val = float(atr or 0.0)
        act = str(action or "").upper()
        if ep <= 0 or atr_val <= 0:
            return None
        trigger_threshold = float(SCALE_OUT_TRIGGER_ATR or 1.20) * atr_val
        if "BUY" in act or "LONG" in act:
            return round(ep + trigger_threshold, int(precision or 2))
        elif "SELL" in act or "SHORT" in act:
            return round(ep - trigger_threshold, int(precision or 2))
    except Exception as exc:
        import logging

        logging.getLogger(__name__).debug("Skipped compute_scale_out_trigger_price fallback: %s", exc)
    return None


def build_history_record(*, time_str, policy_version, policy_hash, policy_snapshot,
                         policy_summary, macro_summary, council_status, ai_last_prompt,
                         pos_mgmt_list, council_transcript, packages, standard_cache):
    """装配 Web 审计历史记录，保留核心决策字段缺键校验。"""
    return {
        "time": time_str,
        "policy_version": policy_version,
        "policy_hash": policy_hash,
        "policy_snapshot": policy_snapshot,
        "policy_snapshot_summary": policy_summary,
        "macro_assessment": macro_summary,
        # 投委会周期级状态（ran/降级原因/参谋有效率）；逐单采纳席位在各缓存条目 "council" 内
        "council_status": council_status,
        "ai_last_prompt": ai_last_prompt,
        "position_management": pos_mgmt_list,
        "council_transcript": council_transcript,
        "top_opportunities": [
            {
                "inst": p["name"],
                "instId": p["instId"],
                "price": p.get("price"),
                "gate_blocked": standard_cache[p["instId"]]["decision"].get("gate_blocked", False),
                "gate_reason": standard_cache[p["instId"]]["decision"].get("gate_reason"),
                "action": standard_cache[p["instId"]]["decision"]["action"],
                "confidence": standard_cache[p["instId"]]["decision"]["confidence"],
                "leverage": standard_cache[p["instId"]]["decision"].get("leverage", 3),
                "council_adopted": (standard_cache[p["instId"]].get("council") or {}).get("adopted_role"),
                "margin_usdt": standard_cache[p["instId"]]["decision"].get("margin_usdt", 0.0),
                "risk_reward_ratio": standard_cache[p["instId"]]["decision"]["risk_reward_ratio"],
                "data_quality": standard_cache[p["instId"]]["data_quality"],
                "policy_version": policy_version,
                "decision_source": standard_cache[p["instId"]]["decision"].get("decision_source", "model"),
                "model_reason": standard_cache[p["instId"]]["decision"].get("model_reason", ""),
                "reason": standard_cache[p["instId"]]["decision"]["summary_reason"],
                "entry_price": standard_cache[p["instId"]]["decision"].get("entry_price"),
                "target_entry_price": standard_cache[p["instId"]]["decision"].get("entry_price"),
                "stop_loss_price": standard_cache[p["instId"]]["decision"].get("stop_loss_price"),
                "take_profit_price": standard_cache[p["instId"]]["decision"].get("take_profit_price"),
                **{key: standard_cache[p["instId"]]["decision"][key]
                   for key in ("dual_engine_setup", "trail_atr_mult", "atr_4h")
                   if key in standard_cache[p["instId"]]["decision"]},
                "scale_out_tp": _calculate_scale_out_tp(
                    standard_cache[p["instId"]]["decision"].get("entry_price"),
                    standard_cache[p["instId"]]["decision"].get("action"),
                    p.get("atr") or p.get("atr_1h") or p.get("atr_15m"),
                    p.get("precision", 2),
                ),
            }
            for p in packages
        ]
    }
