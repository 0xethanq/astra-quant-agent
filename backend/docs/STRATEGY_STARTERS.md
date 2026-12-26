# 从信号到订单 · Strategy Plaza

[English guide](#english-guide)

在自己部署的实例中，打开 **后台 → 策略配置 → 策略广场**。公开看板只能查看结果，无需填写密钥。

| 想做什么 | 选择 | 导入后 |
| --- | --- | --- |
| 观察短线回调后的重新入场机会 | 顺势回踩 · 15 分钟 | 在工作台检查未启用的策略版本 |
| 同时观察突破和回调 | 趋势双引擎 · 4 小时 | 在工作台检查未启用的策略版本 |
| 自己组合入场条件 | 趋势回调因子 · 4 小时 | 在因子库查看均线、RSI 和 BTC 过滤条件 |

## 顺势回踩如何决策

1. **定方向。** 4 小时 EMA21 高于 EMA55 只考虑做多，低于则只考虑做空。均线间距至少为同期 ATR 的四分之一。
2. **等收盘。** 用信号前 20 根 15 分钟 K 线的典型价按成交量加权。以做多为例，前收盘不高于该均价，信号柱收阳并站上均价，收盘位置达到振幅的 65% 以上。做空方向相反。信号量至少为前 20 根均量的 1.2 倍。
3. **看风险。** 止损参考最近两根 K 线极值，并留出波动空间。止损距离超过入场价的 3% 则跳过。初始目标按止损距离的 2.2 倍计算，实际净盈亏还受费用、滑点和成交情况影响。
4. **交给模型复核。** 提示词让模型引用成交量、均价和点差等证据。预设使用 0.5 倍基础风险权重。放行保留该权重，减半降至 0.25 倍，否决不新开仓。权重并非账户资金占比。
5. **下单前再检查。** 下一根 15 分钟 K 线收盘后，旧信号失效。点差超过 8 个基点、报价偏离信号收盘价超过三分之一 ATR，或重新回到均价错误一侧，也会拦截。3 小时是观察周期，不代表到时自动平仓。

## 导入后先查什么

选择「查看并导入」，检查交易所、模型和兼容性。建议风控需单独选择，导入本身不会接管现有持仓。先在模拟环境确认当前策略版本、模型连接、单笔风险和持仓上限。若没有新订单，依次查看信号是否产生、AI 裁决、风控拦截原因和交易所回报。不要为增加交易次数而直接降低门槛。

## English guide

Open **Admin → Strategy Config → Strategy Plaza** on your own installation. Choose **VWAP reclaim** for a 15-minute setup, **Dual trend engine** for 4-hour breakouts and pullbacks, or **Trend pullback factors** for reusable rules. Strategy imports stay inactive. Review optional risk settings separately.

For VWAP reclaim, the 4h EMA21/55 gap must reach 0.25 ATR. The 15m candle must close back across the prior 20 bars’ volume-weighted typical price in the trend direction, with at least 1.2× average volume and a directional close strength of 65% or more. A stop wider than 3% disqualifies the setup. The initial target is 2.2 times the stop distance before costs.

AI approval keeps the initial 0.5 risk weight. A reduction takes it to 0.25. A veto blocks entry. The next 15m close expires the decision. A spread above 8 bps, a move beyond one third of a 15m ATR from the signal close, or a loss of the reclaim can still block execution.

Start in a demo environment. Check the active version, model connection and risk limits, then compare signals, reviews, risk checks and exchange responses. Presets do not guarantee any trade frequency or return.
