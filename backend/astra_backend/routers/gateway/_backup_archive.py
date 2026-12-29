"""Safe backup archive scope validation and extraction helpers."""
from __future__ import annotations

import os
from pathlib import Path
import tarfile
import tempfile

from fastapi import HTTPException

from astra_backend.config import env_str
from astra_backend.okx_broker import CONSENT_FILE

MAX_BACKUP_UPLOAD_BYTES = 512 * 1024 * 1024
MAX_RESTORE_MEMBERS = 2000
MAX_RESTORE_BYTES = 2 * 1024 * 1024 * 1024
RESTORE_ALLOWED_TOP_DIRS = frozenset({"data", "config", "backups", "logs"})
RESTORE_FORBIDDEN_SUFFIXES = frozenset({".py", ".pyc", ".pyo", ".so", ".sh", ".ps1", ".bat", ".cmd", ".enc"})
RESTORE_FORBIDDEN_NAMES = frozenset({
    ".env",
    ".env.local",
    "astra_admin.db",
    "astra_admin.db-wal",
    "astra_admin.db-shm",
    "strategy_trusted_keys.json",
})


def is_allowed_backup_key_env(name: str) -> bool:
    key = str(name or "").strip()
    if not key:
        return False
    if key == "ASTRA_BACKUP_ENCRYPTION_KEY":
        return True
    if not key.startswith("ASTRA_") or not key.endswith("_KEY"):
        return False
    if key.endswith("_API_KEY") or key.endswith("_SECRET_KEY"):
        return False
    return all(ch.isalnum() or ch == "_" for ch in key)


def validate_restore_member_scope(member_name: str) -> None:
    rel_parts = [p for p in Path(member_name.replace("\\", "/")).parts if p not in ("", ".")]
    if not rel_parts:
        raise HTTPException(status_code=400, detail=f"非法归档成员路径: {member_name}")
    top = rel_parts[0]
    base_name = rel_parts[-1].lower()
    if top not in RESTORE_ALLOWED_TOP_DIRS:
        raise HTTPException(status_code=400, detail=f"归档成员不在允许恢复的数据目录范围内: {member_name}")
    if base_name in RESTORE_FORBIDDEN_NAMES or base_name.startswith(".env") or base_name.endswith("_secret_key"):
        raise HTTPException(status_code=400, detail=f"归档禁止覆盖敏感凭证或认证数据库: {member_name}")
    if Path(base_name).suffix in RESTORE_FORBIDDEN_SUFFIXES:
        raise HTTPException(status_code=400, detail=f"归档禁止恢复可执行代码或加密密钥文件: {member_name}")


def extract_backup_archive(
    *,
    candidate: Path,
    root: Path,
    backups_dir: Path,
    key_env: str = "",
) -> list[str]:
    is_encrypted = candidate.name.endswith(".aes256")
    temp_decrypted: Path | None = None
    actual_tar = candidate
    if is_encrypted:
        eff_key_env = key_env or "ASTRA_BACKUP_ENCRYPTION_KEY"
        if not is_allowed_backup_key_env(eff_key_env):
            raise HTTPException(status_code=400, detail=f"非法的加密密钥环境变量名 ({eff_key_env})")
        if not env_str(eff_key_env):
            raise HTTPException(status_code=400, detail=f"恢复加密归档需要有效的加密密钥环境变量 ({eff_key_env})")
        from scripts.backup_runtime import decrypt_archive
        fd, temp_name = tempfile.mkstemp(prefix="astra-restore-", suffix=".tar.gz", dir=backups_dir)
        os.close(fd)
        temp_decrypted = Path(temp_name)
        try:
            actual_tar = decrypt_archive(candidate, eff_key_env, temp_decrypted)
        except Exception as exc:
            temp_decrypted.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail=f"解密归档失败：{exc}") from exc

    restored_files: list[str] = []
    root_resolved = root.resolve()
    try:
        try:
            tar = tarfile.open(actual_tar, "r:gz")
        except (tarfile.TarError, OSError, EOFError) as exc:
            raise HTTPException(status_code=400, detail=f"无效或损坏的归档文件：{exc}") from exc

        with tar:
            members = tar.getmembers()
            if len(members) > MAX_RESTORE_MEMBERS:
                raise HTTPException(status_code=400, detail=f"归档成员数超过安全上限 ({MAX_RESTORE_MEMBERS})")
            total_uncompressed = 0
            for member in members:
                member_path = Path(member.name)
                if member.name.startswith("/") or member_path.is_absolute() or os.path.isabs(member.name):
                    raise HTTPException(status_code=400, detail=f"非法不安全归档路径 (绝对路径): {member.name}")
                if ".." in member_path.parts or ".." in member.name.replace("\\", "/").split("/"):
                    raise HTTPException(status_code=400, detail=f"非法不安全归档路径 (路径逃逸): {member.name}")
                dest_path = (root / member.name).resolve()
                if not dest_path.is_relative_to(root_resolved):
                    raise HTTPException(status_code=400, detail=f"非法越界归档路径: {member.name}")
                if member.issym() or member.islnk():
                    link_target = member.linkname
                    if os.path.isabs(link_target) or ".." in Path(link_target).parts:
                        raise HTTPException(status_code=400, detail=f"非法不安全符号链接: {member.name} -> {link_target}")
                    resolved_link = (root / Path(member.name).parent / link_target).resolve()
                    if not resolved_link.is_relative_to(root_resolved):
                        raise HTTPException(status_code=400, detail=f"符号链接指向项目外部: {member.name} -> {link_target}")
                    raise HTTPException(status_code=400, detail=f"归档禁止包含符号链接或硬链接: {member.name}")
                if member.isdev() or member.ischr() or member.isblk() or member.isfifo():
                    raise HTTPException(status_code=400, detail=f"归档包含特殊设备节点: {member.name}")
                validate_restore_member_scope(member.name)
                total_uncompressed += max(0, int(member.size or 0))
                if total_uncompressed > MAX_RESTORE_BYTES:
                    raise HTTPException(status_code=400, detail="归档解压总体积超过 2 GiB 安全上限")

            extract_kwargs = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
            for member in members:
                if Path(member.name).name in {CONSENT_FILE, f".{CONSENT_FILE}.lock"}:
                    continue
                tar.extract(member, path=root, **extract_kwargs)
                restored_files.append(member.name)
    finally:
        if temp_decrypted and temp_decrypted.exists():
            temp_decrypted.unlink(missing_ok=True)
    return restored_files
