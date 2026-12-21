"""Causal self-evolution, What-If exit counterfactual lab, and statistical proposal gates.

| Module | Responsibility |
|---|---|
| `what_if_exit.py` | Counterfactual replay of closed positions across 4 exit policies |
| `causal_lessons.py` | Causal lesson impact via `decision_cycles.injected_lesson_ids_json` |
| `proposal_gate.py` | Append-only versioned proposal queue with bootstrap CI & drawdown gate |
"""
from __future__ import annotations

from astra_backend.evolution import causal_lessons, proposal_gate, what_if_exit
from astra_backend.evolution.causal_lessons import (
    evaluate_all_causal_lessons,
    evaluate_causal_lesson_impact,
)
from astra_backend.evolution.proposal_gate import (
    append_versioned_proposal,
    evaluate_proposal_gate,
    load_proposal_queue,
)
from astra_backend.evolution.what_if_exit import (
    SUPPORTED_EXIT_POLICIES,
    run_what_if_exit_lab,
    simulate_exit_policy_on_bars,
)

__all__ = [
    "SUPPORTED_EXIT_POLICIES",
    "append_versioned_proposal",
    "causal_lessons",
    "evaluate_all_causal_lessons",
    "evaluate_causal_lesson_impact",
    "evaluate_proposal_gate",
    "load_proposal_queue",
    "proposal_gate",
    "run_what_if_exit_lab",
    "simulate_exit_policy_on_bars",
    "what_if_exit",
]
