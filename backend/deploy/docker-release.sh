#!/usr/bin/env bash
# Run from the instance root. Only standard two-service Compose deployments.
set -Eeuo pipefail
umask 077
die() { echo "$*" >&2; exit 1; }
[[ -f docker-compose.yml && -f backend/.env && ! -L .env ]] || die "Run in the original instance root with a regular Compose .env"
[[ -z ${COMPOSE_FILE:-}${ASTRA_IMAGE:-}${ASTRA_EDITION:-} ]] || die "Unset COMPOSE_FILE, ASTRA_IMAGE and ASTRA_EDITION first"
state=.astra-deploy
mkdir -p "$state"
exec 9>"$state/lock"
flock -n 9 || die "Another deployment is active"
compose() { timeout 300 docker compose "$@"; }
start_pair() {
    trap 'trap - ERR; compose stop gateway' ERR
    compose up -d --no-build --pull never --wait --wait-timeout 180 backend
    compose exec -T --user 10001 backend python3 -c '
import sys
from astra_backend.config import refresh_settings
from astra_gateway.secrets import _decrypt_store
_decrypt_store(strict=True)
settings = refresh_settings()
if settings.edition != sys.argv[2]:
    sys.exit("Deployment edition mismatch")
if sys.argv[1] != "restart" and not settings.trading_paused:
    sys.exit("New configuration does not pause entries")
' "$action" "$edition"
    [[ $(compose exec -T backend cat /app/.astra-revision) == "$revision" ]] || { compose stop gateway; die "Wrong backend revision"; }
    compose up -d --no-build --pull never --wait --wait-timeout 180 gateway
    for service in backend gateway; do
        actual=$(compose exec -T "$service" cat /app/.astra-revision)
        [[ "$actual" == "$revision" ]] || { compose stop gateway; die "Wrong revision in $service"; }
    done
    trap - ERR
}
verify_compose() {
    compose "$@" config --format json | python3 -c '
import json, sys
services = json.load(sys.stdin)["services"]
if set(services) != {"backend", "gateway"} or any(s["image"] != sys.argv[1] for s in services.values()):
    sys.exit("Expected a standard deployment with matching images")
from pathlib import Path
for service in services.values():
    if service["environment"].get("ASTRA_EDITION") != sys.argv[2]:
        sys.exit("Target edition changed")
    mounts = {v["target"]: v.get("source") for v in service["volumes"]}
    if mounts.get("/run/astra/env.seed") != str(Path.cwd() / "backend/.env"):
        sys.exit("Target configuration seed changed")
    for part in ("config", "data", "logs", "backups"):
        if mounts.get("/app/backend/" + part) != str(Path.cwd() / "backend" / part):
            sys.exit("Target storage mount changed")
' "$image" "$edition"
}
action=${1:-}
case "$action" in
    restart)
        revision=$(cat "$state/current")
        edition=$(sed -n 's/^ASTRA_EDITION=//p' .env)
        [[ "$revision" =~ ^[a-f0-9]{40}$ ]] || die "Invalid deployment record"
        image=$(sed -n 's/^ASTRA_IMAGE=//p' .env)
        file=".astra-release-$revision.yml"
        [[ -n "$image" && -n "$edition" && -f "$file" && ! -L "$file" ]] || die "Missing pinned release settings"
        pinned=$(sed -n 's/^COMPOSE_FILE=//p' .env)
        [[ "$pinned" == "$file" || "$pinned" == "$file:docker-compose.override.yml" ]] || die "Restore the pinned root .env first"
        export COMPOSE_FILE="$pinned"
        ;;
    switch)
        target=$(realpath "${2:?release checkout required}")
        edition=${3:?edition required}
        version=${4:?version required}
        revision=${5:?commit required}
        [[ "$revision" =~ ^[a-f0-9]{40}$ && "$(git -C "$target" rev-parse HEAD)" == "$revision" ]] || die "Unexpected target"
        git -C "$target" diff --quiet HEAD -- docker-compose.yml || die "Modified Compose file"
        image="astraquant:$edition-v$version-$revision"
        python3 "$(dirname "$0")/stable_release.py" verify --edition "$edition" --version "$version" --commit "$revision"
        file=".astra-release-$revision.yml"
        [[ ! -L "$file" ]] || die "Unexpected linked release file"
        cp "$target/docker-compose.yml" "$file" ;;
    rollback)
        [[ ${2:-} == --compatible ]] || die "Confirm data compatibility before rollback"
        read -r revision edition image file < "$state/previous" ;;
    *) die "Use switch TARGET EDITION VERSION SHA, rollback --compatible, or restart" ;;
