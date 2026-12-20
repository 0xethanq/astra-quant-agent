"""SQLite-backed durable event and per-channel delivery queue."""
from __future__ import annotations
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from contextlib import contextmanager
from typing import Any

from astra_backend.config import env_str
from astra_backend.sqlite_kit import open_sqlite
from astra_gateway.events import GatewayEvent
import logging
_logger = logging.getLogger(__name__)

_JOB_RUN_COLS = "id, job_name, status, started_at, finished_at, return_code, detail"
_MODEL_CALL_COLS = (
    "id, caller, model, reasoning_effort, status, started_at, duration_ms, "
    "input_chars, output_chars, prompt_fingerprint, prompt_transport, "
    "input_tokens, output_tokens, reasoning_tokens, total_tokens, "
    "cached_tokens, cache_status, usage_keys, error_type"
)
_HAS_ROWS_SQL = {
    "events": "SELECT 1 FROM events LIMIT 1",
    "deliveries": "SELECT 1 FROM deliveries LIMIT 1",
    "job_runs": "SELECT 1 FROM job_runs LIMIT 1",
    "model_calls": "SELECT 1 FROM model_calls LIMIT 1",
}

STORE_TZ = timezone.utc
BJ_TZ = timezone(timedelta(hours=8))
SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;
CREATE TABLE IF NOT EXISTS events (
  event_id TEXT PRIMARY KEY,
  event_type TEXT NOT NULL,
  title TEXT NOT NULL,
  message TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  priority INTEGER NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS deliveries (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT NOT NULL REFERENCES events(event_id),
  channel TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt_at TEXT NOT NULL,
  last_error TEXT NOT NULL DEFAULT '',
  delivered_at TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  UNIQUE(event_id, channel)
);
CREATE INDEX IF NOT EXISTS idx_deliveries_due ON deliveries(status, next_attempt_at);
CREATE TABLE IF NOT EXISTS job_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_name TEXT NOT NULL,
  status TEXT NOT NULL,
  started_at TEXT NOT NULL,
  finished_at TEXT NOT NULL DEFAULT '',
  return_code INTEGER,
  detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_job_runs_name ON job_runs(job_name, id DESC);
CREATE TABLE IF NOT EXISTS runtime_state (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS model_calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  caller TEXT NOT NULL,
  model TEXT NOT NULL,
  reasoning_effort TEXT NOT NULL,
  status TEXT NOT NULL,
  started_at TEXT NOT NULL,
  duration_ms INTEGER NOT NULL,
  input_chars INTEGER NOT NULL,
  output_chars INTEGER NOT NULL,
  prompt_fingerprint TEXT NOT NULL,
  prompt_transport TEXT NOT NULL DEFAULT 'python-direct',
  input_tokens INTEGER,
  output_tokens INTEGER,
  reasoning_tokens INTEGER DEFAULT 0,
  total_tokens INTEGER,
  cached_tokens INTEGER,
  cache_status TEXT NOT NULL DEFAULT '',
  usage_keys TEXT NOT NULL DEFAULT '',
  error_type TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_model_calls_caller ON model_calls(caller, id DESC);
CREATE TABLE IF NOT EXISTS model_health (
  model_id TEXT PRIMARY KEY,
  fail_timestamps_json TEXT NOT NULL,
  open_until REAL,
  updated_at REAL NOT NULL
);
"""

#: 历史 model_calls 表的幂等补列清单（兼容存量遥测库）
MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("reasoning_tokens", "INTEGER DEFAULT 0"),
    ("cached_tokens", "INTEGER"),
    ("cache_status", "TEXT NOT NULL DEFAULT ''"),
    ("usage_keys", "TEXT NOT NULL DEFAULT ''"),
)


import threading

_STORE_INIT_LOCK = threading.Lock()
_INITIALIZED_DB_KEYS: set[tuple[str, int]] = set()
_STORE_SCHEMA_VERSION = 1


class GatewayStore:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        resolved = str(self.path.resolve())
        cache_key: tuple[str, int] | None = None
        try:
            if self.path.exists():
                cache_key = (resolved, self.path.stat().st_ino)
        except OSError:
            cache_key = None
        if cache_key and cache_key in _INITIALIZED_DB_KEYS:
            return
        with _STORE_INIT_LOCK:
            try:
                if self.path.exists():
                    cache_key = (resolved, self.path.stat().st_ino)
                    if cache_key in _INITIALIZED_DB_KEYS:
                        return
            except OSError as exc:
                _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            with self.connect() as connection:
                version = int(connection.execute("PRAGMA user_version").fetchone()[0])
                connection.executescript(SCHEMA)
                self._ensure_columns(connection)
                has_rows = any(
                    connection.execute(sql).fetchone() is not None
                    for sql in _HAS_ROWS_SQL.values()
                )
                if version < _STORE_SCHEMA_VERSION:
                    self._migrate_legacy_timestamps(connection)
                    if has_rows:
                        connection.execute(f"PRAGMA user_version = {_STORE_SCHEMA_VERSION}")
                        version = _STORE_SCHEMA_VERSION
            self._secure_files()
            try:
                if version >= _STORE_SCHEMA_VERSION and self.path.exists():
                    _INITIALIZED_DB_KEYS.add((resolved, self.path.stat().st_ino))
            except OSError as exc:
                _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)

    @staticmethod
    def _migrate_legacy_timestamps(connection: sqlite3.Connection) -> None:
        """Idempotently normalize legacy naive Beijing wall-clock timestamps to UTC 'Z'."""
        naive_re = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?$")
        specs = (
            ("events", "event_id", ("created_at",)),
            ("deliveries", "id", ("next_attempt_at", "created_at", "delivered_at")),
            ("job_runs", "id", ("started_at", "finished_at")),
            ("model_calls", "id", ("started_at",)),
        )
        for table, pk, cols in specs:
            where = " OR ".join(f"({c} <> '' AND {c} NOT LIKE '%Z' AND {c} NOT LIKE '%+%')" for c in cols)
            select_sql = f"SELECT {pk}, {', '.join(cols)} FROM {table} WHERE {where}"
            rows = connection.execute(select_sql).fetchall()
            for row in rows:
                updates: dict[str, str] = {}
                for col in cols:
                    raw = str(row[col] or "").strip()
                    if not raw or not naive_re.match(raw):
                        continue
                    try:
                        parsed = datetime.fromisoformat(raw.replace(" ", "T")).replace(tzinfo=BJ_TZ)
                        updates[col] = parsed.astimezone(STORE_TZ).strftime("%Y-%m-%d %H:%M:%SZ")
                    except ValueError as exc:
                        _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
                        continue
                if updates:
                    assigns = ", ".join(f"{col} = ?" for col in updates)
                    update_sql = f"UPDATE {table} SET {assigns} WHERE {pk} = ?"
                    connection.execute(update_sql, [*updates.values(), row[pk]])

    @staticmethod
    def _ensure_columns(connection: sqlite3.Connection) -> None:
        """幂等补齐历史库缺失的列（老库原地升级，绝不重建）。"""
        existing = {row["name"] for row in connection.execute("PRAGMA table_info(model_calls)")}
        for name, declaration in MIGRATION_COLUMNS:
            if name not in existing:
                alter_sql = f"ALTER TABLE model_calls ADD COLUMN {name} {declaration}"
                connection.execute(alter_sql)

    def _secure_files(self) -> None:
        for candidate in (self.path, Path(str(self.path)+"-wal"), Path(str(self.path)+"-shm")):
            try:
                if candidate.exists(): candidate.chmod(0o600)
            except OSError as exc:
                _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)

    @contextmanager
    def connect(self):
        with open_sqlite(self.path, timeout=10.0, wal=False, synchronous="FULL") as connection:
            try:
                yield connection
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def get_states_by_prefix(self, prefix: str) -> dict[str, str]:
        with open_sqlite(self.path, timeout=10.0, readonly=True) as connection:
            rows = connection.execute(
                "SELECT key, value FROM runtime_state WHERE key LIKE ?",
                (f"{prefix}%",),
            ).fetchall()
        return {str(row["key"]): str(row["value"]) for row in rows}

    def publish(self, event: GatewayEvent, channels: list[str]) -> str:
        with self.connect() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO events VALUES (?, ?, ?, ?, ?, ?, ?)",
                (event.event_id, event.event_type, event.title, event.message, json.dumps(event.payload, ensure_ascii=False), event.priority, event.created_at),
            )
            for channel in channels:
                connection.execute(
                    "INSERT OR IGNORE INTO deliveries(event_id, channel, next_attempt_at, created_at) VALUES (?, ?, ?, ?)",
                    (event.event_id, channel, event.created_at, event.created_at),
                )
        return event.event_id

    def claim_due(self, limit: int = 20, lease_seconds: int = 120) -> list[dict[str, Any]]:
        """领取到点投递任务并刷新租约到期时间，避免 Worker 异常退出后任务长期滞留 processing。"""
        now_dt = datetime.now(STORE_TZ)
        now = now_dt.strftime("%Y-%m-%d %H:%M:%SZ")
        lease_until = (now_dt + timedelta(seconds=max(30, lease_seconds))).strftime("%Y-%m-%d %H:%M:%SZ")
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """SELECT d.id, d.channel, d.attempts, e.* FROM deliveries d
                   JOIN events e ON e.event_id=d.event_id
                   WHERE (d.status IN ('pending','retry')
                          OR (d.status='processing' AND d.next_attempt_at<=?))
                     AND d.next_attempt_at<=?
                   ORDER BY e.priority DESC, d.id ASC LIMIT ?""",
                (now, now, limit),
            ).fetchall()
            ids = [row["id"] for row in rows]
            if ids:
                marks = ",".join("?" for _ in ids)
                connection.execute(
                    f"UPDATE deliveries SET status='processing', next_attempt_at=? WHERE id IN ({marks})",
                    [lease_until, *ids])
            return [dict(row) for row in rows]

    def complete(self, delivery_id: int, status: str = "delivered", detail: str = "") -> None:
        if status not in {"delivered", "accepted"}:
            raise ValueError("delivery completion status must be delivered or accepted")
        now = datetime.now(STORE_TZ).strftime("%Y-%m-%d %H:%M:%SZ")
        with self.connect() as connection:
            connection.execute(
                "UPDATE deliveries SET status=?, delivered_at=?, last_error=? WHERE id=?",
                (status, now, detail[:1000] if status == "accepted" else "", delivery_id),
            )

    def fail(self, delivery_id: int, attempts: int, error: str, max_attempts: int = 6) -> None:
        new_attempts = attempts + 1
        status = "dead" if new_attempts >= max_attempts else "retry"
        delay = min(3600, 30 * (2 ** min(new_attempts - 1, 7)))
        next_at = (datetime.now(STORE_TZ) + timedelta(seconds=delay)).strftime("%Y-%m-%d %H:%M:%SZ")
        with self.connect() as connection:
            connection.execute(
                "UPDATE deliveries SET status=?, attempts=?, next_attempt_at=?, last_error=? WHERE id=?",
                (status, new_attempts, next_at, error[:1000], delivery_id),
            )

    def recover_processing(self) -> None:
        with self.connect() as connection:
            connection.execute("UPDATE deliveries SET status='retry' WHERE status='processing'")

    def replay_dead(self, delivery_id: int) -> bool:
        now = datetime.now(STORE_TZ).strftime("%Y-%m-%d %H:%M:%SZ")
        with self.connect() as connection:
            cursor = connection.execute(
                "UPDATE deliveries SET status='pending', attempts=0, next_attempt_at=?, last_error='', delivered_at='' WHERE id=? AND status='dead'",
                (now, delivery_id),
            )
            return cursor.rowcount == 1

    def begin_job(self, job_name: str) -> int:
        now = datetime.now(STORE_TZ).strftime("%Y-%m-%d %H:%M:%SZ")
        with self.connect() as connection:
            cursor = connection.execute("INSERT INTO job_runs(job_name,status,started_at) VALUES (?,'running',?)", (job_name, now))
            return int(cursor.lastrowid)

    def recover_stale_job_runs(self) -> int:
        """Worker 启动时将历史遗留的 running 作业收编为 interrupted，避免前端长期假亮运行中。"""
        now = datetime.now(STORE_TZ).strftime("%Y-%m-%d %H:%M:%SZ")
        with self.connect() as connection:
            cursor = connection.execute(
                "UPDATE job_runs SET status='interrupted', finished_at=?, detail='进程终止未收尾——worker 启动时收编僵尸 running 行'"
                " WHERE status='running'", (now,))
            return cursor.rowcount

    def finish_job(self, run_id: int, return_code: int, detail: str) -> None:
        now = datetime.now(STORE_TZ).strftime("%Y-%m-%d %H:%M:%SZ")
        status = "success" if return_code == 0 else "failed"
        with self.connect() as connection:
            connection.execute(
                "UPDATE job_runs SET status=?, finished_at=?, return_code=?, detail=? WHERE id=?",
                (status, now, return_code, detail[-2000:], run_id),
            )

    def prune_job_runs(self, keep_days: int | None = None,
                       vacuum: bool = True) -> dict[str, Any]:
        """删除超过保留期的**已结束**作业历史行，并按需 VACUUM 回收空间。

        设计约束（每条都有实测理由，勿放宽）：

        - **绝不删 `running` 行**，哪怕它很老：worker 启动时靠
          `recover_stale_job_runs()` 把僵尸 running 行收编为 interrupted，
          删掉等于销毁"进程崩过"的证据，面板「运行中」也会失真；
        - **只动 `job_runs`**：`events` / `deliveries` / `model_calls` 各有消费方；
        - 时间戳是 `%Y-%m-%d %H:%M:%SZ` 的**字符串**（UTC 时刻）⇒ 直接按字符串比较
          （该格式字典序 == 时间序；历史北京墙上时间戳已在建表迁移期转为 UTC `Z`）；
        - 只有真删了行才 VACUUM；VACUUM 需独占写锁，可能被并发写挤掉 ⇒ 失败不算错误，
          返回 `vacuumed=False`，下一个周期还有机会回收；
        - 保留天数默认 **7 天**，可用 `ASTRA_JOB_RUNS_KEEP_DAYS` 覆盖（**每次调用读取**，
          便于测试与运行期调整）。
        """
        days = keep_days if keep_days is not None else int(env_str("ASTRA_JOB_RUNS_KEEP_DAYS", "7"))
        if days < 1:
            raise ValueError("keep_days 必须 >= 1：0 或负数会清空全部历史")
        cutoff = (datetime.now(STORE_TZ) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%SZ")
        with self.connect() as connection:
            cursor = connection.execute(
                "DELETE FROM job_runs WHERE started_at < ? AND status <> 'running'", (cutoff,))
            deleted = cursor.rowcount or 0
        vacuumed = False
        if deleted and vacuum:
            try:
                with self.connect() as connection:      # VACUUM 必须是该连接的首条语句
                    connection.execute("VACUUM")
                vacuumed = True
            except sqlite3.Error:
                vacuumed = False
        return {"deleted": deleted, "vacuumed": vacuumed, "keep_days": days, "cutoff": cutoff}

    def job_runs(self, limit: int = 30) -> list[dict[str, Any]]:
        from astra_gateway.decision_outcome import read_decision_outcome

        with self.connect() as connection:
            rows = connection.execute(
                f"SELECT {_JOB_RUN_COLS} FROM job_runs ORDER BY id DESC LIMIT ?",
                (max(1, min(limit, 200)),),
            ).fetchall()
        runs = [dict(row) for row in rows]
        for run in runs:
            if run["job_name"] == "trader":
                run["decision_outcome"] = read_decision_outcome(run["detail"] or "")
        return runs

    def record_model_call(self, record: dict[str, Any]) -> int:
        columns = (
            "caller", "model", "reasoning_effort", "status", "started_at", "duration_ms",
            "input_chars", "output_chars", "prompt_fingerprint", "prompt_transport",
            "input_tokens", "output_tokens", "reasoning_tokens", "total_tokens", "cached_tokens",
            "cache_status", "usage_keys", "error_type",
        )
        with self.connect() as connection:
            cursor = connection.execute(
                f"INSERT INTO model_calls({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                tuple(record.get(column) for column in columns),
            )
            return int(cursor.lastrowid)

    def model_calls(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                f"SELECT {_MODEL_CALL_COLS} FROM model_calls ORDER BY id DESC LIMIT ?",
                (max(1, min(limit, 200)),),
            ).fetchall()
        return [dict(row) for row in rows]

    def model_stats(self, detailed: bool = False) -> dict[str, Any]:
        with self.connect() as connection:
            row = connection.execute(
                """SELECT COUNT(*) total_calls,
                   SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) successful_calls,
                   COALESCE(ROUND(AVG(duration_ms)),0) avg_duration_ms,
                   COALESCE(SUM(total_tokens),0) total_tokens,
                   COALESCE(SUM(input_tokens),0) input_tokens_total,
                   COALESCE(SUM(output_tokens),0) output_tokens_total,
                   COALESCE(SUM(CASE WHEN total_tokens > (COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0)) 
                                     THEN total_tokens - (COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0))
                                     ELSE COALESCE(reasoning_tokens, 0) END), 0) reasoning_tokens_total,
                   COALESCE(SUM(cached_tokens),0) cached_tokens_total,
                   SUM(CASE WHEN cache_status='hit' THEN 1 ELSE 0 END) cache_hit_calls,
                   SUM(CASE WHEN cache_status IN ('hit','miss') THEN 1 ELSE 0 END) cache_reporting_calls,
                   COALESCE(SUM(CASE WHEN cache_status IN ('hit','miss') THEN input_tokens ELSE 0 END), 0) reporting_input_tokens,
                   COALESCE(SUM(CASE WHEN cache_status='hit' THEN input_tokens ELSE 0 END), 0) hit_input_tokens
                   FROM model_calls"""
            ).fetchone()
        stats: dict[str, Any] = {
            key: int(row[key] or 0)
            for key in ("total_calls", "successful_calls", "avg_duration_ms", "total_tokens",
                        "cached_tokens_total", "cache_hit_calls", "cache_reporting_calls")
        }
        # 不可判定 ≠ 0：没有任何一次调用得到过上游的缓存字段时，命中率是 None（面板显示 --），
        # 绝不写 0.0 冒充"命中率为零"。
        stats["cache_hit_rate"] = (
            round(stats["cache_hit_calls"] / stats["cache_reporting_calls"] * 100, 1)
            if stats["cache_reporting_calls"] else None
        )
        if detailed:
            stats["call_hit_rate"] = stats["cache_hit_rate"]
            stats["input_tokens_total"] = int(row["input_tokens_total"] or 0)
            stats["output_tokens_total"] = int(row["output_tokens_total"] or 0)
            stats["reasoning_tokens_total"] = int(row["reasoning_tokens_total"] or 0)
            reporting_input = int(row["reporting_input_tokens"] or 0)
            hit_input = int(row["hit_input_tokens"] or 0)
            stats["reporting_input_tokens"] = reporting_input
            stats["hit_input_tokens"] = hit_input
            stats["token_cache_rate"] = (
                round(stats["cached_tokens_total"] / reporting_input * 100, 2)
                if reporting_input > 0 else None
            )
            stats["all_time_token_cache_rate"] = (
                round(stats["cached_tokens_total"] / stats["input_tokens_total"] * 100, 2)
                if stats["input_tokens_total"] > 0 else None
            )
            stats["hit_token_efficiency"] = (
                round(stats["cached_tokens_total"] / hit_input * 100, 1)
                if hit_input > 0 else None
            )
        return stats

    def model_stats_breakdown(self, hours: float | None = None) -> dict[str, Any]:
        """按模型与调用方（席位/模块）维度汇总调用次数、失败次数、平均延时、Token 与估算费用（USD）。"""
        from astra_backend.llm.capabilities import estimate_total_spend_usd

        where = ""
        params: tuple[Any, ...] = ()
        if hours is not None and float(hours) > 0:
            cutoff = (datetime.now(STORE_TZ) - timedelta(hours=float(hours))).strftime("%Y-%m-%d %H:%M:%SZ")
            where = "WHERE started_at >= ?"
            params = (cutoff,)

        with self.connect() as connection:
            model_rows = connection.execute(
                f"""SELECT COALESCE(NULLIF(TRIM(model), ''), 'unknown') AS model_name,
                           COUNT(*) AS total_calls,
                           SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) AS successful_calls,
                           SUM(CASE WHEN status<>'success' THEN 1 ELSE 0 END) AS failed_calls,
                           COALESCE(ROUND(AVG(duration_ms)), 0) AS avg_duration_ms,
                           COALESCE(SUM(input_tokens), 0) AS input_tokens,
                           COALESCE(SUM(output_tokens), 0) AS output_tokens,
                           COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
                           COALESCE(SUM(total_tokens), 0) AS total_tokens
                    FROM model_calls {where}
                    GROUP BY model_name
                    ORDER BY total_calls DESC, model_name ASC""",
                params,
            ).fetchall()
            caller_rows = connection.execute(
                f"""SELECT COALESCE(NULLIF(TRIM(caller), ''), 'unknown') AS caller_name,
                           COALESCE(NULLIF(TRIM(model), ''), 'unknown') AS model_name,
                           COUNT(*) AS total_calls,
                           SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) AS successful_calls,
                           SUM(CASE WHEN status<>'success' THEN 1 ELSE 0 END) AS failed_calls,
                           COALESCE(ROUND(AVG(duration_ms)), 0) AS avg_duration_ms,
                           COALESCE(SUM(input_tokens), 0) AS input_tokens,
                           COALESCE(SUM(output_tokens), 0) AS output_tokens,
                           COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
                           COALESCE(SUM(total_tokens), 0) AS total_tokens
                    FROM model_calls {where}
                    GROUP BY caller_name, model_name
                    ORDER BY total_calls DESC, caller_name ASC""",
                params,
            ).fetchall()

        by_model: list[dict[str, Any]] = []
        total_cost = 0.0
        for r in model_rows:
            in_t = int(r["input_tokens"] or 0)
            out_t = int(r["output_tokens"] or 0)
            cache_t = int(r["cached_tokens"] or 0)
            cost = float(estimate_total_spend_usd(str(r["model_name"]), in_t, out_t, cache_t))
            total_cost += cost
            by_model.append({
                "model": str(r["model_name"]),
                "total_calls": int(r["total_calls"] or 0),
                "successful_calls": int(r["successful_calls"] or 0),
                "failed_calls": int(r["failed_calls"] or 0),
                "avg_duration_ms": int(r["avg_duration_ms"] or 0),
                "input_tokens": in_t,
                "output_tokens": out_t,
                "cached_tokens": cache_t,
                "total_tokens": int(r["total_tokens"] or 0),
                "estimated_cost_usd": round(cost, 6),
            })

        caller_agg: dict[str, dict[str, Any]] = {}
        for r in caller_rows:
            cname = str(r["caller_name"])
            in_t = int(r["input_tokens"] or 0)
            out_t = int(r["output_tokens"] or 0)
            cache_t = int(r["cached_tokens"] or 0)
            calls = int(r["total_calls"] or 0)
            dur = int(r["avg_duration_ms"] or 0)
            cost = float(estimate_total_spend_usd(str(r["model_name"]), in_t, out_t, cache_t))
            slot = caller_agg.setdefault(cname, {
                "caller": cname,
                "total_calls": 0,
                "successful_calls": 0,
                "failed_calls": 0,
                "_dur_weighted": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cached_tokens": 0,
                "total_tokens": 0,
                "estimated_cost_usd": 0.0,
            })
            slot["total_calls"] += calls
            slot["successful_calls"] += int(r["successful_calls"] or 0)
            slot["failed_calls"] += int(r["failed_calls"] or 0)
            slot["_dur_weighted"] += dur * calls
            slot["input_tokens"] += in_t
            slot["output_tokens"] += out_t
            slot["cached_tokens"] += cache_t
            slot["total_tokens"] += int(r["total_tokens"] or 0)
            slot["estimated_cost_usd"] += cost

        by_caller: list[dict[str, Any]] = []
        for slot in sorted(caller_agg.values(), key=lambda x: (-x["total_calls"], x["caller"])):
            calls = slot["total_calls"]
            by_caller.append({
                "caller": slot["caller"],
                "total_calls": calls,
                "successful_calls": slot["successful_calls"],
                "failed_calls": slot["failed_calls"],
                "avg_duration_ms": int(round(slot["_dur_weighted"] / calls)) if calls else 0,
                "input_tokens": slot["input_tokens"],
                "output_tokens": slot["output_tokens"],
                "cached_tokens": slot["cached_tokens"],
                "total_tokens": slot["total_tokens"],
                "estimated_cost_usd": round(slot["estimated_cost_usd"], 6),
            })

        return {
            "window_hours": float(hours) if hours is not None else None,
            "total_estimated_cost_usd": round(total_cost, 6),
            "by_model": by_model,
            "by_caller": by_caller,
        }

    def set_state(self, key: str, value: str) -> None:
        with self.connect() as connection:
            connection.execute("INSERT INTO runtime_state(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    def get_state(self, key: str, default: str = "") -> str:
        with self.connect() as connection:
            row = connection.execute("SELECT value FROM runtime_state WHERE key=?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def event_health(self) -> dict[str, int]:
        with self.connect() as connection:
            row = connection.execute(
                """SELECT
                   SUM(CASE WHEN priority>=90 THEN 1 ELSE 0 END) critical_total,
                   SUM(CASE WHEN priority>=90 AND accepted=0 AND delivery_count>0 THEN 1 ELSE 0 END) critical_unmet,
                   SUM(CASE WHEN priority>=90 AND accepted=0 AND delivery_count>0 AND dead=delivery_count THEN 1 ELSE 0 END) critical_failed,
                   SUM(CASE WHEN priority>=90 AND delivery_count=0 THEN 1 ELSE 0 END) critical_unroutable
                   FROM (
                     SELECT e.event_id,e.priority,COUNT(d.id) delivery_count,
                       SUM(CASE WHEN d.status IN ('delivered','accepted') THEN 1 ELSE 0 END) accepted,
                       SUM(CASE WHEN d.status='dead' THEN 1 ELSE 0 END) dead
                     FROM events e LEFT JOIN deliveries d ON d.event_id=e.event_id GROUP BY e.event_id
                   )"""
            ).fetchone()
        return {key: int(row[key] or 0) for key in ("critical_total", "critical_unmet", "critical_failed", "critical_unroutable")}

    def stats(self) -> dict[str, int]:
        with self.connect() as connection:
            rows = connection.execute("SELECT status, COUNT(*) count FROM deliveries GROUP BY status").fetchall()
        result = {"pending": 0, "processing": 0, "retry": 0, "accepted": 0, "delivered": 0, "dead": 0}
        result.update({row["status"]: row["count"] for row in rows})
        return result

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT d.id, d.channel, d.status, d.attempts, d.last_error, d.delivered_at,
                          e.event_id, e.event_type, e.title, e.message, e.priority, e.created_at
                   FROM deliveries d JOIN events e ON e.event_id=d.event_id
                   ORDER BY d.id DESC LIMIT ?""",
                (max(1, min(limit, 200)),),
            ).fetchall()
        return [dict(row) for row in rows]
