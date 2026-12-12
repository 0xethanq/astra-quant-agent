"""Agent 对话编排主循环：SSE 流式推演、多轮工具调用与变更提案收集落库。"""
from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, AsyncIterator, Dict, List, Optional

from astra_backend.agent.config import load_agent_config, resolve_agent_llm_runtime
from astra_backend.agent.llm_stream import stream_llm_turn
from astra_backend.agent.store import AgentStore
from astra_backend.agent.tools_read import READ_TOOL_SCHEMAS, build_state_summary, execute_read_tool
from astra_backend.agent.tools_trace import SHADOW_START_SCHEMA, execute_shadow_start_tool, is_shadow_start_tool
from astra_backend.agent.tools_verify import REPLAY_START_SCHEMA, VERIFY_TOOL_SCHEMAS, execute_verify_tool, is_verify_tool
from astra_backend.agent.tools_write import WRITE_TOOL_SCHEMAS, build_proposal_item, is_write_proposal_tool

MAX_HISTORY_MESSAGES = 24


def _effective_agent_locale(user_message: str = "", locale: Optional[str] = None) -> str:
    if re.search(r"[\u4e00-\u9fff]", user_message or ""):
        return "zh-CN"
    raw = str(locale or "").strip().lower()
    if raw.startswith("zh"):
        return "zh-CN"
    return "en-US"


def _build_system_prompt(is_superadmin: bool, locale: Optional[str] = None) -> str:
    zh = _effective_agent_locale(locale=locale) == "zh-CN"
    if zh:
        perm_note = (
            "当前操作者为超级管理员 (superadmin)：你可以生成变更提案卡片供其审批确认。"
            if is_superadmin
            else "当前操作者为普通只读管理员 (admin)：严禁生成或承诺写操作落地，仅提供只读诊断、复盘归因与预演建议。"
        )
    else:
        perm_note = (
            "Operator role: superadmin — you may generate structured proposal diff cards for explicit user confirmation."
            if is_superadmin
            else "Operator role: read-only admin — do NOT propose or promise configuration writes; provide diagnostics, attribution, and dry-run analysis only."
        )
    return (
        "You are AstraQuant's Quantitative Operations Copilot Agent, assisting operators with diagnostics, parameter deadlock audits, order-funnel tuning, and prompt engineering.\n\n"
        "[Core Rules (Strictly Enforced)]\n"
        "For full-day scanning, stale positions, low-confidence bottlenecks, or turnover tuning, always inspect read-only state first via get_risk_config, audit_strategy_conflicts, and diagnose_order_funnel, then build side-by-side diffs with propose_risk_update / propose_order_mode_update.\n"
        "1. Read-Only First & Honest Data: Before any diagnosis or recommendation, call read-only inspection tools (overview, ledger, factors, logs, risk, prompts, council, snapshots, diagnose_order_funnel, audit_strategy_conflicts, inspect_council_debates, inspect_order_execution_and_cancels). Report missing fields honestly; never fabricate metrics.\n"
        "2. Proposal-Only Governance: You have zero direct write permissions. Any config or ops action must go through propose_* tools so the operator explicitly confirms a structured Diff card.\n"
        "3. Prompt Editing Hygiene: Inspect get_prompt_library(include_content=true) before editing with propose_prompt_edit. NEVER modify or disable READONLY_OUTPUT_SCHEMA modules. Only clone/switch profiles when explicitly requested.\n"
        "4. Bundle Coherent Changes: Related adjustments (e.g. smart order mode + ATR/RR calibration + prompt refinement) can be emitted in the same turn and merged into one multi-item proposal card.\n"
        "5. Dry-Run & Backtest Verification: Run dry_run_decision_preview or backtest_risk_comparison when evaluating impact.\n"
        "6. Security Boundaries: Never read, echo, or modify exchange/LLM/notification API keys or webhooks, never switch DEMO/LIVE environments, never manually trigger trades/closes, and never manage admin credentials or full backup restores.\n"
        f"7. {perm_note}\n"
        "8. Strategy Workbench Flow: Trace losses via trace_cycle_decision / trace_trade_attribution, compare versions/replay arms with compare_strategy_versions / get_strategy_replay_attribution, draft hypotheses via propose_llm_strategy_version, optionally run start_shadow_comparison (superadmin), and stage releases/rollbacks via propose_strategy_activation / propose_strategy_rollback.\n"
        "9. Language Adaptation: Always respond concisely in the same language as the operator's latest message (English by default unless the user writes in another language such as Chinese), using clear Markdown tables, bullets, and exact parameter values."
    )


