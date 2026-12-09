"""委员会辩论引擎：单席位调用、互评、提示词渲染与整场辩论编排。

配置读写、席位解析与单席位调用器由调用方注入，本模块不直接导入 council_manager。
"""
from __future__ import annotations

import concurrent.futures
import json
import os
import re
import time
from typing import Any, Callable, Dict, Optional, Tuple

from astra_backend.council.role_normalizer import (
    process_brain_output as _normalize_cio_adopted_roles,
)
from astra_backend.council.policy import (
    DEFAULT_CONSENSUS_MODE,
    CIO_MIN_ARBITRATION_TIME,
    DEFAULT_PRESET_TEMPLATES,
    MAX_COUNCIL_TIMEOUT,
    MIN_SAFE_REASONING_TIME,
    VALID_CONSENSUS_MODES,
)


def _load_council_risk_bounds() -> Dict[str, float]:
    """实时读取后台风控口径，确保顾问提案、交叉质询与 CIO 终审使用同一 ATR/RR/杠杆基线。"""
    max_lev, min_lev, min_rr, max_rr, sl_atr, max_tp_atr = 5.0, 2.0, 2.0, 3.5, 2.0, 4.2
    try:
        from risk_constants import (
            MAX_LEVERAGE as _rc_max_lev,
            MIN_LEVERAGE as _rc_min_lev,
            MIN_RISK_REWARD_RATIO as _rc_min_rr,
            MAX_RISK_REWARD_RATIO as _rc_max_rr,
            STOP_LOSS_ATR_MULT as _rc_sl_atr,
            MAX_TAKE_PROFIT_ATR as _rc_max_tp_atr,
        )
        max_lev, min_lev, min_rr, max_rr, sl_atr, max_tp_atr = (
            _rc_max_lev, _rc_min_lev, _rc_min_rr, _rc_max_rr, _rc_sl_atr, _rc_max_tp_atr
        )
    except Exception:
        try:
            from scripts.risk_constants import (
                MAX_LEVERAGE as _rc_max_lev,
                MIN_LEVERAGE as _rc_min_lev,
                MIN_RISK_REWARD_RATIO as _rc_min_rr,
                MAX_RISK_REWARD_RATIO as _rc_max_rr,
                STOP_LOSS_ATR_MULT as _rc_sl_atr,
                MAX_TAKE_PROFIT_ATR as _rc_max_tp_atr,
            )
            max_lev, min_lev, min_rr, max_rr, sl_atr, max_tp_atr = (
                _rc_max_lev, _rc_min_lev, _rc_min_rr, _rc_max_rr, _rc_sl_atr, _rc_max_tp_atr
            )
        except Exception:
            pass
    eff_max_lev = float(os.getenv("ASTRA_MAX_LEVERAGE", "") or max_lev or 5.0)
    eff_min_lev = min(eff_max_lev, float(os.getenv("ASTRA_MIN_LEVERAGE", "") or min_lev or 2.0))
    eff_min_rr = float(os.getenv("ASTRA_MIN_RISK_REWARD", "") or min_rr or 2.0)
    eff_max_rr = max(eff_min_rr, float(os.getenv("ASTRA_MAX_RISK_REWARD", "") or max_rr or 3.5))
    eff_sl_atr = float(os.getenv("ASTRA_STOP_LOSS_ATR_MULT", "") or sl_atr or 2.0)
    eff_max_tp_atr = float(os.getenv("ASTRA_MAX_TAKE_PROFIT_ATR", "") or max_tp_atr or 4.2)
    return {
        "max_leverage": eff_max_lev,
        "min_leverage": eff_min_lev,
        "min_rr": eff_min_rr,
        "max_rr": eff_max_rr,
        "sl_atr_mult": eff_sl_atr,
        "max_tp_atr": eff_max_tp_atr,
    }


def _render_seat_prompt(prompt: str, runtime_context: Optional[Dict[str, Any]]) -> str:
    """席位提示词变量渲染。"""
    if not prompt:
        return ""
    try:
        from prompt_library import render_variables
    except Exception:
        try:
            from scripts.prompt_library import render_variables
        except Exception:
            return prompt
    if runtime_context is None:
        return prompt
    return render_variables(prompt, runtime_context)


