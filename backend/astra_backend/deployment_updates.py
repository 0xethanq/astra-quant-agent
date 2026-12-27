"""Stable release contract shared by the running app and host release tools."""

from dataclasses import dataclass
from datetime import datetime
from http.client import HTTPSConnection, HTTPException
import json
import random
import re
from threading import Lock
import time


EDITIONS = ("okx", "gate", "binance")
UPDATE_HOST = "astraquant.top"
CACHE_SECONDS = 300
RETRY_SECONDS = 30
MAX_MANIFEST_BYTES = 32768
RELEASE_EPOCH = 1
LEGACY_TEST_MIN_MAJOR = 7
_NUM = r"(?:0|[1-9][0-9]{0,8})"
_VERSION = re.compile(rf"{_NUM}\.{_NUM}\.{_NUM}")
_RUNNING_VERSION = re.compile(rf"v?({_NUM}\.{_NUM}\.{_NUM})(-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?")
_SHA = re.compile(r"[a-f0-9]{40}")


def official_repository(edition: str) -> str:
    if edition not in EDITIONS:
        raise ValueError("Unknown AstraQuant edition")
    suffix = "agent" if edition == "okx" else edition
    return f"0xethanq/astra-quant-{suffix}"


def notes_url(edition: str, version: str) -> str:
    return f"https://github.com/{official_repository(edition)}/releases/tag/v{version}"


def valid_commit(value: object) -> bool:
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


def version_key(value: str) -> tuple[int, ...]:
    if not _VERSION.fullmatch(value):
        raise ValueError("Expected stable version in X.Y.Z format")
    return tuple(map(int, value.split(".")))


def infer_release_epoch(version: str, explicit_epoch: int | None = None) -> int:
    """Classify legacy v7.x-v9.x builds as epoch 0 (pre-GA test) and v1.0.1+ as epoch 1 (GA)."""
    if explicit_epoch is not None:
        if type(explicit_epoch) is not int or explicit_epoch < 0:
            raise ValueError("Invalid release epoch")
        return explicit_epoch
    major = version_key(version)[0]
    return 0 if major >= LEGACY_TEST_MIN_MAJOR else RELEASE_EPOCH


def release_version_key(version: str, epoch: int | None = None) -> tuple[int, int, int, int]:
    parts = version_key(version)
    eff_epoch = infer_release_epoch(version, epoch)
    return (eff_epoch, parts[0], parts[1], parts[2])


@dataclass(frozen=True)
class StableRelease:
    version: str
    tag: str
    commit: str
    published_at: str
    notes_url: str
    epoch: int = RELEASE_EPOCH


@dataclass(frozen=True)
class StableManifest:
    release: StableRelease | None
    withdrawn: tuple[str, ...]


def parse_manifest(payload: bytes, edition: str) -> StableManifest:
    data = json.loads(payload)
    if (
        not isinstance(data, dict) or type(data.get("schema_version")) is not int
        or data["schema_version"] != 1 or data.get("edition") != edition
    ):
        raise ValueError("Invalid stable manifest schema or edition")
    withdrawn = data.get("withdrawn")
    if not isinstance(withdrawn, list) or any(not isinstance(v, str) or not _VERSION.fullmatch(v) for v in withdrawn):
        raise ValueError("Invalid withdrawn versions")

    if "epoch" in data and data["epoch"] is not None:
        if type(data["epoch"]) is not int or data["epoch"] < 0:
            raise ValueError("Invalid release epoch")
    explicit_epoch = data.get("epoch")
    version = data["version"]
    if version is None:
        if any(data[key] is not None for key in ("tag", "commit", "published_at", "notes_url")):
            raise ValueError("Unexpected release metadata on an empty manifest")
        return StableManifest(None, tuple(withdrawn))
    if not isinstance(version, str) or not _VERSION.fullmatch(version) or version in withdrawn:
        raise ValueError("Invalid stable version")
    if data.get("tag") != f"v{version}" or not valid_commit(data.get("commit")):
        raise ValueError("Invalid release tag or commit")
    if data.get("notes_url") != notes_url(edition, version):
        raise ValueError("Invalid release notes URL")
    published_at = data["published_at"]
    if not isinstance(published_at, str) or datetime.fromisoformat(published_at).tzinfo is None:
        raise ValueError("Invalid publication time")
    eff_epoch = infer_release_epoch(version, explicit_epoch)
    return StableManifest(
        StableRelease(version, data["tag"], data["commit"], published_at, data["notes_url"], epoch=eff_epoch),
        tuple(withdrawn),
    )


