"""Password-based administrator accounts and server-side sessions."""
from __future__ import annotations
from contextlib import contextmanager
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from astra_backend.config import env_int, env_path
from astra_backend.logging_setup import get_stderr_logger
from astra_backend.sqlite_kit import open_sqlite

ROOT = Path(__file__).resolve().parents[1]
#: 可选环境覆盖 `ASTRA_ADMIN_DB`（生产从不设置 ⇒ 行为逐位不变；测试会话指向临时目录，
#: 因为 `astra_backend/dependencies.py` 在 **import 期**就建 `AdminAuthStore()`）。
DB_PATH = env_path("ASTRA_ADMIN_DB", ROOT / "data" / "astra_admin.db")
BJ_TZ = timezone(timedelta(hours=8))
PBKDF2_ITERATIONS = 600_000
SESSION_SECONDS = env_int("ASTRA_SESSION_SECONDS", 7 * 24 * 60 * 60)
MAX_SESSION_SECONDS = max(SESSION_SECONDS, env_int("ASTRA_SESSION_MAX_SECONDS", 30 * 24 * 60 * 60))
LAST_SEEN_THROTTLE_SECONDS = 60  # 高频轮询 60s 内免重复 fsync 写库
USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{2,31}$")
SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;
CREATE TABLE IF NOT EXISTS admin_users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT NOT NULL UNIQUE COLLATE NOCASE,
  password_hash TEXT NOT NULL,
  salt TEXT NOT NULL,
  iterations INTEGER NOT NULL,
  role TEXT NOT NULL CHECK(role IN ('superadmin','admin')),
  enabled INTEGER NOT NULL DEFAULT 1,
  failed_attempts INTEGER NOT NULL DEFAULT 0,
  locked_until INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  last_login_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS admin_sessions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  token_hash TEXT NOT NULL UNIQUE,
  user_id INTEGER NOT NULL REFERENCES admin_users(id) ON DELETE CASCADE,
  created_at INTEGER NOT NULL,
  expires_at INTEGER NOT NULL,
  last_seen_at INTEGER NOT NULL,
  ip TEXT NOT NULL DEFAULT '',
  user_agent TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_admin_sessions_token ON admin_sessions(token_hash);
