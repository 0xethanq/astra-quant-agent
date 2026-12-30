"""Multi-seat Investment Committee (Council) replay arbitration for Pure-AI strategies."""
from __future__ import annotations

from collections import Counter
import hashlib
import json
import logging
from typing import Any, Callable, Mapping, Optional

from astra_backend.replay._shared import replay_attr
from astra_backend.replay.loader import _model_decisions

_logger = logging.getLogger(__name__)


def _prompt_hash(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()[:16]


def resolve_replay_council_config(version: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """Resolve effective council configuration for an AI strategy with ``council_enabled=True``."""
    if not bool(version.get("council_enabled")):
        return None
    from astra_backend.council_manager import load_council_config
    from astra_backend.strategy_suite import council_for_version

    try:
        local_cfg = load_council_config() or {}
    except Exception as exc:
        _logger.warning("Replay council config unavailable: %s", exc)
        local_cfg = {}
    eff = council_for_version(dict(version), local_cfg)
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


def _seat_agreement_pct(seat_actions: dict[str, dict[str, str]]) -> Optional[float]:
    """Compute mean pairwise action agreement across advisor seats."""
    if len(seat_actions) < 2:
        return None
    all_symbols = sorted({sym for actions in seat_actions.values() for sym in actions})
    if not all_symbols:
        return None
    agreements: list[float] = []
    for sym in all_symbols:
        votes = [actions.get(sym, "WAIT") for actions in seat_actions.values()]
        top_count = Counter(votes).most_common(1)[0][1]
        agreements.append(top_count / len(votes))
    return round(100.0 * sum(agreements) / len(agreements), 2)


def run_ai_council_replay_decision(
    *,
    council_cfg: Mapping[str, Any],
    base_system: str,
    user_payload: str,
    inst_ids: list[str],
    schema_version: str,
    response_format: dict[str, Any],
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
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run per-seat advisor proposals + CIO arbitration using independent cache keys."""
    fn_model = replay_attr("_model_decisions", _model_decisions)
    roles = council_cfg.get("roles") or {}

    def _is_cio(rid: str, spec: Mapping[str, Any]) -> bool:
        return bool(spec.get("is_arbitrator", rid.lower() in {"cio", "arbitrator"}))

    advisors = [
        (rid, spec)
        for rid, spec in roles.items()
        if isinstance(spec, Mapping) and spec.get("enabled", True) and not _is_cio(rid, spec)
    ]
    cio_pair = next(
        (
            (rid, spec)
            for rid, spec in roles.items()
            if isinstance(spec, Mapping) and _is_cio(rid, spec) and spec.get("enabled", True)
        ),
        None,
    )

    seat_notes: list[str] = []
    seat_actions: dict[str, dict[str, str]] = {}
    seat_failures = 0

    for rid, spec in advisors:
        decisions_counter["model_batches"] += 1
        rt = _seat_runtime(spec, fallback_runtime, llm_call_fn)
        seat_prompt = str(spec.get("prompt") or "").strip()
        seat_sys = f"{base_system}\n\n[Council Advisor Seat: {rid}]\n{seat_prompt}".strip()
        try:
            raw = fn_model(
                [{"role": "system", "content": seat_sys}, {"role": "user", "content": user_payload}],
                rt,
                warehouse,
                schema_version=schema_version,
                cache_meta={
                    "council_seat": rid,
                    "council_role": "advisor",
                    "seat_prompt_hash": _prompt_hash(seat_prompt),
                },
                response_format=response_format,
                llm_call_fn=llm_call_fn,
                usage_tracker=usage_tracker,
                max_total_tokens=max_total_tokens,
                max_cost_usd=max_cost_usd,
                max_llm_calls=max_llm_calls,
                cache_policy=cache_policy,
                anonymization_mode=anonymization_mode,
                trial_index=trial_index,
            )
        except Exception as exc:
            _logger.warning("Replay council advisor %s failed: %s", rid, exc)
            decisions_counter["model_failures"] += 1
            seat_failures += 1
            continue
        decs = raw.get("decisions") if isinstance(raw, dict) and isinstance(raw.get("decisions"), dict) else {}
        actions_map = {sym: str((decs.get(sym) or {}).get("action") or "WAIT").upper() for sym in inst_ids}
        seat_actions[rid] = actions_map
        seat_notes.append(f"[{rid}] {json.dumps({'macro': raw.get('macro_assessment', ''), 'actions': actions_map}, ensure_ascii=False)[:600]}")

    cio_id, cio_spec = cio_pair if cio_pair is not None else ("cio", {"prompt": "", "model_id": ""})
    cio_prompt = str(cio_spec.get("prompt") or "").strip()
    cio_sys = f"{base_system}\n\n[Council CIO Arbitrator: {cio_id}]\n{cio_prompt}".strip()
    cio_user = (
        f"{user_payload}\n\n[Council Advisor Proposals]\n" + ("\n".join(seat_notes) if seat_notes else "(No advisor replies)")
    )
    decisions_counter["model_batches"] += 1
    cio_rt = _seat_runtime(cio_spec, fallback_runtime, llm_call_fn)
    try:
        cio_raw = fn_model(
            [{"role": "system", "content": cio_sys}, {"role": "user", "content": cio_user}],
            cio_rt,
            warehouse,
            schema_version=schema_version,
            cache_meta={
                "council_seat": cio_id,
                "council_role": "cio",
                "seat_prompt_hash": _prompt_hash(cio_prompt),
            },
            response_format=response_format,
            llm_call_fn=llm_call_fn,
            usage_tracker=usage_tracker,
            max_total_tokens=max_total_tokens,
            max_cost_usd=max_cost_usd,
            max_llm_calls=max_llm_calls,
            cache_policy=cache_policy,
            anonymization_mode=anonymization_mode,
            trial_index=trial_index,
        )
    except Exception as exc:
        _logger.warning("Replay council CIO %s failed: %s", cio_id, exc)
        decisions_counter["model_failures"] += 1
        cio_raw = {}

    return (cio_raw if isinstance(cio_raw, dict) else {}), {
        "council_replayed": True,
        "seats_invoked": len(advisors) + 1,
        "seat_failures": seat_failures,
        "seat_actions": seat_actions,
        "seat_agreement_pct": _seat_agreement_pct(seat_actions),
    }
