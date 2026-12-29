"""Strategy P reversible prompt profile builder and offline paired A vs P comparator."""
from __future__ import annotations

from collections import Counter, defaultdict
import copy
import hashlib
import json
from pathlib import Path
from typing import Any, Callable, Optional

from astra_backend.brain.portfolio_v2 import (
    PORTFOLIO_V2_SCHEMA_VERSION,
    build_portfolio_v2_json_schema,
    validate_and_normalize_portfolio_plan_v2,
)

from .evidence import CORE, SIDES, classify, timing_issue
from .report import _index_instruments, _snapshot
from .repository import LOCAL, archive

STRATEGY_P_PROFILE_ID = "direction_review_p_v1"
STRATEGY_P_VERSION = "direction_review_p_v1.0"

PROMPT_P_CORE_DIRECTIVE = (
    "【方向复核与多周期证据优先级（策略 P 核心指令）】\n"
    "1. 先判断当前最有力的多头、空头和等待理由，再决定是否开仓。\n"
    "2. 4H 仅表示长期市场背景与风险边界，1H 说明近期方向结构是否仍然成立，15m 收盘用来确认入场触发。\n"
    "3. 风险基调（RISK_ON/RISK_OFF）、4H 广度与同源 4H 趋势评分同源，只能算作一类背景证据，严禁重复计票叠加置信度。\n"
    "4. 在寻找支持原方向的证据前，必须先找出能够推翻原方向的事实，再判断当前反向运动属于正常回调还是结构破坏。\n"
    "5. 当 1H 结构与四币实时 VWAP 广度同时反对原方向，或交易成立依赖未来价格确认时，必须输出 WAIT 并给出可验证的 entry_watches 观察条件。\n"
    "6. 不得用抬高置信度代替尚未出现的 15m 收盘确认；不得为了平衡多空数量强行反手；逆势权限仍严格遵守既有风控门槛。"
)

_ABSOLUTE_PHRASE_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    (
        "① 4H 宏观结构定方向（BULL 只寻回踩低吸或下方限价埋伏 / BEAR 只寻反弹高空或上方限价埋伏 / RANGE 做边缘均值回归）；",
        "① 4H 仅提供长期趋势背景与风险上限（不得单独裁决方向；须结合 1H 结构与实时四币 VWAP 广度验证原趋势是否仍然成立，存疑则 WAIT 并设观察条件）；",
    ),
    (
        "（减速不等于反转：顺 4H 主趋势中 1H MACD 柱收缩是打折买点而不是离场信号）",
        "（须区分正常回调与结构破坏：当 1H 动能反向且四币实时广度同步反对时，禁止将反向运动直接解释为打折回踩，须等待 15m 收盘确认）",
    ),
    (
        "P1 方向与时机证据（最高权重）：慢速 4H 宏观方向锚 + 1H 均值回归/回调时机（T4/T3）+ 横截面 24H 残差：",
        "P1 多周期独立证据分层（禁止同源重复计票）：4H 长期背景 + 1H 当前结构有效性 + 四币实时 VWAP 广度 + 15m 收盘触发确认：",
    ),
    (
        "▍全覆盖与体制识别（以慢速 4H EMA21/EMA55 宏观趋势为方向锚）：",
        "▍全覆盖与体制识别（4H 为背景、1H 定当前结构有效性、15m 定入场确认）：",
    ),
)


def verify_p_binding(profile_id: str, profile: dict | None, rendered: str | None = None) -> None:
    """A P version must never silently execute the baseline or an incomplete pipeline."""
    if profile_id != STRATEGY_P_PROFILE_ID:
        return
    text = rendered if rendered is not None else (profile or {}).get("trading_system", "")
    if (not profile or profile.get("id") != profile_id
            or PROMPT_P_CORE_DIRECTIVE not in str(text) or "打折买点" in str(text)):
        raise ValueError("Direction review P prompt is missing or inconsistent")


