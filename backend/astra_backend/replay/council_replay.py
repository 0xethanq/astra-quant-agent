"""Multi-seat Investment Committee (Council) V3 replay arbitration with per-seat caching."""
from __future__ import annotations

from collections import Counter
import hashlib
import json
import logging
from typing import Any, Callable, Mapping, Optional

from astra_backend.brain.veto import parse_v3_veto_response, uses_v3_council
from astra_backend.replay._shared import replay_attr
from astra_backend.replay.loader import _model_decisions

_logger = logging.getLogger(__name__)
_VERDICT_SEVERITY = {"APPROVE": 0, "REDUCE": 1, "VETO": 2}


def _prompt_hash(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()[:16]


def resolve_replay_council_config(version: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """Resolve effective council configuration for a V3 replay version (suite draft or local config)."""
    if str(version.get("mode") or "") != "candidate_portfolio_v3":
        return None
    from astra_backend.council_manager import load_council_config
    from astra_backend.strategy_suite import council_for_version

    try:
        local_cfg = load_council_config() or {}
    except Exception as exc:
        _logger.warning("Replay council config unavailable: %s", exc)
        local_cfg = {}
    eff = council_for_version(dict(version), local_cfg)
    if not uses_v3_council(version, eff or {}):
        return None
    roles = (eff or {}).get("roles")
    if not isinstance(roles, dict) or not roles:
        return None
    return eff


def _seat_runtime(seat: Mapping[str, Any], fallback_runtime: dict[str, Any], llm_call_fn: Optional[Callable]) -> dict[str, Any]:
    seat_model = str(seat.get("model_id") or "").strip()
    if llm_call_fn is not None:
        return {**fallback_runtime, "model": seat_model or fallback_runtime.get("model") or "injected-council-seat"}
    if not seat_model:
        return dict(fallback_runtime)
    from astra_backend.llm_manager import resolve_model_runtime

    resolved = resolve_model_runtime(seat_model)
    if isinstance(resolved, dict) and resolved.get("api_key"):
        return dict(resolved)
    return dict(fallback_runtime)


def _aggregate_weighted_fallback(
    seat_outputs: list[tuple[str, float, dict[str, Any]]],
    candidates: Any,
    reevals: Any,
) -> dict[str, Any]:
    """Deterministic conservative weighted arbitration fallback when CIO seat fails or is absent."""
    veto_by_key: dict[str, list[tuple[str, float, str]]] = {}
    pos_by_inst: dict[str, list[tuple[str, float, Any, str]]] = {}
    for seat_id, weight, raw in seat_outputs:
        parsed = parse_v3_veto_response(raw, candidates, open_positions=reevals, fail_closed=True)
        for key, rev in (parsed.get("veto_reviews") or {}).items():
            if rev.get("decision_source") == "fail_closed_error":
                continue
            veto_by_key.setdefault(key, []).append(
                (str(rev.get("verdict") or "VETO").upper(), max(0.1, float(weight)), f"{seat_id}:{rev.get('summary_reason', '')}")
            )
        for iid, prev in (parsed.get("position_reviews") or {}).items():
            pos_by_inst.setdefault(iid, []).append(
                (str(prev.get("verdict") or "HOLD").upper(), max(0.1, float(weight)), prev.get("reduce_pct"), f"{seat_id}:{prev.get('reason', '')}")
            )

    final_vetos: dict[str, dict[str, Any]] = {}
    for key, votes in veto_by_key.items():
        scores: Counter[str] = Counter()
        for verdict, w, _ in votes:
            scores[verdict] += w
        # Tie-breaker favors more conservative verdict (VETO > REDUCE > APPROVE)
        winner = max(scores.items(), key=lambda kv: (kv[1], _VERDICT_SEVERITY.get(kv[0], 2)))[0]
        reasons = [r for v, _, r in votes if v == winner][:2]
        final_vetos[key] = {"verdict": winner, "summary_reason": " | ".join(reasons)[:100]}

    final_pos: dict[str, dict[str, Any]] = {}
    for iid, votes in pos_by_inst.items():
        scores_p: Counter[str] = Counter()
        for verdict, w, _, _ in votes:
            scores_p[verdict] += w
        winner = max(scores_p.items(), key=lambda kv: kv[1])[0]
        matching = [item for item in votes if item[0] == winner]
        final_pos[iid] = {
            "verdict": winner,
            "reduce_pct": matching[0][2] if matching else None,
            "reason": (matching[0][3] if matching else "")[:100],
        }
    return {
        "macro_assessment": "多席位投委会加权仲裁完成",
        "veto_reviews": final_vetos,
        "position_reviews": final_pos,
    }


def run_v3_council_replay_decision(
    *,
    council_cfg: Mapping[str, Any],
    base_system: str,
    user_payload: str,
    candidates: Any,
    reevals: Any,
    fallback_runtime: dict[str, Any],
    warehouse: Any,
    llm_call_fn: Optional[Callable[..., Any]],
    usage_tracker: dict[str, Any],
    decisions_counter: Counter[str],
    max_total_tokens: int,
    max_cost_usd: float,
    max_llm_calls: int,
    cache_policy: str,
    anonymization_mode: str,
    trial_index: int,
    de_anonymize_fn: Optional[Callable[[Any], dict[str, Any]]] = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Replay V3 multi-seat council with per-seat caching and CIO arbitration."""
    roles = council_cfg.get("roles") or {}
    trader_seats: list[tuple[str, dict[str, Any]]] = []
    cio_seat: tuple[str, dict[str, Any]] | None = None
    for seat_id, seat_cfg in roles.items():
        if not isinstance(seat_cfg, dict) or not seat_cfg.get("enabled", True):
            continue
        if str(seat_id).lower() in {"cio", "arbitrator"}:
            cio_seat = (str(seat_id), seat_cfg)
        else:
            trader_seats.append((str(seat_id), seat_cfg))

    if not trader_seats:
        return {}, {"council_replayed": False, "seats_invoked": 0, "seats_failed": 0, "seat_agreement_pct": None}

    fn_model = replay_attr("_model_decisions", _model_decisions)
    seat_outputs: list[tuple[str, float, dict[str, Any]]] = []
    seat_verdicts_summary: dict[str, dict[str, str]] = {}
    seats_failed = 0

    for seat_id, seat_cfg in trader_seats:
        decisions_counter["model_batches"] += 1
        seat_prompt = str(seat_cfg.get("prompt") or "").strip()
        seat_sys = (
            f"{base_system}\n\n【投委会席位角色：{seat_cfg.get('name') or seat_id}】\n{seat_prompt[:1200]}"
            if seat_prompt
            else base_system
        )
        rt = _seat_runtime(seat_cfg, fallback_runtime, llm_call_fn)
        try:
            raw = fn_model(
                [{"role": "system", "content": seat_sys}, {"role": "user", "content": user_payload}],
                rt,
                warehouse,
                schema_version="candidate_portfolio_v3",
                cache_meta={
                    "council_seat": seat_id,
                    "seat_prompt_hash": _prompt_hash(seat_prompt),
                },
                response_format={"type": "json_object"},
                llm_call_fn=llm_call_fn,
                usage_tracker=usage_tracker,
                max_total_tokens=max_total_tokens,
                max_cost_usd=max_cost_usd,
                max_llm_calls=max_llm_calls,
                cache_policy=cache_policy,
                anonymization_mode=anonymization_mode,
                trial_index=trial_index,
            )
            if (usage_tracker.get("last_call") or {}).get("truncated"):
                raise ValueError("Truncated seat review")
            if callable(de_anonymize_fn):
                raw = de_anonymize_fn(raw)
            weight = float(seat_cfg.get("weight") or 1.0)
            seat_outputs.append((seat_id, weight, raw))
            parsed_seat = parse_v3_veto_response(raw, candidates, open_positions=reevals, fail_closed=True)
            seat_verdicts_summary[seat_id] = {
                k: str(v.get("verdict") or "VETO")
                for k, v in (parsed_seat.get("veto_reviews") or {}).items()
                if v.get("decision_source") != "fail_closed_error"
            }
        except Exception as exc:
            _logger.warning("Replay council seat %s failed: %s", seat_id, exc)
            decisions_counter["model_failures"] += 1
            seats_failed += 1

    if not seat_outputs:
        return {}, {
            "council_replayed": True,
            "seats_invoked": len(trader_seats),
            "seats_failed": seats_failed,
            "seat_verdicts": seat_verdicts_summary,
            "seat_agreement_pct": 0.0,
        }

    # Measure cross-seat agreement across all candidate keys
    all_keys = sorted({k for sv in seat_verdicts_summary.values() for k in sv})
    agreed = 0
    for key in all_keys:
        votes = [sv[key] for sv in seat_verdicts_summary.values() if key in sv]
        if votes and len(set(votes)) == 1:
            agreed += 1
    agreement_pct = round((agreed / len(all_keys)) * 100.0, 2) if all_keys else None

    # Run CIO arbitrator seat if enabled; otherwise use deterministic weighted fallback
    final_raw: dict[str, Any] = {}
    if cio_seat is not None:
        cio_id, cio_cfg = cio_seat
        decisions_counter["model_batches"] += 1
        cio_prompt = str(cio_cfg.get("prompt") or "").strip()
        cio_sys = (
            f"{base_system}\n\n【投委会首席仲裁官 (CIO)】综合以下各席位审查意见给出最终 JSON 裁决。\n{cio_prompt[:1200]}"
            if cio_prompt
            else f"{base_system}\n\n【投委会首席仲裁官 (CIO)】综合以下各席位审查意见给出最终 JSON 裁决。"
        )
        cio_user = json.dumps(
            {
                "original_review_payload": json.loads(user_payload),
                "seat_opinions": {sid: raw for sid, _w, raw in seat_outputs},
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        cio_rt = _seat_runtime(cio_cfg, fallback_runtime, llm_call_fn)
        try:
            final_raw = fn_model(
                [{"role": "system", "content": cio_sys}, {"role": "user", "content": cio_user}],
                cio_rt,
                warehouse,
                schema_version="candidate_portfolio_v3",
                cache_meta={
                    "council_seat": cio_id,
                    "seat_prompt_hash": _prompt_hash(cio_prompt),
                },
                response_format={"type": "json_object"},
                llm_call_fn=llm_call_fn,
                usage_tracker=usage_tracker,
                max_total_tokens=max_total_tokens,
                max_cost_usd=max_cost_usd,
                max_llm_calls=max_llm_calls,
                cache_policy=cache_policy,
                anonymization_mode=anonymization_mode,
                trial_index=trial_index,
            )
            if callable(de_anonymize_fn):
                final_raw = de_anonymize_fn(final_raw)
        except Exception as exc:
            _logger.warning("Replay council CIO failed, using weighted fallback: %s", exc)
            decisions_counter["model_failures"] += 1
            seats_failed += 1
            final_raw = _aggregate_weighted_fallback(seat_outputs, candidates, reevals)
    else:
        final_raw = _aggregate_weighted_fallback(seat_outputs, candidates, reevals)

    return final_raw, {
        "council_replayed": True,
        "seats_invoked": len(trader_seats) + (1 if cio_seat is not None else 0),
        "seats_failed": seats_failed,
        "seat_verdicts": seat_verdicts_summary,
        "seat_agreement_pct": agreement_pct,
    }
