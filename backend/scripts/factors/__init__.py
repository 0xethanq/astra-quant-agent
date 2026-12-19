"""`scripts/factor_library.py` 多维量化因子子包（行情取数留门面，纯计算与装配下沉本包）。

## 模块清单

| 模块 | 内容 | 注入面 |
|---|---|---|
| `defaults.py` | `build_default_factors(inst_id, name)` —— 7 梯队默认因子结构 | 无（仅依赖 `time.time()`） |
| `scoring.py` | `score_composite_alpha(factors)` —— 六项 7 梯队加权打分与信号建议 | 无（纯入参计算） |
| `candles_15m.py` | `derive_candle_series` / `compute_15m_indicators` / `mark_15m_missing` —— 15M 指标计算（输入由门面 `fetch_candles` 提供） | 无 |
| `okx_quant_factors.py` | 7 梯队量化因子引擎与带 TTL 缓存的公开 REST 装配 | 无 |
| `okx_indicators.py` | 7 梯队量化因子纯数学计算（MACD / RSI / VWAP / VPVR / CVD / 盘口 OBI / 清算） | 无（纯计算） |
| `quant_math.py` | 期权微观、强平堆积、跨标的 Beta/残差/RS 排名与结构锚点纯计算（由 `okx_quant_factors.py` 再导出） | 无 |
| `venue_derivatives.py` | Gate V4 / Binance USDⓈ-M 公开衍生品快照适配器 | 无（转调 `market_data_service`） |
| `cross_venue_funding.py` | 免密跨所永续资金费率与基差参考信号（不触碰下单/账户凭证） | 无 |
| `opportunity_bundle.py` | 多周期 `OpportunityBundle` 候选 + `PositionReevalObject` 持仓重评与跨所成本 OOS 验证 | 无（纯计算） |
| `regime.py` | `classify_market_regime` / `compute_pool_macro_overlay` —— 4 态体制分类与宏观叠加 | 无（纯计算） |
| `smart_money.py` | `fetch_smart_money_for_symbol` / `fetch_smart_money_pool` —— 大户多空比与聪明钱资金流 | 无 |
| `dual_engine.py` | `compute_4h_features` / `evaluate_dual_engine_signal` / `evaluate_dual_engine_pool` —— 4H S4 突破 + S5b 回撤双引擎 | 无（纯计算） |
| `initial_take_profit.py` | `select_initial_take_profit` —— 根据 4H 结构、波动和净盈亏比选择初始止盈 | 无（纯计算） |
| `range_repricing.py` | 从已收盘 K 线推导区间边界并校验重新报价 | 无（纯计算） |
| `strategy_rules.py` | `evaluate_rule_pool` —— 使用已收盘 4H 特征评估策略版本中的规则 | 无（纯计算） |
| `closed_bars.py` | `select_closed_bars` / `strip_live_forming_bars` —— 已收盘 K 线统一过滤（剥离未闭合实时柱） | 无（纯计算） |
"""