def _sha256_short(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _rewrite_text_for_p(text: str, *, prepend_directive: bool = False) -> str:
    out = str(text or "")
    for old, new in _ABSOLUTE_PHRASE_REPLACEMENTS:
        out = out.replace(old, new)
    if prepend_directive and PROMPT_P_CORE_DIRECTIVE not in out:
        out = f"{PROMPT_P_CORE_DIRECTIVE}\n\n{out}"
    return out


def build_prompt_p_profile(base_profile: dict[str, Any]) -> dict[str, Any]:
    """Construct a standalone, reversible Strategy P prompt profile without mutating `base_profile`."""
    if not isinstance(base_profile, dict):
        raise ValueError("base_profile must be a dict")
    prof = copy.deepcopy(base_profile)
    prof["id"] = STRATEGY_P_PROFILE_ID
    prof["name"] = "方向复核对照策略 P（多周期去偏·确认优先）"
    prof["base_profile_id"] = str(base_profile.get("id") or "unknown")
    prof["strategy_version"] = STRATEGY_P_VERSION

    sys_text = _rewrite_text_for_p(prof.get("trading_system") or "", prepend_directive=True)
    usr_text = _rewrite_text_for_p(prof.get("trading_user") or "", prepend_directive=False)
    usr_addon = (
        "\n【方向复核 P 组提醒】对每个标的先列出反方推翻证据，再评估做多/做空/WAIT；"
        "4H/风险基调/趋势分同源仅计一票；若需等待企稳确认请输出 WAIT 与 entry_watches。"
    )
    if usr_addon.strip() not in usr_text:
        usr_text = usr_text + "\n" + usr_addon

    prof["trading_system"] = sys_text
    prof["trading_user"] = usr_text

    pipelines = prof.get("pipelines")
    if isinstance(pipelines, dict):
        for slot in ("trading_system", "trading_user"):
            blocks = pipelines.get(slot)
            if isinstance(blocks, list):
                for block in blocks:
                    if isinstance(block, dict) and not block.get("locked") and isinstance(block.get("content"), str):
                        block["content"] = _rewrite_text_for_p(block["content"], prepend_directive=False)
                if slot == "trading_system":
                    blocks.insert(0, {
                        "id": "direction-review-p-core",
                        "title": "方向复核策略 P 核心指令",
                        "content": PROMPT_P_CORE_DIRECTIVE,
                        "enabled": True,
                        "locked": False,
                        "source": "experiment_p",
                    })

    prof["system_prompt_hash"] = _sha256_short(sys_text)
    prof["user_prompt_hash"] = _sha256_short(usr_text)
    return prof


def select_stratified_cycles(
    root: Path,
    venue: str,
    start: int,
    end: int,
    *,
    max_cycles: int = 24,
) -> list[dict[str, Any]]:
    """Select a deterministic stratified sample across conflict groups (both/1h/breadth/none)."""
    from datetime import datetime
    from decimal import Decimal

    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    with archive(root, venue, start, end) as (cycles, _fills, _account):
        for record in cycles:
            plan = json.loads(record["plan_json"], parse_float=Decimal)
            if "shared_signal" in plan:
                continue
            snapshot = _snapshot(record, venue)
            rows = snapshot["instruments"]
            instruments = _index_instruments(row["instId"] for row in rows)
            by_id = {row["instId"]: row for row in rows}
            pool = {base: by_id[inst] for base, inst in instruments.items()}
            as_of = int(record["as_of_ms"])
            completed = int(record["created_ms"])
            if timing_issue(pool, as_of, completed):
                continue

            decisions = plan.get("decisions") or {}
            decisions_idx = _index_instruments(decisions)
            dominant = "none"
            for symbol in CORE:
                inst = decisions_idx.get(symbol)
                dec = decisions.get(inst) if inst else None
                side = SIDES.get((dec or {}).get("action"))
                if side:
                    ev = classify(pool, symbol, side)
                    if ev.group == "both":
                        dominant = "both"
                        break
                    if ev.group in ("breadth", "1h") and dominant == "none":
                        dominant = ev.group
            day = datetime.fromtimestamp(completed // 1000, LOCAL).date().isoformat()
            buckets[dominant].append({
                "cycle_id": record["cycle_id"],
                "as_of_ms": as_of,
                "completed_ms": completed,
                "day_bjt": day,
                "dominant_group": dominant,
                "snapshot": snapshot,
                "archived_plan": plan,
                "pool": pool,
            })

    selected: list[dict[str, Any]] = []
    order = ("both", "breadth", "1h", "none")
    per_bucket = max(1, max_cycles // len(order))
    for key in order:
        items = buckets.get(key) or []
        if not items:
            continue
        if len(items) <= per_bucket:
            selected.extend(items)
        else:
            step = len(items) / per_bucket
            selected.extend(items[int(i * step)] for i in range(per_bucket))
    selected.sort(key=lambda r: (r["completed_ms"], r["cycle_id"]))
    return selected[:max_cycles]


def _summarize_arm_decisions(records: list[dict[str, Any]]) -> dict[str, Any]:
    raw_counts: Counter = Counter()
    norm_counts: Counter = Counter()
    gate_reasons: Counter = Counter()
    by_group: dict[str, Counter] = defaultdict(Counter)
    conf_by_group: dict[str, list[float]] = defaultdict(list)
    watches_proposed = 0

    for row in records:
        raw_act = str(row["raw_action"])
        norm_act = str(row["normalized_action"])
        grp = str(row["group"])
        raw_counts[raw_act] += 1
        norm_counts[norm_act] += 1
        by_group[grp][f"raw:{raw_act}"] += 1
        by_group[grp][f"norm:{norm_act}"] += 1
        if row.get("gate_reason"):
            gate_reasons[str(row["gate_reason"])] += 1
        if row.get("watch_count"):
            watches_proposed += int(row["watch_count"])
        if norm_act in ("BUY_LONG", "SELL_SHORT") and row.get("confidence") is not None:
            conf_by_group[grp].append(float(row["confidence"]))

    avg_conf = {
        g: round(sum(vals) / len(vals), 2)
        for g, vals in conf_by_group.items()
        if vals
    }
    return {
        "raw_actions": dict(raw_counts),
        "normalized_actions": dict(norm_counts),
        "gate_reasons": dict(gate_reasons),
        "watches_proposed": watches_proposed,
        "by_conflict_group": {g: dict(c) for g, c in by_group.items()},
        "avg_entry_confidence_by_group": avg_conf,
    }


def run_paired_prompt_comparison(
    *,
    cycles: list[dict[str, Any]],
    base_profile: dict[str, Any],
    llm_call_fn: Optional[Callable[..., dict[str, Any]]] = None,
    max_calls: int = 20,
    max_cost_usd: float = 1.0,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run paired A (baseline prompt) vs P (Strategy P prompt) on identical frozen snapshots."""
    p_profile = build_prompt_p_profile(base_profile)
    sys_a = str(base_profile.get("trading_system") or "")
    sys_p = str(p_profile.get("trading_system") or "")
    hash_a = _sha256_short(sys_a)
    hash_p = _sha256_short(sys_p)

    if dry_run:
        return {
            "mode": "dry_run",
            "selected_cycles": len(cycles),
            "by_dominant_group": dict(Counter(c["dominant_group"] for c in cycles)),
            "baseline_profile_id": str(base_profile.get("id") or "baseline"),
            "baseline_system_hash": hash_a,
            "candidate_profile_id": p_profile["id"],
            "candidate_system_hash": hash_p,
            "budget": {"max_calls": int(max_calls), "max_cost_usd": float(max_cost_usd)},
            "estimated_paired_calls": len(cycles) * 2,
        }

    if not callable(llm_call_fn):
        raise ValueError("llm_call_fn is required when dry_run=False")

    calls_made = 0
    cost_used = 0.0
    budget_halted = False
    arm_rows: dict[str, list[dict[str, Any]]] = {"A": [], "P": []}
    paired_cycles = 0

    for item in cycles:
        if calls_made + 2 > max_calls or cost_used >= max_cost_usd:
            budget_halted = True
            break
        snapshot = item["snapshot"]
        pool = item["pool"]
        rows = snapshot.get("instruments") or []
        inst_ids = [str(r["instId"]) for r in rows if isinstance(r, dict) and r.get("instId")]
        schema = build_portfolio_v2_json_schema(inst_ids)
        user_payload = json.dumps({
            "canonical_snapshot": snapshot,
            "risk_budget": {"min_rr": 1.4, "max_leverage": 5, "min_leverage": 2},
        }, ensure_ascii=False, default=str)

        for arm_name, sys_prompt, prof_id in (
            ("A", sys_a, str(base_profile.get("id") or "baseline")),
            ("P", sys_p, p_profile["id"]),
        ):
            raw_resp = llm_call_fn(
                arm=arm_name,
                profile_id=prof_id,
                system_prompt=sys_prompt,
                user_prompt=user_payload,
                response_format={
                    "type": "json_schema",
                    "json_schema": {"name": "portfolio_plan_v2", "strict": False, "schema": schema},
                },
                cycle_id=item["cycle_id"],
            )
            calls_made += 1
            if isinstance(raw_resp, tuple) and len(raw_resp) == 2 and isinstance(raw_resp[1], dict):
                parsed_raw, usage = raw_resp
                cost_used += float(usage.get("cost_usd") or 0.0)
            else:
                parsed_raw = raw_resp if isinstance(raw_resp, dict) else {}

            raw_decs = parsed_raw.get("decisions") if isinstance(parsed_raw.get("decisions"), dict) else {}
            norm_plan, _errors = validate_and_normalize_portfolio_plan_v2(
                parsed_raw,
                packages=rows,
                active_inst_ids=set(),
                usdt_available=10_000.0,
                min_leverage=2,
                max_leverage=5,
                min_net_rr=1.4,
                strict_v2=False,
            )
            norm_decs = norm_plan.get("decisions") if isinstance(norm_plan.get("decisions"), dict) else {}
            for base, inst_id in _index_instruments(inst_ids).items():
                raw_d = raw_decs.get(inst_id) if isinstance(raw_decs.get(inst_id), dict) else {}
                norm_d = norm_decs.get(inst_id) if isinstance(norm_decs.get(inst_id), dict) else {}
                raw_act = str(raw_d.get("action") or "OMITTED").upper()
                norm_act = str(norm_d.get("action") or "WAIT").upper()
                eval_side = SIDES.get(raw_act) or SIDES.get(norm_act)
                if eval_side:
                    grp = classify(pool, base, eval_side).group
                else:
                    # Classify against archived plan direction when WAIT so conflict coverage is measurable.
                    arch_dec = (item["archived_plan"].get("decisions") or {}).get(inst_id) or {}
                    arch_side = SIDES.get(arch_dec.get("action"))
                    grp = classify(pool, base, arch_side).group if arch_side else "none"
                watches = raw_d.get("entry_watches")
                arm_rows[arm_name].append({
                    "cycle_id": item["cycle_id"],
                    "day_bjt": item["day_bjt"],
                    "symbol": base,
                    "group": grp,
                    "raw_action": raw_act,
                    "normalized_action": norm_act,
                    "gate_reason": norm_d.get("gate_reason") or "",
                    "confidence": norm_d.get("confidence"),
                    "watch_count": len(watches) if isinstance(watches, list) else 0,
                })
        paired_cycles += 1

    return {
        "mode": "paired_evaluation",
        "paired_cycles": paired_cycles,
        "calls_made": calls_made,
        "estimated_cost_usd": round(cost_used, 6),
        "budget_halted": budget_halted,
        "baseline_profile_id": str(base_profile.get("id") or "baseline"),
        "baseline_system_hash": hash_a,
        "candidate_profile_id": p_profile["id"],
        "candidate_system_hash": hash_p,
        "arm_A": _summarize_arm_decisions(arm_rows["A"]),
        "arm_P": _summarize_arm_decisions(arm_rows["P"]),
        "schema_version": PORTFOLIO_V2_SCHEMA_VERSION,
    }
