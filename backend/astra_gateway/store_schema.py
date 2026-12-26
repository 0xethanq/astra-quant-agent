"""Gateway event and job storage schema."""
from __future__ import annotations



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