def _summarize_tool_result(tool_name: str, result: Dict[str, Any], locale: Optional[str] = None) -> str:
    zh = _effective_agent_locale(locale=locale) == "zh-CN"
    if isinstance(result, dict) and result.get("error"):
        return f"失败：{str(result['error'])[:80]}" if zh else f"Error: {str(result['error'])[:80]}"
    if is_write_proposal_tool(tool_name):
        title = result.get("title", tool_name)
        return f"已生成提案：{title}" if zh else f"Proposal staged: {title}"
    if tool_name == "get_trade_performance_and_ledger":
        cnt = result.get("total_closed_trades", 0)
        return f"已读取 {cnt} 笔平仓统计" if zh else f"Loaded stats for {cnt} closed trades"
    if tool_name == "get_risk_config":
        cnt = len(result.get("current_values") or {})
        return f"已读取 {cnt} 项风控参数" if zh else f"Loaded {cnt} risk parameters"
    if tool_name == "get_prompt_library":
        pid = result.get("inspected_profile_id", "")
        return f"已读取方案 {pid}" if zh else f"Loaded prompt profile {pid}"
    if tool_name == "diagnose_order_funnel":
        c, r = result.get("cycles_analyzed", 0), result.get("omitted_rate_pct", 0)
        return f"已统计 {c} 轮漏斗（遗漏率 {r}%）" if zh else f"Analyzed {c} cycles ({r}% omitted)"
    if tool_name == "audit_strategy_conflicts":
        st, cf = result.get("status", "ok"), len(result.get("conflicts") or [])
        return f"体检完成（状态 {st}，冲突 {cf} 项）" if zh else f"Audit {st} ({cf} conflicts)"
    if tool_name == "inspect_council_debates":
        cnt = len(result.get("council_rounds") or [])
        return f"已审阅 {cnt} 轮投委会记录" if zh else f"Reviewed {cnt} council rounds"
    if tool_name == "inspect_order_execution_and_cancels":
        mode, n = result.get("order_mode", "limit"), len(result.get("open_order_intents") or [])
        return f"模式 {mode}，在途意图 {n} 条" if zh else f"Mode {mode}, {n} open intents"
    if tool_name == "backtest_risk_comparison":
        return ("已完成历史 K 线回测对比" if zh else "Completed historical K-line backtest") if result.get("ok") else str(result.get("error") or ("回测不可用" if zh else "Backtest unavailable"))
    if tool_name == "dry_run_decision_preview":
        return ("已完成实景快照预演" if zh else "Completed live snapshot dry-run") if result.get("ok") else str(result.get("error") or ("预演失败" if zh else "Dry-run failed"))
    if tool_name == "start_strategy_replay":
        return (f"回测任务已启动 · {result['id']}" if zh else f"Replay job started · {result['id']}")
    if tool_name == "get_strategy_replay":
        return (f"回测状态 · {result['status']}" if zh else f"Replay status · {result['status']}")
    if tool_name == "trace_cycle_decision":
        if "cycles" in result:
            cnt = len(result.get("cycles") or [])
            return f"已查询决策链路（{cnt} 轮）" if zh else f"Inspected {cnt} decision cycles"
        return "已查询单轮决策链路" if zh else "Inspected single cycle trace"
    if tool_name == "trace_trade_attribution":
        if "position" in result:
            return "已读取单笔持仓全链路" if zh else "Loaded single position trace"
        cnt = result.get("total_closed", 0)
        return f"已归因 {cnt} 笔平仓" if zh else f"Attributed {cnt} closed trades"
    if tool_name == "compare_strategy_versions":
        chg = (result.get("summary") or {}).get("field_changes", 0)
        return f"已完成版本对比（差异 {chg} 项）" if zh else f"Compared versions ({chg} field changes)"
    if tool_name == "get_strategy_replay_attribution":
        arms = len(result.get("arms") or [])
        return f"已解析回测归因（{arms} 臂）" if zh else f"Parsed replay attribution ({arms} arms)"
    if tool_name == "start_shadow_comparison":
        sid = (result.get("shadow") or {}).get("session_id", "")
        return f"影子会话已启动 · {sid}" if zh else f"Shadow run started · {sid}"
    return "已完成" if zh else "Done"


