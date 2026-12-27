# AstraQuant 稳定版发布与宿主机升级

稳定版清单由 `astraquant.top` 提供，路径为 `/updates/v1/<edition>/stable.json`。专版名取 `okx`、`gate` 或 `binance`。清单中的 `version`、`tag`、`commit` 是安装目标。`version` 为 `null` 时，该专版暂停提供安装和升级目标。日常提交可以继续进入 `main`。

## 维护者发布与撤回

1. 在门户主机应用 `skillhub` 的 OpenResty 更新路由。发布账号需能写 `/opt/1panel/www/sites/astraquant.top/updates/v1`，OpenResty 容器需能读对应的 `/www/sites/astraquant.top/updates/v1`。路径独立于站点的 `index` 目录。若 CDN 配置了覆盖源站响应头的缓存规则，把 `/updates/v1/*` 设为绕过边缘缓存。
2. 在对应的官方 GitHub 仓库配置 `stable-release` 环境。设置 `PORTAL_SSH_TARGET` 变量（`user@host`），以及 `PORTAL_SSH_KEY`、`PORTAL_SSH_KNOWN_HOSTS` 两个密钥。专版工作流由各自的导出仓库运行，`edition` 必须匹配仓库。
3. 在候选提交同步前后端版本号。等同一 SHA 的 `main` CI 通过，再在测试环境验证全新安装、从上一版升级、配置与数据迁移、后台和网关健康及回退。涉及执行链路的改动用模拟环境验证。
4. 在 Actions 从 `main` 手动运行 **Stable release**，选择 `publish`，填写专版、`X.Y.Z` 和通过验证的完整 SHA，勾选验证项。可提前在 GitHub 发布对应正式 Release 并填写迁移和回退要求。工作流校验现有标签和说明，或生成 Release，再更新清单。发布任务可用相同参数重试。普通推送、候选标签和 CI 通过只提供候选版本。
5. 撤回时运行同一工作流，选择 `withdraw` 并填写当前稳定版本。可填写已通过验证的较早稳定版作为回退目标，留空则暂停提供更新。已装版本由实例管理员决定回退或升级到修复版。

## 首次稳定安装或旧版迁移

从对应专版的清单获取 `tag` 和 `commit`，按该标签检出官方仓库，再核对 `git rev-parse HEAD`。下面的变量应替换成清单值。用独立目录安装，旧实例的数据和配置按后面的升级步骤保留。

```bash
TAG=vX.Y.Z
COMMIT=FULL_COMMIT_SHA
REPO_URL=对应专版的官方仓库地址
git clone --branch "$TAG" --single-branch "$REPO_URL" astra-stable &&
  test "$(git -C astra-stable rev-parse HEAD)" = "$COMMIT"
```

核对成功后，按所检出版本的 README 配置并启动。已有实例还在使用分支提醒时，以清单为准完成一次迁移。旧镜像缺少构建 SHA 时，从宿主机的部署记录核对来源。迁移期间保留原部署目录和上一版镜像。

## 在宿主机准备升级

在管理后台的「版本与更新」确认版本号和完整 SHA。用以下命令在独立目录准备升级。源码部署使用 `--build source` 和 `--from-checkout`。Docker 使用 `--build docker` 和 `--from-revision`，后者填写当前容器内 `/app/.astra-revision` 的值。若生产镜像使用自定义站点、仓库或严格推广模式，在构建前导出相同的 `ASTRA_SITE_URL`、`ASTRA_REPO_URL` 或 `ASTRA_STRICT_PROMO_MODE`。准备过程会校验清单及官方标签。准备失败时继续运行现有服务，可使用新目录重试。

```bash
EDITION=okx
VERSION=X.Y.Z
COMMIT=FULL_COMMIT_SHA
CURRENT=/opt/astra-current
TARGET=/opt/astra-releases/vX.Y.Z
mkdir -p "$(dirname "$TARGET")"
python3 "$CURRENT/backend/deploy/stable_release.py" prepare \
  --edition "$EDITION" --version "$VERSION" --commit "$COMMIT" \
  --destination "$TARGET" --build source --from-checkout "$CURRENT"
```

旧实例缺少脚本时，先按清单检出并核对迁移版。使用该目录下的脚本准备目标，命令里的当前实例参数仍指向旧安装。若历史分叉或当前源码有改动，先在宿主机保留本地工作，再决定如何迁移。

开始切换前，暂停新开仓，完成在途操作并停止旧网关。按发布说明备份运行数据。若升级包含数据迁移，停止写入后执行一致性备份。确认准备期间目标没有被替换或撤回。

```bash
python3 "$TARGET/backend/deploy/stable_release.py" verify \
  --edition "$EDITION" --version "$VERSION" --commit "$COMMIT"
```

### Docker 手工切换（标准双容器优先使用文末脚本）

