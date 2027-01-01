"""Strategy review evidence and confirmed account activation."""
from __future__ import annotations

import hashlib
import json
import re
from decimal import Decimal, InvalidOperation

from pydantic import BaseModel, ConfigDict, Field

from astra_backend.attribution.jobs import read_review_lab_job
from astra_backend.shadow_runner import get_shadow_report
from astra_backend.strategy_replay_jobs import read_review_job
from astra_backend.strategy_workbench import StrategyChanged, activate, diff_versions, get_version, list_versions


class Activation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: str | None
    review_id: str = Field(pattern="^[a-f0-9]{64}$")
    job_id: str | None = Field(default=None, pattern="^[a-f0-9]{32}$")
    lab_job_id: str | None = Field(default=None, pattern="^[a-f0-9]{32}$")
    version_id: str = Field(min_length=1)
    account_scope: str
    reason: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=4, max_length=64)
    move_previous_to_shadow: bool = False


def _pick(record: dict, *keys: str) -> dict:
    return {key: record.get(key) for key in keys}


def _version(version_id: str) -> dict:
    version = get_version(version_id)
    return {
        **_pick(version, "id", "name", "mode"),
        "source": _pick(version.get("source_meta") or {}, "package_id", "package_version", "signature_status"),
    }


def _shadow(account: str, candidate: str) -> dict | None:
    report = get_shadow_report(account) or {}
    runs = [
        row for row in [report, *(report.get("arms") or [])]
        if row.get("account_key") == account and row.get("candidate_version_id") == candidate
        and (row.get("cycles_evaluated") or 0) > 0 and (row.get("last_step_at_ms") or 0) > 0
    ]
    if not runs:
        return None
    latest = max(runs, key=lambda row: row["last_step_at_ms"])
    fwd_ai = latest.get("forward_ai_attribution")
    return {
        **_pick(latest, "session_id", "started_at_ms", "last_step_at_ms", "cycles_evaluated",
                "virtual_return_pct", "max_drawdown_pct", "divergence_count"),
        "recent_divergences": [
            _pick(row, "cycle", "instId", "shadow_action", "live_action")
            for row in (latest.get("recent_divergences") or [])[-10:]
        ],
        "forward_ai_attribution": (
            _pick(
                fwd_ai,
                "evidence_type",
                "settled_tracks_count",
                "open_tracks_count",
                "early_exit_count",
                "early_exit_net_impact_usdt",
                "reduce_count",
                "reduce_net_impact_usdt",
                "capital_guard_blocked_count",
                "capital_guard_net_impact_usdt",
                "gross_ai_impact_usdt",
                "actual_llm_cost_usd",
                "net_ai_value_usdt",
                "fail_closed_error_count",
                "budget_halted_count",
                "negative_ai_warning",
            )
            if isinstance(fwd_ai, dict)
            else None
        ),
    }


def _arm(row: dict) -> dict:
    usage = row.get("token_usage") or {}
    decs = row.get("decisions") or {}
    health = row.get("inference_health") or {}
    batches = int(health.get("attempted_batches") if "attempted_batches" in health else (decs.get("model_batches") or 0))
    failures = int(health.get("failed_batches") if "failed_batches" in health else (decs.get("model_failures") or 0))
    coverage = (
        float(health["inference_coverage_pct"])
        if health.get("inference_coverage_pct") is not None
        else (round((max(0, batches - failures) / batches) * 100.0, 2) if batches > 0 else 100.0)
    )
    return {
        **_pick(row, "version_id", "news_events_enabled"),
        **_pick(row.get("metrics") or {}, "total_return_pct", "max_drawdown_pct", "total_trades", "fees_usdt"),
        "estimated_cost_usd": usage.get("estimated_cost_usd"),
        "budget_halted": bool(usage.get("budget_halted") or health.get("budget_halted")),
        "model_batches": batches,
        "model_failures": failures,
        "inference_coverage_pct": coverage,
        "windows": [_pick(w, "test_start", "train_pct", "test_pct") for w in row.get("rolling_validation") or []],
    }


