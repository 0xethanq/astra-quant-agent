# 新闻事件与 V2 重评

新闻快讯进入事件库后，原帖、媒体报道、官方声明和链上确认都有独立证据记录。事件记录保留发布时间、系统首次见到的时间和实际可读的版本。官方声明的范围以其内容为准。链上读数记录交易和金额，资金用途及控制人归属需要额外证据。

## 接入现有三站

- 单站默认在运行数据目录保存新闻事件库。三站部署在同一台主机时，把同一个本机可写目录挂到各站的后端和网关容器，并把各站的 ASTRA_NEWS_EVENT_DIR 指向容器内该目录。事件共享，交易重评记录按账户独立。
- 在负责接入 X 的一台网关配置 ASTRA_X_BEARER_TOKEN。使用该项目的 X API Filtered Stream 规则订阅监管机构、交易所、实验室、链上分析机构，以及需要跟踪的中英文主题。规则可同时包含账号和主题，例如 (from:elonmusk OR from:arkham OR from:AnthropicAI OR from:OpenAI) -is:retweet。ASTRA_X_PRIMARY_AUTHOR_IDS 接收逗号分隔的 X 作者数字 ID，仅填写可为其自身公告提供一手证据的账号。X 转推事件跳过，引用和回复保留来源关系。
- 现有 RSS、宏观快讯和 OKX 官方公告可直接输入事件库。BTC 校验任务查询事件中带有区块浏览器链接的早期钱包交易，每分钟检查并记录已确认的转账。可从主脑工具 get_market_news_events 查看 X 和链上来源状态及事件版本。
- 新闻上下文随常规定时决策进入 V2。确认事件质量后，可对指定实例设置 ASTRA_NEWS_EVENT_WAKEUP=1，启用事件提前重评。网关沿用当前策略的冷却、交易时段和单周期并发控制。查看实际参与决策的版本时，使用 trace_cycle_decision 并包含快照。

[X Filtered Stream 文档](https://docs.x.com/x-api/posts/filtered-stream/introduction)

## 复盘

工作台回测支持使用已归档事件，也支持单个 V2 版本的有无事件对照。主脑可以通过 start_strategy_replay 的 news_events 参数发起同样的回放，取值为 off、context 或 compare。对照以同一策略、同一组行情和同一组执行成本跑两组结果。模型仅能看到决策时刻已经进入归档的事件；报告显示事件输入开关、收到事件的决策窗口数及净收益、回撤、费用和交易差异。回放按现有 K 线窗口推进，提前唤醒的线上时延需要用网关和决策记录核对。