def _call_single_trader(resolve_seat: Callable[..., Any], 
    role_id: str,
    role_spec: Dict[str, Any],
    market_prompt: str,
    master_constitutional_rules: str,
    timeout: float = 20.0,
    runtime_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Invokes a senior trader role to pitch their complete trade proposal and account review."""
    from astra_backend.llm_manager import execute_llm_request, get_active_llm_runtime, load_llm_config

    # 未登记模型不再静默回落（resolved 里带 registered/fallback 事实）
    resolved = resolve_seat(role_spec)
    override_model = resolved["model"] or None
    override_url = resolved["base_url"]
    override_key = resolved["api_key"]
    override_format = resolved["api_format"]
    override_effort = resolved["effort"]
    temperature = float(role_spec.get("temperature", 0.2))

    prompt_content = _render_seat_prompt(str(role_spec.get("prompt") or ""), runtime_context)
    role_name = role_spec.get("name", role_id)
    proposal_id = f"{role_id}_prop"

    _bounds = _load_council_risk_bounds()
    _sl_atr = _bounds["sl_atr_mult"]
    try:
        from astra_backend.editions import get_edition
        _btc_sym = get_edition().btc_symbol
    except Exception:
        _btc_sym = "BTC-USDT-SWAP"

    trader_system_prompt = (
        f"【最高交易宪法与策略纪律】\n"
        f"{master_constitutional_rules}\n\n"
        f"====================================================\n"
        f"【你的交易员身份与操盘职责（第一轮参谋提案阶段）】\n"
        f"{prompt_content}\n"
        f"说明：本轮你是投委会参谋席位（提案标识: {proposal_id}），请输出专业分析正文并在文末附标准化报价单表格（此阶段以本提示词表格格式为准，不由你输出最终 CIO JSON），"
        f"重点覆盖【账户可用余额】、【在途持仓动态处理】、【在途未成交挂单撤留】与【新标的点位规划】！"
    )

    trader_user_prompt = (
        f"【当前全景市场数据、账户资金与在途持仓挂单】\n"
        f"{market_prompt}\n\n"
        f"====================================================\n"
        f"【作战提案审查通用要求（所有席位统一标准）】\n"
        f"1. 账户持仓与挂单审查：\n"
        f"   - 对在途持仓逐一给出管理建议：HOLD（波段完好继续持有）、CLOSE_MARKET（结构破位斩仓）或 UPDATE_SL（浮盈锁定移动止损）；\n"
        f"   - 对在途未成交限价挂单逐一给出建议：CANCEL（偏离盘口或动能失效立即撤单）或 KEEP（继续保留）；\n"
        f"2. 标的池全标的新开/加仓作战提案（以行情矩阵清单为准，逐标的）：\n"
        f"   - 针对各标的输出明确方案：倾向（BUY_LONG / SELL_SHORT / WAIT）、结构入场参考价、基准 {_sl_atr:g}x 1H ATR 结构止损（结合【本周期风险预算】与各标的 sl_atr_mult）、满足【本周期风险预算】盈亏比底线的结构可达止盈、拟投入保证金与置信度；\n"
        f"3. 质询与风控：简要指出其他交易员方案可能带来的资金过载或流动性风险（60字内/标的）。\n\n"
        f"【提案输出格式（强制）】正文分析之后，必须以标准报价单块收尾（每标的一行，无明确结论的标的也必须列 WAIT 行），供 CIO 与执行层逐项横向对比：\n"
        f"标的 | 倾向 | 限价 | 止损 | 止盈 | 拟用保证金(USDT) | 置信度(0-100) | 一句话依据\n"
        f"示例：{_btc_sym} | WAIT | - | - | - | - | 55 | 箱体中段乱跳，无概率优势\n\n"
        f"====================================================\n"
        f"【本席位提交指令】请以你「{role_name}」（提案标识: {proposal_id}）的专业视角，向首席投资官 (CIO) 提交本轮实操审查与作战方案！"
    )

    messages = [
        {"role": "system", "content": trader_system_prompt},
        {"role": "user", "content": trader_user_prompt},
    ]

    try:
        content, reasoning, usage, latency = execute_llm_request(
            messages=messages,
            model=override_model,
            base_url=override_url,
            api_key=override_key,
            api_format=override_format,
            reasoning_effort=override_effort,
            temperature=temperature,
            timeout=timeout,
            allow_fallback=False,  # 委员会成员优先以其登记模型作答
        )
        return {
            "proposal_id": proposal_id,
            "role_id": role_id,
            "role_name": role_name,
            "model_used": override_model or get_active_llm_runtime().get("model", "default"),
            "model_requested": resolved["requested"],
            "model_registered": resolved["registered"],
            "model_fallback": resolved["fallback"],
            "model_note": resolved["reason"],
            "status": "ok",
            "content": content.strip(),
            "reasoning": reasoning.strip() if reasoning else "",
            "latency_ms": latency,
            "weight": role_spec.get("weight", 1.0),
        }
    except Exception as e:
        # 遇网关并发 504/502 超时，退避 1.5s 后自适应降低强度并重试一次，保住席位
        err_str = str(e)
        if ("504" in err_str or "502" in err_str or "timeout" in err_str.lower()) and timeout > 35.0:
            try:
                time.sleep(1.5)
                retry_effort = "medium" if override_effort == "high" else override_effort
                c_retry, r_retry, _, lat_retry = execute_llm_request(
                    messages=messages,
                    model=override_model,
                    base_url=override_url,
                    api_key=override_key,
                    api_format=override_format,
                    reasoning_effort=retry_effort,
                    temperature=temperature,
                    timeout=max(20.0, timeout - 20.0),
                    allow_fallback=False,
                )
                return {
                    "proposal_id": proposal_id,
                    "role_id": role_id,
                    "role_name": role_name,
                    "model_used": override_model or get_active_llm_runtime().get("model", "default"),
                    "model_requested": resolved["requested"],
                    "model_registered": resolved["registered"],
                    "model_fallback": resolved["fallback"],
                    "model_note": resolved["reason"],
                    "status": "ok",
                    "content": c_retry.strip(),
                    "reasoning": r_retry.strip() if r_retry else "",
                    "latency_ms": lat_retry,
                    "weight": role_spec.get("weight", 1.0),
                }
            except Exception as retry_exc:
                e = retry_exc

        return {
            "proposal_id": proposal_id,
            "role_id": role_id,
            "role_name": role_name,
            "model_used": override_model or "unknown",
            "model_requested": resolved["requested"],
            "model_registered": resolved["registered"],
            "model_fallback": resolved["fallback"],
            "model_note": resolved["reason"],
            "status": "error",
            "content": f"交易员方案提交异常/超时降级: {e}",
            "reasoning": "",
            "latency_ms": 0,
            "weight": 0.0,
        }


def _call_single_trader_critique(resolve_seat: Callable[..., Any], 
    role_id: str,
    role_spec: Dict[str, Any],
    my_proposal: str,
    peer_proposals: str,
    master_constitutional_rules: str,
    timeout: float = 15.0,
    runtime_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Invokes a senior trader role to cross-examine peer proposals for hidden risks, timing, or sizing flaws."""
    from astra_backend.llm_manager import execute_llm_request, get_active_llm_runtime, load_llm_config

    # 未登记模型不再静默回落（resolved 里带 registered/fallback 事实）
    resolved = resolve_seat(role_spec)
    override_model = resolved["model"] or None
    override_url = resolved["base_url"]
    override_key = resolved["api_key"]
    override_format = resolved["api_format"]
    override_effort = resolved["effort"]
    temperature = float(role_spec.get("temperature", 0.2))

    prompt_content = _render_seat_prompt(str(role_spec.get("prompt") or ""), runtime_context)
    role_name = role_spec.get("name", role_id)

    critique_system_prompt = (
        f"【最高交易宪法与策略纪律】\n"
        f"{master_constitutional_rules}\n\n"
        f"====================================================\n"
        f"【你的交易员身份与操盘职责】\n"
        f"{prompt_content}\n"
        f"注意：你现在进入第二轮「同行方案交叉漏洞质询（Cross-Examination）」。你的职责是站在你的专业立场，严肃审查同行交易员的方案，指出其盲区、追高风险或防插针止损不足！"
    )

    _crit_sl_atr = _load_council_risk_bounds()["sl_atr_mult"]
    critique_user_prompt = (
        f"【你第一轮提交的作战提案】\n"
        f"{my_proposal}\n\n"
        f"====================================================\n"
        f"【同行交易员提交的第一轮作战提案卷宗】\n"
        f"{peer_proposals}\n\n"
        f"====================================================\n"
        f"请以你「{role_name}」的专业视角，对同行的方案展开针对性质询（Cross-Examination）：\n"
        f"1. 逐一质询同行方案在点位入场（是否追高）、{_crit_sl_atr:g}x ATR 止损距离、拟用保证金或假突破风险上的漏洞；\n"
        f"2. 明确论证为何你的方案在当前资金与市场环境下更安全或盈亏比更优；\n"
        f"3. 保持专业精炼，直击漏洞要害。"
    )

    messages = [
        {"role": "system", "content": critique_system_prompt},
        {"role": "user", "content": critique_user_prompt},
    ]

    try:
        content, reasoning, usage, latency = execute_llm_request(
            messages=messages,
            model=override_model,
            base_url=override_url,
            api_key=override_key,
            api_format=override_format,
            reasoning_effort=override_effort,
            temperature=temperature,
            timeout=timeout,
            allow_fallback=False,  # 委员会成员必须以其登记模型作答，保住模型身份；只享重试
        )
        return {
            "role_id": role_id,
            "role_name": role_name,
            "model_used": override_model or get_active_llm_runtime().get("model", "default"),
            "model_requested": resolved["requested"],
            "model_registered": resolved["registered"],
            "model_fallback": resolved["fallback"],
            "model_note": resolved["reason"],
            "status": "ok",
            "content": content.strip(),
            "reasoning": reasoning.strip() if reasoning else "",
            "latency_ms": latency,
        }
    except Exception as e:
        return {
            "role_id": role_id,
            "role_name": role_name,
            "model_used": override_model or "unknown",
            "status": "error",
            "content": f"质询提交异常/超时降级: {e}",
            "reasoning": "",
            "latency_ms": 0,
        }


def _parse_cio_json_object(raw_content: str) -> Dict[str, Any]:
    """Parse CIO JSON response, tolerating markdown fences and trailing commas."""
    clean = str(raw_content or "").strip()
    if clean.startswith("```json"):
        clean = clean[7:]
    if clean.startswith("```"):
        clean = clean[3:]
    if clean.endswith("```"):
        clean = clean[:-3]
    clean = clean.strip()

    try:
        parsed = json.loads(clean)
    except json.JSONDecodeError:
        first_brace = clean.find("{")
        last_brace = clean.rfind("}")
        if first_brace != -1 and last_brace > first_brace:
            sliced = clean[first_brace : last_brace + 1]
            repaired = re.sub(r",(\s*[}\]])", r"\1", sliced)
            parsed = json.loads(repaired)
        else:
            first_brack = clean.find("[")
            last_brack = clean.rfind("]")
            if first_brack != -1 and last_brack > first_brack:
                parsed = json.loads(clean[first_brack : last_brack + 1])
            else:
                raise
    if not isinstance(parsed, dict):
        raise ValueError("CIO output root must be a JSON object")
    return parsed


def _execute_v3_veto_council_debate(
    *,
    roles: Dict[str, Any],
    config: Dict[str, Any],
    consensus_mode: str,
    resolve_seat: Callable[..., Any],
    call_trader: Callable[..., Any],
    market_prompt: str,
    original_system_prompt: str,
    runtime_context: Optional[Dict[str, Any]],
    t_start: float,
    deadline: float,
    execute_llm_request: Any,
    get_active_llm_runtime: Any,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Quant-first V3 Council deliberation: seats audit & veto pre-built candidates without rewriting prices."""
    from concurrent.futures import ThreadPoolExecutor

    budget_usd = float(config.get("max_cycle_budget_usd") or 0.0)
    budget_tokens = int(config.get("max_cycle_tokens") or 0)
    enabled_advisors = [
        (rid, spec)
        for rid, spec in (roles or {}).items()
        if isinstance(spec, dict) and spec.get("enabled", True) and not spec.get("is_arbitrator")
    ]
    cio_pair = next(
        (
            (rid, spec)
            for rid, spec in (roles or {}).items()
            if isinstance(spec, dict) and spec.get("is_arbitrator") and spec.get("enabled", True)
        ),
        None,
    )
    cio_id, cio_spec = cio_pair if cio_pair is not None else ("cio", {"name": "Chief Risk Veto Officer", "is_arbitrator": True, "enabled": True})

    prompt_tokens_est = max(400, (len(market_prompt or "") + len(original_system_prompt or "")) // 3)
    calls_est = 1 + len(enabled_advisors)
    est_tokens_total = calls_est * (prompt_tokens_est + 900)
    est_cost_usd = (calls_est * prompt_tokens_est / 1_000_000.0) * 3.0 + (calls_est * 900 / 1_000_000.0) * 15.0
    degraded = bool(
        enabled_advisors
        and ((budget_usd > 0 and est_cost_usd > budget_usd) or (budget_tokens > 0 and est_tokens_total > budget_tokens))
    )
    budget_guard = {
        "degraded": degraded,
        "max_cycle_budget_usd": budget_usd,
        "max_cycle_tokens": budget_tokens,
        "estimated_council_cost_usd": round(est_cost_usd, 6),
        "estimated_council_tokens": est_tokens_total,
    }

    veto_advisor_rules = (
        "【V3 量化候选风险否决官模式 (Risk Veto Officer)】\n"
        "所有交易点位（entry_price / invalidation_price / target_price）已由多周期量化规则池冻结。\n"
        "你禁止新增交易、禁止修改价格参数。仅针对给定候选提交简明风险审查结论：\n"
        "判断是否存在重大新闻事件逆风、板块高相关性叠加、假突破风险，或持仓核心逻辑已失效。\n"
        "结论档位：APPROVE（放行）/ REDUCE（建议风险权重减半）/ VETO（建议否决）。"
    )

    advisors_out: Dict[str, Any] = {}
    if enabled_advisors and not degraded:
        rem_adv = max(8.0, min(60.0, (deadline - time.time()) * 0.45))

        def _run_adv(pair: Tuple[str, Dict[str, Any]]) -> Tuple[str, Dict[str, Any]]:
            rid, spec = pair
            try:
                res = call_trader(
                    resolve_seat, rid, spec, market_prompt, veto_advisor_rules, rem_adv, runtime_context
                )
                return rid, (res if isinstance(res, dict) else {"role_id": rid, "status": "ok", "content": str(res)})
            except Exception as exc:
                return rid, {"role_id": rid, "status": "error", "content": str(exc)}

        with ThreadPoolExecutor(max_workers=min(4, len(enabled_advisors))) as pool:
            for rid, res in pool.map(_run_adv, enabled_advisors):
                advisors_out[rid] = res

    advisor_notes = "\n".join(
        f"- [{rid} | {res.get('status', 'ok')}]: {str(res.get('content') or '')[:500]}"
        for rid, res in advisors_out.items()
    ) or "(Solo CIO 否决审查：无前置顾问席位意见)"

    cio_resolved = resolve_seat(cio_spec) if isinstance(cio_spec, dict) else {}
    cio_model = (cio_resolved or {}).get("model") or None
    cio_sys = (
        f"{original_system_prompt}\n\n"
        "【V3 首席风险否决官 (Chief Risk Veto Officer) 终审判决格式】\n"
        "1. 严禁虚构新开仓点位或改动量化候选价格；\n"
        "2. 仅输出严格单个 JSON 对象，包含字段：\n"
        '   {"macro_assessment": "<120字内宏观综述>", '
        '"veto_reviews": {"<cand_id或instId>": {"verdict": "APPROVE|REDUCE|VETO", "reason": "<80字内>"}}, '
        '"position_reviews": {"<instId>": {"verdict": "HOLD|CLOSE_THESIS_INVALIDATED", "reason": "<80字内>"}}, '
        '"regime_conflicts": ["<简短冲突提示>"]}'
    )
    cio_user = (
        f"{market_prompt}\n\n"
        f"====================================================\n"
        f"【顾问席位风险审阅摘要】\n{advisor_notes}"
    )
    rem_cio = max(10.0, deadline - time.time())
    content, reasoning, usage, latency = execute_llm_request(
        messages=[{"role": "system", "content": cio_sys}, {"role": "user", "content": cio_user}],
        model=cio_model,
        base_url=(cio_resolved or {}).get("base_url"),
        api_key=(cio_resolved or {}).get("api_key"),
        api_format=(cio_resolved or {}).get("api_format"),
        reasoning_effort=(cio_resolved or {}).get("effort") or (cio_resolved or {}).get("reasoning_effort") or "low",
        response_format={"type": "json_object"},
        timeout=rem_cio,
        allow_fallback=True,
    )
    parsed = _parse_cio_json_object(content)
    parsed.setdefault("veto_reviews", {})
    parsed.setdefault("position_reviews", {})
    parsed.setdefault("regime_conflicts", [])
    transcript = {
        "consensus_mode": consensus_mode,
        "v3_veto_mode": True,
        "advisors": advisors_out,
        "critiques": {},
        "cio": {
            "role_id": cio_id,
            "model_used": cio_model or (get_active_llm_runtime() or {}).get("model", "default"),
            "latency_ms": latency,
            "reasoning": (reasoning or "").strip()[:500] if reasoning else "",
            "usage": usage or {},
        },
        "budget_guard": budget_guard,
        "total_duration_ms": int((time.time() - t_start) * 1000),
    }
    return parsed, transcript


def execute_council_debate(load_config: Callable[[], Dict[str, Any]], resolve_seat: Callable[..., Any], call_trader: Callable[..., Any], call_critique: Callable[..., Any], 
    market_prompt: str,
    original_system_prompt: str,
    timeout: float = 240.0,
    runtime_context: Optional[Dict[str, Any]] = None,
    *,
    portfolio_v2: bool = False,
    v3_veto_mode: bool = False,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Execute Hedge Fund Investment Committee Deliberation:

    Converged Real Modes:
    - "standard": 1-round trader proposals -> compiled docket -> CIO final verdict.
    - "cross_examination": Round 1 proposals -> Round 2 peer cross-examination -> CIO verdict.

    Strict Timeout Control:
    - Anchored on deadline = t_start + timeout.
    - Dynamically evaluates rem = deadline - time.time() before every stage.
    - Safely downgrades or raises TimeoutError if remaining budget < MIN_SAFE_REASONING_TIME (5.0s).

    Structured Contract & Adoption Traceability:
    - Proposals are tagged with proposal_id (e.g. trader_trend_prop).
    - CIO decisions must include adopted_role (e.g. 'trader_trend' or 'REJECT_ALL'/None).
    """
    from astra_backend.llm_manager import execute_llm_request, get_active_llm_runtime, load_llm_config

    # 杠杆及盈亏比契约与后台风控页联动（避免委员会路径被静态数字钉死）
    _bounds = _load_council_risk_bounds()
    _ASTRA_MAX_LEVERAGE = _bounds["max_leverage"]
    _ASTRA_MIN_LEVERAGE = _bounds["min_leverage"]
    _ASTRA_MIN_RR = _bounds["min_rr"]
    _ASTRA_MAX_RR = _bounds["max_rr"]
    _ASTRA_SL_ATR = _bounds["sl_atr_mult"]
    _ASTRA_MAX_TP_ATR = _bounds["max_tp_atr"]

    config = load_config()
    roles = config.get("roles", {})
    consensus_mode = str(config.get("consensus_mode", DEFAULT_CONSENSUS_MODE)).strip().lower()
    if consensus_mode not in VALID_CONSENSUS_MODES:
        consensus_mode = DEFAULT_CONSENSUS_MODE

    t_start = time.time()
    effective_timeout = max(1.0, float(timeout))
    # 这里只夹**上限**（防手改配置撞调度器 600s 击杀）；
    # 下限不夹——显式传入极小超时是"立即中止"的既有契约（测试与降级路径依赖它）。
    effective_timeout = min(float(MAX_COUNCIL_TIMEOUT), max(0.0, float(effective_timeout)))
    deadline = t_start + effective_timeout

    rem = deadline - time.time()
    if rem < MIN_SAFE_REASONING_TIME:
        raise TimeoutError(
            f"Council deliberation timeout: remaining time {rem:.2f}s is below safety threshold {MIN_SAFE_REASONING_TIME}s"
        )

    if v3_veto_mode:
        return _execute_v3_veto_council_debate(
            roles=roles,
            config=config,
            consensus_mode=consensus_mode,
            resolve_seat=resolve_seat,
            call_trader=call_trader,
            market_prompt=market_prompt,
            original_system_prompt=original_system_prompt,
            runtime_context=runtime_context,
            t_start=t_start,
            deadline=deadline,
            execute_llm_request=execute_llm_request,
            get_active_llm_runtime=get_active_llm_runtime,
        )

    # Identify CIO (Arbitrator) and Active Traders
    cio_key = next(
        (k for k, r in roles.items() if r.get("is_arbitrator") or k in {"cio", "arbitrator"}),
        "cio",
    )
    cio_spec = roles.get(cio_key, DEFAULT_PRESET_TEMPLATES["cio"])
    trader_keys = [
        k for k in roles.keys()
        if k != cio_key and roles[k].get("enabled", True) is not False
    ]

    trader_proposals: Dict[str, Dict[str, Any]] = {}
    trader_critiques: Dict[str, Dict[str, Any]] = {}
    trader_debates: Dict[str, Dict[str, Any]] = {}

    # Optional cycle LLM cost/token budget guardrail: if exceeded, safely degrade to Solo CIO
    budget_guard: Dict[str, Any] = {
        "degraded": False,
        "reason": "",
        "max_cycle_budget_usd": 0.0,
        "max_cycle_tokens": 0,
        "estimated_council_cost_usd": 0.0,
        "estimated_council_tokens": 0,
    }
    try:
        max_usd_cfg = float(config.get("max_cycle_budget_usd") or os.getenv("ASTRA_COUNCIL_MAX_CYCLE_BUDGET_USD") or 0.0)
    except (TypeError, ValueError):
        max_usd_cfg = 0.0
    try:
        max_tok_cfg = int(config.get("max_cycle_tokens") or os.getenv("ASTRA_COUNCIL_MAX_CYCLE_TOKENS") or 0)
    except (TypeError, ValueError):
        max_tok_cfg = 0
    budget_guard["max_cycle_budget_usd"] = max(0.0, max_usd_cfg)
    budget_guard["max_cycle_tokens"] = max(0, max_tok_cfg)

    if trader_keys and (budget_guard["max_cycle_budget_usd"] > 0.0 or budget_guard["max_cycle_tokens"] > 0):
        from astra_backend.llm.capabilities import estimate_total_spend_usd

        rounds_mult = 2 if consensus_mode in {"cross_examination", "debate"} else 1
        est_prompt_tok = max(1, (len(str(market_prompt or "")) + len(str(original_system_prompt or ""))) // 4)
        est_out_per_call = 1200
        est_total_tokens = 0
        est_total_cost = 0.0
        default_model = str((get_active_llm_runtime() or {}).get("model") or "default")
        for seat_key in [*trader_keys, cio_key]:
            spec = roles.get(seat_key) or {}
            seat_model = str(spec.get("model") or default_model)
            seat_calls = 1 if seat_key == cio_key else rounds_mult
            seat_in = est_prompt_tok * seat_calls
            seat_out = est_out_per_call * seat_calls
            est_total_tokens += seat_in + seat_out
            est_total_cost += float(estimate_total_spend_usd(seat_model, seat_in, seat_out, 0))
        budget_guard["estimated_council_tokens"] = est_total_tokens
        budget_guard["estimated_council_cost_usd"] = round(est_total_cost, 6)
        if budget_guard["max_cycle_budget_usd"] > 0.0 and est_total_cost > budget_guard["max_cycle_budget_usd"]:
            budget_guard["degraded"] = True
            budget_guard["reason"] = (
                f"Council cycle estimated cost ${est_total_cost:.4f} exceeds budget "
                f"${budget_guard['max_cycle_budget_usd']:.4f}; degraded to Solo CIO"
            )
            trader_keys = []
        elif budget_guard["max_cycle_tokens"] > 0 and est_total_tokens > budget_guard["max_cycle_tokens"]:
            budget_guard["degraded"] = True
            budget_guard["reason"] = (
                f"Council cycle estimated tokens {est_total_tokens} exceeds budget "
                f"{budget_guard['max_cycle_tokens']}; degraded to Solo CIO"
            )
            trader_keys = []

    if not trader_keys:
        # Fallback: Solo CIO decision if no active traders enabled
        pass
    elif consensus_mode == "cross_examination":
        # === MODE: Cross-Examination (Double-Round Real Debate) ===
        rem = deadline - time.time()
        if rem < MIN_SAFE_REASONING_TIME * 2.0:
            raise TimeoutError(
                f"Council timeout: remaining time {rem:.2f}s insufficient for cross-examination mode (requires >= {MIN_SAFE_REASONING_TIME * 2.0}s)"
            )

        # Stage 1: Round 1 Independent Proposals
        # 首轮提案预算（保留 90s 下限，防止思考型模型在中低总预算下被比例切分压至超时）
        # 跨审模式同样为 CIO 预留（两轮之后仍要有裁决时间）
        cio_reserve = min(CIO_MIN_ARBITRATION_TIME, max(MIN_SAFE_REASONING_TIME * 2.0, rem * 0.35))
        round1_budget = max(2.0, min(max(rem * 0.55, 90.0), rem - cio_reserve))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(trader_keys))) as pool:
            futures = {}
            for idx, key in enumerate(trader_keys):
                if idx > 0:
                    time.sleep(0.8)  # 错峰 0.8s 提交，防毫秒级并发打穿代理连接池
                fut = pool.submit(
                    call_trader,
                    key,
                    roles[key],
                    market_prompt,
                    original_system_prompt,
                    round1_budget,
                    runtime_context,
                )
                futures[fut] = key
            for fut in concurrent.futures.as_completed(futures):
                key = futures[fut]
                try:
                    trader_proposals[key] = fut.result()
                except Exception as exc:
                    trader_proposals[key] = {
                        "proposal_id": f"{key}_prop",
                        "role_id": key,
                        "role_name": roles[key].get("name", key),
                        "status": "error",
                        "content": f"Proposal exception: {exc}",
                        "weight": 0.0,
                    }

        # Stage 2: Round 2 Cross-Examination Critiques
        rem = deadline - time.time()
        if rem < MIN_SAFE_REASONING_TIME + 2.0:
            # Insufficient budget for second round -> safe degradation: skip critiques to preserve CIO verdict
            for k in trader_keys:
                trader_critiques[k] = {
                    "role_id": k,
                    "role_name": roles[k].get("name", k),
                    "status": "skipped",
                    "content": f"时间预算紧缺 (剩余 {rem:.2f}s < 7.0s)，安全降级跳过交叉质询以确保 CIO 终审",
                    "latency_ms": 0,
                }
        else:
            round2_budget = max(2.0, min(rem * 0.40, rem - min(CIO_MIN_ARBITRATION_TIME, max(MIN_SAFE_REASONING_TIME, rem * 0.5))))
            with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(trader_keys))) as pool:
                critique_futures = {}
                for k in trader_keys:
                    my_prop = trader_proposals.get(k, {}).get("content", "（该交易员第一轮未提交有效提案）")
                    peers_text_list = []
                    for pk in trader_keys:
                        if pk != k:
                            p_res = trader_proposals.get(pk, {})
                            p_id = p_res.get("proposal_id", f"{pk}_prop")
                            p_name = p_res.get("role_name", pk)
                            peers_text_list.append(
                                f"=== 【{p_name}】(提案标识: {p_id}) ===\n"
                                f"{p_res.get('content', '（未提交）')}"
                            )
                    peers_text = "\n\n".join(peers_text_list) if peers_text_list else "（无其他同行提案）"
                    critique_futures[pool.submit(
                        call_critique,
                        k,
                        roles[k],
                        my_prop,
                        peers_text,
                        original_system_prompt,
                        round2_budget,
                        runtime_context,
                    )] = k
                for fut in concurrent.futures.as_completed(critique_futures):
                    k = critique_futures[fut]
                    try:
                        trader_critiques[k] = fut.result()
                    except Exception as exc:
                        trader_critiques[k] = {
                            "role_id": k,
                            "role_name": roles[k].get("name", k),
                            "status": "error",
                            "content": f"质询异常: {exc}",
                            "latency_ms": 0,
                        }
    elif consensus_mode == "debate":
        # === MODE: Adversarial Debate (Round 1 Proposals -> Dispute Detection -> Round 2 Debate) ===
        rem = deadline - time.time()
        if rem < MIN_SAFE_REASONING_TIME * 2.0:
            raise TimeoutError(
                f"Council timeout: remaining time {rem:.2f}s insufficient for debate mode (requires >= {MIN_SAFE_REASONING_TIME * 2.0}s)"
            )

        # Stage 1: Round 1 Independent Proposals
        cio_reserve = min(CIO_MIN_ARBITRATION_TIME, max(MIN_SAFE_REASONING_TIME * 2.0, rem * 0.35))
        round1_budget = max(2.0, min(max(rem * 0.55, 90.0), rem - cio_reserve))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(trader_keys))) as pool:
            futures = {}
            for idx, key in enumerate(trader_keys):
                if idx > 0:
                    time.sleep(0.8)
                fut = pool.submit(
                    call_trader,
                    key,
                    roles[key],
                    market_prompt,
                    original_system_prompt,
                    round1_budget,
                    runtime_context,
                )
                futures[fut] = key
            for fut in concurrent.futures.as_completed(futures):
                key = futures[fut]
                try:
                    trader_proposals[key] = fut.result()
                except Exception as exc:
                    trader_proposals[key] = {
                        "proposal_id": f"{key}_prop",
                        "role_id": key,
                        "role_name": roles[key].get("name", key),
                        "status": "error",
                        "content": f"Proposal exception: {exc}",
                        "weight": 0.0,
                    }

        # Stage 1.5: Detect Disputed Symbols via Consensus Engine
        from astra_backend.council.consensus import (
            calculate_council_consensus,
            extract_disputed_symbols,
        )
        early_consensus = calculate_council_consensus(trader_proposals, roles)
        disputed_symbols = extract_disputed_symbols(early_consensus)

        # Stage 2: Targeted Adversarial Debate on Disputed Symbols
        rem = deadline - time.time()
        if rem < MIN_SAFE_REASONING_TIME + 2.0:
            for k in trader_keys:
                trader_debates[k] = {
                    "role_id": k,
                    "role_name": roles[k].get("name", k),
                    "status": "skipped",
                    "content": f"时间预算紧缺 (剩余 {rem:.2f}s < 7.0s)，安全降级跳过对抗辩论以确保 CIO 终审",
                    "latency_ms": 0,
                }
        elif not disputed_symbols:
            for k in trader_keys:
                trader_debates[k] = {
                    "role_id": k,
                    "role_name": roles[k].get("name", k),
                    "status": "skipped",
                    "content": "全员提案高度共识，无严重多空撕裂标的，自动跳过第二轮红蓝对抗辩论",
                    "latency_ms": 0,
                }
        else:
            round2_budget = max(2.0, min(rem * 0.40, rem - min(CIO_MIN_ARBITRATION_TIME, max(MIN_SAFE_REASONING_TIME, rem * 0.5))))
            with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(trader_keys))) as pool:
                debate_futures = {}
                dispute_header = f"【核心争议对抗标的清单】: {', '.join(disputed_symbols)}（多空存在严重方向撕裂，仅限争议标的辩论）"
                dispute_bases = {str(s).split("-")[0].strip().upper() for s in disputed_symbols if s}
                for k in trader_keys:
                    raw_my_prop = str(trader_proposals.get(k, {}).get("content", "（该交易员第一轮未提交有效提案）"))
                    my_lines = [
                        ln for ln in raw_my_prop.splitlines()
                        if any(db in ln.upper() for db in dispute_bases) or ln.strip().startswith(("#", "【", "{"))
                    ]
                    my_prop = "\n".join(my_lines) if my_lines else raw_my_prop
                    debate_peers_list = [dispute_header]
                    for pk in trader_keys:
                        if pk != k:
                            p_res = trader_proposals.get(pk, {})
                            p_id = p_res.get("proposal_id", f"{pk}_prop")
                            p_name = p_res.get("role_name", pk)
                            p_raw = str(p_res.get("content", "（未提交）"))
                            p_lines = [
                                ln for ln in p_raw.splitlines()
                                if any(db in ln.upper() for db in dispute_bases) or ln.strip().startswith(("#", "【", "{"))
                            ]
                            p_slice = "\n".join(p_lines) if p_lines else p_raw[:800]
                            debate_peers_list.append(
                                f"=== 【{p_name}】(提案标识: {p_id}) ===\n{p_slice}"
                            )
                    peers_text = "\n\n".join(debate_peers_list)
                    debate_futures[pool.submit(
                        call_critique,
                        k,
                        roles[k],
                        my_prop,
                        peers_text,
                        original_system_prompt,
                        round2_budget,
                        runtime_context,
                    )] = k
                for fut in concurrent.futures.as_completed(debate_futures):
                    k = debate_futures[fut]
                    try:
                        trader_debates[k] = fut.result()
                    except Exception as exc:
                        trader_debates[k] = {
                            "role_id": k,
                            "role_name": roles[k].get("name", k),
                            "status": "error",
                            "content": f"对抗辩论异常: {exc}",
                            "latency_ms": 0,
                        }
    else:
        # === MODE: Standard (Single-Round Proposals -> CIO Verdict) ===
        rem = deadline - time.time()
        if rem < MIN_SAFE_REASONING_TIME + 2.0:
            raise TimeoutError(
                f"Council timeout: remaining time {rem:.2f}s insufficient for standard deliberation (requires >= {MIN_SAFE_REASONING_TIME + 2.0}s)"
            )

        # CIO 是唯一会被执行的输出，必须给它留足预算
        # MIN_SAFE_REASONING_TIME(5s)，四席思考型模型吃满后 CIO 只能在几秒内草率定稿。
        cio_reserve = min(CIO_MIN_ARBITRATION_TIME, max(MIN_SAFE_REASONING_TIME, rem * 0.35))
        member_timeout = max(2.0, min(max(rem * 0.55, 90.0), rem - cio_reserve))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(trader_keys))) as pool:
            futures = {}
            for idx, key in enumerate(trader_keys):
                if idx > 0:
                    time.sleep(0.8)  # 错峰 0.8s 提交，防毫秒级并发打穿代理连接池
                fut = pool.submit(
                    call_trader,
                    key,
                    roles[key],
                    market_prompt,
                    original_system_prompt,
                    member_timeout,
                    runtime_context,
                )
                futures[fut] = key
            for fut in concurrent.futures.as_completed(futures):
                key = futures[fut]
                try:
                    trader_proposals[key] = fut.result()
                except Exception as exc:
                    trader_proposals[key] = {
                        "proposal_id": f"{key}_prop",
                        "role_id": key,
                        "role_name": roles[key].get("name", key),
                        "status": "error",
                        "content": f"Proposal exception: {exc}",
                        "weight": 0.0,
                    }

    # Compile the Structured Investment Committee Docket
    transcript_blocks = []
    for k in trader_keys:
        res = trader_proposals.get(k, {})
        weight_str = f" [绩效权重: {res.get('weight', 1.0)}]" if res.get("weight") is not None else ""
        p_id = res.get("proposal_id", f"{k}_prop")
        transcript_blocks.append(
            f"=== 【{res.get('role_name', k)}】实操审查与作战提案 [提案标识: {p_id}]（模型：{res.get('model_used', 'default')}"
            f"{'（⚠ 席位绑定模型未登记，本席由主脑代答）' if res.get('model_fallback') else ''}{weight_str}）===\n"
            f"{res.get('content', '（该交易员本轮未提交有效提案）')}\n"
        )
    compiled_proposals = "\n".join(transcript_blocks) if transcript_blocks else "（无其他交易员提交方案，首席投资官独立决策）"

    # 计算量化共识度矩阵
    try:
        from astra_backend.council.consensus import calculate_council_consensus, format_consensus_docket
        consensus_data = calculate_council_consensus(trader_proposals, roles)
        consensus_docket = format_consensus_docket(consensus_data)
    except Exception as exc:
        consensus_data = {"by_symbol": {}, "error": str(exc)}
        consensus_docket = f"【量化共识度矩阵计算异常】: {exc}"

    if consensus_mode == "cross_examination" and trader_critiques:
        critique_blocks = []
        for k in trader_keys:
            c_res = trader_critiques.get(k, {})
            critique_blocks.append(
                f"=== 【{c_res.get('role_name', k)}】针对同行方案的交叉漏洞质询 ===\n"
                f"{c_res.get('content', '（该交易员未提交质询）')}\n"
            )
        compiled_critiques = "\n".join(critique_blocks)
        docket_content = (
            f"【第一轮：各交易员独立作战提案卷宗】\n{compiled_proposals}\n\n"
            f"====================================================\n"
            f"【第二轮：同行方案交叉漏洞质询与攻防辩论】\n{compiled_critiques}\n\n"
            f"{consensus_docket}"
        )
    elif consensus_mode == "debate" and trader_debates:
        debate_blocks = []
        for k in trader_keys:
            d_res = trader_debates.get(k, {})
            debate_blocks.append(
                f"=== 【{d_res.get('role_name', k)}】针对争议标的的对抗攻防辩论 ===\n"
                f"{d_res.get('content', '（该交易员未提交对抗辩论）')}\n"
            )
        compiled_debates = "\n".join(debate_blocks)
        docket_content = (
            f"【第一轮：各交易员独立作战提案卷宗】\n{compiled_proposals}\n\n"
            f"====================================================\n"
            f"【第二轮：核心争议标的靶向红蓝对抗辩论】\n{compiled_debates}\n\n"
            f"{consensus_docket}"
        )
    else:
        docket_content = (
            f"【交易员实战作战提案卷宗】\n{compiled_proposals}\n\n"
            f"{consensus_docket}"
        )

    try:
        from astra_backend.config import resolve_data_dir
        from astra_backend.council.attribution import compute_council_seat_performance, format_seat_scorecard
        _data_root = resolve_data_dir()
        _scorecard = format_seat_scorecard(compute_council_seat_performance(_data_root))
        if _scorecard:
            docket_content = f"{docket_content}\n\n{_scorecard}"
    except Exception:
        pass

    # CIO Final Review & Funding Verdict
    rem = deadline - time.time()
    if rem < MIN_SAFE_REASONING_TIME:
        raise TimeoutError(
            f"Council deliberation timeout before CIO arbitration: {rem:.2f}s remaining is below safety threshold {MIN_SAFE_REASONING_TIME}s"
        )

    # 仲裁官席位同样不得静默回落（事实进裁决载荷，UI 可标注）
    cio_resolved = resolve_seat({**cio_spec, "reasoning_effort": cio_spec.get("reasoning_effort") or "high"})
    override_model = cio_resolved["model"] or None
    override_url = cio_resolved["base_url"]
    override_key = cio_resolved["api_key"]
    override_format = cio_resolved["api_format"]
    override_effort = cio_resolved["effort"] or "high"
    cio_temperature = float(cio_spec.get("temperature", 0.2))
    try:
        from astra_backend.editions import get_edition
        _cio_btc_sym = get_edition().btc_symbol
    except Exception:
        _cio_btc_sym = "BTC-USDT-SWAP"

    cio_system_prompt = (
        f"{original_system_prompt}\n\n"
        "====================================================\n"
        f"【身份特别授权：你是对冲基金首席投资官 (CIO) 兼交易总监】\n"
        f"{_render_seat_prompt(str(cio_spec.get('prompt') or ''), runtime_context)}\n\n"
        "====================================================\n"
        "【投委会终审发单契约强约束（全面落盘持仓处理、挂单撤留与新标的点位！）】\n"
        "你必须对全局资金、在途持仓、在途挂单及标的池全部标的做出终审裁决：\n"
        "1. 【持仓与挂单闭环管理】：\n"
        "   - 在 position_management 中对所有活动持仓下达权威指令（HOLD / CLOSE_MARKET / UPDATE_SL）及理由；\n"
        "   - 在 pending_orders_management 中对所有在途未成交挂单下达处理指令（CANCEL / KEEP）及理由；\n"
        "2. 【标的池全标的开仓方案终审 (decisions) 与采纳归属 (adopted_role)】：\n"
        f"   - 仔细比对各位交易员提交的方案{'与交叉质询辩论' if consensus_mode == 'cross_examination' else ('与对抗攻防辩论' if consensus_mode == 'debate' else '')}及【量化共识度矩阵】，评估逻辑最扎实者采纳，存在漏洞者驳回；\n"
        f"   - 参考【量化共识度矩阵】：对方向共识度 ≥80% 且高置信度的标的优先批准，除非有重大系统性破位风险；对多空严重撕裂的标的审慎决策或观望；\n"
        f"   - 各席提案末尾附有标准报价单（标的|倾向|限价|止损|止盈|保证金|置信度|依据），请逐项横向对比后再裁决；"
        f"你批复的点位若与被采纳参谋报价单明显偏离，必须在 reasoning 中说明调整原因；\n"
        f"   - 审慎裁决原则：优先采纳至少两位交易员席位方向一致（或单席位高确定性且无风控/反向席位否决）、通过价格几何、R:R 硬底线（当前 {_ASTRA_MIN_RR:g}）与【本周期风险预算】核验的方案并填写 adopted_role；存在未化解多空分歧、硬风控违例或证据不足时判 WAIT / REJECT_ALL，宁缺毋滥；\n"
        "   - 严禁盲目追单与限价埋伏核验：4H 强空头下 1H RSI 偏低（甚至 <32）时，严禁市价地板追空，**仅当存在清晰上方 0.3~1.8×ATR 结构阻力位（EMA9/21、VWAP、前支撑转阻力）且无 1H 底背离时，才可采纳反抽限价空单（SELL_SHORT 限价埋伏）**；4H 强多头下 1H RSI 偏高时对称处理（禁市价追多，仅在清晰下方支撑位且无顶背离时可采纳回踩限价多单）。\n"
        "   - 可达止盈原则：优先采纳止盈锚定在最近真实 1H/4H 结构位（1.8R~2.5R 区间）的方案，主动收窄虚高的天际线止盈，提高止盈兑现率；\n"
        f'   - decisions 必须是标的字典（如 "{_cio_btc_sym}"），且必须完整覆盖标的池全部标的，每个标的必须包含 "adopted_role" 字段：\n'
        "     * 采纳某位交易员方案时填写其 role_id（例如 \"trader_trend\"、\"trader_momentum\"、\"trader_quant\"）；\n"
        "     * 全员驳回或无人被采纳时填写 \"REJECT_ALL\" 或 null；\n"
        "   - 在 reasoning 中明确写出你的仲裁依据（如「【CIO批复】采纳交易员 A 对 BTC 稳健回踩买多方案，驳回交易员 B 的追多」或「【CIO批复】驳回全员方案，市场震荡全员空仓 WAIT」）；\n"
        "   - 若批准对某标的开仓（BUY_LONG 或 SELL_SHORT），必须输出完整的四维点位与采纳归属：\n"
        "     {\n"
        '       "action": "BUY_LONG" 或 "SELL_SHORT",\n'
        '       "adopted_role": "trader_trend",  // 明确采纳的交易员 ID（如 trader_trend / trader_momentum / trader_quant），若无则填写 null\n'
        '       "confidence": 82,  // 最终核定置信度整数 0~100\n'
        '       "entry_price": 78250.0,  // 入场参考价（数字）；近盘/高置信机会可贴盘取值，回踩单挂结构位\n'
        '       "limit_price": 78250.0,  // 入场限价同义兼容\n'
        f'       "stop_loss": 76500.0,  // 基于 {_ASTRA_SL_ATR:g}x 1H ATR 设置的结构失效防插针止损价（数字）\n'
        '       "stop_loss_price": 76500.0,  // 止损价同义兼容\n'
        f'       "take_profit": 81750.0,  // 满足 {_ASTRA_MIN_RR:g}~{_ASTRA_MAX_RR:g}R（且不超过 {_ASTRA_MAX_TP_ATR:g}x ATR 上限）的可达结构止盈价（数字）\n'
        '       "take_profit_price": 81750.0,  // 止盈价同义兼容\n'
        f'       "leverage": {int(max(_ASTRA_MIN_LEVERAGE, min(_ASTRA_MAX_LEVERAGE, (_ASTRA_MIN_LEVERAGE + _ASTRA_MAX_LEVERAGE) / 2)))},  // 杠杆整数：必须落在 [{_ASTRA_MIN_LEVERAGE:g}~{_ASTRA_MAX_LEVERAGE:g}] 区间按信心自主裁决，严禁照抄模板占位值\n'
        '       "margin_usdt": 150.0,  // 拟投入保证金（须在可用余额安全范围内）\n'
        '       "reasoning": "【CIO批复】采纳/驳回了哪位交易员的提案，资金与风控考量"\n'
        "     }\n"
        '   - 若判定为 WAIT 观望，输出: {"action": "WAIT", "adopted_role": "REJECT_ALL", "confidence": 50, "reasoning": "【CIO批复】驳回理由与资金保全考量"}\n\n'
        "3. 最终必须且只能输出严格符合交易契约的 JSON 格式，绝不包含任何 markdown 代码块外部的多余文本！\n"
        "顶层字段和发单字段遵循系统提示词中指定的交易契约。"
    )

    response_format: Dict[str, Any] = {"type": "json_object"}
    if portfolio_v2:
        from scripts.brain.portfolio_v2 import PORTFOLIO_PLAN_V2_JSON_SCHEMA, build_v2_system_addendum

        if "PortfolioPlanV2 多体制与风险预算契约" not in cio_system_prompt:
            cio_system_prompt += build_v2_system_addendum()
        response_format = {
            "type": "json_schema",
            "json_schema": {"name": "portfolio_plan_v2", "strict": False, "schema": PORTFOLIO_PLAN_V2_JSON_SCHEMA},
        }

    cio_user_prompt = (
        "【市场实时全景数据、账户可用资金与在途持仓挂单】\n"
        f"{market_prompt}\n\n"
        "====================================================\n"
        f"{docket_content}\n\n"
        "====================================================\n"
        "请作为首席投资官 (CIO) 审阅卷宗，统筹资金安全，裁定本轮发单并输出标准 JSON：\n"
        "1. 在 macro_assessment 中给出全局资金偏好、仓位总敞口与宏观裁定总括。\n"
        "2. 在 position_management 中落实每一个现有持仓的动态处理。\n"
        "3. 在 decisions 中对标的池全部标的逐一下达方案采纳或驳回批复（包含 adopted_role 与 reasoning），并给出完整四维点位！"
    )

    cio_timeout = max(MIN_SAFE_REASONING_TIME, deadline - time.time())
    content, reasoning, usage, latency = execute_llm_request(
        messages=[
            {"role": "system", "content": cio_system_prompt},
            {"role": "user", "content": cio_user_prompt},
        ],
        model=override_model,
        base_url=override_url,
        api_key=override_key,
        api_format=override_format,
        reasoning_effort=override_effort,
        temperature=cio_temperature,
        response_format=response_format,
        timeout=cio_timeout,
        allow_fallback=True,  # CIO 终审开启安全回退链，避免单一上游抖动导致整场辩论失败
    )

    brain_output = _parse_cio_json_object(content)

    # Post-process & normalize adopted_role in decisions for traceability
    _normalize_cio_adopted_roles(brain_output, roles, trader_keys)

    # 若 CIO 返回字典形态 decisions 但遗漏了卷宗内已评估的标的，则按参谋共识摘要兜底补录，避免下游出现"全市场矩阵综合评估中"占位降级
    decisions_obj = brain_output.get("decisions")
    by_sym = consensus_data.get("by_symbol") if isinstance(consensus_data, dict) else {}
    if isinstance(decisions_obj, dict) and isinstance(by_sym, dict):
        try:
            from astra_backend.editions import canonical_usdt_base as _cio_base
        except Exception:
            def _cio_base(raw_sym: Any) -> str:
                return str(raw_sym or "").strip().upper()
        _answered_bases = {_cio_base(k) for k in decisions_obj if _cio_base(k)}
        for sym, sym_meta in by_sym.items():
            _sym_base = _cio_base(sym)
            if sym not in decisions_obj and not (_sym_base and _sym_base in _answered_bases) and isinstance(sym_meta, dict):
                dom_act = sym_meta.get("dominant_action") or "WAIT"
                dist_sum = sym_meta.get("distribution_summary") or "无参谋详情"
                w_conf = int(sym_meta.get("weighted_confidence") or 50)
                decisions_obj[sym] = {
                    "action": "WAIT",
                    "adopted_role": "REJECT_ALL",
                    "confidence": w_conf,
                    "reasoning": f"【CIO补录】CIO 本轮未对该标的显式作答；参谋共识倾向={dom_act}（{dist_sum}），按安全优先兜底 WAIT。",
                }

    council_transcript = {
        "council_mode": True,
        "council_architecture": "Hedge Fund Investment Committee",
        "consensus_mode": consensus_mode,
        "total_duration_ms": int((time.time() - t_start) * 1000),
        "arbitrator": {
            "role_name": cio_spec.get("name", "首席投资官 (CIO)"),
            "model_used": override_model or get_active_llm_runtime().get("model", "default"),
            "model_requested": cio_resolved["requested"],
            "model_registered": cio_resolved["registered"],
            "model_fallback": cio_resolved["fallback"],
            "model_note": cio_resolved["reason"],
            "latency_ms": latency,
            "reasoning": reasoning,
        },
        "advisors": trader_proposals,
        "cross_examinations": trader_critiques if consensus_mode == "cross_examination" else {},
        "adversarial_debates": trader_debates if consensus_mode == "debate" else {},
        "consensus_metrics": consensus_data,
        "budget_guard": budget_guard,
    }

    brain_output["council_transcript"] = council_transcript
    return brain_output, council_transcript
