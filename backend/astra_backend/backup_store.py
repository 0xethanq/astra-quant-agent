"""Versioned custom backup jobs for the ASTRA disaster-recovery runtime."""
from __future__ import annotations
import copy
import json
import os
import re
import tempfile
import uuid
from pathlib import Path
from typing import Any

from astra_backend.config import env_str
from astra_backend.logging_setup import get_stderr_logger
from astra_backend.time_utils import (
    BJ_TZ as _CORE_BJ_TZ,
    get_business_timezone_name,
    now_business_iso,
    validate_timezone_name,
)

ROOT = Path(__file__).resolve().parents[1]
CONFIG_FILE = ROOT / "data" / "backup_methods.json"
BJ_TZ = _CORE_BJ_TZ
MAX_JOBS = 12
ALLOWED_SCOPES = {"data", "scripts", "dashboard", "astra_backend", "astra_gateway", "tests", "recovery_guide", "agent_profile", "root_configs"}
ALLOWED_TARGETS = {"baidu", "local", "s3", "oss", "webdav", "aliyundrive", "quark"}
DEFAULT_CONFIG = {
    "baidu": {"enabled": False, "label": "百度网盘全量灾备", "retention": 0},
    "local": {"enabled": True, "label": "本地滚动全量归档", "retention": 3},
    "sqlite": {"enabled": False, "label": "SQLite 热备快照", "retention": 7},
}
DEFAULT_EXCLUDES = [
    ".git/**", ".env", ".okx/**", ".bypy/**", "backups/**", "logs/**",
    "**/__pycache__/**", "*.pyc", "data/astra_admin.db*", "data/*.enc",
    "data/.*_key", "data/credentials/**", "data/*.db-wal", "data/*.db-shm",
]
TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]{2,63}$")


def _now() -> str:
    return now_business_iso()


def _default_job() -> dict[str, Any]:
    return {
        "id": "nightly-default",
        "name": "每日全系统灾备",
        "description": "Scheduled daily system backup job.",
        "enabled": True,
        "schedule_times": ["02:00"],
        "timezone": get_business_timezone_name(),
        "scope": ["data", "scripts", "dashboard", "astra_backend", "astra_gateway", "recovery_guide", "agent_profile"],
        "exclude": list(DEFAULT_EXCLUDES),
        "pre_backup_sync": True,
        "compression_level": 6,
        "checksum": "sha256",
        "encryption": {"enabled": False, "key_env": "ASTRA_BACKUP_ENCRYPTION_KEY"},
        "sqlite": {"enabled": False, "retention": 7},
        "targets": [
            {"id": "local-default", "type": "local", "enabled": True, "path": "backups/local", "retention": 3, "retries": 1},
        ],
        "cleanup_local_on_success": True,
        "notify_on_success": True,
        "notify_on_failure": True,
        "created_at": _now(),
        "updated_at": _now(),
    }


def _default() -> dict[str, Any]:
    return {"version": 2, "jobs": [_default_job()]}


# 损坏 ≠ 空库
# create/update_job 的 RMW 会把「最多 12 个自定义任务 + 凭证引用」以默认档静默
# 清零。现置标志，写面拒绝以默认为底覆盖。
_LOAD_WAS_CORRUPT = False


def _atomic_write(payload: dict[str, Any]) -> None:
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".backup-jobs-", suffix=".tmp", dir=CONFIG_FILE.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, CONFIG_FILE)
        os.chmod(CONFIG_FILE, 0o600)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)


