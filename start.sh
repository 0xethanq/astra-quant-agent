#!/usr/bin/env bash
# ==============================================================================
# AstraQuant - Quick Start Script
# ==============================================================================

set -e

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$ROOT_DIR/backend"
cd "$ROOT_DIR"

echo "🚀 [AstraQuant] Initializing system environment..."

# 1. 解释器自适应：专用 backend/.venv 优先，缺失时回退系统 python3
PY="${PYTHON_BIN:-}"
if [ -z "$PY" ]; then
    for cand in "$APP_DIR/.venv/bin/python" "$APP_DIR/.venv/bin/python3"; do
        [ -x "$cand" ] && { PY="$cand"; break; }
    done
fi
[ -n "$PY" ] || PY="$(command -v python3 2>/dev/null || true)"
if [ -z "$PY" ] || [ ! -x "$PY" ]; then
    echo "❌ Error: 找不到 Python 解释器（既无 backend/.venv/bin/python，PATH 里也没有 python3）。"
    echo "   请先执行：./backend/deploy/install.sh   —— 它会创建 backend/.venv 并装好依赖。"
    exit 1
fi
echo "🐍 使用解释器: $PY"

# 2. Check or create .env
if [ ! -f "$APP_DIR/.env" ]; then
    if [ -f "$APP_DIR/env.example" ]; then
        echo "📝 Creating backend/.env from backend/env.example..."
        cp "$APP_DIR/env.example" "$APP_DIR/.env"
        chmod 600 "$APP_DIR/.env"
    else
        echo "⚠️ Warning: backend/env.example not found, please configure backend/.env manually."
    fi
fi

# 3. Create required runtime directories
mkdir -p "$APP_DIR/data" "$APP_DIR/logs" "$APP_DIR/backups"

# ---------------------------------------------------------------------------
# 2.5 运行态旧代号数据迁移前置检查（fail-closed）：检测到未迁移的 r20_* 数据时中止启动
# ---------------------------------------------------------------------------
if [ -f "$APP_DIR/scripts/migrate_r20_to_astra.py" ]; then
    "$PY" "$APP_DIR/scripts/migrate_r20_to_astra.py" --check || {
        rc=$?
        if [ "$rc" != "0" ]; then
            echo "❌ [Entrypoint] 启动前检查未通过（退出码 $rc）：拒绝在未迁移的数据上启动。" >&2
            exit 1
        fi
    }
fi


# 3.1 Initialize default instrument pool if not present (prevents untrusted pool blocking entry)
if [ ! -f "$APP_DIR/data/instrument_pool.json" ]; then
    echo "📋 Initializing default instrument pool..."
    PYTHONPATH="$APP_DIR" "$PY" -c "from scripts.instrument_pool import save_instruments, default_instruments_for; save_instruments(default_instruments_for())" 2>/dev/null || true
fi

# 3.2 Reconcile shipped strategy release baseline before starting
PYTHONPATH="$APP_DIR" "$PY" -c "from astra_backend.strategy_release import reconcile_deployed_strategy_release; reconcile_deployed_strategy_release()" 2>/dev/null || true

# 4. Check Node.js and build frontend if dist doesn't exist or if any file in src was updated
NEED_BUILD=0
if [ ! -d "frontend/dist" ] || [ ! -f "frontend/dist/index.html" ]; then
    NEED_BUILD=1
elif [ -d "frontend/src" ] && find frontend/src -type f -newer frontend/dist/index.html -print -quit 2>/dev/null | grep -q .; then
    NEED_BUILD=1
fi

if [ "$NEED_BUILD" = "1" ]; then
    echo "📦 Frontend production bundle needs build/update. Building Vue 3 SPA..."
    if command -v npm &> /dev/null; then
        cd frontend
        if [ -f "package-lock.json" ]; then
            npm ci
        else
            npm install
        fi
        npm run build
        cd "$ROOT_DIR"
    else
        echo "⚠️ Warning: npm is not installed. Please build frontend manually via 'cd frontend && npm ci && npm run build'."
        echo "   👉 推荐方案：直接使用 Docker 一键启动，无需在宿主机安装 Node.js/npm："
        echo "      ./backend/deploy/docker-start.sh"
    fi
fi

# 5. Start Backend Engine (default loopback; set ASTRA_HOST=0.0.0.0 explicitly if exposing directly)
ASTRA_HOST="${ASTRA_HOST:-127.0.0.1}"
ASTRA_PORT="${ASTRA_PORT:-8080}"
echo "✨ Launching AstraQuant on http://${ASTRA_HOST}:${ASTRA_PORT} ..."
export PYTHONPATH="$APP_DIR"
cd "$APP_DIR"
exec "$PY" -m uvicorn astra_backend.app:app --host "$ASTRA_HOST" --port "$ASTRA_PORT" --no-proxy-headers --timeout-keep-alive 75