def fetch_manifest(edition: str, *, allow_missing: bool = False) -> bytes | None:
    official_repository(edition)
    try:
        return _request_manifest(edition, allow_missing)
    except (TimeoutError, ConnectionError, HTTPException):
        time.sleep(random.uniform(0.2, 0.5))
        return _request_manifest(edition, allow_missing)


def _request_manifest(edition: str, allow_missing: bool) -> bytes | None:
    connection = HTTPSConnection(UPDATE_HOST, timeout=5)
    try:
        connection.request("GET", f"/updates/v1/{edition}/stable.json", headers={
            "Accept": "application/json", "Cache-Control": "no-cache", "User-Agent": "AstraQuant-updater",
        })
        response = connection.getresponse()
        if allow_missing and response.status == 404:
            return None
        if response.status != 200:
            raise ValueError(f"Stable manifest returned HTTP {response.status}")
        payload = response.read(MAX_MANIFEST_BYTES + 1)
        if len(payload) > MAX_MANIFEST_BYTES:
            raise ValueError("Stable manifest exceeds maximum size")
        return payload
    finally:
        connection.close()


@dataclass
class _ManifestCheck:
    manifest: StableManifest | None = None
    checked_at: int | None = None
    last_success_at: int | None = None
    completed_at: float = float("-inf")
    check_ok: bool = False


_checks = {edition: _ManifestCheck() for edition in EDITIONS}
_locks = {edition: Lock() for edition in EDITIONS}


def stable_update_status(edition: str, current_version: str, *, force: bool = False) -> dict:
    requested_at = time.monotonic()
    with _locks[edition]:
        check = _checks[edition]
        # A request that was blocked on a concurrent check can reuse that result.
        elapsed = requested_at - check.completed_at
        ttl = CACHE_SECONDS if check.check_ok else RETRY_SECONDS
        if elapsed >= ttl or (force and elapsed >= 0):
            try:
                payload = fetch_manifest(edition)
                check.manifest = parse_manifest(payload, edition)
            except (OSError, HTTPException, KeyError, ValueError):
                check.check_ok = False
            else:
                check.check_ok = True
                check.last_success_at = int(time.time())
            check.checked_at = int(time.time())
            check.completed_at = time.monotonic()
        return _status(check, edition, current_version)


def _status(check: _ManifestCheck, edition: str, current_version: str) -> dict:
    release = check.manifest.release if check.manifest else None
    running = _RUNNING_VERSION.fullmatch(current_version)
    check_ok = check.check_ok and running is not None
    newer = False
    if release and running:
        latest = release_version_key(release.version, release.epoch)
        current = release_version_key(running[1])
        newer = latest > current or (latest == current and bool(running[2]))
    return {
        "edition": edition,
        "current_version": current_version,
        "latest_version": release.version if release else None,
        "tag": release.tag if release else None,
        "commit": release.commit if release else None,
        "published_at": release.published_at if release else None,
        "notes_url": release.notes_url if release else None,
        "release_epoch": release.epoch if release else (infer_release_epoch(running[1]) if running else RELEASE_EPOCH),
        "update_available": check_ok and newer,
        "current_withdrawn": bool(running and not running[2] and check.manifest and running[1] in check.manifest.withdrawn),
        "check_ok": check_ok,
        "checked_at": check.checked_at,
        "last_success_at": check.last_success_at,
    }