def _normalize_target(raw: dict[str, Any]) -> dict[str, Any]:
    target_type = str(raw.get("type") or "local")
    target_id = str(raw.get("id") or f"target-{uuid.uuid4().hex[:10]}")
    try:
        retention = int(raw.get("retention", 3))
    except (ValueError, TypeError):
        retention = 3
    try:
        retries = int(raw.get("retries", 3))
    except (ValueError, TypeError):
        retries = 3
    return {
        "id": target_id,
        "type": target_type,
        "label": str(raw.get("label") or target_type.upper()).strip()[:80],
        "enabled": bool(raw.get("enabled", True)),
        "credential_ref": str(raw.get("credential_ref") or f"backup:{target_id}").strip()[:100],
        "auth_mode": str(raw.get("auth_mode") or ("bypy" if target_type == "baidu" else "webdav" if target_type in {"aliyundrive", "quark"} else "native"))[:30],
        "endpoint": str(raw.get("endpoint") or "").strip()[:300],
        "region": str(raw.get("region") or "").strip()[:80],
        "bucket": str(raw.get("bucket") or "").strip()[:120],
        "remote_path": str(raw.get("remote_path") or "ASTRA_Backups").strip()[:240],
        "path": str(raw.get("path") or "backups/local").strip()[:240],
        "force_path_style": bool(raw.get("force_path_style", False)),
        "allow_private_endpoint": bool(raw.get("allow_private_endpoint", False)),
        "retention": max(1, min(retention, 365)) if target_type == "local" else 0,
        "retries": max(1, min(retries, 10)),
        "experimental": target_type == "quark" and str(raw.get("auth_mode") or "webdav") == "oauth",
    }


def _normalize_job(raw: dict[str, Any]) -> dict[str, Any]:
    base = _default_job()
    base.update({k: v for k, v in raw.items() if k in base})
    base["id"] = str(raw.get("id") or f"backup-{uuid.uuid4().hex[:10]}")
    base["name"] = str(raw.get("name") or "自定义灾备任务").strip()[:80]
    base["description"] = str(raw.get("description") or "").strip()[:300]
    base["enabled"] = bool(raw.get("enabled", True))
    raw_tz = str(raw.get("timezone") or "").strip()
    try:
        base["timezone"] = validate_timezone_name(raw_tz) if raw_tz else get_business_timezone_name()
    except ValueError:
        base["timezone"] = get_business_timezone_name()
    times = raw.get("schedule_times") if isinstance(raw.get("schedule_times"), list) else [raw.get("schedule_time", "02:00")]
    base["schedule_times"] = sorted(set(str(x) for x in times if TIME_RE.fullmatch(str(x)))) or ["02:00"]
    base["scope"] = [str(x) for x in raw.get("scope", base["scope"]) if str(x) in ALLOWED_SCOPES]
    base["exclude"] = [str(x).strip() for x in raw.get("exclude", base["exclude"]) if str(x).strip()][:100]
    try:
        comp = int(raw.get("compression_level", 6))
    except (ValueError, TypeError):
        comp = 6
    base["compression_level"] = max(1, min(comp, 9))
    base["checksum"] = "sha256"
    encryption = raw.get("encryption") if isinstance(raw.get("encryption"), dict) else {}
    base["encryption"] = {"enabled": bool(encryption.get("enabled", False)), "key_env": str(encryption.get("key_env") or "ASTRA_BACKUP_ENCRYPTION_KEY").strip()}
    sqlite = raw.get("sqlite") if isinstance(raw.get("sqlite"), dict) else {}
    try:
        sqlite_ret = int(sqlite.get("retention", 7))
    except (ValueError, TypeError):
        sqlite_ret = 7
    base["sqlite"] = {"enabled": bool(sqlite.get("enabled", False)), "retention": max(1, min(sqlite_ret, 365))}
    base["targets"] = [_normalize_target(x) for x in raw.get("targets", []) if isinstance(x, dict) and str(x.get("type")) in ALLOWED_TARGETS]
    base["pre_backup_sync"] = bool(raw.get("pre_backup_sync", True))
    base["cleanup_local_on_success"] = bool(raw.get("cleanup_local_on_success", True))
    base["notify_on_success"] = bool(raw.get("notify_on_success", True))
    base["notify_on_failure"] = bool(raw.get("notify_on_failure", True))
    base["created_at"] = str(raw.get("created_at") or _now())
    base["updated_at"] = str(raw.get("updated_at") or _now())
    return base


