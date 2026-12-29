"""Strategy draft contracts and mode validation."""
from __future__ import annotations

from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator
from astra_backend.strategy_workbench_risk import _coerce_risk_overrides

Feature = Literal[
    "close_4h", "atr_4h_pct", "rsi_4h", "ema21_4h", "ema55_4h", "ret_3d_pct", "ret_14d_pct",
    "donchian_high_60_4h", "donchian_low_60_4h", "btc_ret_14d_pct",
    "adx_4h", "bb_width_4h_pct", "vol_ratio_4h", "ema_spread_4h_pct",
]
ENTRY_STRATEGY_FIELDS = ("strategy_version", "strategy_mode", "strategy_exit_policy")
ONLINE_STRATEGY_MODE = "llm_portfolio_v2"
V3_STRATEGY_MODE = "candidate_portfolio_v3"
QUANT_PURE_STRATEGY_MODE = "quant_pure"
ONLINE_STRATEGY_MODES = frozenset({V3_STRATEGY_MODE, QUANT_PURE_STRATEGY_MODE, ONLINE_STRATEGY_MODE})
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
    weights: dict[str, Annotated[float, Field(ge=0, le=1.5)]] = Field(default_factory=dict)
    states: dict[str, Literal["active", "canary", "shadow_only", "disabled", "demoted"]] = Field(default_factory=dict)
    long: list[WeightedFactor] = Field(default_factory=list, max_length=12)
    short: list[WeightedFactor] = Field(default_factory=list, max_length=12)
    min_score: int = Field(default=100, ge=1, le=100, strict=True)
    routing: Literal["auto", "maker_only"] = "auto"
    max_spread_bps: int | None = Field(default=None, ge=1, le=500, strict=True)
    max_drift_bps: int | None = Field(default=None, ge=1, le=500, strict=True)
    position_instruction: str = Field(default="", max_length=600)

    @model_validator(mode="after")
    def known_playbooks(self):
        from astra_backend.playbook_registry import PLAYBOOK_CATALOG

        if (self.weights.keys() | self.states.keys()) - PLAYBOOK_CATALOG.keys():
            raise ValueError("Unknown suite playbook")
        return self

    def validate_mode(self, mode: str) -> None:
        if mode == QUANT_PURE_STRATEGY_MODE and self.position_instruction:
            raise ValueError("Quant Pure cannot use position prompts")
        if mode == ONLINE_STRATEGY_MODE and self != SuitePolicy():
            raise ValueError("Factor and execution policies require a candidate strategy")


class StrategyDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80)
    mode: Literal["quant", "llm", "hybrid", "llm_portfolio_v2", "candidate_portfolio_v3", "quant_pure"]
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
    playbook_overrides: dict[str, Literal["active", "canary", "shadow_only", "disabled"]] | None = None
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
        is_discretionary = self.mode in {"llm", "llm_portfolio_v2"}
        is_candidate_v3 = self.mode in {V3_STRATEGY_MODE, QUANT_PURE_STRATEGY_MODE}
        if is_discretionary and self.rules is not None:
            raise ValueError("Rule conditions apply to quant, hybrid, and V3 candidate strategies")
        if self.mode in {"quant", "hybrid", QUANT_PURE_STRATEGY_MODE} and (
            self.prompt_profile_id is not None or self.prompt_instruction is not None
        ):
            raise ValueError("A discretionary prompt profile applies to LLM strategies")
        if self.entry_policy != "original" and (is_discretionary or self.rules is not None):
            raise ValueError("The trend entry guard applies to the built-in S4/S5 strategy")
        if self.schema_version == "llm_portfolio_v2" and self.mode != ONLINE_STRATEGY_MODE:
            raise ValueError("PortfolioPlanV2 schema applies to llm_portfolio_v2 strategies")
        if self.schema_version in {V3_STRATEGY_MODE, QUANT_PURE_STRATEGY_MODE} and not is_candidate_v3:
            raise ValueError("V3 candidate schema applies to candidate_portfolio_v3 or quant_pure strategies")
        if self.counter_4h_policy is not None and not is_discretionary and not is_candidate_v3:
            raise ValueError("Counter-4H policy applies to LLM or V3 candidate strategies")
        if self.wakeup_policy is not None and not is_discretionary and not is_candidate_v3:
            raise ValueError("Wakeup policy applies to LLM or V3 candidate strategies")
        if self.risk_overrides is not None:
            _coerce_risk_overrides(self.risk_overrides)
        return self


class OnlineStrategyDraft(StrategyDraft):
    """Create candidates for online AI Portfolio V2 (plus research-only V3/Quant Pure drafts)."""

    mode: Literal["candidate_portfolio_v3", "quant_pure", "llm_portfolio_v2"] = ONLINE_STRATEGY_MODE
    schema_version: Literal["candidate_portfolio_v3", "quant_pure", "llm_portfolio_v2"] | None = None
    entry_policy: Literal["original", "trend_guard_v1", "dual_enhanced_v1"] = "original"

    @model_validator(mode="after")
    def _sync_online_fields(self):
        if self.schema_version is None:
            self.schema_version = self.mode
        elif self.schema_version != self.mode:
            raise ValueError(f"schema_version ({self.schema_version}) must match mode ({self.mode})")
        if self.mode == ONLINE_STRATEGY_MODE and self.rules is not None:
            raise ValueError("Rule conditions do not apply to llm_portfolio_v2")
        if self.mode == QUANT_PURE_STRATEGY_MODE:
            self.veto_mode = "deterministic"
            self.council_enabled = False
        return self
