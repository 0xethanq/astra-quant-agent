"""`scripts/ai_factor_trader.py` 实盘交易执行子包（所有共享依赖均按调用期注入）。

## 模块清单

| 模块 | 内容 | 注入面 |
|---|---|---|
| `factors.py` | `fetch_single_instrument_data` 单标的行情/指标装配 | 宽（多函数） |
| `signals.py` | `evaluate_asset_signal` / `clamp` 多因子评分 | `asset_class_profiles` / `is_in_stop_cooldown` / `load_adaptive_config` |
| `protection.py` | 止损信号、棘轮移损、AI 收紧判定、平仓载荷/手续费 | `safe_float` 等，全部调用期注入 |
| `gates.py` | `order_margin_gate` / `equity_margin_cap` / `is_tradfi_market_liquid` | `MAX_SINGLE_ASSET_MARGIN` / `MAX_MARGIN_EQUITY_RATIO` |
| `position_mgmt.py` | `execute_ai_position_management` 主脑持仓指令执行器 | 文件路径 / `ai_tightens_stop` / `close_position_confirmed` / `okx_rest` / `venue_registry` / `current_environment`，调用期注入 |
| `brackets.py` | `normalize_bracket_prices` 三价顺序钳制 + `reanchor_brackets_to_market` 市价保护价重锚 | 无（纯函数） |
| `pyramiding.py` | `pyramiding_gate` 顺势浮盈加仓五条门禁 | 风控常量与中间量，调用期注入 |
| `order_intent.py` | `resolve_entry_prices` 三价定价 + `build_order_intent` 下单载荷装配 | 全部入参；保证金闸门/权益顶留在门面 |
| `notifications.py` | `entry_action_message` / `entry_failure_message` / `trade_open_kwargs` 方向文案与通知参数 | 方向入参；单型字调用期读 `ASTRA_ORDER_MODE` |
| `cycle_snapshot.py` | `build_state_payload` 面板状态快照 + `venue_position_span` 持仓构成行 | 信号求值函数，调用期 |
| `signal_snapshot.py` | `build_signal_snapshot` 开仓时刻因果/数理/舆情观测组装 | 调用期注入 `DATA_DIR` |
| `close_evidence.py` | `build_close_evidence` / `append_close_evidence` / `resolve_decision_attribution` / `exit_cause_label` / `load_close_evidence` 平仓证据归档 | 调用期注入 `DATA_DIR` 派生路径 |
| `cycle_stages.py` | `execute_portfolio` 周期阶段封装：`fetch_positions_and_reconcile` / `preflight_reconcile_and_housekeeping` / `fetch_universe_and_manage_positions` / `persist_state_and_sync_ledger` | 同名 kw-only 入参；返回 None 表示本周期中止 |
| `cycle_orchestrator.py` | 周期级文件锁与 15m 同槽防重、节流与暂停判断、阶段后状态重刷及 Stage 5 反转重评 | 调用期解析门面锁/槽路径与环境 |
| `state_snapshot.py` | 追踪器读写与 `UnreadableTrackers` 保护、原子 JSON 落盘、信号日记、观望诊断与周期披露 | 调用期注入路径与序列化回调 |
| `entry_execution.py` | `execute_entry_scan` 入场扫描主循环 + `submitted_bracket` | 41 项同名入参 |
| `entry_support.py` | `resolve_confidence_tier_and_entry_plan` / `handle_accepted_protection_or_tracker` / BBO 刷新等入场辅助 | 调用期注入 |
| `entry_guards.py` | 4H/大盘逆势过滤、冷却期与 Phase 2B 相关性风控前置实现 | 调用期由 `entry_execution` 注入 |
| `cycle_helpers.py` | 市场快照归档、观望诊断渲染、事件唤醒与决策节流实现 | 调用期由 `ai_factor_trader` 注入 |
| `confidence_sizing.py` | 风控配置映射至置信度、杠杆、持仓时间与下单方式 | risk_constants |
| `holding_health.py` | 单侧无进展、回吐和恶化指标，供机械退出、Agent 和哨兵复用 | risk_constants |
| `position_exit.py` | `manage_position_tp_and_trailing` 持仓机械退出主流程 | 同名注入 17 项；非 OKX 只读跳过 |
| `managed_exit_kernel.py` | `compute_managed_exit_thresholds` / `evaluate_managed_exit_step` 实盘与沙箱共用阶梯锁利/减险/动能回撤内核 | 无（支持 `ratchet_fn` 注入） |
| `order_submit.py` | `submit_protected_limit_order` 受保护限价单提交（唯一落单入口） | 同名注入 11 项 |
| `order_validation.py` | 下单前价格重锚、几何复验、穿价/远价校验、杠杆同步与张数校验 | 由 `order_submit` 调用期注入 |
| `order_dispatch.py` | 幂等 `clOrdId` 生成、意图追踪初始化与不确定传输错误回查 | 由 `order_submit` 调用期注入 |
| `order_protection_attach.py` | 成交回查确认、云端保护腿核验与最终归因更新 | 由 `order_submit` 调用期注入 |
| `routing_policy.py` | 路由与预算政策域：`load_routing_mode` / `load_preferred_venue` / `portfolio_risk_budget_usdt` / `estimate_margin_usdt` / `portfolio_budget_guard` / `route_and_reserve_signal` | 调用期注入模块与配置 |
| `venue_query.py` | `query_positions` / `venue_execution_ready` / `fetch_other_venue_positions` / `_venue_health_stamp` / `close_position_confirmed` | 同名按调用期/引用注入 |
| `cloud_protection.py` | `_live_oco_coverage` / `ensure_cloud_position_protection` / `sync_cloud_algo_stop` 云端 OCO 与条件单同步 | 同名注入 |
| `entry_outcomes.py` | 记录入场执行结果，核验委托、撤销与成交状态 | 只读交易所接口与本地快照 |
| `order_execution.py` | 将交易所订单状态、累计成交与手续费归一化为追踪字段 | 无（纯转换） |
| `scenario_exit.py` | 按策略场景识别区间或突破失效的退出条件 | 策略追踪器与已收盘 K 线 |
| `order_lifecycle.py` | `clean_stale_open_orders` 超时挂单回收 + `reconcile_pending_orders` 重启接管对账 | 同名注入 |
| `ledger_writer.py` | `record_trade` 成交双写台账（JSON + SQLite）+ `record_open_intent` 意图簿清理 | 同名注入 |
| `circuit_guard.py` | `check_black_swan_sentinel` 黑天鹅哨兵 + `is_circuit_breaker_active` 开仓熔断三查 | 门面调用期注入 |
| `leverage.py` | `clamp_ai_leverage` AI 杠杆夹取 | MIN/MAX_LEVERAGE + 池上限 |
| `sizing.py` | `size_for_decision` 按 AI 决策推导下单张数 | quantize_size + max_size_within_margin |
| `position_universe.py` | `collect_okx_position_payloads` 从因子快照摘出 OKX 在仓并补追踪器字段 | 无（纯装配） |
| `data_shape.py` | 生产数据产物形状校验 + `read_json_safe` | 无（纯函数） |
| `reservation_reconcile.py` | `_utc_age_seconds` + `reconcile_reservation_ledger` 预留台账回笼 | 调用期注入 |
| `scale_out.py` | `execute_scale_out_if_eligible` 分批止盈执行引擎 | 调用期注入 |
| `tp1.py` | TP1/TP2 单一真源与几何守卫 | 无（纯函数） |
| `legs.py` | 持仓保护双腿编排（TP1 腿 + 余仓腿） | `okx_rest` 调用期注入 |
| `tp_sync.py` | 持仓中调整止盈的腿感知 amend | `okx_rest` 调用期注入 |
| `venue_protection.py` | 保护腿覆盖核验与逐腿归属判定：`scan_protective_orders` / `attribute_protective_orders` / `read_ledger_rows` | 零门面注入 |
| `session.py` | 交易时段闸门（窗口解析与 `manage_only` / `off` 判定；配置缺失按全天候运行） | 无（纯函数） |
| `trigger_scanner.py` | 高频事件扫描器（扫描 `factor_library_snapshot.json` 唤醒主脑） | 无（纯函数） |

## 约束

1. **子模块不得在 import 期绑定门面全局名字**：一律通过调用期入参注入，保证热重载与测试 patch 生效。
2. **门面保留真实 `def name(...)` 转发函数**：避免使用 `name = impl` 别名破坏源码定位。
3. **`execute_portfolio` 保持长短双分支测试锚点**（`resolve_entry_prices` / `build_order_intent` / `normalize_bracket_prices` / `order_margin_gate` / `notify_trade_open`）。
"""