def _migrate(raw: dict[str, Any]) -> dict[str, Any]:
    if int(raw.get("version", 1)) >= 2 and isinstance(raw.get("jobs"), list):
        return {"version": 2, "jobs": [_normalize_job(x) for x in raw["jobs"] if isinstance(x, dict)][:MAX_JOBS]}
    job = _default_job()
    methods = copy.deepcopy(DEFAULT_CONFIG)
    for key in methods:
        if isinstance(raw.get(key), dict):
            methods[key].update(raw[key])
    # Legacy v1 payloads may still carry the Baidu switch; the factory default is
    # local-only, so materialise the deprecated target on demand for migration.
    if isinstance(raw.get("baidu"), dict) and not any(t["type"] == "baidu" for t in job["targets"]):
        job["targets"].append(_normalize_target({"id": "baidu-legacy", "type": "baidu", "enabled": False}))
    job["sqlite"] = {"enabled": bool(methods["sqlite"]["enabled"]), "retention": int(methods["sqlite"]["retention"])}
    for target in job["targets"]:
        old = methods[target["type"]]
        target["enabled"] = bool(old["enabled"])
        target["retention"] = int(old["retention"])
    return {"version": 2, "jobs": [job]}


def load_backup_config() -> dict[str, Any]:
    global _LOAD_WAS_CORRUPT
    try:
        raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        _LOAD_WAS_CORRUPT = False
        return _migrate(raw if isinstance(raw, dict) else {})
    except FileNotFoundError:
        _LOAD_WAS_CORRUPT = False  # 从未配置 = 合法默认档
        return _default()
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        # 文件存在但读不出/解不开 → 损坏，写面熔断
        _LOAD_WAS_CORRUPT = True
        print_msg = f"[backup_store] CRITICAL backup_methods.json 损坏不可读（任务保存已熔断，防止以默认档覆盖既有任务与凭证引用）: {exc}"
        get_stderr_logger(__name__).critical(print_msg)
        return _default()


def save_backup_config(payload: dict[str, Any]) -> None:
    if _LOAD_WAS_CORRUPT:
        raise ValueError("灾备配置文件当前损坏不可读：拒绝以默认配置覆盖（既有任务与凭证引用"
                         "可能被静默清零）。请先人工恢复 data/backup_methods.json。")
    jobs = payload.get("jobs") if isinstance(payload.get("jobs"), list) else []
    if not jobs:
        raise ValueError("至少保留一个灾备任务")
    if len(jobs) > MAX_JOBS:
        raise ValueError(f"灾备任务最多 {MAX_JOBS} 个")
    normalized = {"version": 2, "jobs": [_normalize_job(x) for x in jobs]}
    job_ids = [j["id"] for j in normalized["jobs"]]
    if len(job_ids) != len(set(job_ids)):
        raise ValueError("灾备任务 ID 不能重复")
    for job in normalized["jobs"]:
        validate_backup_job(job, raise_error=True)
    _atomic_write(normalized)


