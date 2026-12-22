"""`scripts/ai_brain_trader.py` 主脑决策子包（所有可替换全局与风控常量均按调用期注入）。

## 模块清单

| 模块 | 内容 | 主要注入面 |
|---|---|---|
| `packages.py` | `fetch_single_instrument_package` 单标的数据包装配 | `fetch_candles` / `fetch_single_indicator` |
| `package_cache.py` | 行情源降级兜底与多空/宏观缓存组装辅助 | 调用期注入 |
| `decisions.py` | `validate_and_filter_decision` + `assemble_decision_cache` 决策校验与缓存装配 | `data_dir` / 杠杆范围 / `safe_float` / `get_system_version_tag` / `validate`（4 位置参数） |
| `cycle_parts.py` | `normalize_position_management` / `build_effective_prompt_text` / `build_history_record` | `safe_float` |
| `prompt.py` | `construct_full_market_prompt` 全市场提示词装配 | 提示词与风控常量、路径及持仓/挂单文本构造器（调用期注入防快照过期） |
| `snapshot_builder.py` | `build_canonical_market_snapshot` / `compute_thesis_drift` | 无（纯确定性快照与假设漂移装配） |
| `portfolio_v2.py` | `PORTFOLIO_PLAN_V2_JSON_SCHEMA` / `validate_and_normalize_portfolio_plan_v2` | 无（纯契约校验与成本净R:R计算） |
| `runtime.py` | `capture_policy_snapshot` 策略快照冻结 + `resolve_llm_runtime` 运行时解析 | 门面配置与运行时调用器 |
| `entry_watches.py` | 管理等待触发的入场计划与失效判定 | 缓存路径、账户范围与行情快照 |
| `snapshots.py` | `update_factor_library_snapshot` + `write_prompt_snapshot` 快照写入 | 无（失败仅告警） |
| `dispatch.py` | `dispatch_llm_and_persist_decisions` LLM 请求派发、解析校验与落盘 | 36 项同名注入 |
| `dispatch_trace.py` | TraceStore 记录与 JSON 解析修复辅助 | 无（内部辅助） |
| `dispatch_v3.py` | `_dispatch_v3_and_persist_decisions` V3/QuantPure 组合分配与落盘 | 调用期注入 |
| `risk_budget.py` | `build_risk_budget_text` 自适应周期风险预算 prompt 小节 | 无（动态读取 `risk_constants` 与池规模） |
| `cycle_runner.py` | `collect_cycle_packages` / `populate_runtime_context` / 挂单撤单辅助 | 调用期注入 |
| `output_schema.py` | `READONLY_OUTPUT_SCHEMA` / `READONLY_OUTPUT_SCHEMA_EN` / `SYSTEM_PROMPT` 只读 JSON 契约 | 无（纯静态常量） |
| `account_text.py` | `build_position_lines` + `build_pending_order_lines` 在途仓单三态文本 | 调用期注入 |
| `calibration.py` | `calibrate_confidence`（Beta-Binomial 收缩）+ `net_expected_value_r` | 无（纯函数 + 可选台账路径） |
| `veto.py` | `build_no_candidate_output` / `build_veto_prompts` / `merge_veto_results` / `build_v3_veto_prompts` / `parse_v3_veto_response` | 无（纯计算与提示词装配） |
| `portfolio_allocator.py` | `allocate_portfolio_v3` / `build_v3_candidate_decisions` / `select_execution_style` | 无（Live/Shadow/Replay 统一组合分配内核） |
| `stage5_reeval.py` | `run_stage5_reversal_reeval` 盘中平仓后反转重评 | 无（可选注入 `llm_request_fn`） |
| `shared_signal_cycle.py` | 跨所共享信号总线的从站零 LLM 消费落盘与主站发布编排 | 调用期注入 |
"""