"""


def _now_text() -> str:
    return datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _hash_password(password: str, salt: bytes | None = None, iterations: int = PBKDF2_ITERATIONS) -> tuple[str, str, int]:
    salt = salt or secrets.token_bytes(24)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return digest.hex(), salt.hex(), iterations


def _password_valid(password: str) -> bool:
    return len(password) >= 12 and len(password) <= 128 and any(c.isalpha() for c in password) and any(c.isdigit() for c in password)


class AdminAuthStore:
    def __init__(self, path: Optional[Path] = None):
        # ⚠️ 默认值**不能**写成 `path: Path = DB_PATH`：默认参数在**类定义（import）期**
        # 求值并永久绑定，于是测试沙箱重定向 `admin_auth.DB_PATH` 对它**完全无效**
        # ——`astra_backend/dependencies.py:30` 的 import 期 `AdminAuthStore()` 会照样
        # 连生产 `data/astra_admin.db`。
        # 改成调用期读模块常量：生产语义逐位不变（默认仍是 DB_PATH），沙箱可重定向。
        self.path = path if path is not None else DB_PATH
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for attempt in range(10):
            try:
                with self.connect() as connection:
                    connection.executescript(SCHEMA)
                    cols = {row["name"] for row in connection.execute("PRAGMA table_info(admin_sessions)").fetchall()}
                    if "ip" not in cols:
                        connection.execute("ALTER TABLE admin_sessions ADD COLUMN ip TEXT NOT NULL DEFAULT ''")
                    if "user_agent" not in cols:
                        connection.execute("ALTER TABLE admin_sessions ADD COLUMN user_agent TEXT NOT NULL DEFAULT ''")
                break
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if ("locked" in msg or "busy" in msg) and attempt < 9:
                    time.sleep(0.05 * (attempt + 1))
                    continue
                raise
        os.chmod(self.path, 0o600)

    @contextmanager
    def connect(self):
        with open_sqlite(self.path, timeout=30.0, synchronous="FULL") as connection:
            try:
                yield connection
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def has_users(self) -> bool:
        with self.connect() as connection:
            return bool(connection.execute("SELECT 1 FROM admin_users LIMIT 1").fetchone())

    def initialize_from_legacy(self, password: str) -> bool:
        if self.has_users() or not password:
            return False
        self.create_user("admin", password, "superadmin")
        return True

    def create_user(self, username: str, password: str, role: str = "admin") -> dict[str, Any]:
        username = username.strip()
        if not USERNAME_RE.fullmatch(username):
            raise ValueError("账号必须以字母开头，只能包含字母、数字、点、下划线或短横线，长度 3-32")
        if role not in {"superadmin", "admin"}:
            raise ValueError("无效管理员角色")
        if not _password_valid(password):
            raise ValueError("密码必须为 12-128 位，且同时包含字母和数字")
        password_hash, salt, iterations = _hash_password(password)
        now = _now_text()
        try:
            with self.connect() as connection:
                cursor = connection.execute(
                    "INSERT INTO admin_users(username,password_hash,salt,iterations,role,created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
                    (username, password_hash, salt, iterations, role, now, now),
                )
                user_id = int(cursor.lastrowid)
        except sqlite3.IntegrityError as exc:
            raise ValueError("管理员账号已存在") from exc
        return self.get_user(user_id)

    def get_user(self, user_id: int) -> dict[str, Any]:
        with self.connect() as connection:
            row = connection.execute("SELECT id,username,role,enabled,created_at,updated_at,last_login_at,locked_until FROM admin_users WHERE id=?", (user_id,)).fetchone()
        if not row:
            raise ValueError("管理员不存在")
        return dict(row)

    def list_users(self) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute("SELECT id,username,role,enabled,created_at,updated_at,last_login_at,locked_until FROM admin_users ORDER BY id").fetchall()
        return [dict(row) for row in rows]

    def verify_password(self, user_id: int, password: str) -> bool:
        with self.connect() as connection:
            row = connection.execute("SELECT password_hash,salt,iterations,enabled FROM admin_users WHERE id=?", (user_id,)).fetchone()
        if not row or not row["enabled"]:
            return False
        digest, _, _ = _hash_password(password, bytes.fromhex(row["salt"]), int(row["iterations"]))
        return hmac.compare_digest(digest, row["password_hash"])

    def login(self, username: str, password: str, *, ip: str = "", user_agent: str = "") -> dict[str, Any]:
        now_epoch = int(time.time())
        # 对外统一返回通用错误信息避免账号枚举，真实拒绝原因仅记入 stderr 与审计日志
        generic = "账号或密码错误"
        reason = generic
        failure_message = ""
        # 1. 只读查询账号信息并立即关闭连接，避免在持锁期间跑 60 万次 PBKDF2
        with self.connect() as connection:
            row = connection.execute(
                "SELECT id, username, password_hash, salt, iterations, role, enabled, "
                "failed_attempts, locked_until, created_at, updated_at, last_login_at "
                "FROM admin_users WHERE username=? COLLATE NOCASE",
                (username.strip(),),
            ).fetchone()
            user_row = dict(row) if row else None

        if user_row and not user_row["enabled"]:
            reason = "管理员账号已停用"
            failure_message = generic
        elif user_row and int(user_row["locked_until"]) > now_epoch:
            remaining = max(1, int(user_row["locked_until"]) - now_epoch)
            minutes = (remaining + 59) // 60
            reason = f"账号锁定中，约 {minutes} 分钟后解锁"
            failure_message = generic

        valid = False
        if user_row and not failure_message:
            digest, _, _ = _hash_password(password, bytes.fromhex(user_row["salt"]), int(user_row["iterations"]))
            valid = hmac.compare_digest(digest, user_row["password_hash"])
        else:
            # Constant-time dummy computation for missing/disabled/locked accounts to prevent timing side-channel
            _hash_password(password, b"\x00" * 24, PBKDF2_ITERATIONS)

        token = ""
        expires = 0
        # 2. 在短写事务中原子更新失败计数或签发会话
        with self.connect() as connection:
            if not valid and not failure_message:
                if user_row:
                    cur_row = connection.execute(
                        "SELECT failed_attempts, locked_until FROM admin_users WHERE id=?",
                        (user_row["id"],),
                    ).fetchone()
                    prev_attempts = int(cur_row["failed_attempts"]) if cur_row else int(user_row["failed_attempts"])
                    prev_locked = int(cur_row["locked_until"]) if cur_row else int(user_row["locked_until"])
                    # 锁定已过期则重新计次，避免过期后单次输错立即再次锁定 15 分钟
                    base_attempts = 0 if (0 < prev_locked <= now_epoch) else prev_attempts
                    failures = base_attempts + 1
                    locked_until = now_epoch + 15 * 60 if failures >= 5 else 0
                    connection.execute(
                        "UPDATE admin_users SET failed_attempts=?,locked_until=?,updated_at=? WHERE id=?",
                        (failures, locked_until, _now_text(), user_row["id"]),
                    )
                    reason = ("触发 15 分钟锁定" if locked_until
                              else f"密码错误，剩余尝试 {max(0, 5 - failures)} 次")
                else:
                    reason = "账号不存在"
                failure_message = generic

            if failure_message:
                connection.commit()
                get_stderr_logger(__name__).warning(
                    "[admin_auth] login_denied user=%r reason=%s",
                    username.strip(),
                    reason,
                )
            else:
                token = secrets.token_urlsafe(48)
                expires = now_epoch + min(SESSION_SECONDS, MAX_SESSION_SECONDS)
                connection.execute("DELETE FROM admin_sessions WHERE expires_at<=?", (now_epoch,))
                connection.execute(
                    "INSERT INTO admin_sessions(token_hash,user_id,created_at,expires_at,last_seen_at,ip,user_agent) VALUES (?,?,?,?,?,?,?)",
                    (_token_hash(token), user_row["id"], now_epoch, expires, now_epoch, str(ip or "")[:64], str(user_agent or "")[:200]),
                )
                connection.execute(
                    "UPDATE admin_users SET failed_attempts=0,locked_until=0,last_login_at=?,updated_at=? WHERE id=?",
                    (_now_text(), _now_text(), user_row["id"]),
                )
        if failure_message:
            raise PermissionError(failure_message)
        return {"session_token": token, "expires_at": expires, "user": self.get_user(int(user_row["id"]))}

    def validate_session(self, token: str) -> dict[str, Any] | None:
        if not token:
            return None
        now_epoch = int(time.time())
        with self.connect() as connection:
            row = connection.execute(
                """SELECT u.id,u.username,u.role,u.enabled,u.created_at,u.updated_at,u.last_login_at,s.id session_id,s.created_at session_created_at,s.expires_at,s.last_seen_at
                   FROM admin_sessions s JOIN admin_users u ON u.id=s.user_id
                   WHERE s.token_hash=? AND s.expires_at>? AND u.enabled=1""",
                (_token_hash(token), now_epoch),
            ).fetchone()
            if not row:
                return None
            max_expires = int(row["session_created_at"]) + MAX_SESSION_SECONDS
            if now_epoch >= max_expires:
                connection.execute("DELETE FROM admin_sessions WHERE id=?", (row["session_id"],))
                return None
            new_expires = min(int(row["expires_at"]), max_expires)
            # 活跃会话平滑滚动续期，同时受 MAX_SESSION_SECONDS 绝对上限约束
            if new_expires - now_epoch < SESSION_SECONDS // 2:
                new_expires = min(now_epoch + SESSION_SECONDS, max_expires)
            last_seen = int(row["last_seen_at"] or 0)
            if new_expires != row["expires_at"] or (now_epoch - last_seen) >= LAST_SEEN_THROTTLE_SECONDS:
                connection.execute("UPDATE admin_sessions SET last_seen_at=?, expires_at=? WHERE id=?", (now_epoch, new_expires, row["session_id"]))
        return dict(row)

    def list_user_sessions(self, user_id: int, current_token: str = "") -> list[dict[str, Any]]:
        now_epoch = int(time.time())
        current_hash = _token_hash(current_token) if current_token else ""
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT id, token_hash, created_at, expires_at, last_seen_at, ip, user_agent
                   FROM admin_sessions
                   WHERE user_id=? AND expires_at>?
                   ORDER BY last_seen_at DESC""",
                (user_id, now_epoch),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            max_expires = int(row["created_at"]) + MAX_SESSION_SECONDS
            if now_epoch >= max_expires:
                continue
            result.append({
                "id": int(row["id"]),
                "created_at": int(row["created_at"]),
                "expires_at": min(int(row["expires_at"]), max_expires),
                "max_expires_at": max_expires,
                "last_seen_at": int(row["last_seen_at"]),
                "ip": str(row["ip"] or ""),
                "user_agent": str(row["user_agent"] or ""),
                "current": bool(current_hash and hmac.compare_digest(str(row["token_hash"]), current_hash)),
            })
        return result

    def revoke_other_sessions(self, user_id: int, keep_token: str = "") -> int:
        with self.connect() as connection:
            if keep_token:
                cursor = connection.execute(
                    "DELETE FROM admin_sessions WHERE user_id=? AND token_hash<>?",
                    (user_id, _token_hash(keep_token)),
                )
            else:
                cursor = connection.execute("DELETE FROM admin_sessions WHERE user_id=?", (user_id,))
            return int(cursor.rowcount or 0)

    def logout(self, token: str) -> None:
        with self.connect() as connection:
            connection.execute("DELETE FROM admin_sessions WHERE token_hash=?", (_token_hash(token),))

    def logout_user(self, user_id: int) -> None:
        with self.connect() as connection:
            connection.execute("DELETE FROM admin_sessions WHERE user_id=?", (user_id,))

    def unlock_user(self, user_id: int) -> None:
        with self.connect() as connection:
            row = connection.execute("SELECT id FROM admin_users WHERE id=?", (user_id,)).fetchone()
            if not row:
                raise ValueError("管理员不存在")
            connection.execute(
                "UPDATE admin_users SET failed_attempts=0,locked_until=0,updated_at=? WHERE id=?",
                (_now_text(), user_id),
            )

    def change_password(self, user_id: int, new_password: str) -> None:
        if not _password_valid(new_password):
            raise ValueError("密码必须为 12-128 位，且同时包含字母和数字")
        password_hash, salt, iterations = _hash_password(new_password)
        with self.connect() as connection:
            connection.execute("UPDATE admin_users SET password_hash=?,salt=?,iterations=?,updated_at=? WHERE id=?", (password_hash, salt, iterations, _now_text(), user_id))
            connection.execute("DELETE FROM admin_sessions WHERE user_id=?", (user_id,))

    def set_enabled(self, user_id: int, enabled: bool, actor_id: int) -> None:
        if user_id == actor_id and not enabled:
            raise ValueError("不能停用当前登录账号")
        with self.connect() as connection:
            target = connection.execute("SELECT role,enabled FROM admin_users WHERE id=?", (user_id,)).fetchone()
            if not target:
                raise ValueError("管理员不存在")
            if not enabled and target["role"] == "superadmin" and target["enabled"]:
                count = connection.execute("SELECT COUNT(*) count FROM admin_users WHERE role='superadmin' AND enabled=1").fetchone()["count"]
                if int(count) <= 1:
                    raise ValueError("至少保留一个启用的超级管理员")
            connection.execute("UPDATE admin_users SET enabled=?,updated_at=? WHERE id=?", (1 if enabled else 0, _now_text(), user_id))
            if not enabled:
                connection.execute("DELETE FROM admin_sessions WHERE user_id=?", (user_id,))
