"""Portfolio replay for saved strategies using point-in-time public market data.

Implementation resides in `astra_backend.replay` submodules; this module is the
stable facade consumed by `shadow_runner.py`, `strategy_replay_jobs.py`,
`agent/tools_verify.py`, and replay test suites.
"""
from __future__ import annotations

from astra_backend.replay.loader import (  # noqa: F401
    BAR_MS,
    CACHE_KEY_VERSION,
    FOUR_HOURS_MS,
    ReplayRequest,
    _SPEC_OVERRIDE_KEYS,
    _backfill_recent,
    _derive_short_term_regime,
    _enrich_positions_for_v2,
    _estimate_cost_usd,
    _estimate_messages_tokens,
    _list_open_orders,
    _load_replay_instrument_specs,
    _load_replay_oi,
    _load_replay_sub_bars_1m,
    _model_decisions,
    _ms,
    _series,
    _sf,
    _spec_values,
)
from astra_backend.replay.metrics import (  # noqa: F401
    _trace_action_map,
    build_playbook_breakdown,
    build_replay_limitations,
    compute_arm_comparison,
)
from astra_backend.replay.planner import (  # noqa: F401
    allocate_legacy_bar_orders,
    build_bar_packages,
    build_orders_from_v2_plan,
    evaluate_post_close_reeval,
)
from astra_backend.replay.preflight import run_replay_preflight  # noqa: F401
from astra_backend.replay.report import run_strategy_replay  # noqa: F401
from astra_backend.replay.simulator import _run_version  # noqa: F401
from astra_backend.sandbox.cost_model import ExecutionCostModel, calibrate_cost_model_from_trace  # noqa: F401
from astra_backend.sandbox.data_warehouse import DEFAULT_DB_PATH, MarketReplayWarehouse  # noqa: F401
from astra_backend.sandbox.replay import PointInTimeReplayEngine  # noqa: F401
from astra_backend.strategy_workbench import ROOT, get_version, resolve_strategy_model  # noqa: F401
from astra_backend.trading_settings import config_path  # noqa: F401
from scripts.factors.dual_engine import TREND_GUARD_V1, compute_4h_features  # noqa: F401
from scripts.factors.strategy_rules import evaluate_rule_pool  # noqa: F401

__all__ = [
    "BAR_MS",
    "CACHE_KEY_VERSION",
    "DEFAULT_DB_PATH",
    "ExecutionCostModel",
    "FOUR_HOURS_MS",
    "MarketReplayWarehouse",
    "PointInTimeReplayEngine",
    "ROOT",
    "ReplayRequest",
    "TREND_GUARD_V1",
    "_backfill_recent",
    "_derive_short_term_regime",
    "_enrich_positions_for_v2",
    "_estimate_cost_usd",
    "_estimate_messages_tokens",
    "_list_open_orders",
    "_load_replay_instrument_specs",
    "_load_replay_oi",
    "_load_replay_sub_bars_1m",
    "_model_decisions",
    "_ms",
    "_run_version",
    "_series",
    "_sf",
    "_spec_values",
    "_trace_action_map",
    "build_orders_from_v2_plan",
    "calibrate_cost_model_from_trace",
    "compute_4h_features",
    "compute_arm_comparison",
    "config_path",
    "evaluate_rule_pool",
    "get_version",
    "resolve_strategy_model",
    "run_replay_preflight",
    "run_strategy_replay",
]
