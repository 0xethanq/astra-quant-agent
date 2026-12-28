"""Request and response schemas for ASTRA backend."""
from __future__ import annotations
import re
from typing import Any
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class StrictRequestModel(BaseModel):
    """Strict request DTO base rejecting unexpected extra keys."""

    model_config = ConfigDict(extra="forbid")


class CompatRequestModel(BaseModel):
    """Explicit opt-in base for legacy request DTOs tolerating extra keys."""

    model_config = ConfigDict(extra="ignore")


class AdminLoginRequest(StrictRequestModel):
    username: str = Field(min_length=3, max_length=32)
    password: str = Field(min_length=1, max_length=128)


class AdminCreateRequest(StrictRequestModel):
    username: str = Field(min_length=3, max_length=32)
    password: str = Field(min_length=12, max_length=128)
    role: str = Field(default="admin", pattern=r"^(superadmin|admin)$")


class AdminPasswordRequest(StrictRequestModel):
    current_password: str = Field(default="", max_length=128)
    new_password: str = Field(min_length=12, max_length=128)


class AdminEnabledRequest(StrictRequestModel):
    enabled: bool


class AdminUnlockRequest(StrictRequestModel):
    confirmation: str = Field(min_length=12, max_length=100)


class MultiExchangeUpdate(StrictRequestModel):
    okx_live_api_key: str | None = None
    okx_live_secret_key: str | None = None
    okx_live_passphrase: str | None = None
    okx_demo_api_key: str | None = None
    okx_demo_secret_key: str | None = None
    okx_demo_passphrase: str | None = None
    okx_execution: bool | None = None      # ASTRA_OKX_EXECUTION 总开关
    okx_environment: str | None = None     # OKX 资金环境：demo|live
    venue_live_api_key: str | None = None
    venue_live_secret_key: str | None = None
    venue_live_passphrase: str | None = None
    venue_demo_api_key: str | None = None
    venue_demo_secret_key: str | None = None
    venue_demo_passphrase: str | None = None
    venue_execution: bool | None = None
    venue_environment: str | None = None
    preferred_venue: str | None = None  # 全局路由首选（合法值见 routing_policy.VALID_PREFERRED_VENUES）
    routing_mode: str | None = None     # 选所路由模式：auto|balanced|split
    confirmation: str = ""               # 变更执行开关必须精确确认短语


class VenueTestConnectionRequest(StrictRequestModel):
    venue: str = Field(..., pattern=r"^(okx|gate|binance)$")
    environment: str = Field(default="live", pattern=r"^(live|demo|testnet|sandbox)$")
    api_key: str | None = None
    secret_key: str | None = None
    passphrase: str | None = None
    timeout: float = Field(default=8.0, ge=1.0, le=30.0)


class AdminConfigUpdate(StrictRequestModel):
    okx_environment: str | None = Field(default=None, pattern=r"^(demo|live|testnet)$")
    okx_live_api_key: str | None = None
    okx_live_secret_key: str | None = None
    okx_live_passphrase: str | None = None
    okx_demo_api_key: str | None = None
    okx_demo_secret_key: str | None = None
    okx_demo_passphrase: str | None = None
    okx_api_key: str | None = None
    okx_secret_key: str | None = None
    okx_passphrase: str | None = None
    okx_simulated: bool | None = None
    venue_environment: str | None = Field(default=None, pattern=r"^(demo|live|testnet)$")
    venue_live_api_key: str | None = None
    venue_live_secret_key: str | None = None
    venue_live_passphrase: str | None = None
    venue_demo_api_key: str | None = None
    venue_demo_secret_key: str | None = None
    venue_demo_passphrase: str | None = None
    llm_base_url: str | None = None
    llm_api_key: str | None = None
    llm_model: str | None = None
    llm_reasoning_effort: str | None = Field(default=None, pattern=r"^(low|medium|high|minimal|none|auto)$")
    notification_webhook: str | None = None
    manual_close_enabled: bool | None = None
    order_mode: str | None = Field(default=None, pattern=r"^(limit|market|smart)$")
    scale_out_enabled: bool | None = None
    scale_out_ratio: float | None = Field(default=None, ge=0.1, le=0.9)
    scale_out_trigger_atr: float | None = Field(default=None, ge=0.5, le=5.0)


