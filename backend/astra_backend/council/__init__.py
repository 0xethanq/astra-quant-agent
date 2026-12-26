"""投委会辩论与共识子包（子模块不得 import `council_manager.py`，配置常量经调用方传入）。

## 模块清单

| 模块 | 内容 |
|---|---|
| `debate.py` | 辩论引擎：整场辩论编排与预算管理 |
| `debate_seats.py` | 单席位提案/质询调用、V3 风险否决终审与风控边界解析 |
| `policy.py` | 常量与预设模板（共识模式、超时下限、`DEFAULT_PRESET_TEMPLATES`） |
| `presets.py` / `roster.py` | 预设与花名册的纯数据/纯计算部件 |
| `role_normalizer.py` | CIO 终审输出的 `adopted_role` 归一化（纯函数，无 I/O） |
| `consensus.py` | 报价单结构化解析与共识度量化计算（纯函数，无 I/O） |
| `attribution.py` | 席位历史采纳战绩与胜率归因统计（纯数据计算） |
| `docket.py` | Compile trading proposals, critiques, consensus and seat scorecards |
"""
