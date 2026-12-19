"""生命周期台账构建子包（公开门面为 `scripts/sync_full_ledger.py`，时间与 I/O 依赖由调用方注入）。

## 模块清单

| 模块 | 内容 | 注入面 |
|---|---|---|
| `okx_history.py` | `build_okx_trade(...)` —— 将 OKX 成交/账单原始行规范化为台账行 | 无（纯转换） |
| `gate_history.py` | `build_gate_trade(...)` —— 将 Gate V4 `positions_history` 原始行折为台账行 | 无（纯转换） |
| `binance_history.py` | `build_binance_trade(...)` —— 将 Binance USDⓈ-M `positions_history` 原始行折为台账行 | 无（纯转换） |
| `merge.py` | `merge_lifecycle_trades(...)` —— 旧台账与本轮新成交的合并去重 | 无（纯入参） |
| `evidence_join.py` | `enrich_closed_rows_with_evidence(...)` —— 按标的/方向/开仓时间容差关联平仓证据并标注 `exit_reason_source` | 无（纯入参，零 I/O） |
| `holdings.py` | `judge_position_side(...)` 方向判定与 `format_holding_duration(...)` 时长格式化 | `datetime` 调用方注入 |
| `notify.py` | `notify_newly_closed_trades(...)` —— 台账落盘后推送新平仓通知（失败只告警） | 依赖由参数传入 |
| `persistence.py` | SQLite 历史币种读取、初始状态/旧台账加载、意图快照回填、孤儿生命周期对账与原子落盘 | 路径与回调由参数注入 |
| `canonical.py` | 语言无关台账枚举归一（`side_code` / `status_code` / `exit_reason_code` / `duration_seconds`），旧中文行兼容回退 | 无（纯转换） |
"""
