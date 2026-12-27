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

if [ -f .astra-deploy/current ]; then
    exec bash "$ROOT_DIR/deploy/docker-release.sh" restart
fi
if [ -f "$ROOT_DIR/config/.env" ] || { [ -d "$ROOT_DIR/config" ] && [ ! -x "$ROOT_DIR/config" ]; }; then
    echo "Using the installed images without rebuilding"
    docker compose start backend gateway
    exit
fi
umask 077
# 1. 确保运行时挂载目录存在
mkdir -p "$ROOT_DIR/config" "$ROOT_DIR/data" "$ROOT_DIR/logs" "$ROOT_DIR/backups"
for path in config data logs backups; do
    [ -w "$ROOT_DIR/$path" ] || { echo "Check permissions: $ROOT_DIR/$path" >&2; exit 1; }
done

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

if ! grep -Eq '^ASTRA_ADMIN_TOKEN=.+$' "$ROOT_DIR/.env"; then
    python3 "$ROOT_DIR/scripts/setup_wizard.py" --non-interactive
fi
python3 "$ROOT_DIR/scripts/migrate_r20_to_astra.py" --check
if git diff --quiet HEAD -- 2>/dev/null; then
    export ASTRA_BUILD_REVISION="$(git rev-parse HEAD)"
fi

echo "🚀 Building and starting AstraQuant stack..."
docker info >/dev/null
$COMPOSE_CMD config --format json | python3 -c '
import json, shutil, socket, sys
from pathlib import Path
services = json.load(sys.stdin)["services"]
for port in services["backend"].get("ports", []):
    with socket.socket() as probe:
        probe.bind((port.get("host_ip", "127.0.0.1"), int(port["published"])))
print("Free disk space (MiB):", shutil.disk_usage(Path.cwd()).free // 1048576)
'
if command -v timedatectl >/dev/null && [ -d /run/systemd/system ]; then
    timedatectl show --property=NTPSynchronized
fi
$COMPOSE_CMD up --help | grep -- '--wait-timeout' >/dev/null || { echo "Install Compose v2 with --wait-timeout" >&2; exit 1; }
$COMPOSE_CMD up -d --build --wait --wait-timeout 180

echo "✅ ASTRA Docker Stack successfully launched!"
echo "--------------------------------------------------------"
echo "🖥️  Web Dashboard:  http://localhost:${ASTRA_HOST_PORT:-8080}"
echo "⚙️  Admin Console:  http://localhost:${ASTRA_HOST_PORT:-8080}/admin/login"
echo "📜 View Logs:      $COMPOSE_CMD logs -f"
echo "🛑 Stop Stack:     $COMPOSE_CMD down"
echo "--------------------------------------------------------"
