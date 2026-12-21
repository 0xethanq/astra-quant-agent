"""ASTRA 交易所适配层。

| 模块 | 内容 |
|---|---|
| `base.py` | `ExchangeCapabilities` 能力表 / `InstrumentSpec` / `BaseExchangeAdapter` |
| `okx.py` | OKX V5 公共行情只读适配器 |
| `gate.py` | Gate V4 USDT 永续合约适配器 |
| `binance.py` | Binance USDⓈ-M 永续合约适配器 |
| `env_profiles.py` | `(venue, environment)` 端点档单一入口 |
| `identity.py` | `AccountKey` 三元身份 (venue, environment, credential fingerprint) |
| `registry.py` | venue 注册表与执行门禁 `require_execution()` |
| `diagnostics.py` | 场所连通性诊断 |
| `listing.py` | 上币/交易对目录读取 |
| `routing_policy.py` | 选所路由策略 |
| `execution_contract.py` | 统一多所类型化执行契约与对冲腿索引 |
"""
from . import env_profiles
from .base import (
    BaseExchangeAdapter,
    ExchangeCapabilities,
    ExchangeCapabilityError,
    InstrumentSpec,
    canonical_base,
)
from .diagnostics import diagnose_venue_connection
from .execution_contract import (
    ExecutionContract,
    UnifiedExecutionClient,
    index_positions_by_leg,
)
from .identity import (
    ANON_CREDENTIAL,
    AccountKey,
    credential_fingerprint,
    is_sandbox_environment,
)
from .binance import BinanceAdapter
from .gate import GateAdapter
from .okx import OKXAdapter, OKXPublicAdapter
from .registry import (
    ADAPTER_EXECUTION_ENABLED,
    clear_instances,
    execution_open,
    get_adapter,
    is_registered,
    registered_venues,
    require_execution,
    resolve_symbol,
    venue_credentials,
    venue_passphrase,
    venue_testnet_enabled,
)

__all__ = [
    "BaseExchangeAdapter", "ExchangeCapabilities", "ExchangeCapabilityError",
    "ExecutionContract", "UnifiedExecutionClient", "index_positions_by_leg",
    "InstrumentSpec", "canonical_base",
    "OKXAdapter", "OKXPublicAdapter", "SandboxExchangeAdapter", "ADAPTER_EXECUTION_ENABLED", "execution_open",
    "get_adapter", "is_registered", "registered_venues", "require_execution",
    "resolve_symbol", "clear_instances", "venue_credentials", "venue_passphrase",
    "venue_testnet_enabled", "env_profiles", "diagnose_venue_connection",
    "AccountKey", "ANON_CREDENTIAL", "credential_fingerprint",
    "is_sandbox_environment",
]


def __getattr__(name: str):
    if name == "SandboxExchangeAdapter":
        from astra_backend.sandbox.adapter import SandboxExchangeAdapter
        return SandboxExchangeAdapter
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