def validate_backup_job(job: dict[str, Any], raise_error: bool = False) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    if not str(job.get("name") or "").strip():
        errors.append("任务名称不能为空")
    if not job.get("scope") and not job.get("sqlite", {}).get("enabled"):
        errors.append("至少选择一个文件范围或启用 SQLite 热备")
    enabled_targets = [x for x in job.get("targets", []) if x.get("enabled")]
    if not enabled_targets and not job.get("sqlite", {}).get("enabled"):
        errors.append("至少启用一个备份目标或 SQLite 热备")
    enc = job.get("encryption", {})
    if enc.get("enabled") and not ENV_RE.fullmatch(str(enc.get("key_env") or "")):
        errors.append("加密密钥环境变量名称无效")
    for target in job.get("targets", []):
        if target.get("type") == "local":
            candidate = (ROOT / str(target.get("path") or "")).resolve()
            if not candidate.is_relative_to((ROOT / "backups").resolve()):
                errors.append("本地目标必须位于项目 backups/ 目录内")
            try:
                ret = int(target.get("retention", 0))
            except (ValueError, TypeError):
                ret = 0
            if ret < 1:
                errors.append("本地归档至少保留 1 份")
        if target.get("type") != "local" and ".." in Path(str(target.get("remote_path") or "")).parts:
            errors.append(f"{target.get('type')} 远程路径不能包含 ..")
        if target.get("type") in {"s3", "oss"} and target.get("enabled"):
            if not str(target.get("endpoint") or "").strip() or not str(target.get("bucket") or "").strip():
                errors.append(f"{target.get('type').upper()} 目标必须配置 Endpoint 与 Bucket")
        if target.get("type") in {"s3", "oss", "webdav", "aliyundrive", "quark"} and target.get("enabled") and target.get("endpoint"):
            try:
                from astra_backend.net_security import validate_outbound_url
                validate_outbound_url(str(target.get("endpoint")), allow_private=bool(target.get("allow_private_endpoint")))
            except (ValueError, Exception) as exc:
                errors.append(f"{target.get('label') or target.get('type')} Endpoint：{exc}")
        if target.get("type") == "quark" and target.get("experimental"):
            warnings.append("夸克原生 OAuth 仍属实验性，推荐通过 OpenList/WebDAV 接入")
        if target.get("enabled"):
            try:
                from astra_backend.backup_secrets import load_credentials
                fields = set(load_credentials(str(target.get("credential_ref") or "")))
            except Exception:
                fields = set()
            required = {"s3": {"access_key_id", "secret_access_key"}, "oss": {"access_key_id", "secret_access_key"}}.get(str(target.get("type")), set())
            if target.get("type") == "baidu" and target.get("auth_mode") == "oauth":
                required = {"app_key", "app_secret", "refresh_token"}
            missing = sorted(required - fields)
            if missing:
                errors.append(f"{target.get('label') or target.get('type')} 凭证未完整配置：{', '.join(missing)}")
            if target.get("type") == "baidu" and target.get("auth_mode") == "bypy" and not (Path.home() / ".bypy").exists():
                errors.append("百度 ByPy 尚未在当前运行用户下授权")
    if enc.get("enabled") and not env_str(str(enc.get("key_env") or "")):
        warnings.append("加密密钥环境变量尚未配置，任务运行时将 Fail-Closed")
    result = {"valid": not errors, "errors": list(dict.fromkeys(errors)), "warnings": warnings}
    if raise_error and errors:
        raise ValueError("；".join(result["errors"]))
    return result


def list_jobs() -> list[dict[str, Any]]:
    return copy.deepcopy(load_backup_config()["jobs"])


def get_job(job_id: str) -> dict[str, Any]:
    job = next((x for x in list_jobs() if x["id"] == job_id), None)
    if not job:
        raise ValueError("灾备任务不存在")
    return job


