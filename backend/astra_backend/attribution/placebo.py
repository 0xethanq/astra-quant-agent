"""Zero-token same-rate random veto placebo engine for AI selection-skill verification."""
from __future__ import annotations

from decimal import Decimal
import math
import random
from typing import Any, Mapping, Optional, Sequence

from astra_backend.replay.loader import ReplayRequest
from astra_backend.replay.simulator import _run_version
from astra_backend.sandbox.cost_model import ExecutionCostModel


def _q2(val: Decimal) -> str:
    return format(val.quantize(Decimal("0.01")), "f")


def _quantile_dec(sorted_vals: Sequence[Decimal], q: float) -> Decimal:
    if not sorted_vals:
        return Decimal("0")
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = max(0.0, min(1.0, float(q))) * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * Decimal(str(pos - lo))


def _make_random_veto_fn(*, p_veto: float, p_reduce: float, seed: int):
    rng = random.Random(int(seed))

    def _random_veto(*, candidates: Any, reevals: Any, as_of_ms: int) -> dict[str, Any]:
        _ = (reevals, as_of_ms)
        reviews: dict[str, dict[str, Any]] = {}
        for cand in candidates or ():
            cid = str(getattr(cand, "candidate_id", "") or (cand.get("candidate_id") if isinstance(cand, Mapping) else ""))
            iid = str(getattr(cand, "inst_id", "") or (cand.get("inst_id") if isinstance(cand, Mapping) else ""))
            key = cid or iid
            if not key:
                continue
            u = rng.random()
            if u < p_veto:
                verdict = "VETO"
            elif u < p_veto + p_reduce:
                verdict = "REDUCE"
            else:
                verdict = "APPROVE"
            reviews[key] = {"verdict": verdict, "summary_reason": "placebo"}
        return {"macro_assessment": "placebo", "veto_reviews": reviews, "position_reviews": {}}

    return _random_veto


def run_random_veto_placebo(
    *,
    version: dict[str, Any],
    request: ReplayRequest,
    data: Any,
    risk: dict[str, Any],
    instrument_specs: dict[str, dict[str, Any]],
    oi_history: dict[str, list[dict[str, Any]]],
    cost_model: Optional[ExecutionCostModel],
    sub_bars_1m: dict[str, list[list[Any]]],
    ai_arm: Mapping[str, Any],
    n_trials: int = 20,
    base_seed: int = 20261230,
) -> dict[str, Any]:
    """Run M zero-token random-veto placebo replays matching the AI arm's empirical veto/reduce rates."""
    health = ai_arm.get("inference_health") or {}
    n_approve = int(health.get("genuine_approve") or 0)
    n_reduce = int(health.get("genuine_reduce") or 0)
    n_veto = int(health.get("genuine_veto") or 0)
    total_dec = n_approve + n_reduce + n_veto
    if total_dec <= 0 or (n_veto == 0 and n_reduce == 0):
        return {
            "enabled": True,
            "trials": 0,
            "p_veto": 0.0,
            "p_reduce": 0.0,
            "ai_vs_placebo_percentile": None,
            "beats_placebo_p90": False,
            "skipped_reason": "AI issued no genuine VETO or REDUCE verdicts to benchmark against placebo",
        }

    p_veto = n_veto / total_dec
    p_reduce = n_reduce / total_dec
    trials = max(5, min(50, int(n_trials)))
    placebo_version = {**version, "veto_mode": "deterministic"}

    net_pnls: list[Decimal] = []
    returns: list[Decimal] = []
    max_dds: list[Decimal] = []
    init_eq = Decimal(str(request.initial_equity))

    for i in range(trials):
        arm = _run_version(
            placebo_version,
            request,
            data=data,
            warehouse=None,
            runtime={},
            risk=risk,
            progress=lambda _step: None,
            instrument_specs=instrument_specs,
            oi_history=oi_history,
            cost_model=cost_model,
            sub_bars_1m=sub_bars_1m,
            ai_scope="entry_only",
            custom_v3_veto_fn=_make_random_veto_fn(p_veto=p_veto, p_reduce=p_reduce, seed=base_seed + i * 97),
            keep_full_records=True,
        )
        m = arm.get("metrics") or {}
        final_eq = Decimal(str(m.get("final_equity") if m.get("final_equity") is not None else init_eq))
        net_pnls.append(final_eq - init_eq)
        returns.append(Decimal(str(m.get("total_return_pct") or 0)))
        max_dds.append(Decimal(str(m.get("max_drawdown_pct") or 0)))

    net_pnls.sort()
    returns.sort()
    max_dds.sort()

    ai_metrics = ai_arm.get("metrics") or {}
    ai_final = Decimal(str(ai_metrics.get("final_equity") if ai_metrics.get("final_equity") is not None else init_eq))
    ai_net = ai_final - init_eq
    below = sum(1 for v in net_pnls if v < ai_net)
    equal = sum(1 for v in net_pnls if v == ai_net)
    pct_rank = round(((below + 0.5 * equal) / trials) * 100.0, 2)
    p90_net = _quantile_dec(net_pnls, 0.90)

    return {
        "enabled": True,
        "trials": trials,
        "p_veto": round(p_veto, 4),
        "p_reduce": round(p_reduce, 4),
        "ai_net_pnl_usdt": _q2(ai_net),
        "placebo_net_pnl_usdt": {
            "min": _q2(net_pnls[0]),
            "median": _q2(_quantile_dec(net_pnls, 0.50)),
            "p75": _q2(_quantile_dec(net_pnls, 0.75)),
            "p90": _q2(p90_net),
            "p95": _q2(_quantile_dec(net_pnls, 0.95)),
            "max": _q2(net_pnls[-1]),
        },
        "placebo_return_pct": {
            "median": _q2(_quantile_dec(returns, 0.50)),
            "p90": _q2(_quantile_dec(returns, 0.90)),
        },
        "placebo_max_drawdown_pct": {
            "median": _q2(_quantile_dec(max_dds, 0.50)),
            "p10_best": _q2(_quantile_dec(max_dds, 0.10)),
        },
        "ai_vs_placebo_percentile": pct_rank,
        "beats_placebo_p90": bool(ai_net > p90_net),
    }
