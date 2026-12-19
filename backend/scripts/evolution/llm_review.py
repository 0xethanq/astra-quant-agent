"""LLM cooldowns, multi-dimensional prompt composition, and evolution review invocation."""
from __future__ import annotations

import datetime
import json
import os
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from astra_backend.config import env_str
from astra_backend.time_utils import (
    get_business_timezone,
    get_business_timezone_name,
    timezone_offset_label,
)
from scripts.evolution.observability import (
    audit_snapshot_observability,
    render_observability_brief,
)
from scripts.evolution.review_context import (
    build_host_constitution,
    summarize_closed_trades,
)


def load_model_cooldowns_impl(
    *,
    cooldown_file: str,
    now: Optional[float] = None,
    logger: Any,
) -> Dict[str, float]:
    """Read `{model_id: expires_ts}` and strip expired entries; corrupt/missing returns `{}`."""
    current = time.time() if now is None else float(now)
    try:
        with open(cooldown_file, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return {}
    entries = raw.get("cooldowns") if isinstance(raw, dict) else None
    if not isinstance(entries, dict):
        return {}
    out: Dict[str, float] = {}
    for model_id, until in entries.items():
        try:
            until_f = float(until)
        except (TypeError, ValueError) as exc:
            logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            continue
        if str(model_id).strip() and until_f > current:
            out[str(model_id)] = until_f
    return out


def note_model_billing_failure_impl(
    model_id: str,
    reason: str = "",
    now: Optional[float] = None,
    *,
    cooldown_file: str,
    window: float,
    load_cooldowns_fn: Callable[[Optional[float]], Dict[str, float]],
    atomic_write_json_fn: Callable[[str, Any], None],
) -> float:
    """Record a billing/auth cooldown deadline and persist atomically."""
    clean_id = str(model_id or "").strip()
    if not clean_id or window <= 0:
        return 0.0
    current = time.time() if now is None else float(now)
    until = current + window
    cooldowns = load_cooldowns_fn(current)
    cooldowns[clean_id] = until
    try:
        atomic_write_json_fn(
            cooldown_file,
            {
                "cooldowns": cooldowns,
                "updated_at": current,
                "last_reason": f"{clean_id}: {str(reason or '')[:200]}",
            },
        )
    except OSError:
        return 0.0
    return until


def clear_model_cooldown_impl(
    model_id: str,
    *,
    cooldown_file: str,
    load_cooldowns_fn: Callable[[Optional[float]], Dict[str, float]],
    atomic_write_json_fn: Callable[[str, Any], None],
) -> bool:
    """Remove ``model_id`` from cooldown storage when a probe or review succeeds."""
    clean_id = str(model_id or "").strip()
    if not clean_id:
        return False
    cooldowns = load_cooldowns_fn(None)
    if clean_id not in cooldowns:
        return False
    cooldowns.pop(clean_id, None)
    try:
        atomic_write_json_fn(
            cooldown_file,
            {
                "cooldowns": cooldowns,
                "updated_at": time.time(),
                "last_reason": f"{clean_id}: cleared",
            },
        )
    except OSError:
        return False
    return True


def evolution_fallback_candidates_impl(
    *,
    load_cooldowns_fn: Callable[[Optional[float]], Dict[str, float]],
    log_msg_fn: Callable[[str], None],
) -> List[str]:
    """Return un-cooled fallback models sorted with same-gateway models first."""
    try:
        from astra_backend.llm_manager import init_llm_config

        cfg = init_llm_config() or {}
        active = str(cfg.get("active_model_id") or "").strip()
        models = [m for m in (cfg.get("models") or []) if isinstance(m, dict)]
        active_base = ""
        for m in models:
            if str(m.get("id") or "").strip() == active:
                active_base = str(m.get("base_url") or "").strip()
                break
        same_gw, other_gw = [], []
        for m in models:
            mid = str(m.get("id") or "").strip()
            if not mid or mid == active:
                continue
            (same_gw if str(m.get("base_url") or "").strip() == active_base else other_gw).append(mid)
        seen: List[str] = []
        for mid in same_gw + other_gw:
            if mid not in seen:
                seen.append(mid)
        cooled = load_cooldowns_fn(None)
        if cooled:
            kept: List[str] = []
            for mid in seen:
                if mid in cooled:
                    remain = int(max(0.0, cooled[mid] - time.time()))
                    log_msg_fn(f"⏭️ 回退候选 {mid} 处于计费/鉴权冷却中（剩余约 {remain}s），本轮不尝试")
                    continue
                kept.append(mid)
            return kept
        return seen
    except Exception as exc:
        log_msg_fn(f"复盘回退模型解析失败: {exc}")
    return []


def compute_multi_dimensional_breakdown_impl(
    closed_trades: List[Dict[str, Any]],
    *,
    data_dir: str,
    logger: Any,
) -> str:
    """Compute multi-dimensional attribution matrix across symbol, direction, exit type, and fees."""
    if not closed_trades:
        return "暂无平仓样本"

    sym_stats: Dict[str, Dict[str, Any]] = {}
    dir_stats = {"long": {"count": 0, "wins": 0, "pnl": 0.0}, "short": {"count": 0, "wins": 0, "pnl": 0.0}}
    exit_reasons: Dict[str, int] = {}
    gross_win = 0.0
    total_fee = 0.0

    for t in closed_trades:
        sym = str(t.get("inst") or t.get("symbol") or t.get("instId") or "UNKNOWN")
        side = str(t.get("side") or "").lower()
        d_key = "short" if ("short" in side or "空" in side) else "long"
        pnl = float(t.get("net_pnl") or 0.0)
        fee = float(t.get("fee") or 0.0)
        total_fee += fee
        if pnl > 0:
            gross_win += pnl

        if sym not in sym_stats:
            sym_stats[sym] = {"count": 0, "wins": 0, "pnl": 0.0}
        sym_stats[sym]["count"] += 1
        sym_stats[sym]["pnl"] += pnl
        if pnl > 0:
            sym_stats[sym]["wins"] += 1

        dir_stats[d_key]["count"] += 1
        dir_stats[d_key]["pnl"] += pnl
        if pnl > 0:
            dir_stats[d_key]["wins"] += 1

        reason = str(t.get("exit_reason") or t.get("reason") or "常规平仓")
        r_type = (
            "止盈达成"
            if any(k in reason for k in ("止盈", "TP", "tp", "take_profit"))
            else (
                "止损触发"
                if any(k in reason for k in ("止损", "SL", "sl", "stop_loss"))
                else ("移动棘轮锁利" if any(k in reason for k in ("棘轮", "保本", "ratchet")) else "其他/主动结清")
            )
        )
        exit_reasons[r_type] = exit_reasons.get(r_type, 0) + 1

    lines = ["【多维量化战绩透视矩阵】:", "- 标的胜负与净盈亏分布:"]
    for sym, st in sorted(sym_stats.items(), key=lambda x: x[1]["pnl"], reverse=True):
        cnt = st["count"]
        w = st["wins"]
        wr = round(w / cnt * 100, 1) if cnt > 0 else 0.0
        lines.append(f"  • {sym}: {cnt}笔 (胜{w}/负{cnt-w} | 胜率 {wr}% | 净利 {st['pnl']:+.2f} USDT)")

    l_cnt, s_cnt = dir_stats["long"]["count"], dir_stats["short"]["count"]
    l_wr = round(dir_stats["long"]["wins"] / l_cnt * 100, 1) if l_cnt > 0 else 0.0
    s_wr = round(dir_stats["short"]["wins"] / s_cnt * 100, 1) if s_cnt > 0 else 0.0
    lines.append(
        f"- 多空方向偏向: 多头 {l_cnt}笔 (胜率 {l_wr}% | 净利 {dir_stats['long']['pnl']:+.2f} U) "
        f"| 空头 {s_cnt}笔 (胜率 {s_wr}% | 净利 {dir_stats['short']['pnl']:+.2f} U)"
    )

    r_parts = [f"{k}: {v}笔" for k, v in sorted(exit_reasons.items(), key=lambda x: x[1], reverse=True)]
    lines.append(f"- 出场形态分布: {', '.join(r_parts)}")

    fee_pct = round(total_fee / gross_win * 100, 1) if gross_win > 0 else 0.0
    lines.append(f"- 交易摩擦成本: 累计手续费 {total_fee:.2f} U (占毛利 {fee_pct}%)")

    try:
        mults_path = os.path.join(data_dir, "asset_multipliers.json")
        if os.path.exists(mults_path):
            with open(mults_path, "r", encoding="utf-8") as f:
                cur_m = json.load(f).get("multipliers", {})
                if cur_m:
                    m_str = ", ".join(f"{k}: {v:.2f}x" for k, v in cur_m.items())
                    lines.append(f"- 当前标的自适应权重: {m_str}")
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        logger.debug("Failed to read asset_multipliers for evolution prompt: %s", exc)

    return "\n".join(lines)


def compose_evolution_prompts_impl(
    closed_trades: List[Dict[str, Any]],
    existing_memory_md: str = "",
    timestamp_str: str = "",
    *,
    breakdown_fn: Callable[[List[Dict[str, Any]]], str],
    target_instruments: List[str],
    version_str: str,
    active_profile_fn: Callable[[], Dict[str, Any]],
    apply_module_layout_fn: Callable[..., str],
    evolution_system_prompt: str,
) -> Tuple[str, str, str, Dict[str, int]]:
    """Build system/user evolution prompts with deterministic observability and ledger metrics."""
    _tz = get_business_timezone()
    _tz_name = get_business_timezone_name()
    _now_dt = datetime.datetime.now(_tz)
    _tz_lbl = f"UTC{timezone_offset_label(_now_dt, _tz_name)}"
    now_bj_str = timestamp_str or _now_dt.strftime(f"%Y-%m-%d %H:%M:%S ({_tz_lbl})")

    (total, wins, losses, win_rate, total_net, total_fees, snapshot_audit, observability_brief) = summarize_closed_trades(
        audit_snapshot_observability=audit_snapshot_observability,
        closed_trades=closed_trades,
        render_observability_brief=render_observability_brief,
    )

    from astra_backend.editions import active_venue

    default_venue_label = active_venue("okx").upper()
    v_counts: Dict[str, int] = {}
    for t in closed_trades:
        v = str(t.get("venue") or default_venue_label).upper()
        v_counts[v] = v_counts.get(v, 0) + 1
    v_summary = ", ".join(f"{v}: {c}笔" for v, c in sorted(v_counts.items())) if v_counts else "无"

    memory_context = (
        f"""======================= 【当前系统已有的历史长期记忆库】 =======================
{existing_memory_md.strip()}
"""
        if existing_memory_md.strip()
        else "当前长期记忆库为空 (系统初始冷启动状态)"
    )

    breakdown_text = breakdown_fn(closed_trades)
    exit_quality_brief = ""
    try:
        from scripts.evolution.exit_quality import analyze_exit_quality, render_exit_quality_brief

        _eq_analysis = analyze_exit_quality(closed_trades=closed_trades)
        if isinstance(_eq_analysis, dict) and int(_eq_analysis.get("evidence_rows") or 0) > 0:
            exit_quality_brief = render_exit_quality_brief(_eq_analysis)
    except Exception:
        exit_quality_brief = ""

    prompt = f"""======================= 【当前认知复盘基准时间】 =======================
【复盘基准时间】: {now_bj_str}

{memory_context}

======================= 【AstraQuant 加密量化实盘战绩与历史交易台账】 =======================
【统计汇总】:
- 总平仓笔数: {total} 笔 (胜 {len(wins)} / 负 {len(losses)} | 胜率: {win_rate}%)
- 跨交易所分布: {v_summary}
- 累计净盈亏: {total_net:+.2f} USDT | 累计手续费消耗: {total_fees:.2f} USDT
- 当前聚焦标的池: {target_instruments}

{breakdown_text}
{("\n【离场质量与盈利回吐分析】:\n" + exit_quality_brief + "\n") if exit_quality_brief else ""}

【逐笔历史交易明细 (按时间排序)】:
{json.dumps(closed_trades, indent=2, ensure_ascii=False)}

【复盘与长期记忆进化任务】:
请严格基于可观测台账证据与透视矩阵复盘。以宿主注入的「数理快照可观测性审计」为准：对 PRICE_ONLY / NONE 的交易不得输出任何数理因果，只能标注“数理快照不可观测”。证据不足时使用 NO_CHANGE，不得强行生成新规律。输出标准 JSON：
{{
  "change_status": "NO_CHANGE" | "ADD" | "REVISE" | "INVALIDATE",
  "diagnosis_insights": [
    "0~4 条有台账字段支持的诊断；每条以【战绩归因】/【风控审查】/【时段特征】等标签开头；区分已验证事实与待验证假设"
  ],
  "evolution_actions": [
    "0~4 条可执行改进；每条以【参数校准】/【执行优化】开头；证据不足时只提出数据采集或观察建议"
  ],
  "asset_multipliers": {{
    "BTC": 1.0,
    "ETH": 1.0
  }},
  "ai_long_term_memory": [
    "生效后的完整心法清单：系统无预设基准心法，仅保留有台账证据支撑的规则；新增条目须有多个独立样本支持；严禁生成与现有心法同名或矛盾的冲突规则；严禁硬编码具体绝对金额（必须以 R、ATR 或风险预算比例表达）；不得覆盖任何硬风控"
  ],
  "memory_overwrites_reason": "说明证据支持何种变更；NO_CHANGE 时明确为何不覆盖旧记忆"
}}
"""

    profile = active_profile_fn()
    runtime_context = {
        "decision_timestamp": now_bj_str,
        "timestamp": now_bj_str,
        "timestamp_beijing": now_bj_str,
        "trading_memory": existing_memory_md.strip(),
        "existing_memory_markdown": existing_memory_md.strip() or "当前长期记忆库为空 (系统初始冷启动状态)",
        "total": total,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": win_rate,
        "total_net": f"{total_net:+.2f}",
        "total_fees": f"{total_fees:.2f}",
        "target_instruments": ", ".join(target_instruments),
        "closed_trades_json": json.dumps(closed_trades, indent=2, ensure_ascii=False),
        "active_instruments": ",".join(target_instruments),
        "snapshot_observability_summary": observability_brief,
        "dynamics_observable_trades": snapshot_audit["math_observable"],
        "unobservable_trades": snapshot_audit["PRICE_ONLY"] + snapshot_audit["NONE"],
        "profile_name": profile.get("name", ""),
        "timezone": _tz_name,
        "strategy_version": env_str("ASTRA_VERSION", f"v{version_str}"),
    }
    effective_evolution_system = apply_module_layout_fn(
        evolution_system_prompt,
        profile,
        "evolution_system",
        f"{profile.get('name', '稳健')}自进化系统提示词模板",
        context=runtime_context,
    )
    effective_evolution_user = apply_module_layout_fn(
        prompt,
        profile,
        "evolution_user",
        f"{profile.get('name', '稳健')}自进化用户提示词模板",
        context=runtime_context,
    )
    host_constitution = build_host_constitution(observability_brief=observability_brief)
    effective_evolution_system = effective_evolution_system.rstrip() + host_constitution
    effective_evolution_user = effective_evolution_user.rstrip() + host_constitution
    return effective_evolution_system, effective_evolution_user, now_bj_str, snapshot_audit


def call_llm_evolution_review_impl(
    closed_trades: List[Dict[str, Any]],
    existing_memory_md: str = "",
    timestamp_str: str = "",
    model_override: Optional[str] = None,
    repair_hint: str = "",
    *,
    data_dir: str,
    last_prompt_file: str,
    get_cpa_client_config_fn: Callable[[], Tuple[str, str]],
    compose_prompts_fn: Callable[..., Tuple[str, str, str, Dict[str, int]]],
    telemetry_cls: Any,
    log_msg_fn: Callable[[str], None],
    urllib_request: Any,
    parse_review_json_fn: Callable[..., Tuple[str, Dict[str, Any]]],
    logger: Any,
) -> Dict[str, Any]:
    """Execute one LLM evolution review request with snapshot persistence and fail-open error capture."""
    base_url, api_key = get_cpa_client_config_fn()
    if not api_key:
        log_msg_fn("[AI Evolution] Error: CPA API Key not found, using fallback heuristics.")
        return {}

    effective_evolution_system, effective_evolution_user, now_bj_str, _audit = compose_prompts_fn(
        closed_trades, existing_memory_md=existing_memory_md, timestamp_str=timestamp_str
    )
    request_user_prompt = str(effective_evolution_user)
    if repair_hint:
        request_user_prompt = f"{request_user_prompt}\n\n{repair_hint}"
    try:
        snapshot = (
            f"【SYSTEM PROMPT】:\n{effective_evolution_system.strip()}\n\n"
            f"{'=' * 70}\n【USER PROMPT ({now_bj_str})】：\n{request_user_prompt.strip()}"
        )
        fd, temp_path = tempfile.mkstemp(prefix=".evolution-prompt-", suffix=".tmp", dir=data_dir)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(snapshot)
        os.replace(temp_path, last_prompt_file)
    except OSError as exc:
        logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)

    from astra_backend.config import load_llm_env

    _llm_env = load_llm_env()
    model_name = str(_llm_env["raw_model"])
    effort = str(_llm_env["reasoning_effort"])
    api_format = "openai_chat"
    thinking_timeout = max(90.0, float(_llm_env["thinking_timeout"]))
    execute_llm_request = None

    try:
        from astra_backend.evolution_config import load_evolution_config, resolve_evolution_llm_runtime
        from astra_backend.llm_manager import execute_llm_request as _exec

        evo_cfg = load_evolution_config()
        evo_runtime = resolve_evolution_llm_runtime(evo_cfg)
        if evo_runtime:
            model_name = evo_runtime.get("model") or model_name
            base_url = evo_runtime.get("base_url") or base_url
            api_key = evo_runtime.get("api_key") or api_key
            api_format = evo_runtime.get("api_format") or "openai_chat"
            effort = env_str("LLM_REASONING_EFFORT") or evo_runtime.get("reasoning_effort") or effort
            thinking_timeout = float(evo_runtime.get("thinking_timeout") or thinking_timeout)
        execute_llm_request = _exec
    except Exception:
        execute_llm_request = None

    if model_override:
        model_name = str(model_override)
        if execute_llm_request is not None:
            try:
                from astra_backend.llm_manager import resolve_model_runtime

                resolved_override = resolve_model_runtime(model_name)
                if resolved_override and resolved_override.get("model"):
                    base_url = resolved_override.get("base_url") or base_url
                    api_key = resolved_override.get("api_key") or api_key
                    api_format = resolved_override.get("api_format") or api_format
            except Exception as exc:
                logger.debug("Model override runtime lookup failed for %s: %s", model_name, exc)

    telemetry = telemetry_cls("self_improvement", model_name, str(effort), effective_evolution_system, request_user_prompt)
    try:
        t0 = time.time()
        log_msg_fn(
            f"🚀 正在调用自进化专属引擎 {model_name} ({api_format} / 思考上限 {thinking_timeout:.0f}s / 推理强度 {effort}) "
            "进行多维实战复盘与策略进化..."
        )
        raw_res = None
        content = ""
        if execute_llm_request:
            content, _, usage_dict, _ = execute_llm_request(
                messages=[
                    {"role": "system", "content": effective_evolution_system},
                    {"role": "user", "content": request_user_prompt},
                ],
                model=model_name,
                base_url=base_url,
                api_key=api_key,
                api_format=api_format,
                reasoning_effort=effort,
                temperature=0.2,
                response_format={"type": "json_object"},
                timeout=thinking_timeout,
            )
            raw_res = {"usage": usage_dict} if isinstance(usage_dict, dict) else {}
        else:
            payload: Dict[str, Any] = {
                "model": model_name,
                "messages": [
                    {"role": "system", "content": effective_evolution_system},
                    {"role": "user", "content": request_user_prompt},
                ],
                "temperature": 0.2,
                "response_format": {"type": "json_object"},
            }
            if effort not in ("none", "auto"):
                payload["reasoning_effort"] = effort
            req = urllib_request.Request(
                f"{base_url}/chat/completions",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
            )
            with urllib_request.urlopen(req, timeout=thinking_timeout) as resp:
                res = json.loads(resp.read().decode("utf-8"))
                content = res["choices"][0]["message"]["content"].strip()
                raw_res = res

        content = (content or "").strip()
        content, review_json = parse_review_json_fn(content=content)
        telemetry.finish("success", raw_res, output_chars=len(content))
        log_msg_fn(f"✅ AI 大脑认知复盘完成 (耗时 {round(time.time() - t0, 2)}s)")
        return review_json
    except Exception as e:
        telemetry.finish("failed", error=e)
        log_msg_fn(f"Error in LLM evolution review: {e}")
        return {"__llm_error__": f"{type(e).__name__}: {e}"}
