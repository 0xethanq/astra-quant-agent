# AstraQuant 跨机迁移与本地开发接手指南（v1.0.2 GA）

用于将 `astra-quant-agent` 迁移至新机器（Linux / macOS / Windows WSL2）并快速恢复开发、测试与部署环境。

---

## 1. 环境要求

- **Python**: `3.14`（建议使用 `backend/.venv` 虚拟环境）
- **Node.js**: `24+` / `26.x`（构建前端与运行前端门禁测试）
- **Docker & Compose**: 生产单机容器部署使用

---

## 2. 获取源码与初始化

```bash
git clone https://github.com/0xethanq/astra-quant-agent.git
cd astra-quant-agent

# 1. 创建本地配置（backend/env.example 中 ASTRA_OKX_ENV 默认为 demo，可按需修改）
cp backend/env.example backend/.env
chmod 600 backend/.env

# 2. 初始化后端虚拟环境与依赖
sh backend/deploy/install.sh
source backend/.venv/bin/activate

# 3. 构建前端静态产物
cd frontend && npm ci && npm run build && cd ..
```

> 离线归档迁移时请确保不包含个人 `backend/.env`、加密密钥文件（`astra_secrets.enc` / `.astra_secret_key`）、生产 SQLite 数据库、日志与备份目录。

---

## 3. 质量门禁验证

每次跨机接手或提交修改前执行以下验证：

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
  ASTRA_BUILD_REVISION="$(git rev-parse HEAD)" docker compose up -d --build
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
