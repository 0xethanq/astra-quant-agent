"""Agent database schema and additive migrations."""
from __future__ import annotations

import sqlite3
from typing import Dict

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS agent_sessions (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  actor TEXT NOT NULL,
  model_id TEXT NOT NULL DEFAULT 'auto',
  pinned INTEGER NOT NULL DEFAULT 0,
  summary_text TEXT NOT NULL DEFAULT '',
  summary_upto_msg_id INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agent_messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL REFERENCES agent_sessions(id) ON DELETE CASCADE,
  role TEXT NOT NULL,
  content TEXT NOT NULL DEFAULT '',
  reasoning TEXT NOT NULL DEFAULT '',
  tool_calls_json TEXT NOT NULL DEFAULT '[]',
  proposal_ids_json TEXT NOT NULL DEFAULT '[]',
  usage_json TEXT NOT NULL DEFAULT '{}',
  cards_json TEXT NOT NULL DEFAULT '[]',
  followups_json TEXT NOT NULL DEFAULT '[]',
  model_meta_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_messages_session ON agent_messages(session_id, id);

CREATE TABLE IF NOT EXISTS agent_proposals (
  id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL REFERENCES agent_sessions(id) ON DELETE CASCADE,
  title TEXT NOT NULL,
  summary TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL CHECK(status IN ('pending','applied','rejected','partially_applied','failed')),
  items_json TEXT NOT NULL DEFAULT '[]',
  snapshot_hash TEXT NOT NULL DEFAULT '',
  pre_state_json TEXT NOT NULL DEFAULT '{}',
  applied_result_json TEXT NOT NULL DEFAULT '{}',
  actor TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  resolved_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_agent_proposals_session ON agent_proposals(session_id, created_at);

CREATE TABLE IF NOT EXISTS agent_steps (
  session_id TEXT NOT NULL REFERENCES agent_sessions(id) ON DELETE CASCADE,
  task_id TEXT NOT NULL,
  step INTEGER NOT NULL,
  operation TEXT NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('running','ok','error')),
  updated_at TEXT NOT NULL,
  PRIMARY KEY(session_id,task_id,step)
);
CREATE INDEX IF NOT EXISTS agent_steps_recent ON agent_steps(session_id,updated_at);
CREATE TABLE IF NOT EXISTS agent_preferences (
  id TEXT PRIMARY KEY,
  content TEXT NOT NULL,
  category TEXT NOT NULL DEFAULT 'general',
  created_by TEXT NOT NULL DEFAULT 'admin',
  updated_by TEXT NOT NULL DEFAULT 'admin',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1
);
"""

# Immutable migrations applied after the original bootstrap and legacy columns.
EXECUTION_MIGRATIONS = (
    ("agent_002_execution_plan", "ALTER TABLE agent_proposals ADD COLUMN execution_json TEXT NOT NULL DEFAULT '{}';"),
)

_MIGRATIONS = (
    ("agent_sessions", "pinned", "INTEGER NOT NULL DEFAULT 0"),
    ("agent_sessions", "summary_text", "TEXT NOT NULL DEFAULT ''"),
    ("agent_sessions", "summary_upto_msg_id", "INTEGER NOT NULL DEFAULT 0"),
    ("agent_messages", "cards_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("agent_messages", "followups_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("agent_messages", "model_meta_json", "TEXT NOT NULL DEFAULT '{}'"),
)

def _ensure_migrations(conn: sqlite3.Connection) -> None:
    cols_cache: Dict[str, set[str]] = {}
    for table, col_name, col_def in _MIGRATIONS:
        if table not in cols_cache:
            rows = conn.execute("PRAGMA table_info(" + table + ")").fetchall()
            cols_cache[table] = {str(r[1]) for r in rows}
        if col_name not in cols_cache[table]:
            conn.execute("ALTER TABLE " + table + " ADD COLUMN " + col_name + " " + col_def)
            cols_cache[table].add(col_name)
