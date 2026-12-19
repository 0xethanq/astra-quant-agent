"""快讯重要度与加权选择纯函数子包（公开门面为 `scripts/news_sentiment_harvester.py`，需保持 re-export）。

## 模块清单

| 模块 | 职责 | 注入面 |
|---|---|---|
| `importance.py` | 快讯重要度分级 `_classify_importance` 与币种识别 `_extract_coins`（保持无 I/O） | 无（纯文本入参） |
| `selection.py` | 快讯分类与提示词加权筛选 `select_weighted_news` / `format_news_for_prompt` | 无（纯计算与格式化） |
| `events.py` | 新闻事件库 SQLite 存储（`NewsEventStore`）、传闻归并与按时间检索渲染 | 无（本地 SQLite 读写） |
| `event_sources.py` | X Filtered Stream、RSS/快讯/公告及链上交易确认入库校验 | 需传入拉取器/抓取结果 |
| `sources.py` | 多源加密快讯、OKX 公告、全球宏观 RSS/中文宏观与 Rubik 账户多空比抓取实现 | 需传入 `urllib_request` 等回调 |
"""
