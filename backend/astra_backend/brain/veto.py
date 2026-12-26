"""量化优先 AI 风险否决官模块 (Quant-First AI Veto-Officer, v10)。

职责边界：
1. 当 4H 双引擎 (`S4_DONCHIAN_BREAKOUT` + `S5_TREND_PULLBACK`) 无触发候选时，
   直接生成确定性 `WAIT` 输出，零 LLM Token 消耗、零幻觉开仓；
2. 当存在 1+ 触发候选时，构建 `< 2000 tokens` 紧凑风险审查提示词，仅授权单模型作为
   风控否决官（Risk Veto Officer）输出 `APPROVE` / `REDUCE` / `VETO`：
   - AI 无法对非候选币种凭空编造开仓方向；
   - AI 无法篡改止损/止盈或改用窄止损。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "build_no_candidate_output",
    "build_veto_prompts",
    "merge_veto_results",
    "build_v3_no_candidate_output",
    "build_v3_veto_prompts",
    "extract_v3_custom_instruction",
    "parse_v3_veto_response",
]


def extract_v3_custom_instruction(
    version: Optional[Mapping[str, Any]],
    *,
    max_chars: int = 1600,
) -> str:
    """Extract optional V3 strategy prompt override / embedded prompt text within token budget."""
    if not isinstance(version, Mapping):
        return ""
    parts: List[str] = []
    override = str(version.get("prompt_override") or version.get("prompt_instruction") or "").strip()
    if override:
        parts.append(override)
    snap = version.get("prompt_snapshot")
    if isinstance(snap, Mapping):
        snap_sys = str(snap.get("trading_system") or "").strip()
        if snap_sys and snap_sys not in override:
            parts.append(snap_sys)
    merged = "\n\n".join(parts).strip()
    if len(merged) > max_chars:
        return merged[: max(0, max_chars - 1)].rstrip() + "…"
    return merged


def _canonical_base(raw: Any) -> str:
    try:
        from astra_backend.editions import canonical_usdt_base
        return canonical_usdt_base(raw)
    except Exception:
        text = str(raw or "").strip().upper()
        for suffix in ("-USDT-SWAP", "_USDT", "-USDT", "/USDT"):
            if text.endswith(suffix):
                return text[: -len(suffix)]
        if text.endswith("USDT") and len(text) > 4:
            return text[:-4]
        return text


def build_no_candidate_output(
    all_signals: Dict[str, Dict[str, Any]],
    btc_ret_14d_pct: Optional[float],
    time_str: str,
) -> Dict[str, Any]:
    """当 4H 双引擎全池零触发时构建确定性零 Token WAIT 载荷。"""
    btc_txt = f"{btc_ret_14d_pct:+.1f}%" if btc_ret_14d_pct is not None else "N/A"
    macro_summary = f"4H双引擎无候选(BTC 14D={btc_txt})·零Token跳过"[:120]
    decisions: Dict[str, Any] = {}
    for inst_id, sig in (all_signals or {}).items():
        reason = str(sig.get("summary_reason") or "无4H双引擎信号")
        evidence = str(sig.get("factor_evidence") or reason)
        decisions[inst_id] = {
            "action": "WAIT",
            "confidence": 0.0,
            "leverage": 3,
            "margin_usdt": 0.0,
            "entry_price": 0.0,
            "take_profit_price": 0.0,
            "stop_loss_price": 0.0,
            "summary_reason": reason[:120],
            "market_structure": f"4H量化扫描无信号 ({time_str})",
            "factor_evidence": evidence,
            "volume_and_oi": "--",
            "veto_verdict": "NO_CANDIDATE",
        }
    return {
        "macro_assessment": macro_summary,
        "position_management": [],
        "pending_orders_management": [],
        "decisions": decisions,
    }


def build_veto_prompts(
    candidates: Sequence[Dict[str, Any]],
    all_signals: Dict[str, Dict[str, Any]],
    packages: Sequence[Dict[str, Any]],
    active_inst_ids: set,
    active_position_sides: Dict[str, str],
    btc_ret_14d_pct: Optional[float],
    time_str: str,
) -> Tuple[str, str]:
    """构建轻量单模型风险否决官 (Risk Veto Officer) System/User Prompt。"""
    pkg_by_id = {
        str(p.get("instId")): p
        for p in (packages or ())
        if isinstance(p, dict) and p.get("instId")
    }
    first_cand = candidates[0] if candidates else {}
    ex_inst = str(first_cand.get("instId") or next(iter(pkg_by_id), "BTCUSDT"))

    system_prompt = (
        "你是 AstraQuant 的【量化风控否决官 (Risk Veto Officer)】。\n"
        "上游 4H 量化规则已经给出候选信号。\n"
        "你的唯一职责是对已触发的候选信号做快速尾部风险与拥挤度终审，严禁修改方向、价位、止损或对未触发币种开仓。\n\n"
        "每个候选只能给出以下三类裁决之一 (verdict)：\n"
        "- APPROVE: 按执行层当前首仓预算放行（默认项）；\n"
        "- REDUCE: 按首仓预算的 50% 放行（资金费率显著不利、拥挤有可见证据或逆结构波动明显升高）；\n"
        "- VETO: 彻底否决并转为观望（明确黑天鹅崩盘/暴雷、极其恶劣资金费或明显流动性危机）。\n\n"
        "持仓数与同向槽位由执行层管理。仅在候选和已有同向持仓或同批候选存在可验证的共同风险时考虑降级，"
        "例如同方向同步急涨且不利费率明显抬升。持仓数本身、相同方向或缺失数据都不足以构成异常的证据。"
        "每个触发候选都要给一条裁决，降级或否决需点明依据。\n\n"
        "你必须直接输出严格合法的 JSON 对象（禁止 Markdown 围栏与多余散文），格式如下：\n"
        "{\n"
        '  "macro_assessment": "30字内全市场宏观与情绪简要判断",\n'
        '  "veto_reviews": {\n'
        f'    "{ex_inst}": {{"verdict": "APPROVE", "summary_reason": "40字内风控审查结论"}}\n'
        "  }\n"
        "}"
    )

    btc_txt = f"{btc_ret_14d_pct:+.2f}%" if btc_ret_14d_pct is not None else "N/A"
    if active_inst_ids:
        pos_desc = ", ".join(
            f"{iid}({active_position_sides.get(iid, '?')})" for iid in sorted(active_inst_ids)
        )
    else:
        pos_desc = "当前空仓"

    cand_lines: List[str] = []
    for cand in candidates:
        iid = str(cand.get("instId") or "")
        pkg = pkg_by_id.get(iid, {})
        m = cand.get("metrics") or {}
        fr = pkg.get("fundingRate", "--")
        oi = pkg.get("oiUsd", "--")
        ls = pkg.get("lsRatio", "--")
        tk = pkg.get("takerNetUsd", "--")
        cand_lines.append(
            f"- 标的: {iid} ({cand.get('name', iid)})\n"
            f"  信号: {cand.get('action')} | 引擎: {cand.get('setup_type')} | 摘要: {cand.get('summary_reason')}\n"
            f"  价位计划: entry={cand.get('entry_price')}, SL={cand.get('stop_loss_price')} "
            f"({cand.get('sl_atr_mult')}×ATR4H), CloudTP={cand.get('take_profit_price')}, "
            f"Chandelier={cand.get('trail_atr_mult')}×ATR4H；止盈依据={(cand.get('initial_tp') or {}).get('source', '未记录')}\n"
            f"  4H指标: close4H={m.get('close_4h')}, ATR4H={m.get('atr_4h')} ({m.get('atr_4h_pct')}%), "
            f"14D={m.get('ret_14d_pct')}%, 3D={m.get('ret_3d_pct')}%, RSI4H={m.get('rsi_4h')}\n"
            f"  衍生品与盘口: 资金费率={fr}, OI={oi}, 多空比={ls}, 5M净吃单={tk}, 24h涨跌={pkg.get('chg24h', '--')}%"
        )

    non_cands = [
        f"{iid}: {sig.get('summary_reason')}"
        for iid, sig in (all_signals or {}).items()
        if not sig.get("triggered")
    ]
    non_cand_txt = "; ".join(non_cands[:12]) if non_cands else "无"

    user_prompt = (
        f"【审查时间】{time_str} BJT | BTC 14D收益: {btc_txt}\n"
        f"【在途持仓】{pos_desc}\n\n"
        f"【本次 4H 双引擎触发候选 ({len(candidates)} 个)】:\n"
        + "\n".join(cand_lines)
        + f"\n\n【其余未触发标的（已锁定 WAIT，无需评审）】:\n{non_cand_txt}\n"
    )
    return system_prompt, user_prompt


def merge_veto_results(
    all_signals: Dict[str, Dict[str, Any]],
    veto_output: Optional[Dict[str, Any]],
    packages: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    """把 AI 否决官裁决合入确定性双引擎信号，构造标准 `brain_output` 载荷。"""
    v_out = veto_output if isinstance(veto_output, dict) else {}
    macro = str(v_out.get("macro_assessment") or "4H双引擎与AI否决终审完成")[:120]
    raw_reviews = v_out.get("veto_reviews")
    if not isinstance(raw_reviews, dict):
        # 容错：模型把裁决放在 decisions 键里
        alt = v_out.get("decisions")
        raw_reviews = alt if isinstance(alt, dict) else {}

    pkg_by_id = {
        str(p.get("instId")): p
        for p in (packages or ())
        if isinstance(p, dict) and p.get("instId")
    }
    base_counts: Dict[str, int] = {}
    base_first: Dict[str, str] = {}
    for iid in all_signals:
        b = _canonical_base(iid)
        if b:
            base_counts[b] = base_counts.get(b, 0) + 1
            base_first.setdefault(b, iid)
    unique_base_map = {b: iid for b, iid in base_first.items() if base_counts.get(b, 0) == 1}

    reviews_by_id: Dict[str, Dict[str, Any]] = {}
    for k, rv in raw_reviews.items():
        if not isinstance(rv, dict):
            continue
        if k in all_signals:
            reviews_by_id[k] = rv
        else:
            mapped = unique_base_map.get(_canonical_base(k))
            if mapped and mapped not in reviews_by_id:
                reviews_by_id[mapped] = rv

    decisions: Dict[str, Any] = {}
    for inst_id, sig in (all_signals or {}).items():
        pkg = pkg_by_id.get(inst_id, {})
        vol_oi = f"OI: {pkg.get('oiUsd', '--')}, Taker: {pkg.get('takerNetUsd', '--')}"
        if not sig.get("triggered"):
            reason = str(sig.get("summary_reason") or "4H双引擎未触发")
            decisions[inst_id] = {
                "action": "WAIT",
                "confidence": 0.0,
                "leverage": 3,
                "margin_usdt": 0.0,
                "entry_price": 0.0,
                "take_profit_price": 0.0,
                "stop_loss_price": 0.0,
                "summary_reason": reason[:120],
                "market_structure": "4H双引擎未触发，锁定观望",
                "factor_evidence": str(sig.get("factor_evidence") or reason),
                "volume_and_oi": vol_oi,
                "veto_verdict": "NO_CANDIDATE",
            }
            continue

        rv = reviews_by_id.get(inst_id) or {}
        verdict = str(rv.get("verdict") or rv.get("action") or "VETO").strip().upper()
        if verdict not in {"APPROVE", "REDUCE", "VETO"}:
            verdict = "VETO"
        ai_note = str(rv.get("summary_reason") or rv.get("reason") or "").strip()[:60]
        setup_type = str(sig.get("setup_type") or "S4_DONCHIAN_BREAKOUT")
        trail_mult = float(sig.get("trail_atr_mult") or 3.0)
        atr_4h = float(sig.get("atr_4h") or 0.0)
        quant_reason = str(sig.get("summary_reason") or setup_type)

        if verdict == "VETO":
            reason_txt = f"[量化触发·AI否决] {ai_note or '风控否决官拦截'}"
            decisions[inst_id] = {
                "action": "WAIT",
                "confidence": 0.0,
                "leverage": 3,
                "margin_usdt": 0.0,
                "entry_price": 0.0,
                "take_profit_price": 0.0,
                "stop_loss_price": 0.0,
                "summary_reason": reason_txt[:120],
                "market_structure": f"4H双引擎({setup_type})被AI风控否决",
                "factor_evidence": str(sig.get("factor_evidence") or quant_reason),
                "volume_and_oi": vol_oi,
                "dual_engine_setup": setup_type,
                "veto_verdict": "VETO",
                "veto_risk_scale": 0.0,
            }
            continue

        risk_scale = 0.5 if verdict == "REDUCE" else 1.0
        tag = "[量化通过·AI减半仓]" if verdict == "REDUCE" else "[量化通过·AI放行]"
        joined = f"{tag} {quant_reason}" + (f" | {ai_note}" if ai_note else "")
        decisions[inst_id] = {
            "action": sig["action"],
            "confidence": float(sig.get("confidence") or 80.0),
            "leverage": 3,
            "margin_usdt": 0.0,
            "entry_price": float(sig["entry_price"]),
            "take_profit_price": float(sig["take_profit_price"]),
            "stop_loss_price": float(sig["stop_loss_price"]),
            "summary_reason": joined[:120],
            "market_structure": f"4H量化双引擎({setup_type}) + AI风控{verdict}",
            "factor_evidence": str(sig.get("factor_evidence") or quant_reason),
            "volume_and_oi": vol_oi,
            "dual_engine_setup": setup_type,
            "trail_atr_mult": trail_mult,
            "atr_4h": atr_4h,
            "veto_verdict": verdict,
            "veto_risk_scale": risk_scale,
            **{key: sig[key] for key in ("initial_tp_plan", "initial_tp", "entry_guard") if key in sig},
            "thesis_card": {
                "setup_type": setup_type,
                "thesis": quant_reason[:150],
                "invalidation_condition": f"触及 {trail_mult:g}×ATR4H 吊灯追踪止损线",
                "expected_horizon_hours": 48,
            },
        }

    return {
        "macro_assessment": macro,
        "position_management": [],
        "pending_orders_management": [],
        "decisions": decisions,
    }


def build_v3_no_candidate_output(
    *,
    packages: Sequence[Dict[str, Any]],
    allocated: Dict[str, Any],
    btc_ret_14d_pct: Optional[float],
    time_str: str,
) -> Dict[str, Any]:
    """Zero-token deterministic output when V3 multi-playbook scan finds no eligible candidate."""
    btc_txt = f"{btc_ret_14d_pct:+.1f}%" if btc_ret_14d_pct is not None else "N/A"
    shadow_cnt = int((allocated.get("metrics") or {}).get("shadow_candidate_count") or 0)
    macro = (
        f"V3量化多Playbook零合格候选(BTC 14D={btc_txt}, 影子={shadow_cnt})·零Token休眠 ({time_str})"
    )[:120]
    return {
        **allocated,
        "macro_assessment": macro,
        "zero_token_idle": True,
        "tokens_saved_estimate": max(900, len(list(packages or ())) * 160),
    }


def build_v3_veto_prompts(
    candidates: Sequence[Any],
    reevals: Sequence[Any],
    packages: Sequence[Dict[str, Any]],
    active_position_sides: Dict[str, str],
    btc_ret_14d_pct: Optional[float],
    time_str: str,
    *,
    custom_instruction: str = "",
) -> Tuple[str, str]:
    """Build compact (<2k token) Risk Veto Officer & Thesis Arbiter prompt for V3 bundles."""
    pkg_by_id = {
        str(p.get("instId")): p
        for p in (packages or ())
        if isinstance(p, dict) and p.get("instId")
    }
    first_cand = candidates[0] if candidates else None
    ex_inst = (
        first_cand.get("inst_id") if isinstance(first_cand, dict) else getattr(first_cand, "inst_id", None)
    ) or next(iter(pkg_by_id), "BTC-USDT-SWAP")

    system_prompt = (
        "你是 AstraQuant v1.0.1 的【量化组合风控否决官与假设仲裁官 (Veto & Thesis Arbiter)】。\n"
        "上游多 Playbook 确定性引擎已经计算出全部候选的入场价、失效止损价、目标价与扣成本后净期望(bps)。\n"
        "严格约束：你**无权修改任何价格、方向或杠杆**，也不得对未触发标的开仓！\n\n"
        "你只需执行两项审查：\n"
        "1. 对每个候选给出裁决 (verdict)：\n"
        "   - APPROVE: 放行（默认项，证据完备且无结构冲突）；\n"
        "   - REDUCE: 风险权重减半（存在不利资金费率、跨周期局部冲突或同向拥挤抬升）；\n"
        "   - VETO: 彻底否决（明确尾部黑天鹅、流动性异常或证据明显自相矛盾）。\n"
        "2. 对已有在途持仓的假设重评给出意见 (position_reviews)：HOLD | CLOSE_THESIS_INVALIDATED | REDUCE_PARTIAL。\n\n"
        "必须严格返回合法 JSON 对象（禁止 Markdown 围栏与多余正文）：\n"
        "{\n"
        '  "macro_assessment": "40字内宏观与市场结构摘要",\n'
        '  "regime_conflicts": [{"instId": "' + str(ex_inst) + '", "continuation_case": "...", "reversal_case": "...", "decisive_evidence": "...", "flip_trigger": "..."}],\n'
        '  "veto_reviews": {\n'
        f'    "{ex_inst}": {{"verdict": "APPROVE", "summary_reason": "40字内审查结论"}}\n'
        "  },\n"
        '  "position_reviews": {}\n'
        "}"
    )
    clean_custom = str(custom_instruction or "").strip()
    if clean_custom:
        system_prompt += (
            "\n\n【策略附加风控审查准则（仅用于细化 APPROVE/REDUCE/VETO 与持仓重评依据，"
            "绝不得突破上述不可改价、不可改方向与严格 JSON 输出铁律）】\n"
            + clean_custom[:1600]
        )

    btc_txt = f"{btc_ret_14d_pct:+.2f}%" if btc_ret_14d_pct is not None else "N/A"
    pos_desc = ", ".join(f"{iid}({side})" for iid, side in sorted(active_position_sides.items())) if active_position_sides else "空仓"

    cand_lines: List[str] = []
    for raw in candidates:
        c = raw if isinstance(raw, dict) else (raw.to_dict() if hasattr(raw, "to_dict") else {})
        iid = str(c.get("inst_id") or c.get("instId") or "")
        pkg = pkg_by_id.get(iid, {})
        cand_lines.append(
            f"- {iid} | playbook={c.get('playbook')}({c.get('timeframe')}) | dir={c.get('direction')} "
            f"| entry={c.get('entry_price')}, invalidation={c.get('invalidation_price')}, target={c.get('target_price')}\n"
            f"  netEdge={c.get('expected_net_edge_bps')}bps, netRR={c.get('net_rr_after_cost')}, horizon={c.get('hold_horizon_hours')}h, "
            f"conf={c.get('confidence')} | regime={pkg.get('market_regime', '--')} "
            f"| FR={pkg.get('fundingRate', '--')}, OI={pkg.get('oiUsd', '--')}, Taker={pkg.get('takerNetUsd', '--')}"
        )

    reeval_lines: List[str] = []
    for raw_r in (reevals or ()):
        r = raw_r if isinstance(raw_r, dict) else (raw_r.to_dict() if hasattr(raw_r, "to_dict") else {})
        reeval_lines.append(
            f"- {r.get('inst_id')}({r.get('pos_side')}): playbook={r.get('entry_playbook')}, "
            f"entryRegime={r.get('entry_regime')} -> curRegime={r.get('current_regime')}, "
            f"intact={r.get('thesis_intact')}, holdBps={r.get('hold_value_bps')}, exitBps={r.get('exit_value_bps')}, "
            f"rec={r.get('recommended_action')} ({r.get('reason')})"
        )

    user_prompt = (
        f"【审查时间】{time_str} BJT | BTC 14D={btc_txt} | 【在途持仓】{pos_desc}\n\n"
        f"【待审候选机会 ({len(cand_lines)} 个)】:\n" + ("\n".join(cand_lines) if cand_lines else "无新候选") + "\n\n"
        f"【在途持仓假设重评 ({len(reeval_lines)} 个)】:\n" + ("\n".join(reeval_lines) if reeval_lines else "无在途持仓") + "\n"
    )
    return system_prompt, user_prompt


def parse_v3_veto_response(
    raw_output: Optional[Dict[str, Any]],
    candidates: Sequence[Any],
    *,
    fail_closed: bool = True,
    open_positions: Sequence[Any] = (),
) -> Dict[str, Any]:
    """Extract sanitized Veto verdicts & position reviews, stripping any price edits."""
    v_out = raw_output if isinstance(raw_output, dict) else {}
    macro = str(v_out.get("macro_assessment") or "V3 组合风控否决审查完成")[:120]
    raw_reviews = v_out.get("veto_reviews")
    if not isinstance(raw_reviews, dict):
        alt = v_out.get("decisions")
        raw_reviews = alt if isinstance(alt, dict) else {}

    cand_ids: List[str] = []
    cand_id_to_inst: Dict[str, str] = {}
    for raw in candidates:
        c = raw if isinstance(raw, dict) else (raw.to_dict() if hasattr(raw, "to_dict") else {})
        iid = str(c.get("inst_id") or c.get("instId") or "")
        cid = str(c.get("candidate_id") or c.get("id") or "")
        if iid and iid not in cand_ids:
            cand_ids.append(iid)
        if cid and iid:
            cand_id_to_inst[cid] = iid

    base_counts: Dict[str, int] = {}
    base_first: Dict[str, str] = {}
    for iid in cand_ids:
        b = _canonical_base(iid)
        if b:
            base_counts[b] = base_counts.get(b, 0) + 1
            base_first.setdefault(b, iid)
    unique_base = {b: iid for b, iid in base_first.items() if base_counts.get(b, 0) == 1}

    veto_reviews: Dict[str, Dict[str, Any]] = {}
    for k, rv in raw_reviews.items():
        if not isinstance(rv, dict):
            continue
        k_str = str(k)
        target = (
            k_str if k_str in cand_ids
            else cand_id_to_inst.get(k_str) or unique_base.get(_canonical_base(k_str))
        )
        if not target or target in veto_reviews:
            continue
        verdict = str(rv.get("verdict") or rv.get("action") or ("VETO" if fail_closed else "APPROVE")).strip().upper()
        if verdict not in {"APPROVE", "REDUCE", "VETO"}:
            verdict = "VETO" if fail_closed else "APPROVE"
        veto_reviews[target] = {
            "verdict": verdict,
            "summary_reason": str(rv.get("summary_reason") or rv.get("reason") or "")[:100],
            "conflict_note": str(rv.get("conflict_note") or "")[:100],
        }

    for iid in cand_ids:
        if iid not in veto_reviews:
            veto_reviews[iid] = {
                "verdict": "VETO" if fail_closed else "APPROVE",
                "summary_reason": "AI 审查漏答，Fail-Closed 保守否决" if fail_closed else "自动放行",
            }

    open_ids: List[str] = []
    for raw_pos in (open_positions or ()):
        p = raw_pos if isinstance(raw_pos, dict) else (raw_pos.to_dict() if hasattr(raw_pos, "to_dict") else {})
        piid = str(p.get("inst_id") or p.get("instId") or getattr(raw_pos, "inst_id", "") or "")
        if piid and piid not in open_ids:
            open_ids.append(piid)
    pos_base_counts: Dict[str, int] = dict(base_counts)
    pos_base_first: Dict[str, str] = dict(base_first)
    for piid in open_ids:
        if piid in cand_ids:
            continue
        pb = _canonical_base(piid)
        if pb:
            pos_base_counts[pb] = pos_base_counts.get(pb, 0) + 1
            pos_base_first.setdefault(pb, piid)
    pos_unique_base = {b: iid for b, iid in pos_base_first.items() if pos_base_counts.get(b, 0) == 1}

    raw_pos_rev = v_out.get("position_reviews") if isinstance(v_out.get("position_reviews"), dict) else {}
    pos_reviews: Dict[str, Dict[str, Any]] = {}
    for k, rv in raw_pos_rev.items():
        if not isinstance(rv, dict):
            continue
        verdict = str(rv.get("verdict") or "HOLD").strip().upper()
        if verdict not in {"HOLD", "CLOSE_THESIS_INVALIDATED", "REDUCE_PARTIAL"}:
            verdict = "HOLD"
        entry = {
            "verdict": verdict,
            "reduce_pct": rv.get("reduce_pct"),
            "reason": str(rv.get("reason") or rv.get("summary_reason") or "")[:120],
        }
        k_str = str(k)
        pos_reviews[k_str] = entry
        k_base = _canonical_base(k_str)
        if k_base and k_base not in pos_reviews:
            pos_reviews[k_base] = entry
        canonical_iid = pos_unique_base.get(k_base) or unique_base.get(k_base)
        if canonical_iid and canonical_iid not in pos_reviews:
            pos_reviews[canonical_iid] = entry

    conflicts = v_out.get("regime_conflicts")
    if not isinstance(conflicts, list):
        conflicts = []
    norm_conflicts: List[Dict[str, Any]] = []
    for c in conflicts[:12]:
        if isinstance(c, dict):
            norm_conflicts.append(c)
        elif isinstance(c, str) and c.strip():
            norm_conflicts.append({"note": c.strip()[:160]})

    return {
        "macro_assessment": macro,
        "veto_reviews": veto_reviews,
        "position_reviews": pos_reviews,
        "regime_conflicts": norm_conflicts,
    }
