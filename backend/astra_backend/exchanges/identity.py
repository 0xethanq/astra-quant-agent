"""AccountKey 三元身份模型（venue, environment, credential_fingerprint），隔离多环境与密钥轮换缓存。"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass

#: 凭证未配置的显式哨兵（不参与任何真实账户语义）
ANON_CREDENTIAL = "anon"

#: profile 档名中属于「沙盒/模拟资金环境」的三个取值（执行许可走独立开关）
SANDBOX_ENVIRONMENTS = frozenset({"sandbox", "demo", "testnet"})


def credential_fingerprint(api_key: str) -> str:
    """(api_key or anon) → sha256 前 12 位 hex。纯函数，零 IO。"""
    seed = str(api_key or "").strip() or ANON_CREDENTIAL
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]


def is_sandbox_environment(environment: str) -> bool:
    return str(environment or "").strip().lower() in SANDBOX_ENVIRONMENTS


@dataclass(frozen=True)
class AccountKey:
    """适配器实例缓存的三元身份键。frozen+hashable，直接做 dict key。"""

    venue: str
    environment: str
    fingerprint: str

    def __str__(self) -> str:  # 诊断用；fingerprint 已是单向摘要
        return f"{self.venue}:{self.environment}:{self.fingerprint}"
