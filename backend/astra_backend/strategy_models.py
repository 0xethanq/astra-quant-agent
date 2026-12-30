"""Strategy draft contracts and mode validation (Pure AI single-engine)."""
from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator
from astra_backend.strategy_workbench_risk import _coerce_risk_overrides

Feature = Literal[
    "close_4h", "atr_4h_pct", "rsi_4h", "ema21_4h", "ema55_4h", "ret_3d_pct", "ret_14d_pct",
    "donchian_high_60_4h", "donchian_low_60_4h", "btc_ret_14d_pct",
    "adx_4h", "bb_width_4h_pct", "vol_ratio_4h", "ema_spread_4h_pct",
]
ENTRY_STRATEGY_FIELDS = ("strategy_version", "strategy_mode", "strategy_exit_policy")
ONLINE_STRATEGY_MODE = "llm_portfolio_v2"
ONLINE_STRATEGY_MODES = frozenset({ONLINE_STRATEGY_MODE})
ENTRY_V2_PLAN_FIELDS = (
    "playbook", "portfolio_rank", "risk_weight_r", "execution_style", "suite_quote",
    "schema_version", "cycle_id", "decision_intent_id", "net_rr_after_cost", "edge_cost_multiple", "breakout_level",
    "confidence_tier", "time_stop_mult", "real_entry_atr", "expected_horizon_hours",
    "candidate_id", "expected_net_edge_bps", "veto_verdict", "invalidation_rule",
)


class Condition(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    feature: Feature
    op: Literal[">", ">=", "<", "<="]
    value: Feature | float


class Rules(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    long: list[Condition] = Field(default_factory=list, max_length=12)
    short: list[Condition] = Field(default_factory=list, max_length=12)
    stop_atr: float = Field(default=2.5, ge=1, le=5)
    trail_atr: float = Field(default=3.0, ge=1, le=6)

    @model_validator(mode="after")
    def require_direction(self):
        if not (self.long or self.short):
            raise ValueError("At least one side needs entry conditions")
        return self


class WeightedFactor(Condition):
    weight: int = Field(default=1, ge=1, le=100, strict=True)


class SuitePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    revision: Literal[1] = 1
    weights: dict[str, float] = Field(default_factory=dict)
    states: dict[str, str] = Field(default_factory=dict)
    long: list[WeightedFactor] = Field(default_factory=list, max_length=12)
    short: list[WeightedFactor] = Field(default_factory=list, max_length=12)
    min_score: int = Field(default=100, ge=1, le=100, strict=True)
    routing: Literal["auto", "maker_only"] = "auto"
    max_spread_bps: int | None = Field(default=None, ge=1, le=500, strict=True)
    max_drift_bps: int | None = Field(default=None, ge=1, le=500, strict=True)
    position_instruction: str = Field(default="", max_length=600)

    def validate_mode(self, mode: str) -> None:
        _ = mode


class StrategyDraft(BaseModel):
    """Permissive reader model so historical records on disk never crash startup."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80)
    mode: Literal["quant", "llm", "hybrid", "llm_portfolio_v2", "candidate_portfolio_v3", "quant_pure"] = ONLINE_STRATEGY_MODE
    schema_version: Literal["legacy", "llm_portfolio_v2", "candidate_portfolio_v3", "quant_pure"] | None = None
    council_enabled: bool = False
    cadence_minutes: Literal[15, 30, 60, 120, 240] | None = None
    exit_policy: Literal["chandelier", "managed"] | None = None
    entry_policy: Literal["original", "trend_guard_v1", "dual_enhanced_v1"] = "original"
    position_handoff: Literal["isolate_legacy", "adopt_existing"] = "isolate_legacy"
    counter_4h_policy: Literal["llm_decides", "strict_4h"] | None = None
    wakeup_policy: dict[str, Any] | None = None
    rules: Rules | None = None
    suite: SuitePolicy | None = None
    prompt_profile_id: str | None = Field(default=None, max_length=100)
    prompt_mode: Literal["follow_baseline", "pinned"] | None = None
    prompt_instruction: str | None = Field(default=None, max_length=4000)
    model_mode: Literal["follow_active", "pinned"] | None = None
    parent_version_id: str | None = Field(default=None, max_length=64)
    hypothesis: str | None = Field(default=None, max_length=500)
    risk_overrides: dict[str, Any] | None = None
    playbook_overrides: dict[str, str] | None = None
    allow_experimental_playbooks: bool = False
    include_range_repricing: bool = False
    dynamic_weight_enabled: bool = False
    veto_mode: Literal["llm_veto", "council_veto", "deterministic"] = "llm_veto"

    @model_validator(mode="after")
    def check_mode(self):
        if self.suite:
            self.suite.validate_mode(self.mode)
        if not self.name.strip():
            raise ValueError("A strategy name is required")
        if self.mode == ONLINE_STRATEGY_MODE and self.rules is not None:
            raise ValueError("Rule conditions do not apply to AI strategies")
        if self.risk_overrides is not None:
            _coerce_risk_overrides(self.risk_overrides)
        return self


class OnlineStrategyDraft(StrategyDraft):
    """Create new AI strategy versions (single online & research engine)."""

    mode: Literal["llm_portfolio_v2"] = ONLINE_STRATEGY_MODE
    schema_version: Literal["llm_portfolio_v2"] | None = None

    @model_validator(mode="after")
    def _sync_online_fields(self):
        self.schema_version = ONLINE_STRATEGY_MODE
        self.counter_4h_policy = "llm_decides"
        self.exit_policy = "managed"
        self.entry_policy = "original"
        return self