def _replay(account: str, base: str | None, candidate: str, job_id: str, gaps: list[str]) -> dict | None:
    job = read_review_job(job_id, account)
    report = job.get("report") or {}
    if job.get("status") != "completed" or not report:
        gaps.append("incomplete")
        return None
    if report.get("venue") != account.partition(":")[0]:
        gaps.append("venue")
        return None
    arms = [_arm(a) for a in report.get("arms", []) if a.get("version_id") in {base, candidate}]
    if not any(a["version_id"] == candidate for a in arms):
        gaps.append("candidate")
        return None
    if base and not any(a["version_id"] == base for a in arms):
        gaps.append("baseline")
    news = {a["news_events_enabled"] for a in arms}
    if len(news) != 1 or None in news:
        gaps.append("news")
    symbols = report.get("symbols") or []
    manifest = report.get("market_manifest") or {}
    fingerprints = {symbol: manifest.get(symbol, {}).get("sha256") for symbol in symbols}
    if not symbols or not all(re.fullmatch("[a-f0-9]{64}", value or "") for value in fingerprints.values()):
        gaps.append("market")
    request = job.get("request") or {}
    if not request.get("start") or not request.get("end") or (
        report.get("data_from"), report.get("data_until_exclusive")
    ) != (request["start"], request["end"]):
        gaps.append("dates")
    costs = report.get("cost_model") or {}
    profile = _pick(costs.get("default") or {}, "maker_fee_bps", "taker_fee_bps", "slippage_bps", "stop_slippage_bps")
    if None in profile.values():
        gaps.append("costs")
    if any(not a["windows"] for a in arms):
        gaps.append("windows")
    if any(not a["total_trades"] for a in arms):
        gaps.append("trades")
    if (report.get("budget_usage") or {}).get("budget_halted") or any(a.get("budget_halted") for a in arms):
        gaps.append("llm_budget_halted")
    if any((a.get("model_batches") or 0) > 0 and float(a.get("inference_coverage_pct") or 0.0) < 95.0 for a in arms):
        gaps.append("llm_incomplete")
    return {
        "job_id": job_id, "arms": arms, "fingerprints": fingerprints,
        **_pick(report, "data_from", "data_until_exclusive"),
        "costs": {"source": costs.get("source"), **profile},
    }


_REPLAY_BLOCKS = {"venue", "candidate", "market", "dates", "costs", "incomplete",
                  "llm_budget_halted", "llm_incomplete"}
_HARD_REJECT_GAPS = _REPLAY_BLOCKS | {
    "ai_lab_incomplete", "ai_lab_candidate", "ai_lab_budget_halted", "ai_lab_low_coverage",
    "live_requires_evidence",
}


def _build_review_verdict(
    *,
    gaps: list[str],
    replay: dict | None,
    shadow: dict | None,
    baseline: dict | None,
    account_mode: str = "demo",
) -> dict:
    hard_blocks = [g for g in gaps if g in _HARD_REJECT_GAPS]
    if hard_blocks:
        status = "reject"
    elif gaps:
        status = "needs_evidence"
    else:
        status = "ready_for_confirmation"

    fwd = (shadow or {}).get("forward_ai_attribution") if isinstance(shadow, dict) else None
    checklist = [
        {
            "key": "replay",
            "status": "fail" if any(g in _REPLAY_BLOCKS for g in gaps) else ("missing" if replay is None else ("warn" if any(g in {"baseline", "windows", "trades", "news", "llm_budget_halted", "llm_incomplete"} for g in gaps) else "pass")),
        },
        {
            "key": "shadow",
            "status": "missing" if shadow is None else ("warn" if any(g in {"shadow_llm_budget_halted", "forward_ai_negative_net_value"} for g in gaps) else "pass"),
        },
        {
            "key": "forward_ai",
            "status": (
                "missing"
                if not isinstance(fwd, dict) or int(fwd.get("settled_tracks_count") or 0) == 0
                else ("warn" if fwd.get("negative_ai_warning") else "pass")
            ),
        },
        {
            "key": "baseline",
            "status": "pass" if baseline is not None else "warn",
        },
    ]
    return {
        "status": status,
        "environment_policy": "live_strict" if account_mode == "live" else "demo_permissive",
        "blocking_gaps": hard_blocks,
        "evidence_gaps": [g for g in gaps if g not in _HARD_REJECT_GAPS],
        "checklist": checklist,
        "profitability_note": "Review status checks evidence completeness and safety only; it does not certify future profitability.",
    }


