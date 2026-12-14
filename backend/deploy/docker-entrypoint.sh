#!/usr/bin/env bash
set -e

# ==============================================================================
# AstraQuant - Container Entrypoint
# ==============================================================================

ROOT_DIR="/app/backend"
cd "$ROOT_DIR"

# 1. 确保必要运行时目录存在
mkdir -p "$ROOT_DIR/data" "$ROOT_DIR/logs" "$ROOT_DIR/backups"

# Seed shared runtime configuration once. Both services lock the same file.
if [ -d "$ROOT_DIR/config" ]; then
    python3 - <<'PY'
import os
from pathlib import Path
import tempfile

from astra_backend.file_locks import file_lock

config = Path("/app/backend/config")
config.chmod(0o700)
env_file = config / ".env"
seed = Path("/run/astra/env.seed")
if not seed.is_file():
    raise SystemExit("Create backend/.env from backend/env.example before starting Compose.")
with file_lock(env_file):
    if not env_file.exists():
        with tempfile.NamedTemporaryFile(dir=config, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(seed.read_bytes())
                stream.flush()
                os.fsync(stream.fileno())
                os.replace(temporary, env_file)
            finally:
                temporary.unlink(missing_ok=True)
PY
    ln_target=""
    if [ -L "$ROOT_DIR/.env" ]; then
        ln_target="$(readlink "$ROOT_DIR/.env" 2>/dev/null || true)"
    fi
    if [ "$ln_target" != "$ROOT_DIR/config/.env" ]; then
        ln -sfn "$ROOT_DIR/config/.env" "$ROOT_DIR/.env"
    fi
elif [ -d "$ROOT_DIR/.env" ]; then
    echo "Invalid .env: expected a configuration file." >&2
    exit 1
elif [ ! -f "$ROOT_DIR/.env" ] && [ -f "$ROOT_DIR/env.example" ]; then
    install -m 600 "$ROOT_DIR/env.example" "$ROOT_DIR/.env"
fi

# Drop root privileges after seeding config/.env and ensuring runtime directory ownership.
if [ "$(id -u)" = "0" ] && [ "${ASTRA_RUN_AS_ROOT:-0}" != "1" ]; then
    chown -R 10001:10001 "$ROOT_DIR/data" "$ROOT_DIR/logs" "$ROOT_DIR/backups" 2>/dev/null || true
    if [ -d "$ROOT_DIR/config" ]; then
        chown -R 10001:10001 "$ROOT_DIR/config" 2>/dev/null || true
    fi
    if [ -f "$ROOT_DIR/.env" ] && [ ! -L "$ROOT_DIR/.env" ]; then
        chown 10001:10001 "$ROOT_DIR/.env" 2>/dev/null || true
    fi
    if command -v setpriv >/dev/null 2>&1; then
        exec setpriv --reuid=10001 --regid=10001 --clear-groups -- "$0" "$@"
    fi
    echo "❌ [Entrypoint] setpriv is unavailable; refusing to continue as root (set ASTRA_RUN_AS_ROOT=1 to override)." >&2
    exit 1
fi

# ---------------------------------------------------------------------------
# 2.5 改名前置检查（fail-closed）：`r20` → `astra` 的运行态数据是否已迁移。
#
# 2026-09-27 把内部代号全量改名。**配置契约是硬切**（旧的 `R20_*` 不再被读取），
# 但运行态数据不能硬切：库名/凭证库/锁/心跳还叫 `r20_*` 时直接启动，
# 系统会"认不出自己的台账与凭证"—— 表现为**空的持仓台账 + 账户凭证 NOT READY**，
# 而且不报错、只是安静地用新库跑起来。这是最难排查的一类事故。
#
# 故在此 fail-closed：检测到未迁移就停在这里，并把该敲的命令原样打出来。
# 退出码 3 = 检测到遗留；0 = 无需迁移；其它 = 检查本身出问题（同样停下）。
# 全新安装与已迁移实例都返回 0，不受影响。
# ---------------------------------------------------------------------------
if [ -f "$ROOT_DIR/scripts/migrate_r20_to_astra.py" ]; then
    python3 "$ROOT_DIR/scripts/migrate_r20_to_astra.py" --check || {
        rc=$?
        if [ "$rc" != "0" ]; then
            echo "❌ [Entrypoint] 启动前检查未通过（退出码 $rc）：拒绝在未迁移的数据上启动。" >&2
            exit 1
        fi
    }
fi

# 3. 初始化默认标的池（如果不存在，避免冷启动阻断）
if [ ! -f "$ROOT_DIR/data/instrument_pool.json" ]; then
    echo "📋 [Entrypoint] Initializing default instrument pool in data/..."
    python3 -c "from scripts.instrument_pool import save_instruments, default_instruments_for; save_instruments(default_instruments_for())" 2>/dev/null || true
fi

# 3.5 发版策略基线幂等对账：防止持久卷内的旧默认值/旧冻结版本卡死新版策略
python3 -c "from astra_backend.strategy_migration import reconcile_deployed_strategy_release; reconcile_deployed_strategy_release()" || echo "⚠️ [Entrypoint] Strategy release sync warning (continuing)" >&2

MODE="${1:-backend}"

case "$MODE" in
    backend|web)
        # 2026-09：改为由看门狗托管，而不是直接 exec uvicorn。
        # 理由：Docker 的 `restart:` 策略只对**退出**生效；"进程还在、HTTP 卡死"这种死法
        # Docker 根本不会重启（健康检查只影响 `docker ps` 的显示）。看门狗按
        # /api/v1/health 探测并拉起，把"卡死"一并覆盖。看门狗缺失时退回直接起 uvicorn。
        if [ -f "$ROOT_DIR/scripts/astra_watchdog.sh" ]; then
            echo "✨ [ASTRA] Starting Web Engine & Control Plane on 0.0.0.0:8080 (supervised)..."
            exec bash "$ROOT_DIR/scripts/astra_watchdog.sh"
        fi
        echo "✨ [ASTRA] Starting Web Engine & Control Plane on 0.0.0.0:8080..."
        exec python3 -m uvicorn astra_backend.app:app --host 0.0.0.0 --port 8080 --no-proxy-headers --timeout-keep-alive 75 --backlog 2048
        ;;
    gateway|worker)
        # 同理：网关的死法更隐蔽 —— 后端照常绿着、看板能开，调度却已停。
        # 判据是 worker 每轮循环写的存活心跳（见 scripts/gateway_liveness.py）。
        if [ -f "$ROOT_DIR/scripts/astra_watchdog.sh" ]; then
            echo "🚀 [ASTRA] Starting Quantitative Gateway & Dispatch Worker (supervised)..."
            exec bash "$ROOT_DIR/scripts/astra_watchdog.sh" gateway
        fi
        echo "🚀 [ASTRA] Starting Quantitative Gateway & Dispatch Worker..."
        exec python3 -m astra_gateway.worker
        ;;
    all)
        echo "✨ [ASTRA] Starting All-in-One Mode (Web + Gateway Worker)..."
        python3 -m uvicorn astra_backend.app:app --host 0.0.0.0 --port 8080 --no-proxy-headers &
        BACKEND_PID=$!
        python3 -m astra_gateway.worker &
        GATEWAY_PID=$!

        trap 'echo "🛑 Stopping services..."; kill -TERM $BACKEND_PID $GATEWAY_PID 2>/dev/null' TERM INT
        wait -n $BACKEND_PID $GATEWAY_PID
        EXIT_CODE=$?
        kill -TERM $BACKEND_PID $GATEWAY_PID 2>/dev/null || true
        exit $EXIT_CODE
        ;;
    *)
        exec "$@"
        ;;
esac
