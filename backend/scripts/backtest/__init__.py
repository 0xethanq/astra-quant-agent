"""回测引擎领域实现子包（公开门面为 `scripts/backtest_engine.py`）。

## 模块清单

| 模块 | 职责 | 注入面 |
|---|---|---|
| `lifecycle.py` | 持仓生命周期：保本锁定 / 止损止盈判定 / 结算（注：会原地更新锁定止损，`r_dist` 须取 `initial_stop_loss`；平仓滑点取不利方向） | 无（费率与滑点由调用方传参） |
| `metrics.py` | 入场装配、绩效统计与组合等权汇总（以 `len(symbols)` 作分母；开仓滑点取不利方向） | 无（资本、费率与 `rr` 由调用方传参） |
| `ingest_history.py` | 90~180 天 `15m`/`1H`/`4H` K 线、资金费率与 OI 历史入库至 `MarketReplayWarehouse` | 可注入行情抓取与 warehouse 路径 |
| `shadow_entries.py` | 历史模型限价与成本结构限价分钟级回放对比 | 无（无下单或 LLM 调用） |
| `llm_replay.py` | Walk-Forward 验证、分层盲测 LLM Replay（`temp=0` + SQLite 响应缓存）与 A/B 对比 | 可注入 LLM 调用器、数据源与 warehouse |
| `robustness.py` | 防过拟合统计（Deflated Sharpe、CSCV PBO、按周 Bootstrap 95% CI）、体制×标的×时段归因与上线门禁评估 | 无（纯计算） |
"""
