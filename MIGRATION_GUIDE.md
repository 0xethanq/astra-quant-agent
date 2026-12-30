# AstraQuant 跨机迁移与本地开发接手指南

用于将 `astra-quant-agent` 迁移至新机器（Linux / macOS / Windows WSL2）并快速恢复开发、测试与部署环境。

---

## 1. 环境要求

- **Python**: `3.14`（建议使用 `backend/.venv` 虚拟环境）
- **Node.js**: `24+` / `26.x`（构建前端与运行前端门禁测试）
- **Docker & Compose**: 生产单机容器部署使用

---

## 2. 获取源码与初始化

```bash
# 已按对应专版 README 的稳定标签和完整 SHA 检出，并进入全新目录
set -eu
python3 --version
node --version
npm --version
test ! -e backend/.env && test ! -e backend/config/.env || exit 1
umask 077

# 1. 创建本地配置（backend/env.example 中 ASTRA_OKX_ENV 默认为 demo，可按需修改）
cp backend/env.example backend/.env
chmod 600 backend/.env

# 2. 初始化后端虚拟环境与依赖
sh backend/deploy/install.sh
source backend/.venv/bin/activate
python backend/scripts/setup_wizard.py

# 3. 构建前端静态产物
cd frontend && npm ci && npm run build && cd ..
```

> 离线归档迁移时请确保不包含个人 `backend/.env`、加密密钥文件（`astra_secrets.enc` / `.astra_secret_key`）、生产 SQLite 数据库、日志与备份目录。

---

### Windows PowerShell

Use a clean verified checkout. Install Python 3.14 and Node.js 26. Stop on any failure. Restrict the configuration ACL to the current account before adding secrets.

```powershell
if (Test-Path backend/.env) { throw "Existing instance" }
py -3.14 -m venv backend/.venv
backend/.venv/Scripts/python.exe -m pip install -r backend/requirements.txt
Copy-Item backend/env.example backend/.env
icacls backend/.env /inheritance:r /grant:r "$($env:USERNAME):(R,W)"
if ($LASTEXITCODE) { throw "ACL failed" }
backend/.venv/Scripts/python.exe backend/scripts/setup_wizard.py
npm --prefix frontend ci
npm --prefix frontend run build
./start.ps1
```

### 生产实例迁移 / Production migration

1. 记录专版、提交 SHA、暂停状态、部署参数与外部密钥路径。停止旧机写入并按[恢复手册](RECOVERY_GUIDE.md)备份。不要将生产状态打入源码归档。
2. 目标机先使用相同版本，单独安全传输完整 data、配置、密钥、日志及备份。Docker 保留 backend/.env 和 backend/config/.env，重新核对根 .env 与覆盖文件。源码使用 backend/.env。外置 ASTRA_DATA_DIR 的旧版还要检查原 backend/data 的 astra_secrets.enc 和 .astra_secret_key，成对迁入目标数据目录。如两处都有密文，停止并人工核对，禁止相互覆盖。
3. 源码切换建议将新版本 backend/data 整体挂载到原持久目录，避免遗留脚本读取空目录。先保存新版本随附模板。复制受保护的 .env 并保留外部 ASTRA_SECRET_KEY_FILE 设置。单独运行 systemd 网关时设置 ASTRA_STANDALONE_GATEWAY=true，按实际路径修改两个服务单元。使用 start.sh 内置网关时不要再启动独立网关或旧调度器。
4. 在目标目录验证凭证库，再核对交易所、数据库与网关心跳。新机运行期间保持旧机停止，避免双重调度。

```bash
cd backend
.venv/bin/python -c 'from astra_backend import config; from astra_gateway.secrets import _decrypt_store; _decrypt_store(strict=True)'
cd ..
```

For source upgrades, preserve the whole runtime directory, environment and any external key. Stop all writers before copying. Verify the original encrypted store and matching key exist at the destination before running the check. Keep the old host offline until reconciliation is complete.

## 3. 质量门禁验证

开发者安装 requirements-dev.txt 后执行以下验证。生产恢复无需运行测试。

```bash
# 后端文档与离线单元测试
cd backend
PYTHONPATH=. python -m unittest tests/audit/test_directory_docs_current.py tests/core/test_readme_baseline_numbers.py
cd ..

# 前端设计令牌、可访问性与生产构建
cd frontend
npm test
npm run build
cd ..
```

---

## 4. 启动方式

- **Docker Compose（推荐生产）**：
  ```bash
  ASTRA_BUILD_REVISION="$(git rev-parse HEAD)" docker compose up -d --build --wait
  ```
- **本地开发脚本**：
  ```bash
  ./start.sh
  ```

启动后访问 `http://127.0.0.1:8080`；管理后台入口为 `/admin/login`。

---

## 5. 常见排查

| 现象 | 原因 | 处理方式 |
|---|---|---|
| `ModuleNotFoundError: astra_backend` | 未激活 `.venv` 或未设置 `PYTHONPATH` | 在 `backend/` 下设置 `PYTHONPATH=.` 或激活 `backend/.venv` |
| `8080` 端口 404 / 白屏 | 未构建 `frontend/dist` | 执行 `cd frontend && npm ci && npm run build` |
| 后端启动显示 `NOT READY` | 未配置完整交易所 API 凭据，触发 Fail-Closed 保护 | 在 `/admin/security` 配置当前环境（`LIVE` / `DEMO`）对应的 API 凭据；公开行情查询不受影响 |
| 交易所鉴权签名失败 | 宿主机时钟漂移 | 启用 NTP 对时（`timedatectl` / `chronyc tracking`） |

---

## 4. 从 v1.7.x / v1.8.0 升级至 v2.0.0（及安全回滚说明）

- **平滑升级零停机风险**：AstraQuant 2.0.0 统一在线与回放为纯 AI 自主决策引擎，并硬删旧版量化/否决/Playbook/安慰剂/黄金场景/对账模块；已有服务器上保存的 `strategy_versions.json`、`astra_trace.db` 与 `astra_secrets.enc` 无需手工迁移，启动时可兼容读取历史归档版本，且绝不会自动平仓在途持仓。
- **内置套件变更**：套件中心已更新为 3 套纯 AI 套件（`ai-portfolio-core` / `ai-portfolio-swing-4h` / `ai-portfolio-momentum`），导入后默认停用，需经回放与在途持仓交接预检后人工发布。
- **版本回滚须知**：后台「发布与历史」支持一键回滚至上一生效版本或默认内置策略；回滚仅切换版本指针，不会撤销已成交订单或自动平仓在途持仓。