class LLMActivateRequest(StrictRequestModel):
    model_id: str
    provider_id: str | None = None
    reasoning_effort: str | None = Field(default=None, pattern=r"^(low|medium|high|minimal|none|auto|max|xhigh)$")
    thinking_timeout: float | None = Field(default=None, ge=5.0, le=1800.0)


class LLMSettingsUpdateRequest(StrictRequestModel):
    thinking_timeout: float | None = Field(default=None, ge=5.0, le=1800.0)
    active_model_id: str | None = None
    reasoning_effort: str | None = None
    request_attempts: int | None = Field(default=None, ge=1, le=10)
    fallback_model_ids: list[str] | None = None


class LLMTestRequest(StrictRequestModel):
    model: str
    provider_id: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    api_format: str = "openai_chat"
    reasoning_effort: str = Field(default="auto", pattern=r"^(low|medium|high|minimal|none|auto)$")
    reasoning_type: str = "auto"


class LLMProviderUpsertRequest(StrictRequestModel):
    id: str | None = None
    name: str
    type: str | None = None
    group: str | None = "其他"
    enabled: bool | None = False
    multi_key_enabled: bool | None = False
    response_api_enabled: bool | None = False
    base_url: str
    api_key: str | None = None
    api_format: str | None = "openai_chat"
    api_path: str | None = "/chat/completions"
    description: str | None = ""
    models: list[dict[str, Any]] | None = None


class LLMProviderToggleRequest(StrictRequestModel):
    enabled: bool | None = None


class LLMModelUpsertRequest(StrictRequestModel):
    id: str
    name: str | None = None
    provider_id: str | None = None
    provider_name: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    api_format: str = "openai_chat"
    reasoning_type: str = "auto"
    default_effort: str | None = None
    reasoning_effort: str | None = None
    capabilities: list[str] | None = None
    context_length: int | None = None
    description: str | None = ""


class LLMFetchModelsRequest(StrictRequestModel):
    base_url: str | None = None
    api_key: str | None = None
    provider_id: str | None = None


class CouncilSeatEdit(StrictRequestModel):
    name: str | None = Field(default=None, max_length=80)
    enabled: bool | None = None
    weight: float | None = Field(default=None, ge=0, le=1)
    model_id: str | None = Field(default=None, max_length=120)
    reasoning_effort: str | None = Field(default=None, max_length=32)
    temperature: float | None = Field(default=None, ge=0, le=1)
    prompt: str | None = Field(default=None, max_length=20000)
    # Accept metadata from older clients, but only the persisted roster owns it.
    id: str | None = None
    is_arbitrator: bool | None = None
    role_title: str | None = None
    description: str | None = None


class CouncilConfigUpdateRequest(StrictRequestModel):
    expected_revision: str | None = Field(default=None, max_length=64)
    enabled: bool
    consensus_mode: str = Field(default="standard")
    # 与 council_manager.MIN/MAX/DEFAULT_COUNCIL_TIMEOUT 同源
    # （旧默认 60 与引擎默认 240 不一致，管理员不改这一项时前后端口径就不同）
    timeout_seconds: float = Field(default=240.0, ge=30.0, le=420.0)
    max_cycle_budget_usd: float = Field(default=0.0, ge=0.0, le=100.0)
    max_cycle_tokens: int = Field(default=0, ge=0, le=2_000_000)
    roles: dict[str, CouncilSeatEdit]


class CouncilApplySuiteRequest(StrictRequestModel):
    suite_id: str


class CouncilResetRoleRequest(StrictRequestModel):
    role_id: str


class CouncilImportRequest(StrictRequestModel):
    payload: dict[str, Any]


class CouncilTestRequest(StrictRequestModel):
    mock_market_prompt: str | None = None


class InitialCapitalUpdate(StrictRequestModel):
    initial_capital: float = Field(gt=0, le=1_000_000_000)
    confirmation: str = Field(min_length=1, max_length=80)


class ResetTimeUpdate(StrictRequestModel):
    reset_time: str = Field(min_length=10, max_length=30)
    confirmation: str = Field(min_length=1, max_length=80)


class GatewayReplayRequest(StrictRequestModel):
    confirmation: str