def _build_conversation_messages(
    history: List[Dict[str, Any]],
    is_superadmin: bool,
    proposals_by_id: Optional[Dict[str, Dict[str, Any]]] = None,
    locale: Optional[str] = None,
) -> List[Dict[str, Any]]:
    zh = _effective_agent_locale(locale=locale) == "zh-CN"
    msgs: List[Dict[str, Any]] = [{"role": "system", "content": _build_system_prompt(is_superadmin, locale=locale)}]
    prop_map = proposals_by_id or {}
    for row in history[-MAX_HISTORY_MESSAGES:]:
        role = str(row.get("role") or "user")
        if role not in ("user", "assistant"):
            continue
        content = str(row.get("content") or "").strip()
        if role == "assistant":
            notes: List[str] = []
            tcs = row.get("tool_calls") or []
            if isinstance(tcs, list) and tcs:
                parts = [f"{tc.get('name', '?')}->{tc.get('summary', tc.get('status', 'ok'))}" for tc in tcs[:6] if isinstance(tc, dict)]
                if parts:
                    lbl = "历史工具摘要" if zh else "Tool History"
                    notes.append(f"[{lbl}: " + "; ".join(parts) + "]")
            pids = row.get("proposal_ids") or []
            if isinstance(pids, list) and pids:
                p_notes = []
                for pid in pids[:3]:
                    p = prop_map.get(str(pid))
                    if p:
                        rb = ("(已回滚)" if zh else "(rolled back)") if p.get("rolled_back") else ""
                        p_notes.append(f"{pid}:{p.get('title', '')}[{p.get('status', '')}{rb}]")
                    else:
                        p_notes.append(str(pid))
                if p_notes:
                    lbl = "历史提案状态" if zh else "Proposal Status"
                    notes.append(f"[{lbl}: " + "; ".join(p_notes) + "]")
            if notes:
                content = f"{content}\n" + "\n".join(notes) if content else "\n".join(notes)
        if not content:
            continue
        msgs.append({"role": role, "content": content})
    return msgs


