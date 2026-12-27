# AstraQuant 紧急恢复与排查手册

用于在服务器重启、网络中断、API 限流或策略异常时快速停盘、核查状态与手动恢复。

---

## 1. 最快安全停盘方式（推荐优先通过网页控制面）

1. **只暂停新开仓（保留现有持仓止损与分批止盈守护）**：
   - 登录 `/admin/agent`（**AI 助手**），在右侧「策略状态 → 快捷开关」打开 **暂停新开仓**；
   - 或在 `/admin/strategy`（**策略配置**）右上角关闭 **开仓开关**。
2. **极端行情逐仓快平与撤单前排查**：
   - 前往 `/admin/security`（**账户与应急**），打开“暂停新开仓”开关，查看实时持仓与活动挂单列表，并对需要处理的仓位逐仓执行 **快速平仓**（需输入二次确认口令与登录密码）。
3. **控制台不可用时**，先核对交易所侧保护措施，停止网关及后端。仅修改 .env 可能被 data/trading_settings.json 中的已保存值覆盖。使用对应实例的应用写入暂停状态并检查有效值。Docker 在原部署根目录执行以下命令，源码部署在 backend 下用 .venv/bin/python 执行相同 Python 代码。不要同时运行旧实例。

```bash
docker compose stop gateway backend
docker compose run --rm --no-deps --entrypoint python3 --user 10001 -w /app/backend backend -c '
from astra_backend.trading_settings import save
from pathlib import Path
save(Path("data/trading_settings.json"), {"ASTRA_TRADING_PAUSED": "1"})
'
```

以上命令适用于默认数据目录。使用自定义数据目录时，改为对应持久目录。先单独启动后端，在页面核实暂停状态，再启动网关。

## 2. 容器恢复与离线快照

进入原实例根目录，沿用原 Compose 项目名。先检查 `docker compose ps -a` 和 `docker compose logs --tail=120 backend gateway`。先记录交易所实际持仓、挂单和最后成交，确认暂停开仓。停止网关会中断本机持仓管理。

- 已存在 `.astra-deploy/current` 时，使用[升级手册](backend/docs/STABLE_RELEASES.md)的 restart 命令。不要用旧目录重新构建镜像。
- 未使用切换脚本时，先核对 `docker compose config --images` 与部署记录，再执行 `docker compose up -d --no-build --pull never --wait`。核验两个容器的 `/app/.astra-revision`、健康接口、网关心跳和账户状态。
- `backend/.env` 是必需的只读种子。若丢失，优先从私有备份恢复。若路径变成目录，先移至独立位置检查，禁止递归删除。仅在确认 `backend/config/.env` 完好且种子不存在时，才可用 `install -m 600 backend/config/.env backend/.env` 补回。若共享配置丢失，先恢复它，避免启动时导入过期种子。

### 停机备份与恢复演练

在原实例根目录运行，确保有读取 UID 10001 文件的权限。额外备份根 .env、部署定义、覆盖文件、自定义数据路径及外部密钥。备份包含明文配置和解密材料，限制权限，加密后离机保存。

```bash
set -eu
umask 077
docker compose stop gateway
docker compose stop backend
SNAPSHOT=$(mktemp -d)
tar -C backend -cf "$SNAPSHOT/state.tar" config data .env
tar -tf "$SNAPSHOT/state.tar" >/dev/null
echo "$SNAPSHOT"
```

仅恢复可信、完整的自有备份。在空目录解包，检查 SQLite 文件及 WAL、管理员账户、策略、密钥与密文库。自动切换脚本生成的快照中种子名为 env.seed。禁止将旧快照直接覆盖运行中的数据库。

```bash
RESTORE=$(mktemp -d)
tar -xf "$SNAPSHOT/state.tar" -C "$RESTORE"
if test -f "$RESTORE/env.seed"; then mv "$RESTORE/env.seed" "$RESTORE/.env"; fi
test -f "$RESTORE/config/.env" && test -f "$RESTORE/.env"
```

在隔离实例内恢复上述三个路径，保持暂停，先单独启动后端。核验数据库、账户、凭证、订单与交易所一致后，才启动网关。旧实例必须保持停止。若快照后存在成交，先完成台账对账。不要同时运行两套网关。

## 3. 策略回滚与模型/账户排查

- **策略误改一键回滚**：
  - 在 `/admin/agent` 中找到已应用的配置 Diff 卡片，点击 **回滚（Rollback）** 即可恢复到该次改动前自动保存的策略快照；
  - 或在 AI 助手右侧 Inspector「快照（Snapshots）」标签页点击恢复任意历史策略包。
- **LLM 接口超时 / 降级**：
  - 前往 `/admin/llm`（**模型连接**）测试激活模型连通性，并配置备用降级模型（Fallback）。当主模型连续超时时引擎会自动切换备用模型。
- **OKX API 鉴权报错（50111 / 50119 等）**：
  - 前往 `/admin/security` 确认当前环境模式（`LIVE` / `DEMO`）与填入的三件套（API Key / Secret Key / Passphrase）匹配；`DEMO` 与 `LIVE` 需使用各自独立申请的 API Key。
  - 若宿主机系统时间漂移超过 30 秒，会导致 OKX V5 签名失败，请启用 NTP 时间同步（`chronyc tracking` / `timedatectl`）。

---

## 4. 手工单次执行与对账命令

以下手工任务可能产生外部请求和状态变更，先停止自动调度并核对执行环境。容器路径以 /app 为根。在宿主机或容器内 (`docker compose exec --user 10001 backend bash`) 可运行以下脚本诊断：

- **查看后端健康快照**：
  `curl -s http://127.0.0.1:8080/api/v1/health`
- **手工运行一轮市场因子快照**：
  `cd /app/backend && python3 scripts/factor_library.py`
- **手工单次执行 AI 决策周期**：
  `cd /app/backend && python3 scripts/ai_brain_trader.py`
- **手工同步 OKX 历史台账与资金费率**：
  `cd /app/backend && python3 scripts/sync_full_ledger.py`
- **手工运行一次闭环策略复盘**：
  `cd /app/backend && python3 scripts/self_improvement_engine.py`
- **手工触发全量多通道加密备份**：
  `cd /app/backend && python3 scripts/nightly_backup_and_clean.py --all-enabled`
- **磁盘空间与日志轮转清理**：
  `cd /app/backend && python3 scripts/cleanup_disk.py`

> **注意**：`backend/.env`、`backend/config/.env`、`backend/data/.astra_secret_key` 与 `backend/data/astra_secrets.enc` 包含管理员凭据与交易密钥，请定期通过 `/admin/notify` 和 `/admin/backup` 确认离线加密备份通道（WebDAV / S3 / Telegram / 邮箱）可用。