class InstrumentAddRequest(StrictRequestModel):
    inst_id: str = Field(pattern=r"^[A-Z0-9]{2,15}(?:-USDT-SWAP|_USDT|USDT)$")


class InstrumentDeleteRequest(StrictRequestModel):
    confirmation: str = ""


class ManualCloseRequest(StrictRequestModel):
    close_token: str = Field(min_length=20, max_length=200)
    admin_password: str = Field(min_length=1, max_length=128)
    confirmation: str = Field(min_length=8, max_length=200)
    venue: str = Field(default="okx")


class UpdateRequest(StrictRequestModel):
    confirmation: str
    version: str | None = Field(default=None, max_length=29)
    commit: str | None = Field(default=None, max_length=40)


class PromptOverrideRequest(StrictRequestModel):
    content: str = Field(max_length=12000)


class PromptLibraryUpdate(StrictRequestModel):
    # 出厂预设为 allpattern_swing / high_risk_momentum（含英文版）；保留 stable/aggressive 以兼容旧客户端请求
    active_style: str = Field(
        pattern=r"^(allpattern_swing|allpattern_swing_en|high_risk_momentum|high_risk_momentum_en|stable|aggressive|custom)$"
    )
    trading_system: str = Field(default="", max_length=12000)
    trading_user: str = Field(default="", max_length=12000)
    evolution_system: str = Field(default="", max_length=12000)
    evolution_user: str = Field(default="", max_length=12000)


class PromptProfileCreateRequest(StrictRequestModel):
    name: str = Field(min_length=1, max_length=60)
    description: str = Field(default="", max_length=240)
    source_id: str = Field(default="allpattern_swing", max_length=80)

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        clean = v.strip()
        if not clean:
            raise ValueError("方案名称不能为空")
        return clean


class PromptProfileUpdateRequest(CompatRequestModel):
    name: str | None = Field(default=None, min_length=1, max_length=60)
    description: str | None = Field(default=None, max_length=240)
    enabled: bool | None = None
    editor_mode: str | None = Field(default=None, pattern=r"^(simple|advanced|modules)$")
    simple_policy: dict[str, Any] | None = None
    pipelines: dict[str, list[dict[str, Any]]] | None = None
    trading_system: str | None = Field(default=None, max_length=12000)
    trading_user: str | None = Field(default=None, max_length=12000)
    evolution_system: str | None = Field(default=None, max_length=12000)
    evolution_user: str | None = Field(default=None, max_length=12000)
    note: str = Field(default="后台更新", max_length=240)

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str | None) -> str | None:
        if v is not None:
            clean = v.strip()
            if not clean:
                raise ValueError("方案名称不能为空")
            return clean
        return v


class PromptImportRequest(StrictRequestModel):
    payload: dict[str, Any]
    name_override: str = Field(default="", max_length=60)