def _rekey_targets(targets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result = copy.deepcopy(targets)
    for target in result:
        target_id = f"{target.get('type','target')}-{uuid.uuid4().hex[:10]}"
        target["id"] = target_id
        target["credential_ref"] = f"backup:{target_id}"
        target.pop("credential_status", None)
    return result


def create_job(name: str, source_id: str = "nightly-default") -> dict[str, Any]:
    from astra_backend.file_locks import file_lock

    with file_lock(CONFIG_FILE):
        config = load_backup_config()
        if len(config["jobs"]) >= MAX_JOBS:
            raise ValueError(f"灾备任务最多 {MAX_JOBS} 个")
        source = next((x for x in config["jobs"] if x["id"] == source_id), None) or _default_job()
        job = _normalize_job({
            **copy.deepcopy(source),
            "targets": _rekey_targets(source.get("targets", [])),
            "id": f"backup-{uuid.uuid4().hex[:10]}",
            "name": name,
            "enabled": False,
            "created_at": _now(),
            "updated_at": _now(),
        })
        config["jobs"].append(job)
        save_backup_config(config)
        return job


def update_job(job_id: str, changes: dict[str, Any]) -> dict[str, Any]:
    from astra_backend.file_locks import file_lock

    with file_lock(CONFIG_FILE):
        config = load_backup_config()
        index = next((i for i, x in enumerate(config["jobs"]) if x["id"] == job_id), None)
        if index is None:
            raise ValueError("灾备任务不存在")
        job = _normalize_job({**config["jobs"][index], **changes, "id": job_id, "updated_at": _now()})
        validate_backup_job(job, raise_error=True)
        config["jobs"][index] = job
        save_backup_config(config)
        return job


def delete_job(job_id: str) -> None:
    from astra_backend.file_locks import file_lock

    with file_lock(CONFIG_FILE):
        config = load_backup_config()
        if len(config["jobs"]) <= 1:
            raise ValueError("至少保留一个灾备任务")
        config["jobs"] = [x for x in config["jobs"] if x["id"] != job_id]
        save_backup_config(config)


def jobs_due_at(hhmm: str) -> list[dict[str, Any]]:
    return [x for x in list_jobs() if x.get("enabled") and hhmm in x.get("schedule_times", [])]


def export_job(job_id: str) -> dict[str, Any]:
    job = get_job(job_id)
    safe = copy.deepcopy(job)
    safe["id"] = ""
    safe["enabled"] = False
    safe["created_at"] = ""
    safe["updated_at"] = ""
    safe["targets"] = [{**target, "id": "", "credential_ref": ""} for target in safe.get("targets", [])]
    return {"format": "astra-backup-job", "version": 1, "exported_at": _now(), "job": safe}


def import_job(payload: dict[str, Any], name_override: str = "") -> dict[str, Any]:
    from astra_backend.file_locks import file_lock

    if payload.get("format") != "astra-backup-job" or not isinstance(payload.get("job"), dict):
        raise ValueError("无效的 ASTRA 灾备任务文件")
    with file_lock(CONFIG_FILE):
        config = load_backup_config()
        if len(config["jobs"]) >= MAX_JOBS:
            raise ValueError(f"灾备任务最多 {MAX_JOBS} 个")
        raw = copy.deepcopy(payload["job"])
        raw["id"] = f"backup-{uuid.uuid4().hex[:10]}"
        raw["targets"] = _rekey_targets(raw.get("targets", []))
        raw["name"] = name_override or str(raw.get("name") or "导入灾备任务")
        raw["enabled"] = False
        raw["created_at"] = _now()
        raw["updated_at"] = _now()
        job = _normalize_job(raw)
        validate_backup_job(job, raise_error=True)
        config["jobs"].append(job)
        save_backup_config(config)
        return job


# Backward compatibility for the original three-switch API and runtime.
def load_backup_methods() -> dict[str, Any]:
    job = list_jobs()[0]
    targets = {x["type"]: x for x in job["targets"]}
    return {
        "baidu": {"enabled": bool(targets.get("baidu", {}).get("enabled")), "label": "百度网盘全量灾备", "retention": int(targets.get("baidu", {}).get("retention", 0))},
        "local": {"enabled": bool(targets.get("local", {}).get("enabled")), "label": "本地滚动全量归档", "retention": int(targets.get("local", {}).get("retention", 3))},
        "sqlite": {"enabled": bool(job["sqlite"]["enabled"]), "label": "SQLite 热备快照", "retention": int(job["sqlite"]["retention"])},
    }


def save_backup_methods(methods: dict[str, Any]) -> None:
    job = list_jobs()[0]
    targets = {x["type"]: x for x in job["targets"]}
    for target_type in ("baidu", "local"):
        if target_type in methods:
            if target_type not in targets:
                targets[target_type] = _normalize_target({
                    "id": f"{target_type}-legacy", "type": target_type, "enabled": False,
                })
            targets[target_type]["enabled"] = bool(methods[target_type].get("enabled", targets[target_type]["enabled"]))
            targets[target_type]["retention"] = max(0, min(int(methods[target_type].get("retention", targets[target_type]["retention"])), 365))
    if "sqlite" in methods:
        job["sqlite"] = {"enabled": bool(methods["sqlite"].get("enabled", job["sqlite"]["enabled"])), "retention": max(1, min(int(methods["sqlite"].get("retention", job["sqlite"]["retention"])), 365))}
    job["targets"] = list(targets.values())
    update_job(job["id"], job)
