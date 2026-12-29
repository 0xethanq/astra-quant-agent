"""Unified `.astra` v1.0 declarative package specification and validation models.

Supports 5 shareable resource kinds across OKX, Gate, and Binance editions:
- ``strategy``: online V3 / quant_pure / V2 strategy configuration
- ``prompt``: modular or template prompt profile (compatible with ``astra-prompt-profile``)
- ``factor``: reusable closed-bar condition block
- ``factor_set``: complete reusable 4H ``Rules`` preset
- ``council``: multi-seat committee role/consensus configuration (model bindings stripped)
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from astra_backend.editions import ALLOWED_EDITIONS, EDITIONS
from astra_backend.strategy_models import SuitePolicy
from astra_backend.strategy_workbench import Condition, Feature, Rules

PACKAGE_FORMAT = "astra-package"
PACKAGE_SPEC_VERSION = "1.0"
MAX_PACKAGE_BYTES = 262_144  # 256 KiB hard ceiling

PackageKind = Literal["strategy", "prompt", "factor", "factor_set", "council"]
StyleName = Literal["trend", "breakout", "mean_reversion", "range", "multi_factor", "discretionary", "custom"]
TimeframeName = Literal["15m", "30m", "1h", "2h", "4h", "multi"]
RiskTierName = Literal["conservative", "balanced", "aggressive", "custom"]

SUPPORTED_KINDS: tuple[str, ...] = get_args(PackageKind)
# A shared .astra manifest can name more venues than this distribution can run.
_PACKAGE_VENUES = tuple(EDITIONS)
SUPPORTED_VENUES: tuple[str, ...] = ALLOWED_EDITIONS
SUPPORTED_FEATURES: tuple[str, ...] = get_args(Feature)

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._/-]{1,95}$")
_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$")
_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")

BUILTIN_FEATURE_CATALOG: tuple[dict[str, Any], ...] = (
    {
        "id": "close_4h",
        "category": "price",
        "timeframe": "4h",
        "unit": "price",
        "label_zh": "4H 收盘价",
        "label_en": "4H Close Price",
        "desc_zh": "最近一根已闭合 4H K 线收盘价（严格无未来函数）。",
        "desc_en": "Last closed 4H bar close price (strictly lookahead-free).",
    },
    {
        "id": "atr_4h_pct",
        "category": "volatility",
        "timeframe": "4h",
        "unit": "pct",
        "label_zh": "4H ATR 波动率 (%)",
        "label_en": "4H ATR Volatility (%)",
        "desc_zh": "14 周期 Wilder ATR 占收盘价百分比，用于衡量波动水平与过滤极端行情。",
        "desc_en": "14-period Wilder ATR as a percentage of close price.",
    },
    {
        "id": "rsi_4h",
        "category": "momentum",
        "timeframe": "4h",
        "unit": "index_0_100",
        "label_zh": "4H RSI(14)",
        "label_en": "4H RSI(14)",
        "desc_zh": "14 周期 Wilder 相对强弱指标（0-100），常用于顺势回调复位或防追高。",
        "desc_en": "14-period Wilder Relative Strength Index (0-100).",
    },
    {
        "id": "ema21_4h",
        "category": "trend",
        "timeframe": "4h",
        "unit": "price",
        "label_zh": "4H EMA21",
        "label_en": "4H EMA21",
        "desc_zh": "21 周期指数移动平均线，用于短期趋势方向与动态支撑阻力判断。",
        "desc_en": "21-period exponential moving average on closed 4H closes.",
    },
    {
        "id": "ema55_4h",
        "category": "trend",
        "timeframe": "4h",
        "unit": "price",
        "label_zh": "4H EMA55",
        "label_en": "4H EMA55",
        "desc_zh": "55 周期指数移动平均线，常与 EMA21 搭配构成多空趋势排列。",
        "desc_en": "55-period exponential moving average on closed 4H closes.",
    },
    {
        "id": "ret_3d_pct",
        "category": "momentum",
        "timeframe": "4h",
        "unit": "pct",
        "label_zh": "3 日涨跌幅 (%)",
        "label_en": "3-Day Return (%)",
        "desc_zh": "近 18 根 4H 闭合柱累计涨跌幅（%），常用于识别短期回撤与过热。",
        "desc_en": "Cumulative percentage return over the last 18 closed 4H bars (3 days).",
    },
    {
        "id": "ret_14d_pct",
        "category": "momentum",
        "timeframe": "4h",
        "unit": "pct",
        "label_zh": "14 日动量 TSMOM (%)",
        "label_en": "14-Day Momentum TSMOM (%)",
        "desc_zh": "近 84 根 4H 闭合柱时间序列动量（%），用于判定中期主趋势。",
        "desc_en": "14-day (84 x 4H) time-series momentum return percentage.",
    },
    {
        "id": "donchian_high_60_4h",
        "category": "channel",
        "timeframe": "4h",
        "unit": "price",
        "label_zh": "4H 60柱唐奇安上轨",
        "label_en": "4H 60-Bar Donchian High",
        "desc_zh": "前 60 根已闭合 4H K 线最高价（不含当前信号柱），用于多头突破确认。",
        "desc_en": "Highest high of the prior 60 closed 4H bars (excluding signal bar).",
    },
    {
        "id": "donchian_low_60_4h",
        "category": "channel",
        "timeframe": "4h",
        "unit": "price",
        "label_zh": "4H 60柱唐奇安下轨",
        "label_en": "4H 60-Bar Donchian Low",
        "desc_zh": "前 60 根已闭合 4H K 线最低价（不含当前信号柱），用于空头突破确认。",
        "desc_en": "Lowest low of the prior 60 closed 4H bars (excluding signal bar).",
    },
    {
        "id": "btc_ret_14d_pct",
        "category": "macro",
        "timeframe": "4h",
        "unit": "pct",
        "label_zh": "BTC 14 日宏观动量 (%)",
        "label_en": "BTC 14-Day Macro Return (%)",
        "desc_zh": "大盘基准 BTC 14 日涨跌幅（%），用于山寨币顺势/逆势宏观滤网。",
        "desc_en": "Benchmark BTC 14-day return percentage used as macro market filter.",
    },
    {
        "id": "adx_4h",
        "category": "trend",
        "timeframe": "4h",
        "unit": "index_0_100",
        "label_zh": "4H ADX(14) 趋势强度",
        "label_en": "4H ADX(14) Trend Strength",
        "desc_zh": "14 周期 Wilder 平均趋向指数（0-100），用于区分单边趋势（≥20）与震荡箱体。",
        "desc_en": "14-period Wilder Average Directional Index (0-100) for trend vs. range regime filtering.",
    },
    {
        "id": "bb_width_4h_pct",
        "category": "volatility",
        "timeframe": "4h",
        "unit": "pct",
        "label_zh": "4H 布林带宽度 (%)",
        "label_en": "4H Bollinger Band Width (%)",
        "desc_zh": "20 周期 2σ 布林带上下轨宽度占中轨百分比，用于识别波动率挤压蓄势状态。",
        "desc_en": "20-period 2-sigma Bollinger bandwidth percentage for volatility squeeze detection.",
    },
    {
        "id": "vol_ratio_4h",
        "category": "volume",
        "timeframe": "4h",
        "unit": "ratio",
        "label_zh": "4H 成交量比",
        "label_en": "4H Volume Ratio",
        "desc_zh": "最近闭合 4H 柱成交量与前 20 根均量比值，用于确认放量突破与拒绝无量假突破。",
        "desc_en": "Ratio of last closed 4H bar volume to prior 20-bar average volume.",
    },
    {
        "id": "ema_spread_4h_pct",
        "category": "trend",
        "timeframe": "4h",
        "unit": "pct",
        "label_zh": "4H EMA21/55 乖离度 (%)",
        "label_en": "4H EMA21/55 Spread (%)",
        "desc_zh": "4H EMA21 相对 EMA55 的百分比差值，量化多空均线排列的张口强度。",
        "desc_en": "Percentage spread between closed 4H EMA21 and EMA55.",
    },
)


class PackageAuthor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    handle: str = Field(default="local-operator", min_length=1, max_length=64)
    display_name: str = Field(default="AstraQuant Operator", min_length=1, max_length=80)
    url: str = Field(default="", max_length=256)


class PackageMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80)
    summary: str = Field(default="", max_length=240)
    description_md: str = Field(default="", max_length=12000)
    author: PackageAuthor = Field(default_factory=PackageAuthor)
    license: str = Field(default="CC-BY-4.0", max_length=40)
    locale: Literal["zh-CN", "en-US"] = "zh-CN"
    tags: list[str] = Field(default_factory=list, max_length=16)
    style: StyleName = "custom"
    timeframe: TimeframeName = "4h"
    risk_tier: RiskTierName = "balanced"
    forked_from: str | None = Field(default=None, max_length=128)

    @field_validator("tags")
    @classmethod
    def _clean_tags(cls, tags: list[str]) -> list[str]:
        cleaned: list[str] = []
        for raw in tags:
            tag = str(raw or "").strip()[:32]
            if tag and tag not in cleaned:
                cleaned.append(tag)
        return cleaned[:16]


class PackageCompatibility(BaseModel):
    model_config = ConfigDict(extra="forbid")

    min_client_version: str = Field(default="1.1.0", max_length=32)
    venues: list[str] = Field(default_factory=lambda: list(SUPPORTED_VENUES), min_length=1, max_length=3)
    required_features: list[str] = Field(default_factory=list, max_length=32)
    required_playbooks: list[str] = Field(default_factory=list, max_length=16)
    requires_llm: bool = False
    requires_council: bool = False

    @field_validator("venues")
    @classmethod
    def _validate_venues(cls, items: list[str]) -> list[str]:
        cleaned: list[str] = []
        for raw in items:
            v = str(raw or "").strip().lower()
            if v not in _PACKAGE_VENUES:
                raise ValueError(f"Unsupported venue {raw!r}; expected one of {_PACKAGE_VENUES}")
            if v not in cleaned:
                cleaned.append(v)
        if not any(v in SUPPORTED_VENUES for v in cleaned):
            raise ValueError("Package must support at least one venue available in this distribution")
        return cleaned

    @field_validator("min_client_version")
    @classmethod
    def _validate_semver(cls, value: str) -> str:
        text = str(value or "").strip().lstrip("v")
        if not _SEMVER_RE.match(text):
            raise ValueError(f"Invalid min_client_version semver: {value!r}")
        return text


class PackageEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    source: Literal["self_reported", "astra_replay_v1", "shadow_v1"] = "self_reported"
    disclaimer: str = Field(default="Historical replay does not guarantee future performance.", max_length=240)
    period: dict[str, str] = Field(default_factory=dict)
    venue: str | None = None
    symbols: list[str] = Field(default_factory=list, max_length=32)
    cost_bps: float | None = Field(default=None, ge=0.0, le=500.0)
    metrics: dict[str, float | int | str | None] = Field(default_factory=dict)

    @field_validator("venue")
    @classmethod
    def _validate_venue(cls, value: str | None) -> str | None:
        if value is None or not str(value).strip():
            return None
        v = str(value).strip().lower()
        if v not in _PACKAGE_VENUES:
            raise ValueError(f"Unsupported evidence venue {value!r}")
        return v


class PackageIntegrity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    canonical_sha256: str = Field(default="", max_length=64)
    ed25519: str | None = Field(default=None, pattern=r"^[0-9a-f]{128}$")

    @field_validator("canonical_sha256")
    @classmethod
    def _validate_sha(cls, value: str) -> str:
        text = str(value or "").strip().lower()
        if text and not _SHA256_RE.match(text):
            raise ValueError("canonical_sha256 must be a 64-character lowercase hex digest")
        return text


class FactorPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    id: str = Field(default="", max_length=64)
    name: str = Field(min_length=1, max_length=80)
    direction: Literal["long", "short", "both"] = "long"
    conditions: list[Condition] = Field(min_length=1, max_length=12)
    description: str = Field(default="", max_length=500)


class FactorSetPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    id: str = Field(default="", max_length=64)
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=500)
    rules: Rules


class PromptPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=500)
    editor_mode: Literal["simple", "advanced", "modules"] = "advanced"
    pipelines: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    simple_policy: dict[str, Any] | None = None
    trading_system: str = Field(default="", max_length=40000)
    trading_user: str = Field(default="", max_length=40000)
    evolution_system: str = Field(default="", max_length=40000)
    evolution_user: str = Field(default="", max_length=40000)
    allowed_variables: list[str] = Field(default_factory=list, max_length=64)


class CouncilRolePayload(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    id: str = Field(default="", max_length=48)
    name: str = Field(default="", max_length=60)
    role_title: str = Field(default="", max_length=80)
    description: str = Field(default="", max_length=200)
    prompt: str = Field(min_length=1, max_length=20000)
    weight: float = Field(default=0.3, ge=0.05, le=1.0)
    temperature: float = Field(default=0.2, ge=0.0, le=1.0)
    reasoning_effort: Literal["none", "minimal", "low", "medium", "high"] = "medium"
    enabled: bool = True
    is_arbitrator: bool = False
    model_id: str = Field(default="", max_length=80)


class CouncilPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    enabled: bool = True
    consensus_mode: Literal[
        "standard",
        "cross_examination",
        "debate",
        "cio",
        "majority",
        "unanimous",
        "weighted",
    ] = "standard"
    timeout_seconds: float = Field(default=60.0, ge=10.0, le=300.0)
    max_cycle_budget_usd: float = Field(default=0.0, ge=0.0, le=100.0)
    max_cycle_tokens: int = Field(default=0, ge=0, le=2_000_000)
    roles: dict[str, CouncilRolePayload] = Field(min_length=1)


class StrategyPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    name: str = Field(min_length=1, max_length=80)
    mode: Literal["candidate_portfolio_v3", "quant_pure", "llm_portfolio_v2"] = "candidate_portfolio_v3"
    schema_version: Literal["candidate_portfolio_v3", "quant_pure", "llm_portfolio_v2"] | None = None
    cadence_minutes: Literal[15, 30, 60, 120, 240] | None = None
    exit_policy: Literal["chandelier", "managed"] | None = None
    entry_policy: Literal["original", "trend_guard_v1", "dual_enhanced_v1"] = "original"
    position_handoff: Literal["isolate_legacy", "adopt_existing"] = "isolate_legacy"
    counter_4h_policy: Literal["llm_decides", "strict_4h"] | None = None
    wakeup_policy: dict[str, Any] | None = None
    rules: Rules | None = None
    prompt_mode: Literal["follow_baseline", "pinned"] | None = None
    prompt_instruction: str | None = Field(default=None, max_length=4000)
    hypothesis: str | None = Field(default=None, max_length=500)
    playbook_overrides: dict[str, Literal["active", "canary", "shadow_only", "demoted", "disabled"]] | None = None
    allow_experimental_playbooks: bool = False
    include_range_repricing: bool = False
    dynamic_weight_enabled: bool = False
    veto_mode: Literal["llm_veto", "council_veto", "deterministic"] = "llm_veto"
    council_enabled: bool = False
    suite: SuitePolicy | None = None
    embedded_prompt: PromptPayload | None = None
    embedded_council: CouncilPayload | None = None
    advisory_risk: dict[str, float | int] | None = None

    @model_validator(mode="after")
    def _validate_mode_invariants(self) -> "StrategyPayload":
        if self.suite:
            self.suite.validate_mode(self.mode)
        if self.schema_version is None:
            self.schema_version = self.mode
        elif self.schema_version != self.mode:
            raise ValueError(f"schema_version ({self.schema_version}) must match mode ({self.mode})")
        if self.mode == "llm_portfolio_v2" and self.rules is not None:
            raise ValueError("Rule conditions do not apply to llm_portfolio_v2")
        if self.mode == "quant_pure":
            self.veto_mode = "deterministic"
            self.council_enabled = False
            if self.prompt_instruction is not None or self.embedded_prompt is not None:
                raise ValueError("Prompt fields do not apply to quant_pure strategies")
        return self


_PAYLOAD_MODELS: dict[str, type[BaseModel]] = {
    "strategy": StrategyPayload,
    "prompt": PromptPayload,
    "factor": FactorPayload,
    "factor_set": FactorSetPayload,
    "council": CouncilPayload,
}


class AstraPackage(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    format: Literal["astra-package"] = PACKAGE_FORMAT
    spec_version: Literal["1.0"] = PACKAGE_SPEC_VERSION
    kind: PackageKind
    package_id: str = Field(min_length=2, max_length=96)
    version: str = Field(default="1.0.0", max_length=32)
    metadata: PackageMetadata
    compatibility: PackageCompatibility = Field(default_factory=PackageCompatibility)
    payload: dict[str, Any]
    evidence: PackageEvidence | None = None
    integrity: PackageIntegrity = Field(default_factory=PackageIntegrity)

    @field_validator("package_id")
    @classmethod
    def _validate_package_id(cls, value: str) -> str:
        text = str(value or "").strip().lower()
        if not _SLUG_RE.match(text):
            raise ValueError(f"Invalid package_id slug: {value!r}")
        return text

    @field_validator("version")
    @classmethod
    def _validate_version(cls, value: str) -> str:
        text = str(value or "").strip().lstrip("v")
        if not _SEMVER_RE.match(text):
            raise ValueError(f"Invalid package version semver: {value!r}")
        return text

    @model_validator(mode="after")
    def _validate_typed_payload(self) -> "AstraPackage":
        model_cls = _PAYLOAD_MODELS[self.kind]
        parsed = model_cls.model_validate(self.payload)
        self.payload = parsed.model_dump(exclude_none=True)
        return self


class ImportOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name_override: str = Field(default="", max_length=80)
    apply_advisory_risk: bool = False
    localize_symbols: bool = True
    import_embedded_prompt: bool = True
    import_embedded_council: bool = False
    reuse_existing: bool = False
    expected_canonical_sha256: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")


def signature_message(pkg: AstraPackage) -> bytes:
    """Sign the full normalized package, including evidence, without the integrity envelope."""
    body = pkg.model_dump(exclude_none=True, exclude={"integrity"})
    encoded = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return b"astra-package-ed25519-v1\x00" + encoded.encode("utf-8")


def canonical_package_body(pkg_dict: dict[str, Any]) -> dict[str, Any]:
    """Extract canonical signable body (excluding ``integrity``)."""
    return {
        key: pkg_dict[key]
        for key in ("format", "spec_version", "kind", "package_id", "version", "metadata", "compatibility", "payload")
        if key in pkg_dict
    }


def compute_canonical_sha256(pkg_dict: dict[str, Any]) -> str:
    """Compute deterministic SHA-256 digest of the canonical package body."""
    body = canonical_package_body(pkg_dict)
    encoded = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def slugify_package_name(name: str, *, prefix: str = "local") -> str:
    """Generate a safe lowercase ``<prefix>/<slug>`` package_id from arbitrary display names."""
    ascii_only = re.sub(r"[^a-z0-9]+", "-", str(name or "").strip().lower()).strip("-")
    if not ascii_only:
        ascii_only = hashlib.sha256(str(name or "pkg").encode("utf-8")).hexdigest()[:10]
    safe_prefix = re.sub(r"[^a-z0-9-]+", "", prefix.lower()) or "local"
    return f"{safe_prefix}/{ascii_only[:64]}"


def normalize_incoming_package(raw: dict[str, Any]) -> tuple[AstraPackage, str]:
    """Validate an incoming `.astra` package or wrap legacy prompt/council export envelopes."""
    if not isinstance(raw, dict):
        raise ValueError("Package payload must be a JSON object")

    raw_bytes = len(json.dumps(raw, ensure_ascii=False, allow_nan=False).encode("utf-8"))
    if raw_bytes > MAX_PACKAGE_BYTES:
        raise ValueError(f"Package exceeds maximum size limit ({MAX_PACKAGE_BYTES} bytes)")

    fmt = str(raw.get("format") or "").strip()
    if fmt == PACKAGE_FORMAT:
        return AstraPackage.model_validate(raw), PACKAGE_FORMAT

    if fmt == "astra-prompt-profile" and isinstance(raw.get("profile"), dict):
        prof = raw["profile"]
        name = str(prof.get("name") or raw.get("profile_id") or "Imported Prompt").strip()[:80]
        wrapped = {
            "format": PACKAGE_FORMAT,
            "spec_version": PACKAGE_SPEC_VERSION,
            "kind": "prompt",
            "package_id": slugify_package_name(name, prefix="legacy-prompt"),
            "version": "1.0.0",
            "metadata": {
                "name": name,
                "summary": str(prof.get("description") or "")[:240],
                "style": "discretionary",
            },
            "compatibility": {
                "min_client_version": "1.1.0",
                "venues": list(SUPPORTED_VENUES),
                "requires_llm": True,
            },
            "payload": {
                "name": name,
                "description": str(prof.get("description") or "")[:500],
                "editor_mode": prof.get("editor_mode") or "advanced",
                "pipelines": prof.get("pipelines") or {},
                "simple_policy": prof.get("simple_policy"),
                "trading_system": str(prof.get("trading_system") or ""),
                "trading_user": str(prof.get("trading_user") or ""),
                "evolution_system": str(prof.get("evolution_system") or ""),
                "evolution_user": str(prof.get("evolution_user") or ""),
                "allowed_variables": list(raw.get("allowed_variables") or []),
            },
        }
        pkg = AstraPackage.model_validate(wrapped)
        return pkg, "astra-prompt-profile"

    if fmt == "astra-council-config" and isinstance(raw.get("config"), dict):
        cfg = raw["config"]
        roles_raw = cfg.get("roles") if isinstance(cfg.get("roles"), dict) else {}
        clean_roles: dict[str, Any] = {}
        for rid, role in roles_raw.items():
            if not isinstance(role, dict):
                continue
            clean_roles[str(rid)] = {
                "id": str(role.get("id") or rid)[:48],
                "name": str(role.get("name") or rid)[:60],
                "role_title": str(role.get("role_title") or "")[:80],
                "description": str(role.get("description") or "")[:200],
                "prompt": str(role.get("prompt") or ""),
                "weight": float(role.get("weight", 0.3)),
                "temperature": float(role.get("temperature", 0.2)),
                "reasoning_effort": str(role.get("reasoning_effort") or "medium").lower(),
                "enabled": bool(role.get("enabled", True)),
                "is_arbitrator": bool(role.get("is_arbitrator", False)),
                "model_id": "",
            }
        wrapped = {
            "format": PACKAGE_FORMAT,
            "spec_version": PACKAGE_SPEC_VERSION,
            "kind": "council",
            "package_id": "legacy-council/imported-council",
            "version": "1.0.0",
            "metadata": {
                "name": "Imported Council Config",
                "summary": "Legacy astra-council-config envelope",
                "style": "discretionary",
            },
            "compatibility": {
                "min_client_version": "1.1.0",
                "venues": list(SUPPORTED_VENUES),
                "requires_llm": True,
                "requires_council": True,
            },
            "payload": {
                "enabled": bool(cfg.get("enabled", True)),
                "consensus_mode": str(cfg.get("consensus_mode") or "cio").lower(),
                "timeout_seconds": float(cfg.get("timeout_seconds", 60.0)),
                "max_cycle_budget_usd": float(cfg.get("max_cycle_budget_usd") or 0.0),
                "max_cycle_tokens": int(cfg.get("max_cycle_tokens") or 0),
                "roles": clean_roles,
            },
        }
        pkg = AstraPackage.model_validate(wrapped)
        return pkg, "astra-council-config"

    raise ValueError(
        f"Unsupported package format {fmt!r}; expected {PACKAGE_FORMAT!r}, "
        "'astra-prompt-profile', or 'astra-council-config'"
    )
