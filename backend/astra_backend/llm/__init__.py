"""LLM 子系统（llm_manager 为测试注入接缝门面，本包提供核心子模块）。

模块清单
--------
| 模块 | 职责 |
|---|---|
| `policy.py` | 不可变策略常量（重试/回退预算、支持的 API 格式、默认供应商） |
| `capabilities.py` | 模型能力/思考类型/API 格式探测 |
| `providers.py` | 端点拼装与供应商辅助 |
| `transport.py` | 三协议请求构造与响应解析（含缓存/截断指标） |
| `call.py` | 统一执行器（重试、回退、连接自检） |
| `failover.py` | 回退事件记录 |
| `store.py` | 配置读写、激活与供应商管理门面 |
| `credential_sync.py` | LLM 凭据加解密水化、Fernet 落盘与 `.env` 同步 |
| `config_loader.py` | 配置初始化 (`init_llm_config`)、加载规范化与活跃/回退运行时解析 |
| `model_registry.py` | 主脑一键激活、全局韧性配置与模型增删 |
| `provider_repo.py` | 供应商增改、开关、清空与级联删除 |
| `store_normalize.py` | 配置规范化与脱敏 |
| `store_upsert.py` | 供应商/模型写入辅助 |
| `env_sync.py` | 与 `.env` 的双向同步 |
| `util.py` | 通用小工具 |
| `model_health.py` | 模型条目**结构自检**（密钥/供应商/格式/路径；只判结构，不据运行态判死） |
| `query_cache.py` | 应用层 L1 精确哈希查询缓存（带 TTL、LRU 与持久化） |
"""