async def run_agent_chat(
    store: AgentStore,
    session_id: str,
    user_message: str,
    actor: str,
    is_superadmin: bool,
    model_override: Optional[str] = None,
    locale: Optional[str] = None,
) -> AsyncIterator[Dict[str, Any]]:
    """执行一次 Agent 对话流：持续 yield SSE 事件直到 done 或 error。"""
    eff_locale = _effective_agent_locale(user_message=user_message, locale=locale)
    zh = eff_locale == "zh-CN"
    session = store.get_session(session_id)
    if not session:
        yield {"type": "error", "error": "会话不存在或已被删除" if zh else "Agent session not found or deleted."}
        return

    clean_msg = (user_message or "").strip()
    if not clean_msg:
        yield {"type": "error", "error": "输入消息不能为空" if zh else "Message cannot be empty."}
        return

    existing_history = store.list_messages(session_id, limit=200)
    if not existing_history and session.get("title") in ("新会话", "New Session", ""):
        auto_title = clean_msg.replace("\n", " ")[:28] + ("..." if len(clean_msg) > 28 else "")
        store.rename_session(session_id, title=auto_title)
        yield {"type": "session_updated", "session": store.get_session(session_id)}

    store.append_message(session_id, role="user", content=clean_msg)
    full_history = store.list_messages(session_id, limit=200)
    proposals_by_id = {p["id"]: p for p in store.list_proposals(session_id)}
    messages = _build_conversation_messages(full_history, is_superadmin, proposals_by_id=proposals_by_id, locale=eff_locale)

    agent_cfg = load_agent_config()
    eff_override = (model_override or "").strip() or (
        session.get("model_id") if session.get("model_id") and session.get("model_id") != "auto" else None
    )
    try:
        runtime = resolve_agent_llm_runtime(agent_cfg, model_override=eff_override)
    except Exception as exc:
        err_msg = str(exc)
        store.append_message(session_id, role="assistant", content=(f"⚠️ 模型未就绪：{err_msg}" if zh else f"Model unavailable: {err_msg}"))
        yield {"type": "error", "error": err_msg}
        return

    tools = [*READ_TOOL_SCHEMAS, *VERIFY_TOOL_SCHEMAS]
    if is_superadmin:
        tools.extend([*WRITE_TOOL_SCHEMAS, REPLAY_START_SCHEMA, SHADOW_START_SCHEMA])

    max_rounds = int(agent_cfg.get("max_tool_rounds") or 8)
    collected_text: List[str] = []
    collected_reasoning: List[str] = []
    tool_trace: List[Dict[str, Any]] = []
    pending_items: List[Dict[str, Any]] = []
    last_usage: Dict[str, Any] = {}

    for _round_idx in range(max_rounds):
        round_text: List[str] = []
        round_calls: List[Dict[str, Any]] = []
        round_error: Optional[str] = None

        async for ev in stream_llm_turn(runtime, messages, tools, temperature=0.2):
            etype = ev.get("type")
            if etype == "reasoning_delta":
                txt = str(ev.get("text") or "")
                collected_reasoning.append(txt)
                yield {"type": "reasoning_delta", "text": txt}
            elif etype == "text_delta":
                txt = str(ev.get("text") or "")
                round_text.append(txt)
                collected_text.append(txt)
                yield {"type": "text_delta", "text": txt}
            elif etype == "tool_calls":
                round_calls = list(ev.get("calls") or [])
            elif etype == "usage":
                if isinstance(ev.get("usage"), dict):
                    last_usage = dict(ev["usage"])
            elif etype == "error":
                round_error = str(ev.get("error") or ("未知推演错误" if zh else "Unknown inference error"))

        if round_error:
            if not collected_text:
                collected_text.append((f"⚠️ 推演中断：{round_error}" if zh else f"Inference interrupted: {round_error}"))
            store.append_message(
                session_id,
                role="assistant",
                content="".join(collected_text),
                reasoning="".join(collected_reasoning),
                tool_calls=tool_trace,
                usage=last_usage,
            )
            yield {"type": "error", "error": round_error}
            return

        if not round_calls:
            break

        messages.append({
            "role": "assistant",
            "content": "".join(round_text),
            "tool_calls": round_calls,
        })

        for call in round_calls:
            cid = str(call.get("id") or "")
            cname = str(call.get("name") or "")
            cargs = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
            yield {"type": "tool_start", "id": cid, "name": cname, "arguments": cargs}

        async def _run_read_or_verify(call_item: Dict[str, Any]) -> tuple[str, Dict[str, Any], int]:
            cname = str(call_item.get("name") or "")
            cargs = call_item.get("arguments") if isinstance(call_item.get("arguments"), dict) else {}
            t0 = time.perf_counter()
            try:
                if cname in {"start_strategy_replay", "start_shadow_comparison"} and not is_superadmin:
                    raise ValueError("需要超级管理员权限才能执行该操作")
                if is_shadow_start_tool(cname):
                    res = await asyncio.to_thread(execute_shadow_start_tool, cname, cargs, actor=actor)
                elif is_verify_tool(cname):
                    res = await asyncio.to_thread(execute_verify_tool, cname, cargs)
                else:
                    res = await asyncio.to_thread(execute_read_tool, cname, cargs)
                return "ok", res, int((time.perf_counter() - t0) * 1000)
            except Exception as exc:
                return "error", {"ok": False, "error": str(exc)}, int((time.perf_counter() - t0) * 1000)

        read_indices = [
            idx for idx, c in enumerate(round_calls)
            if not is_write_proposal_tool(str(c.get("name") or ""))
        ]
        read_outcomes: Dict[int, tuple[str, Dict[str, Any], int]] = {}
        if read_indices:
            gathered = await asyncio.gather(*(_run_read_or_verify(round_calls[i]) for i in read_indices))
            for idx, outcome in zip(read_indices, gathered):
                read_outcomes[idx] = outcome

        for idx, call in enumerate(round_calls):
            cid = str(call.get("id") or "")
            cname = str(call.get("name") or "")
            cargs = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}

            if idx in read_outcomes:
                status, result_obj, duration_ms = read_outcomes[idx]
            else:
                t0 = time.perf_counter()
                status = "ok"
                try:
                    if not is_superadmin:
                        raise PermissionError("仅超级管理员 (superadmin) 允许发起策略变更提案" if zh else "Only superadmins may stage policy change proposals.")
                    item = await asyncio.to_thread(build_proposal_item, cname, cargs)
                    pending_items.append(item)
                    result_obj = {
                        "ok": True,
                        "proposal_item_created": item["id"],
                        "title": item["title"],
                        "high_risk": item["high_risk"],
                        "required_phrase": item["required_phrase"],
                        "diff": item["diff"],
                    }
                except Exception as exc:
                    status = "error"
                    result_obj = {"ok": False, "error": str(exc)}
                duration_ms = int((time.perf_counter() - t0) * 1000)

            summary = _summarize_tool_result(cname, result_obj, locale=eff_locale)
            serialized = json.dumps(result_obj, ensure_ascii=False, default=str)
            preview = serialized[:300] + ("..." if len(serialized) > 300 else "")
            tool_trace.append({
                "id": cid,
                "name": cname,
                "arguments": cargs,
                "status": status,
                "summary": summary,
                "duration_ms": duration_ms,
                "result_preview": preview,
            })
            yield {
                "type": "tool_result",
                "id": cid,
                "name": cname,
                "status": status,
                "summary": summary,
                "duration_ms": duration_ms,
                "result_preview": preview,
            }

            if len(serialized) > 24000:
                serialized = serialized[:24000] + "...(truncated)"
            messages.append({
                "role": "tool",
                "tool_call_id": cid,
                "tool_name": cname,
                "content": serialized,
            })

    proposal_ids: List[str] = []
    created_proposal: Optional[Dict[str, Any]] = None
    if pending_items:
        if len(pending_items) == 1:
            prop_title = str(pending_items[0].get("title") or ("策略变更提案" if zh else "Policy Change Proposal"))
        else:
            prop_title = f"联动变更提案（共 {len(pending_items)} 项）" if zh else f"Bundled Proposal ({len(pending_items)} items)"
        prop_summary = ("；" if zh else "; ").join(str(i.get("title") or "") for i in pending_items)[:240]
        created_proposal = store.create_proposal(
            session_id=session_id,
            title=prop_title,
            items=pending_items,
            summary=prop_summary,
            actor=actor,
        )
        proposal_ids.append(created_proposal["id"])
        yield {"type": "proposal", "proposal": created_proposal}

    final_content = "".join(collected_text).strip()
    if not final_content and created_proposal is not None:
        final_content = (
            f"已为你生成变更提案「{created_proposal['title']}」，请核对下方 Diff 详情后勾选确认应用。"
            if zh
            else f"Proposal \"{created_proposal['title']}\" generated. Review the diff below and confirm to apply."
        )
        yield {"type": "text_delta", "text": final_content}

    saved_msg = store.append_message(
        session_id,
        role="assistant",
        content=final_content,
        reasoning="".join(collected_reasoning),
        tool_calls=tool_trace,
        proposal_ids=proposal_ids,
        usage=last_usage,
    )

    try:
        state_summary = await asyncio.to_thread(build_state_summary)
    except Exception:
        state_summary = None

    yield {
        "type": "done",
        "message": saved_msg,
        "proposal": created_proposal,
        "state_summary": state_summary,
    }
