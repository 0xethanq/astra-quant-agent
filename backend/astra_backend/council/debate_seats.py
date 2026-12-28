"""Council seat execution, risk bound loading, CIO JSON parsing, and V3 veto deliberation."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import logging
import re
import sys
import time
from typing import Any, Callable, Dict, Optional, Tuple

_logger = logging.getLogger(__name__)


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
        except Exception as exc:
            _logger.debug("Using fallback council risk bounds: %s", exc)
    from astra_backend.config import load_trading_env

    t_env = load_trading_env()
    eff_max_lev = float(t_env["max_leverage"] or max_lev or 5.0)
    eff_min_lev = min(eff_max_lev, float(t_env["min_leverage"] or min_lev or 2.0))
    eff_min_rr = float(t_env["min_risk_reward"] or min_rr or 2.0)
    eff_max_rr = max(eff_min_rr, float(t_env["max_risk_reward"] or max_rr or 3.5))
    eff_sl_atr = float(t_env["stop_loss_atr_mult"] or sl_atr or 2.0)
    eff_max_tp_atr = float(t_env["max_take_profit_atr"] or max_tp_atr or 4.2)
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


def _resolve_render_seat_prompt() -> Callable[[str, Optional[Dict[str, Any]]], str]:
    debate_mod = sys.modules.get("astra_backend.council.debate")
    fn = getattr(debate_mod, "_render_seat_prompt", None) if debate_mod is not None else None
    return fn if callable(fn) and fn is not _render_seat_prompt else _render_seat_prompt


def _call_single_trader(
    resolve_seat: Callable[..., Any],
    role_id: str,
    role_spec: Dict[str, Any],
    market_prompt: str,
    master_constitutional_rules: str,
    timeout: float = 20.0,
    runtime_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Invokes a senior trader role to pitch their complete trade proposal and account review."""
    from astra_backend.llm_manager import execute_llm_request, get_active_llm_runtime

    resolved = resolve_seat(role_spec)
    override_model = resolved["model"] or None
    override_url = resolved["base_url"]
    override_key = resolved["api_key"]
    override_format = resolved["api_format"]
    override_effort = resolved["effort"]
    temperature = float(role_spec.get("temperature", 0.2))

    prompt_content = _resolve_render_seat_prompt()(str(role_spec.get("prompt") or ""), runtime_context)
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

    t_call_start = time.monotonic()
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
            total_timeout=timeout,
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
            "content": content.strip(),
            "reasoning": reasoning.strip() if reasoning else "",
            "latency_ms": latency,
            "weight": role_spec.get("weight", 1.0),
        }
    except Exception as e:
        err_str = str(e)
        remaining_after_err = float(timeout) - (time.monotonic() - t_call_start)
        if ("504" in err_str or "502" in err_str or "timeout" in err_str.lower()) and remaining_after_err > 20.0 and float(timeout) > 35.0:
            try:
                time.sleep(1.5)
                retry_timeout = max(20.0, min(float(timeout) - 20.0, float(timeout) - (time.monotonic() - t_call_start) - 1.0))
                retry_effort = "medium" if override_effort == "high" else override_effort
                c_retry, r_retry, _, lat_retry = execute_llm_request(
                    messages=messages,
                    model=override_model,
                    base_url=override_url,
                    api_key=override_key,
                    api_format=override_format,
                    reasoning_effort=retry_effort,
                    temperature=temperature,
                    timeout=retry_timeout,
                    total_timeout=retry_timeout,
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


def _call_single_trader_critique(
    resolve_seat: Callable[..., Any],
    role_id: str,
    role_spec: Dict[str, Any],
    my_proposal: str,
    peer_proposals: str,
    master_constitutional_rules: str,
    timeout: float = 15.0,
    runtime_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Invokes a senior trader role to cross-examine peer proposals for hidden risks, timing, or sizing flaws."""
    from astra_backend.llm_manager import execute_llm_request, get_active_llm_runtime

    resolved = resolve_seat(role_spec)
    override_model = resolved["model"] or None
    override_url = resolved["base_url"]
    override_key = resolved["api_key"]
    override_format = resolved["api_format"]
    override_effort = resolved["effort"]
    temperature = float(role_spec.get("temperature", 0.2))

    prompt_content = _resolve_render_seat_prompt()(str(role_spec.get("prompt") or ""), runtime_context)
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
            total_timeout=timeout,
            allow_fallback=False,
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
    budget_usd = float(config.get("max_cycle_budget_usd") or 0.0)
    budget_tokens = int(config.get("max_cycle_tokens") or 0)

    # Legacy editor saves can omit the flag on the built-in CIO.
    def is_cio(rid: str, spec: dict) -> bool:
        return bool(spec.get("is_arbitrator", rid.lower() in {"cio", "arbitrator"}))

    enabled_advisors = [
        (rid, spec)
        for rid, spec in (roles or {}).items()
        if isinstance(spec, dict) and spec.get("enabled", True) and not is_cio(rid, spec)
    ]
    cio_pair = next(
        (
            (rid, spec)
            for rid, spec in (roles or {}).items()
            if isinstance(spec, dict) and is_cio(rid, spec) and spec.get("enabled", True)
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
        "按 review_key 分别引用输入字段，说明支持或反驳该方向的事实。缺失信息写未知，不推测新闻或相关性。\n"
        "结论档位：APPROVE（放行）/ REDUCE（建议风险权重减半）/ VETO（建议否决）。"
    )

    advisors_out: Dict[str, Any] = {}
    if enabled_advisors and not degraded:
        rem_adv = max(8.0, min(60.0, (deadline - time.time()) * 0.45))

        def _run_adv(pair: Tuple[str, Dict[str, Any]]) -> Tuple[str, Dict[str, Any]]:
            rid, spec = pair
            try:
                res = call_trader(
                    rid, spec, market_prompt, veto_advisor_rules, rem_adv, runtime_context
                )
                return rid, (res if isinstance(res, dict) else {"role_id": rid, "status": "ok", "content": str(res)})
            except Exception as exc:
                return rid, {"role_id": rid, "status": "error", "content": str(exc)}

        with ThreadPoolExecutor(max_workers=min(4, len(enabled_advisors))) as pool:
            for rid, res in pool.map(_run_adv, enabled_advisors):
                advisors_out[rid] = res

    advisor_notes = "\n".join(
        f"- [{rid} | {res.get('status', 'ok')}]: {str(res.get('content') or '')[:500]}"
        for rid, res in advisors_out.items() if res.get("status") != "error"
    ) or "(Solo CIO 否决审查：无前置顾问席位意见)"

    cio_resolved = resolve_seat(cio_spec) if isinstance(cio_spec, dict) else {}
    cio_model = (cio_resolved or {}).get("model") or None
    cio_sys = (
        f"{original_system_prompt}\n\n"
        "【V3 首席风险否决官 (Chief Risk Veto Officer) 终审判决格式】\n"
        "按上文 JSON 格式逐个 review_key 终审，持仓按 instId 审查。顾问意见须与原始字段核对，不按票数表决。"
    )
    cio_user = (
        f"{market_prompt}\n\n"
        f"====================================================\n"
        f"【顾问席位风险审阅摘要】\n{advisor_notes}"
    )
    rem_cio = deadline - time.time()
    if rem_cio <= 1.0:
        raise TimeoutError(f"V3 Council CIO 剩余预算耗尽 (remaining={rem_cio:.1f}s)")
    content, reasoning, usage, latency = execute_llm_request(
        messages=[{"role": "system", "content": cio_sys}, {"role": "user", "content": cio_user}],
        model=cio_model,
        base_url=(cio_resolved or {}).get("base_url"),
        api_key=(cio_resolved or {}).get("api_key"),
        api_format=(cio_resolved or {}).get("api_format"),
        reasoning_effort=(cio_resolved or {}).get("effort") or (cio_resolved or {}).get("reasoning_effort") or "low",
        response_format={"type": "json_object"},
        timeout=rem_cio,
        total_timeout=rem_cio,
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