class PromptRollbackRequest(StrictRequestModel):
    revision_id: str = Field(min_length=1, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")


class BackupJobCreateRequest(StrictRequestModel):
    name: str = Field(min_length=1, max_length=80)
    source_id: str = Field(default="nightly-default", max_length=80)


class BackupJobUpdateRequest(StrictRequestModel):
    job: dict[str, Any]


class SimpleBackupUpdateRequest(StrictRequestModel):
    enabled: bool = True
    schedule_time: str = Field(default="02:00", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    destination: str = Field(pattern=r"^(local|s3|oss|webdav|baidu_oauth)$")
    retention: int = Field(default=3, ge=1, le=365)
    endpoint: str = Field(default="", max_length=300)
    bucket: str = Field(default="", max_length=120)
    credentials: dict[str, str] = Field(default_factory=dict)


class BackupCredentialUpdateRequest(StrictRequestModel):
    credential_ref: str = Field(min_length=1, max_length=100)
    credentials: dict[str, str]


class BackupJobRunRequest(StrictRequestModel):
    confirmation: str


class BackupJobImportRequest(StrictRequestModel):
    payload: dict[str, Any]
    name_override: str = Field(default="", max_length=80)


class BackupVerifyRequest(StrictRequestModel):
    archive_path: str = Field(min_length=1, max_length=300)
    expected_sha256: str = Field(default="", max_length=64)
    key_env: str = Field(default="", max_length=64)


class ChannelToggleRequest(StrictRequestModel):
    enabled: bool
    webhook_url: str | None = None
    discord_webhook: str | None = None
    slack_webhook: str | None = None
    wechat_webhook: str | None = None
    feishu_webhook: str | None = None
    feishu_secret: str | None = None
    dingtalk_webhook: str | None = None
    dingtalk_secret: str | None = None
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    telegram_api_base: str | None = None
    qq_app_id: str | None = None
    qq_client_secret: str | None = None
    qq_openid: str | None = None


class BackupMethodsUpdate(StrictRequestModel):
    baidu_enabled: bool
    local_enabled: bool
    local_retention: int = Field(ge=1, le=30)
    sqlite_enabled: bool
    sqlite_retention: int = Field(ge=1, le=90)


class NotificationConfigUpdate(StrictRequestModel):
    webhook_enabled: bool = False
    webhook_url: str = ""
    discord_enabled: bool = False
    discord_webhook: str = ""
    slack_enabled: bool = False
    slack_webhook: str = ""
    wechat_enabled: bool = False
    wechat_webhook: str = ""
    feishu_enabled: bool = False
    feishu_webhook: str = ""
    feishu_secret: str | None = None
    dingtalk_enabled: bool = False
    dingtalk_webhook: str = ""
    dingtalk_secret: str | None = None
    telegram_enabled: bool = False
    telegram_bot_token: str | None = None
    telegram_chat_id: str = ""
    telegram_api_base: str | None = None
    qq_enabled: bool = False
    qq_app_id: str = ""
    qq_client_secret: str | None = None
    qq_openid: str = ""


class QQOpenIDCaptureStartRequest(StrictRequestModel):
    app_id: str | None = None
    client_secret: str | None = None
    timeout: int = Field(default=60, ge=10, le=300)


class NotificationTestRequest(StrictRequestModel):
    channel: str = Field(pattern=r"^(webhook|discord|slack|wechat|telegram|qq|feishu|dingtalk)$")
    confirmation: str = ""


class NotificationScheduleUpdate(StrictRequestModel):
    briefing_times: list[str] = Field(min_length=1, max_length=6)
    timezone: str | None = Field(default=None, max_length=64)


class TradingSessionWindow(StrictRequestModel):
    """一段交易时段。`days` 为 `0=周一 … 6=周日`，空 = 每天；`end <= start` = 跨午夜。"""
    days: list[int] = Field(default_factory=list, max_length=7)
    start: str = Field(min_length=1, max_length=5)
    end: str = Field(min_length=1, max_length=5)


class TradingSessionUpdate(StrictRequestModel):
    """交易时段配置的写入载荷（上限 12 段：够表达一周的常规窗口，又不至于让页面失控）。

    ⚠️ 归一化与校验的**唯一实现**在 `scripts/trader/session.py::normalize_session`
    （路由调用它），保证"页面校验口径 == 交易引擎判定口径"。
    """
    enabled: bool = False
    mode_outside: str = Field(default="manage_only", max_length=16)
    timezone: str | None = Field(default=None, max_length=64)
    windows: list[TradingSessionWindow] = Field(default_factory=list, max_length=12)


class BackupRequest(StrictRequestModel):
    confirmation: str


class BackupRestoreRequest(StrictRequestModel):
    archive_name: str
    confirmation: str
    key_env: str = Field(default="", max_length=64)


class MemoryItemRequest(StrictRequestModel):
    expected_version: str | None = Field(default=None, max_length=64)
    text: str = Field(min_length=1, max_length=1000)


class MemoryUpdateAllRequest(StrictRequestModel):
    expected_version: str | None = Field(default=None, max_length=64)
    items: list[str] = Field(min_length=0, max_length=50)


class RiskConfigUpdate(BaseModel):
    # Contract test RiskConfigUpdateTests::test_unknown_fields_are_ignored pins ignore semantics.
    model_config = ConfigDict(extra="ignore")
    values: dict[str, Any] = Field(default_factory=dict)
    suite_id: str = ""
    # 越过"极端值"线时须逐字提交 HIGH RISK（前端弹逐字确认框）
    confirmation: str = ""


class RiskResetRequest(StrictRequestModel):
    confirmation: str = ""


class PolicyArchiveRequest(StrictRequestModel):
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=240)
    tags: list[str] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        clean = v.strip()
        if not clean:
            raise ValueError("快照名称不能为空")
        return clean


class PolicyRestoreRequest(StrictRequestModel):
    policy_hash: str = Field(default="", min_length=0, max_length=64)

    @model_validator(mode="before")
    @classmethod
    def unify_hash(cls, data: Any) -> Any:
        if isinstance(data, dict):
            normalized = dict(data)
            legacy_hash = normalized.pop("hash", None)
            val = normalized.get("policy_hash") or legacy_hash or ""
            if not re.match(r"^[a-zA-Z0-9_-]{6,64}$", val):
                raise ValueError("policy_hash 必须为 6~64 位的字母、数字、下划线或短横线")
            normalized["policy_hash"] = val
            return normalized
        return data


class SystemSetupRequest(StrictRequestModel):
    okx_env: str = Field(default="demo")
    okx_api_key: str = Field(default="")
    okx_secret_key: str = Field(default="")
    okx_passphrase: str = Field(default="")
    venue_env: str | None = Field(default=None)
    venue_api_key: str | None = Field(default=None)
    venue_secret_key: str | None = Field(default=None)
    venue_passphrase: str | None = Field(default=None)
    llm_base_url: str = Field(default="https://api.deepseek.com/v1")
    llm_api_key: str = Field(default="")
    llm_model: str = Field(default="deepseek-chat")
    llm_reasoning_effort: str = Field(default="high")
    risk_profile: str = Field(default="balanced")
    # 初始本金基线：可选。留空表示沿用现有基线（全新安装默认 10,000）。
    # 它只影响累计盈亏/ROI 口径，不会改动已有交易台账的起算时间。
    initial_capital: float | None = Field(default=None, gt=0, le=1_000_000_000)
    admin_password: str = Field(default="")


class AgentConfigUpdateRequest(StrictRequestModel):
    model_id: str | None = Field(default=None, max_length=120)
    fallback_model_id: str | None = Field(default=None, max_length=120)
    reasoning_effort: str | None = Field(default=None, pattern=r"^(none|minimal|low|medium|high)$")
    max_tool_rounds: int | None = Field(default=None, ge=1, le=15)


class AgentSessionCreateRequest(StrictRequestModel):
    title: str = Field(default="", max_length=80)
    model_id: str = Field(default="auto", max_length=120)


class AgentSessionUpdateRequest(StrictRequestModel):
    title: str | None = Field(default=None, min_length=1, max_length=80)
    model_id: str | None = Field(default=None, max_length=120)
    pinned: bool | None = None


class AgentSessionForkRequest(StrictRequestModel):
    upto_message_id: int | None = Field(default=None, ge=1)
    title: str | None = Field(default=None, min_length=1, max_length=80)


class AgentChatRequest(StrictRequestModel):
    mode: str = Field(default="manage", pattern=r"^(analysis|manage|develop)$")
    token_budget: int = Field(default=32000, ge=2000, le=120000, strict=True)
    message: str = Field(min_length=1, max_length=8000)
    model_id: str | None = Field(default=None, max_length=120)
    reasoning_effort: str | None = Field(default=None, pattern=r"^(none|minimal|low|medium|high)$")


class AgentProposalPrecheckRequest(StrictRequestModel):
    item_overrides: dict[str, dict[str, Any]] = Field(default_factory=dict)


class AgentProposalApplyRequest(StrictRequestModel):
    selected_item_ids: list[str] | None = None
    confirmations: dict[str, str] = Field(default_factory=dict)
    item_overrides: dict[str, dict[str, Any]] = Field(default_factory=dict)


class AgentProposalReconcileRequest(StrictRequestModel):
    resolution: str = Field(default="inspect", pattern=r"^(inspect|archive_unknown)$")


class AgentProposalRejectRequest(StrictRequestModel):
    reason: str = Field(default="", max_length=200)


class AgentPreferenceCreateRequest(StrictRequestModel):
    content: str = Field(min_length=2, max_length=500)
    category: str = Field(default="general", pattern=r"^(general|style|risk_focus|reporting)$")


class AgentPreferenceUpdateRequest(StrictRequestModel):
    content: str | None = Field(default=None, min_length=2, max_length=500)
    category: str | None = Field(default=None, pattern=r"^(general|style|risk_focus|reporting)$")
    active: bool | None = None