def _ai_lab(account: str, candidate: str, lab_job_id: str, gaps: list[str]) -> dict | None:
    job = read_review_lab_job(lab_job_id, account)
    report = job.get("report") or {}
    if job.get("status") != "completed" or report.get("attribution_schema") not in (2, 3):
        gaps.append("ai_lab_incomplete")
        return None
    if (report.get("account_scope") != account or report.get("venue") != account.partition(":")[0]
            or str(report.get("version_id") or "") != candidate):
        gaps.append("ai_lab_candidate")
        return None
    attr = (report.get("attributions") or {}).get("ai_full") or {}
    health = attr.get("inference_health") or {}
    try:
        net = Decimal(str(attr.get("net_ai_value_usdt")))
        cost = Decimal(str(attr.get("actual_llm_cost_usd")))
    except InvalidOperation:
        gaps.append("ai_lab_incomplete")
        return None
    if not net.is_finite() or not cost.is_finite() or cost < 0:
        gaps.append("ai_lab_incomplete")
        return None
    if health.get("budget_halted") or (report.get("budget_usage") or {}).get("budget_halted"):
        gaps.append("ai_lab_budget_halted")
    if not health.get("attempted_batches") or not 95 <= float(health.get("inference_coverage_pct") or 0) <= 100:
        gaps.append("ai_lab_low_coverage")
    blind = report.get("blind_audit") or {}
    if blind and not blind.get("compared_reviews"):
        gaps.append("ai_lab_no_blind_sample")
    verdict = "negative_net_value" if net < 0 else ("positive_net_value" if net > 0 else "zero_net_value")
    if net < 0:
        gaps.append("ai_lab_negative_net_value")
    if blind.get("contamination_warning"):
        gaps.append("ai_lab_contamination_warning")
    return {
        "job_id": lab_job_id,
        "verdict": verdict,
        "net_ai_value_usdt": str(net),
        "actual_llm_cost_usd": str(cost),
        "replay_equivalent_cost_usd": attr.get("replay_equivalent_cost_usd"),
        "usable": not any(g.startswith("ai_lab_") and g in _HARD_REJECT_GAPS for g in gaps),
        "paired_weekly_bootstrap_utc_95ci": (attr.get("statistical_rigor") or {}).get("paired_weekly_bootstrap_utc_95ci"),
        "inference_coverage_pct": health.get("inference_coverage_pct"),
        "contamination_warning": bool(blind.get("contamination_warning")),
    }


def _cloud_target(row: dict, *keys: str) -> bool:
    for key in keys:
        if key in row:
            try:
                price = Decimal(str(row[key] or 0))
                return price.is_finite() and price > 0
            except InvalidOperation:
                return False
    return False


def build_handoff_preview(
    account: str,
    candidate_version: dict,
    *,
    baseline_version_id: str | None = None,
) -> dict:
    """Build read-only pre-publish in-flight position handoff and rollback guidance preview."""
    handoff_mode = str(candidate_version.get("position_handoff") or "isolate_legacy")
    from astra_backend.dashboard_cache import handoff_positions

    rows = handoff_positions(account)
    open_positions = []
    unprotected_count = 0
    unknown_count = 0
    for row in rows or ():
        inst_id = str(row.get("instId") or row.get("symbol") or "").strip()
        if not inst_id:
            rows = None
            open_positions.clear()
            break
        readable = row.get("protectionReadable") is not False
        has_sl = _cloud_target(row, "exchangeSl", "slTriggerPx", "sl_trigger_px", "stopLoss") if readable else None
        has_tp = _cloud_target(row, "exchangeTp", "tpTriggerPx", "tp_trigger_px", "takeProfit") if readable else None
        status = row.get("protectionStatus")
        # Current snapshots carry the dashboard's pre-rounding SL verdict. Legacy rows only had trigger prices.
        covered = row.get("stopCoverageVerified", has_sl)
        if not readable or covered is None or status in {"unknown", "unknown_stale", "verification_stale"}:
            unknown_count += 1
        elif not has_sl or not covered or status == "unprotected":
            unprotected_count += 1
        open_positions.append({
            "inst_id": inst_id,
            "pos_side": str(row.get("posSide") or row.get("side") or "net"),
            "notional_usdt": row.get("notionalUsd") or row.get("notional_usdt"),
            "has_cloud_sl": has_sl,
            "has_cloud_tp": has_tp,
        })

    is_first_activation = baseline_version_id is None
    behavior_summary = (
        "接管在途持仓（adopt_existing）：下一周期由新 AI 策略统一评估现有持仓的减仓、移损与平仓。"
        if handoff_mode == "adopt_existing"
        else "隔离在途持仓（isolate_legacy）：新策略仅对新开仓生效，现有持仓保持原保护单，不会因版本切换触发自动平仓。"
    )
    rollback_note = (
        "首次版本激活：回滚将恢复至系统内置默认策略；回滚仅切换版本指针，绝不自动平仓或撤回已成交订单，在途仓位需由人工或云端保护单处理。"
        if is_first_activation
        else f"若需回滚，可一键切回上一生效版本（{baseline_version_id}）；回滚仅切换版本指针，不会自动平仓在途持仓。"
    )
    return {
        "account_scope": account,
        "position_handoff": handoff_mode,
        "open_positions_count": len(open_positions) if rows is not None else None,
        "unprotected_positions_count": unprotected_count if rows is not None and (unprotected_count or not unknown_count) else None,
        "unknown_protection_count": unknown_count if rows is not None else None,
        "open_positions": open_positions[:20],
        "behavior_summary": behavior_summary,
        "is_first_activation": is_first_activation,
        "rollback_target": baseline_version_id or "default(builtin)",
        "rollback_guidance": rollback_note,
        "auto_close_disabled": True,
    }


