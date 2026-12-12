# 时区与时间契约（Global Timezone & Legacy Beijing Compatibility Contract）

自全球化改造起，业务自然日、调度器、熔断与默认容器环境由 `ASTRA_TIMEZONE`（IANA 时区，**新部署默认 `UTC`**；老用户可配置 `Asia/Shanghai` 保持 +08:00 口径）统一控制；**全链路禁止读取宿主机隐式本地时区**。

> 下文保留原始「北京时间契约」基线说明：所有未携带 offset 的历史持久化文本在读取解析时仍以 `LEGACY_NAIVE_TZ = Asia/Shanghai`（UTC+8）兜底，以确保存量台账/SQLite 升级零漂移。

# 北京时间契约（历史基线）

交易系统用户可见的时间与业务自然日统一为 `Asia/Shanghai`（UTC+8），不依赖服务器或浏览器的本地时区。

## 显示与解析

- `frontend/src/utils/format.ts` 是前台/后台页面的唯一时间格式化入口。
- 无时区的历史业务文本默认按北京时间解释（台账、审计、新闻、推演、Gateway）。
- 明确 UTC 来源的旧字段，例如 `updated_utc`、旧策略归档 `archived_at`，使用 `utcStrToBj`；不能对这些字段使用默认的北京时间解析。
- 有 `Z`、`+08:00`、其他 offset 的值保留其真实瞬间，不能再盲目加 8 小时。
- epoch 秒/毫秒只转换显示，不平移数值。CSV 台账时间输出带 `+08:00`。
- K 线刻度、倒计时、图上 VWAP 自然日、推演日期分组、新闻相对年龄、策略快照、故障切换事件及导出文件名都采用北京时间。
- 前台与后台顶栏标注北京时间；中等宽度前台为避免与导航相撞隐藏额外时钟，不改变任何时间显示口径。

## 后端

- `astra_backend/time_utils.py` 负责有时区/无时区业务输入的规范化。
- 日亏损、日报、权益日序列按转换后的北京时间归日。
- 自进化快照关联必须先完整解析时区再转北京，禁止截去输入 offset 再关联。
- Gateway 历史 `last_scheduled_at` 读入后统一为 aware 北京时间，防止 naive/aware 相减失败及跨日重复调度。
- 因子快照、投委会配置、策略归档、模型故障记录、清理报告、QQ 控制台日志的新时间文本显式北京并携带 `+08:00`。
- Scheduler 使用局部 formatter，从日志记录的原始 epoch 转换，不修改全局 logging 行为。
- watchdog 的 `date` 单次调用指定 `TZ=Asia/Shanghai`。

## 必须保持原义的字段

OKX UTC 签名、S3 SigV4 日期、交易所 Unix 时间戳、TTL、耗时、鉴权有效期和数据库原始审计时间不平移。历史原始日志与已归档文件不批量改写。

审计发现历史成交记录里，仍有 2 条无时区 UTC `time` 写在旧 SQLite 台账中；原始值未改写，历史行一律**按来源规范化**后展示，不能直接假定全部是北京。若未来新增 SQLite 导出/页面，必须继续按来源规范化它们。

## 全球化实现范围（2026-12）

