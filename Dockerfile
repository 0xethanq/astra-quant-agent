# ==============================================================================
# AstraQuant - Multi-stage Production Dockerfile
# ==============================================================================

# ------------------------------------------------------------------------------
# Stage 1: Build Vue 3 Production Frontend
# ------------------------------------------------------------------------------
FROM node:26-slim AS frontend-builder

WORKDIR /build

ARG ASTRA_EDITION=okx
ARG ASTRA_SITE_URL=""
ARG ASTRA_REPO_URL=""
ARG ASTRA_STRICT_PROMO_MODE=0
ARG ASTRA_OFFICIAL_BUILD=0
ARG CF_WEB_ANALYTICS_TOKEN=""

ENV NODE_ENV=development \
    VITE_ASTRA_EDITION=${ASTRA_EDITION} \
    ASTRA_SITE_URL=${ASTRA_SITE_URL} \
    ASTRA_REPO_URL=${ASTRA_REPO_URL} \
    ASTRA_STRICT_PROMO_MODE=${ASTRA_STRICT_PROMO_MODE} \
    ASTRA_OFFICIAL_BUILD=${ASTRA_OFFICIAL_BUILD} \
    VITE_ASTRA_OFFICIAL_BUILD=${ASTRA_OFFICIAL_BUILD} \
    CF_WEB_ANALYTICS_TOKEN=${CF_WEB_ANALYTICS_TOKEN} \
    VITE_CF_WEB_ANALYTICS_TOKEN=${CF_WEB_ANALYTICS_TOKEN}

# 先安装依赖利用 Docker 缓存层（严格遵守 package-lock.json，不回退 npm install）
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --prefer-offline

# 复制前端源码并构建
COPY frontend/ ./
# 若 public/images 为外部软链接则解绑防范构建断链
RUN rm -rf public/images && mkdir -p public/images
# 落地页与 /docs 文档以 /images/*.png 引用文档截图（本地由软链接指向 docs/images），
# 解绑软链接后必须从构建上下文补回，否则 Vite 构建与容器静态挂载会缺失新截图
COPY backend/docs/images/ ./public/images/
RUN npm run build

# ------------------------------------------------------------------------------
# Stage 2: Python 3.14 Runtime Container
# ------------------------------------------------------------------------------
FROM python:3.14-slim AS runtime

WORKDIR /app

# 安装必要的运行时工具与时区数据
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    tzdata \
    procps \
    && rm -rf /var/lib/apt/lists/*

# 设置环境变量：Python 输出直冲控制台、全球化默认 UTC/en-US、PYTHONPATH 指向 backend/ 包根
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app/backend \
    TZ=UTC \
    ASTRA_TIMEZONE=UTC \
    ASTRA_LOCALE=en-US \
    ASTRA_AI_LOCALE=en-US \
    ASTRA_NEWS_REGIONAL_CN=0

# 安装 Python 后端核心依赖
COPY backend/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 从 Stage 1 复制已编译好的静态资源（FastAPI 会自动在 frontend/dist 挂载）
COPY --from=frontend-builder /build/dist /app/frontend/dist
COPY --from=frontend-builder /build/src /app/frontend/src

# 复制应用代码
COPY backend/astra_backend/ /app/backend/astra_backend/
COPY backend/astra_gateway/ /app/backend/astra_gateway/
COPY backend/scripts/ /app/backend/scripts/
COPY backend/deploy/docker-entrypoint.sh /app/backend/deploy/
COPY backend/docs/ /app/backend/docs/
COPY backend/env.example /app/backend/env.example
RUN python3 /app/backend/astra_backend/agent/project.py
COPY backend/data/prompt_library.json /app/backend/data/prompt_library.json
# Mirror the shipped prompt baseline outside the bind-mounted /app/backend/data
# volume so deploying a new image is never shadowed by a stale host file.
COPY backend/data/prompt_library.json /app/backend/astra_backend/defaults/prompt_library.json

# Create non-root runtime user and pre-create writable directories
RUN groupadd -g 10001 astra && \
    useradd -u 10001 -g astra -m -s /bin/bash astra && \
    mkdir -p /app/backend/data /app/backend/logs /app/backend/backups && \
    chmod -R a+rX /app/backend /app/frontend/dist && \
    chown -R astra:astra /app/backend/data /app/backend/logs /app/backend/backups

# 入口脚本赋予可执行权限
RUN chmod +x /app/backend/deploy/docker-entrypoint.sh

ARG ASTRA_EDITION=okx
ARG ASTRA_SITE_URL=""
ARG ASTRA_REPO_URL=""
ARG ASTRA_STRICT_PROMO_MODE=0
ARG ASTRA_OFFICIAL_BUILD=0
ARG CF_WEB_ANALYTICS_TOKEN=""
ARG ASTRA_BUILD_REVISION=""
ENV ASTRA_EDITION=${ASTRA_EDITION} \
    ASTRA_SITE_URL=${ASTRA_SITE_URL} \
    ASTRA_REPO_URL=${ASTRA_REPO_URL} \
    ASTRA_STRICT_PROMO_MODE=${ASTRA_STRICT_PROMO_MODE} \
    ASTRA_OFFICIAL_BUILD=${ASTRA_OFFICIAL_BUILD} \
    CF_WEB_ANALYTICS_TOKEN=${CF_WEB_ANALYTICS_TOKEN}
LABEL org.opencontainers.image.revision=${ASTRA_BUILD_REVISION} \
      org.astraquant.edition=${ASTRA_EDITION}
RUN printf '%s\n' "$ASTRA_BUILD_REVISION" > /app/.astra-revision

# 暴露 FastAPI 控制面端口
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8080/api/v1/health || exit 1

ENTRYPOINT ["/app/backend/deploy/docker-entrypoint.sh"]
CMD ["backend"]