保留现有 Compose 项目名和宿主机实例目录，使用准备阶段打印的同一个镜像重建后端和网关。下面使用目标提交的 Compose 文件，并通过 `--project-directory` 保持原来的配置、数据、日志及备份挂载。手工切换须将 ASTRA_IMAGE、ASTRA_EDITION 和 COMPOSE_FILE 持久化到实例根 .env，保留原项目名及所有覆盖文件。若生产环境使用 Compose 覆盖文件，也要在本次切换中沿用。切换前记下原容器镜像 ID、Compose 文件位置和上一次部署参数，保留原镜像供回退。

```bash
INSTANCE=/opt/astra-current
IMAGE=准备阶段打印的镜像名
ASTRA_EDITION="$EDITION" ASTRA_IMAGE="$IMAGE" \
  docker compose --project-directory "$INSTANCE" -f "$TARGET/docker-compose.yml" \
  up -d --no-build --pull never --wait backend gateway
```

### 源码切换

将后台与网关的服务配置一起切到 `$TARGET`，包括工作目录、`PYTHONPATH` 和准备好的虚拟环境。新部署须继续读取原有环境文件和凭证。先按[迁移指南](../../MIGRATION_GUIDE.md)核对原 backend/data 下的密钥和凭证库，特别是旧版已经设置 ASTRA_DATA_DIR 的实例。设置相同的 `ASTRA_DATA_DIR`，并让其余运行态路径继续指向既有日志、备份和配置目录。根据本机部署方式选择服务目录或原子切换已有的 `current` 链接。源码和新建的虚拟环境保留在准备时的目录。

### 验证与恢复

检查 `/api/v1/health` 的 `edition` 和 `version`，并在后台检查运行提交、网关在线与心跳更新。Docker 可读取两个容器内的 `/app/.astra-revision`，源码部署可检查两个进程的工作目录，确认它们来自同一发布目标。确认账户、配置和运行数据可读后，再恢复升级前的交易状态。健康检查失败时先保持网关停止。数据兼容时使用保留的目录或镜像切回上一版。若涉及不可逆迁移，先核对停机期间的订单与持仓，再按恢复手册评估备份恢复。 [恢复手册](../../RECOVERY_GUIDE.md)

## Docker 标准双容器升级与回退 / Docker upgrade and rollback

以下脚本面向 Linux、Bash、GNU timeout、flock、Python 3.14 和 Compose v2。使用原实例目录及原项目名，仅支持默认挂载、两个服务和可选的 docker-compose.override.yml。自定义 COMPOSE_FILE、外置密钥或数据路径请执行上面的手工流程，另行保存部署参数。清单为空、SHA 缺失、专版不符或历史分叉时停止。不要覆盖种子文件或重新运行向导。

Run in the original project directory. The admin page checks the release. The host performs the switch. Use the matching edition and verified manifest values. Record the prior pause state, pause entries, reconcile pending orders and arrange protection for existing positions during downtime. Verify free disk space for a complete offline backup. Keep external keys and overrides separately.

```bash
set -eu
EDITION=okx
VERSION=X.Y.Z
COMMIT=FULL_COMMIT_SHA
INSTANCE=$PWD
TARGET="/opt/astra-releases/$EDITION-v$VERSION"
mkdir -p "$(dirname "$TARGET")"
OLD=$(docker compose exec -T backend cat /app/.astra-revision)
test -n "$OLD"
python3 backend/deploy/stable_release.py prepare --edition "$EDITION" \
  --version "$VERSION" --commit "$COMMIT" --destination "$TARGET" \
  --build docker --from-revision "$OLD"
# 在后台暂停开仓并确认生效，完成在途订单对账。data/trading_settings.json 优先于 .env
bash "$TARGET/backend/deploy/docker-release.sh" switch "$TARGET" "$EDITION" "$VERSION" "$COMMIT"
docker compose ps
docker compose exec -T backend curl -fsS http://127.0.0.1:8080/api/v1/health
```

脚本会停止网关和后端，将 config、data 和种子文件保存到实例根目录下的 .astra-deploy，保留上一镜像并更新根 .env 的 Compose 文件和镜像选择。备份含密钥，须加密离机保存。保留目标目录和 .astra-release-*.yml。以后打开新终端时，先进入原实例根目录并将 TARGET 设为保留的发布目录。不要再次使用旧源码执行 up --build。第一次从旧版本切入时，使用已核验的新版本脚本。版本、专版、两个 SHA、心跳和持仓均通过后才可恢复原交易状态。

The switch stops both services, archives local state, pins Compose and the image in the root .env, and retains one previous image. Encrypt backups off-host. Keep the target checkout. Verify edition, version, both revisions, heartbeat and positions before restoring the prior pause state. After an interrupted switch inspect both containers and the backup before restarting. Never rebuild from the old checkout.

```bash
# 日常恢复 / Restart pinned services
bash "$TARGET/backend/deploy/docker-release.sh" restart
```

仅在已暂停且确认数据库向后兼容时执行下列回退。若迁移不可逆或期间有成交，先停止服务并按恢复手册在隔离目录核对快照。Rollback requires paused entries and confirmed database compatibility. Reconcile any intervening fills before restoring a snapshot.

```bash
bash "$TARGET/backend/deploy/docker-release.sh" rollback --compatible
```