| 层 | 实现 |
|---|---|
| 存储/传输 | 新写入时间一律为 Unix epoch 或带显式 offset 的 ISO-8601；无 offset 的历史文本仅在读取时按 `LEGACY_NAIVE_TZ=Asia/Shanghai` 兜底 |
| 业务时区 | `ASTRA_TIMEZONE`（IANA，默认 `UTC`）驱动日切、熔断、日报、调度与交易时段；`ZoneInfo` 不可用时回退内置固定偏移/夏令时规则 |
| API 语言 | `Accept-Language` → `ASTRA_LOCALE`（默认 `en-US`）；错误响应带稳定 `X-Astra-Error-Code`，`detail` 按请求语言渲染 |
| 数据枚举 | 台账/看板输出 `side_code` / `status_code` / `exit_reason_code` / `duration_seconds` / `source_group` / `sentiment_code`，前端优先按枚举渲染，旧中文行仍兼容 |
| 前端展示 | 默认跟随访客浏览器时区（`auto`），可切换 `UTC` 或服务端业务时区；CSV 导出携带真实 offset |
| AI | `ASTRA_AI_LOCALE`（默认 `en-US`）选择主脑/复盘基准提示词；Copilot 跟随用户提问语言；`evolution_shield` 中英双语反投毒拦截 |
| SEO/文档 | 默认英文 canonical 元数据与 `/docs` 正文，浏览器/`?lang=zh` 自动切中文；`ASTRA_SITE_URL` 全版本生效 |
| 区域能力 | 国内新闻源由 `ASTRA_NEWS_REGIONAL_CN` 控制；通知主推 Discord / Slack / Telegram / Webhook；灾备出厂默认仅 `local`，S3/WebDAV 主推，国内网盘归入区域存储 |
| CLI 向导 | `setup_wizard.py` 按 `ASTRA_SETUP_LANG`（回退 `ASTRA_LOCALE`，默认英文）提供中英双语交互 |

## 回归验证

```sh
# 前端多时区 + i18n + 类型检查/构建
for zone in UTC Asia/Shanghai America/New_York Europe/London Asia/Tokyo; do
  TZ="$zone" node --test frontend/tests/time.test.mjs
done
cd frontend && npm test && npx vue-tsc --noEmit && npm run build

# 后端时区/枚举/双语错误/AI 安全/环境键文档
cd backend
PYTHONPATH=. ASTRA_TESTING=1 TZ=UTC python -m pytest -q \
  tests/core/test_global_timezone_contract.py \
  tests/core/test_i18n_and_canonical_codes.py \
  tests/core/test_globalization_endpoints.py \
  tests/core/test_beijing_time_producers.py \
  tests/core/test_day_key_uses_beijing_tz.py \
  tests/core/test_schedule_store.py \
  tests/core/test_scheduler.py \
  tests/trading/test_trading_session_gate.py \
  tests/llm/test_evolution_shield_gates.py \
  tests/audit/test_env_keys_are_documented.py \
  tests/audit/test_admin_token_duplication_contract.py
```

> Linux CI 为完整套件基线；Windows 上 `chmod 0600`、`fcntl`、SQLite 临时目录清理等用例会因平台语义失败，不属于业务回归。

2026-09-10 实测：5 时区各 5 项前端测试通过；后端 99 项及 10 个 subtests 通过；类型检查及构建通过。前台运行页已读到新顶栏北京时钟、08:30 推演记录；自然 factor 周期已生成带 `+08:00` 的快照。

## 部署边界

前端构建直接由当前服务加载；定时脚本在下一自然周期读新代码。常驻后端/Gateway、QQ daemon 与已运行 watchdog 必须经维护重启才加载对应修改。

2026-09-10 用户明确确认重启后，08:51–08:52 北京时间完成维护：
- 确认 08:45 交易周期已成功结束、无交易脚本在运行后才停止旧服务；未手动触发交易或修改持仓。
- 新后端 PID 2456208，托管 Gateway PID 2456212；QQ daemon PID 2456209 已连接并 ONLINE，启动日志为 `08:51:18+08:00`。
- 旧 watchdog 停止后未被 supervisor 自动拉起，已显式补充启动 PID 2457191，单实例确认，启动日志为 `08:51:51 +08:00`。现有 supervisor 配置与实际自动重启行为不一致，不能将本次成功启动视作已验证容器重启恢复。
- `/api/v1/health` HTTP 200/status=ok；`/api/all` HTTP 200，显示 `2026-09-10 08:52:10 (北京时间)`。
- 重启后自然 factor 周期 `08:51:48–08:51:51` success；快照 `2026-09-10 08:51:51+08:00` 与 epoch 对应瞬间一致。
- 维护暂停文件已移除，四个服务各一个进程；历史日志保留原值，新日志使用北京时间。