esac
[[ $(timeout 30 docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image") == "$revision" ]] || die "Image revision mismatch"
[[ $(timeout 30 docker image inspect -f '{{index .Config.Labels "org.astraquant.edition"}}' "$image") == "$edition" ]] || die "Image edition mismatch"
if [[ "$action" == restart ]]; then
    verify_compose
    start_pair
    exit
fi
old=$(compose ps -aq backend)
worker=$(compose ps -aq gateway)
docker inspect "$old" "${worker:-$old}" | python3 -c '
import json, sys
from pathlib import Path
root = Path.cwd() / "backend"
for container in json.load(sys.stdin):
    mounts = {m["Destination"]: m["Source"] for m in container["Mounts"]}
    for part in ("config", "data", "logs", "backups"):
        if mounts.get("/app/backend/" + part) != str(root / part):
            sys.exit("Nonstandard mounts require manual migration")
    if mounts.get("/run/astra/env.seed") != str(root / ".env"):
        sys.exit("Check the configuration seed mount")
'
old_id=$(docker inspect -f '{{.Image}}' "$old")
[[ "$1" == rollback || $(docker inspect -f '{{.Image}}' "$worker") == "$old_id" ]] || die "Mixed installation"
old_rev=$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$old_id")
[[ "$old_rev" =~ ^[a-f0-9]{40}$ && $(docker image inspect -f '{{index .Config.Labels "org.astraquant.edition"}}' "$old_id") == "$edition" ]] || die "Check existing edition and build SHA"
old_file=docker-compose.yml
if [[ -f "$state/current" ]]; then
    old_file=".astra-release-$old_rev.yml"
    [[ "$1" == rollback || -f "$old_file" ]] || die "Missing previous Compose definition"
elif [[ -f .env ]] && grep -Eq '^(COMPOSE_FILE|ASTRA_IMAGE|ASTRA_EDITION)=' .env; then
    die "Custom deployment detected. Use the manual migration procedure."
fi
override=
if [[ -f docker-compose.override.yml ]]; then override=:docker-compose.override.yml; fi
[[ -f "$file" ]] || die "Missing Compose definition"
if [[ -f .env ]]; then
    if grep -q '^# AstraQuant release$' .env; then
        grep -q '^# End AstraQuant release$' .env || die "Incomplete deployment settings"
    fi
    sed '/^# AstraQuant release$/,/^# End AstraQuant release$/d' .env > "$state/next"
else
    : > "$state/next"
fi
printf '\n# AstraQuant release\nCOMPOSE_FILE=%s%s\nASTRA_IMAGE=%s\nASTRA_EDITION=%s\n# End AstraQuant release\n' "$file" "$override" "$image" "$edition" >> "$state/next"
verify_compose --env-file "$state/next"
timeout 60 docker run --rm --network none --volumes-from "$old:ro" --entrypoint python3 "$image" -c '
from pathlib import Path
import sys
sys.path.insert(0, "/app/backend")
from astra_backend.env_loader import parse_dotenv_file
cfg = parse_dotenv_file(Path("/app/backend/config/.env"))
from astra_backend.trading_settings import read
saved = read(Path("/app/backend/data/trading_settings.json"))
paused = saved.get("ASTRA_TRADING_PAUSED", cfg.get("ASTRA_TRADING_PAUSED"))
if (paused or "").lower() not in {"1","true","yes","on"}:
    sys.exit("Pause entries in the admin console before switching")
if cfg.get("ASTRA_DATA_DIR","/app/backend/data") != "/app/backend/data" or cfg.get("ASTRA_SECRET_KEY_FILE"):
    sys.exit("Custom storage requires a manual backup and switch")
'
if [[ "$1" == switch && "$old_rev" == "$revision" ]]; then die "Already on this revision"; fi
if [[ "$1" == switch ]]; then
    git -C "$target" merge-base --is-ancestor "$old_rev" "$revision" || die "Installed SHA is outside the target history"
fi
if [[ "$1" == switch ]]; then docker tag "$old_id" "astraquant:rollback-$old_rev"; fi
if [[ "$1" == switch && "$old_file" == docker-compose.yml ]]; then
    [[ ! -L ".astra-release-$old_rev.yml" ]] || die "Unexpected linked prior release"
    cp "$old_file" ".astra-release-$old_rev.yml"
fi
compose stop gateway
compose stop backend
archive="$state/$(date -u +%Y%m%dT%H%M%SZ)-$old_rev-$$.tar"
timeout 1800 docker run --rm --network none --volumes-from "$old:ro" --entrypoint tar "$old_id" \
    -C /app/backend -cf - config data -C /run/astra env.seed > "$archive.partial"
tar -tf "$archive.partial" >/dev/null
mv "$archive.partial" "$archive"
echo "Offline backup: $archive"
if [[ "$1" == switch ]]; then
    printf '%s %s %s %s\n' "$old_rev" "$edition" "astraquant:rollback-$old_rev" ".astra-release-$old_rev.yml" > "$state/previous.tmp"
    mv "$state/previous.tmp" "$state/previous"
fi
printf '%s\n' "$revision" > "$state/current.tmp"
mv "$state/next" .env
mv "$state/current.tmp" "$state/current"
start_pair
