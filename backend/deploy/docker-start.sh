#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# AstraQuant - Docker One-click Launcher
# ==============================================================================

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# 目录收敛后本脚本位于 backend/deploy/，ROOT_DIR=backend/；compose 文件仍在仓库根。
REPO_ROOT="$(cd "$ROOT_DIR/.." && pwd)"
cd "$REPO_ROOT"

echo "🐳 [ASTRA Docker Launcher] Pre-flight checks..."

# 1. 确保运行时挂载目录存在
mkdir -p "$ROOT_DIR/config" "$ROOT_DIR/data" "$ROOT_DIR/logs" "$ROOT_DIR/backups"

# 2. 检查 .env 配置文件（防范 docker mount 把 .env 误当作目录创建）
if [ -d "$ROOT_DIR/.env" ]; then
    echo "Invalid backend/.env: move the directory aside and create the configuration file." >&2
    exit 1
fi

if [ ! -f "$ROOT_DIR/.env" ]; then
    if [ -f "$ROOT_DIR/env.example" ]; then
        echo "📝 Creating initial .env from env.example..."
        cp "$ROOT_DIR/env.example" "$ROOT_DIR/.env"
        chmod 600 "$ROOT_DIR/.env"
        echo "⚠️ Note: Default .env created. Please configure your API keys if needed."
    else
        echo "❌ Error: Neither .env nor env.example found."
        exit 1
    fi
else
    chmod 600 "$ROOT_DIR/.env"
fi

# 3. 检查 Docker 与 Docker Compose 命令
if command -v docker &> /dev/null && docker compose version &> /dev/null; then
    COMPOSE_CMD="docker compose"
elif command -v docker-compose &> /dev/null; then
    COMPOSE_CMD="docker-compose"
else
    echo "❌ Error: Neither 'docker compose' nor 'docker-compose' is installed."
    echo "Please install Docker and Docker Compose plugin first."
    exit 1
fi

if git diff --quiet HEAD -- 2>/dev/null; then
    export ASTRA_BUILD_REVISION="$(git rev-parse HEAD)"
fi

echo "🚀 Building and starting AstraQuant stack..."
$COMPOSE_CMD up -d --build

echo "✅ ASTRA Docker Stack successfully launched!"
echo "--------------------------------------------------------"
echo "🖥️  Web Dashboard:  http://localhost:8080"
echo "⚙️  Admin Console:  http://localhost:8080/admin/login"
echo "📜 View Logs:      $COMPOSE_CMD logs -f"
echo "🛑 Stop Stack:     $COMPOSE_CMD down"
echo "--------------------------------------------------------"