def strategy_review(account: str, candidate: str, job_id: str | None, *, lab_job_id: str | None = None) -> dict:
    state = list_versions(account)
    base = state["active_version"]
    raw_candidate = get_version(candidate)
    target = _version(candidate)
    diff = diff_versions(base, candidate) if base else None
    gaps = []
    replay = _replay(account, base, candidate, job_id, gaps) if job_id else None
    if not job_id:
        gaps.append("replay")
    shadow = _shadow(account, candidate)
    if not shadow:
        gaps.append("shadow")
    else:
        fwd = shadow.get("forward_ai_attribution") if isinstance(shadow.get("forward_ai_attribution"), dict) else {}
        if fwd.get("negative_ai_warning"):
            gaps.append("forward_ai_negative_net_value")
        if int(fwd.get("budget_halted_count") or 0) > 0:
            gaps.append("shadow_llm_budget_halted")
    account_mode = account.split(":", 2)[1] if account.count(":") >= 2 else "unknown"
    if account_mode == "live" and replay is None and shadow is None:
        gaps.append("live_requires_evidence")
    ai_lab = _ai_lab(account, candidate, lab_job_id, gaps) if lab_job_id else None
    baseline_meta = _version(base) if base else None
    verdict = _build_review_verdict(
        gaps=gaps, replay=replay, shadow=shadow, baseline=baseline_meta, account_mode=account_mode,
    )
    review = {
        "revision": state["review_revision"], "job_id": job_id,
        "account_scope": account, "baseline": baseline_meta, "candidate": target,
        "position_handoff": str(raw_candidate.get("position_handoff") or "isolate_legacy"),
        "diff": _pick(diff, "field_diffs", "risk_diffs", "summary") if diff else None,
        "replay": replay, "shadow": shadow, "gaps": gaps, "verdict": verdict,
    }
    if lab_job_id is not None:
        review["lab_job_id"] = lab_job_id
        review["ai_lab"] = ai_lab
    encoded = json.dumps(review, sort_keys=True, separators=(",", ":"), allow_nan=False)
    handoff_preview = build_handoff_preview(account, raw_candidate, baseline_version_id=base)
    return {
        **review,
        "review_id": hashlib.sha256(encoded.encode()).hexdigest(),
        "handoff_preview": handoff_preview,
    }


def activate_reviewed(account: str, candidate: str, *, expected: str | None, actor: str,
                      reason: str, job_id: str | None, review_id: str,
                      idempotency_key: str | None = None, lab_job_id: str | None = None,
                      move_previous_to_shadow: bool = False) -> dict:
    """Rebuild evidence outside the write lock. Commit the summary with the account transition."""
    if idempotency_key:
        # Handle network-timeout retry cleanly when the prior activation already succeeded.
        state = list_versions(account)
        matched = next(
            (h for h in state.get("activation_history") or [] if h.get("idempotency_key") == idempotency_key),
            None,
        )
        if matched is not None:
            prev_rev = (matched.get("review") or {}).get("review_id")
            if (matched.get("to_version") == candidate and prev_rev == review_id
                    and bool(matched.get("move_previous_to_shadow")) == move_previous_to_shadow):
                return {
                    "account": account,
                    "from_version": matched.get("from_version"),
                    "to_version": matched.get("to_version"),
                    "changed": False,
                    "idempotent_replay": True,
                }
            raise StrategyChanged("Idempotency key already used with different activation intent.")
    try:
        review = strategy_review(account, candidate, job_id, lab_job_id=lab_job_id)
    except (OSError, ValueError) as exc:
        raise StrategyChanged("Review unavailable. Refresh before publishing.") from exc
    if review["review_id"] != review_id:
        raise StrategyChanged("Review expired. Refresh before publishing.")
    if review["verdict"]["status"] == "reject":
        raise StrategyChanged("Review rejected: " + ", ".join(review["verdict"]["blocking_gaps"]))
    diff = review["diff"]
    if diff:
        review["diff"] = {
            "summary": diff["summary"],
            "fields": [row["field"] for row in diff["field_diffs"]],
            "risks": [row["key"] for row in diff["risk_diffs"]],
        }
    return activate(
        account, candidate, expected=expected, actor=actor, reason=reason,
        review=review, idempotency_key=idempotency_key, move_previous_to_shadow=move_previous_to_shadow,
    )
