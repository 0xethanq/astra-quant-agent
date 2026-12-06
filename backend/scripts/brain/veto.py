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

from typing import Any, Dict, List, Optional, Sequence, Tuple

__all__ = [
    "build_no_candidate_output",
    "build_veto_prompts",
    "merge_veto_results",
]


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
