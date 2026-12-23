"""Agent 多会话、消息轨迹、变更提案与团队运维偏好 SQLite WAL 持久化存储。"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from astra_backend.config import resolve_db_path
from astra_backend.sqlite_kit import open_sqlite
from astra_backend.time_utils import BJ_TZ as _CORE_BJ_TZ, parse_instant

_logger = logging.getLogger(__name__)

_SESSION_COLS = (
    "id, title, actor, model_id, pinned, summary_text, summary_upto_msg_id, created_at, updated_at"
)
_SELECT_SESSION_BY_ID = f"SELECT {_SESSION_COLS} FROM agent_sessions WHERE id = ?"
_LIST_SESSIONS_SQL = f"SELECT {_SESSION_COLS}, rowid AS _rid FROM agent_sessions"

_MESSAGE_COLS = (
    "id, session_id, role, content, reasoning, tool_calls_json, proposal_ids_json, "
    "usage_json, cards_json, followups_json, model_meta_json, created_at"
)
_SELECT_MESSAGE_BY_ID = f"SELECT {_MESSAGE_COLS} FROM agent_messages WHERE id = ?"
_LIST_MESSAGES_SQL = (
    f"SELECT {_MESSAGE_COLS} FROM agent_messages WHERE session_id = ? ORDER BY id ASC LIMIT ?"
)

_PROPOSAL_COLS = (
    "id, session_id, title, summary, status, items_json, snapshot_hash, "
    "pre_state_json, applied_result_json, actor, created_at, resolved_at"
)
_SELECT_PROPOSAL_BY_ID = f"SELECT {_PROPOSAL_COLS} FROM agent_proposals WHERE id = ?"
_LIST_PROPOSALS_SQL = (
    f"SELECT {_PROPOSAL_COLS}, rowid AS _rid FROM agent_proposals WHERE session_id = ?"
)

_PREF_COLS = (
    "id, content, category, created_by, updated_by, created_at, updated_at, active"
)
_SELECT_PREF_BY_ID = f"SELECT {_PREF_COLS} FROM agent_preferences WHERE id = ?"
_LIST_PREFS_ACTIVE_SQL = (
    f"SELECT {_PREF_COLS} FROM agent_preferences WHERE active = 1 ORDER BY updated_at DESC, id ASC"
)
_LIST_PREFS_ALL_SQL = (
    f"SELECT {_PREF_COLS} FROM agent_preferences ORDER BY active DESC, updated_at DESC, id ASC"
)

ROOT = Path(__file__).resolve().parents[2]
BJ_TZ = _CORE_BJ_TZ


class AppliedProposalConflictError(Exception):
    """Raised when truncating/rewriting history would cross an applied proposal."""

    def __init__(self, message: str, proposal_ids: List[str]):
        super().__init__(message)
        self.proposal_ids = proposal_ids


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

_MIGRATIONS = (
    ("agent_sessions", "pinned", "INTEGER NOT NULL DEFAULT 0"),
    ("agent_sessions", "summary_text", "TEXT NOT NULL DEFAULT ''"),
    ("agent_sessions", "summary_upto_msg_id", "INTEGER NOT NULL DEFAULT 0"),
    ("agent_messages", "cards_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("agent_messages", "followups_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("agent_messages", "model_meta_json", "TEXT NOT NULL DEFAULT '{}'"),
)


def _db_path() -> Path:
    return resolve_db_path("ASTRA_AGENT_DB", "astra_agent.db", root=ROOT)


def _now_text() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _json_loads(raw: Any, default: Any) -> Any:
    if not isinstance(raw, str) or not raw.strip():
        return default
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return default


def _ensure_migrations(conn: sqlite3.Connection) -> None:
    cols_cache: Dict[str, set[str]] = {}
    for table, col_name, col_def in _MIGRATIONS:
        if table not in cols_cache:
            rows = conn.execute("PRAGMA table_info(" + table + ")").fetchall()
            cols_cache[table] = {str(r[1]) for r in rows}
        if col_name not in cols_cache[table]:
            conn.execute("ALTER TABLE " + table + " ADD COLUMN " + col_name + " " + col_def)
            cols_cache[table].add(col_name)


class AgentStore:
    """线程安全的 Agent 会话、消息、审批提案与团队偏好仓储。"""

    def __init__(self, path: Optional[Path] = None):
        self._explicit_path = Path(path) if path is not None else None
        self._initialized_paths: set[str] = set()

    def resolved_path(self) -> Path:
        return self._explicit_path if self._explicit_path is not None else _db_path()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        db_file = self.resolved_path()
        key = str(db_file.resolve())
        with open_sqlite(db_file, timeout=10.0) as conn:
            if key not in self._initialized_paths or not db_file.exists():
                conn.executescript(SCHEMA)
                _ensure_migrations(conn)
                self._initialized_paths.add(key)
                try:
                    os.chmod(db_file, 0o600)
                except OSError as exc:
                    _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            with conn:
                yield conn

    def _row_to_session(self, row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "id": str(row["id"]),
            "title": str(row["title"]),
            "actor": str(row["actor"]),
            "model_id": str(row["model_id"]),
            "pinned": bool(row["pinned"]),
            "summary_text": str(row["summary_text"] or ""),
            "summary_upto_msg_id": int(row["summary_upto_msg_id"] or 0),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    def _row_to_message(self, row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "id": int(row["id"]),
            "session_id": str(row["session_id"]),
            "role": str(row["role"]),
            "content": str(row["content"]),
            "reasoning": str(row["reasoning"]),
            "tool_calls": _json_loads(row["tool_calls_json"], []),
            "proposal_ids": _json_loads(row["proposal_ids_json"], []),
            "usage": _json_loads(row["usage_json"], {}),
            "cards": _json_loads(row["cards_json"], []),
            "followups": _json_loads(row["followups_json"], []),
            "model_meta": _json_loads(row["model_meta_json"], {}),
            "created_at": str(row["created_at"]),
        }

    def _row_to_proposal(self, row: sqlite3.Row) -> Dict[str, Any]:
        applied_res = _json_loads(row["applied_result_json"], {})
        return {
            "id": str(row["id"]),
            "session_id": str(row["session_id"]),
            "title": str(row["title"]),
            "summary": str(row["summary"]),
            "status": str(row["status"]),
            "items": _json_loads(row["items_json"], []),
            "snapshot_hash": str(row["snapshot_hash"]),
            "pre_state": _json_loads(row["pre_state_json"], {}),
            "applied_result": applied_res,
            "rolled_back": bool(isinstance(applied_res, dict) and applied_res.get("rolled_back", False)),
            "actor": str(row["actor"]),
            "created_at": str(row["created_at"]),
            "resolved_at": str(row["resolved_at"]),
        }

    def _row_to_pref(self, row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "id": str(row["id"]),
            "content": str(row["content"]),
            "category": str(row["category"] or "general"),
            "created_by": str(row["created_by"] or "admin"),
            "updated_by": str(row["updated_by"] or "admin"),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "active": bool(row["active"]),
        }

    # --- Sessions ---

    def create_session(self, actor: str, title: str = "新会话", model_id: str = "auto") -> Dict[str, Any]:
        sid = f"sess_{uuid.uuid4().hex[:12]}"
        now = _now_text()
        clean_title = (title or "新会话").strip()[:80] or "新会话"
        clean_model = (model_id or "auto").strip() or "auto"
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO agent_sessions(id, title, actor, model_id, pinned, summary_text, summary_upto_msg_id, created_at, updated_at) "
                "VALUES (?,?,?,?,0,'',0,?,?)",
                (sid, clean_title, actor or "admin", clean_model, now, now),
            )
            row = conn.execute(_SELECT_SESSION_BY_ID, (sid,)).fetchone()
        return self._row_to_session(row)

    def list_sessions(self, limit: int = 50, search: str = "") -> List[Dict[str, Any]]:
        lim = max(1, min(int(limit), 200))
        q = (search or "").strip().lower()
        with self.connect() as conn:
            rows = conn.execute(_LIST_SESSIONS_SQL).fetchall()
            pending_rows = conn.execute(
                "SELECT session_id, COUNT(1) AS cnt FROM agent_proposals WHERE status = 'pending' GROUP BY session_id"
            ).fetchall()
            msg_count_rows = conn.execute(
                "SELECT session_id, COUNT(1) AS cnt FROM agent_messages GROUP BY session_id"
            ).fetchall()
        pending_map = {str(r["session_id"]): int(r["cnt"]) for r in pending_rows}
        msg_count_map = {str(r["session_id"]): int(r["cnt"]) for r in msg_count_rows}

        sessions = []
        for r in rows:
            s = self._row_to_session(r)
            if q and q not in s["title"].lower() and q not in s["actor"].lower():
                continue
            s["pending_proposals_count"] = pending_map.get(s["id"], 0)
            s["message_count"] = msg_count_map.get(s["id"], 0)
            s["_sort_ts"] = dt.timestamp() if (dt := parse_instant(r["updated_at"])) is not None else 0.0
            s["_rid"] = int(r["_rid"])
            sessions.append(s)

        sessions.sort(key=lambda x: (1 if x["pinned"] else 0, x["_sort_ts"], x["_rid"]), reverse=True)
        out = []
        for s in sessions[:lim]:
            s.pop("_sort_ts", None)
            s.pop("_rid", None)
            out.append(s)
        return out

    def get_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute(_SELECT_SESSION_BY_ID, (session_id,)).fetchone()
        return self._row_to_session(row) if row else None

    def rename_session(
        self,
        session_id: str,
        title: Optional[str] = None,
        model_id: Optional[str] = None,
        pinned: Optional[bool] = None,
    ) -> Optional[Dict[str, Any]]:
        now = _now_text()
        with self.connect() as conn:
            existing = conn.execute(_SELECT_SESSION_BY_ID, (session_id,)).fetchone()
            if not existing:
                return None
            new_title = title.strip()[:80] if isinstance(title, str) and title.strip() else str(existing["title"])
            new_model = model_id.strip() if isinstance(model_id, str) and model_id.strip() else str(existing["model_id"])
            new_pinned = int(bool(pinned)) if pinned is not None else int(existing["pinned"] or 0)
            conn.execute(
                "UPDATE agent_sessions SET title = ?, model_id = ?, pinned = ?, updated_at = ? WHERE id = ?",
                (new_title, new_model, new_pinned, now, session_id),
            )
            row = conn.execute(_SELECT_SESSION_BY_ID, (session_id,)).fetchone()
        return self._row_to_session(row) if row else None

    def update_session_summary(self, session_id: str, summary_text: str, upto_msg_id: int) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE agent_sessions SET summary_text = ?, summary_upto_msg_id = ? WHERE id = ?",
                ((summary_text or "")[:6000], int(upto_msg_id), session_id),
            )

    def touch_session(self, session_id: str) -> None:
        now = _now_text()
        with self.connect() as conn:
            conn.execute("UPDATE agent_sessions SET updated_at = ? WHERE id = ?", (now, session_id))

    def delete_session(self, session_id: str) -> bool:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM agent_sessions WHERE id = ?", (session_id,))
        return cur.rowcount > 0

    def fork_session(
        self,
        session_id: str,
        actor: str,
        upto_message_id: Optional[int] = None,
        title: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            src = conn.execute(_SELECT_SESSION_BY_ID, (session_id,)).fetchone()
            if not src:
                return None
            new_sid = f"sess_{uuid.uuid4().hex[:12]}"
            now = _now_text()
            base_title = (title or f"{src['title']} (Fork)").strip()[:80]
            conn.execute(
                "INSERT INTO agent_sessions(id, title, actor, model_id, pinned, summary_text, summary_upto_msg_id, created_at, updated_at) "
                "VALUES (?,?,?,?,0,'',0,?,?)",
                (new_sid, base_title, actor or str(src["actor"]), str(src["model_id"]), now, now),
            )
            msg_rows = conn.execute(_LIST_MESSAGES_SQL, (session_id, 500)).fetchall()
            for r in msg_rows:
                if upto_message_id is not None and int(r["id"]) >= int(upto_message_id):
                    break
                conn.execute(
                    "INSERT INTO agent_messages(session_id, role, content, reasoning, tool_calls_json, "
                    "proposal_ids_json, usage_json, cards_json, followups_json, model_meta_json, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        new_sid, r["role"], r["content"], r["reasoning"], r["tool_calls_json"],
                        "[]", r["usage_json"], r["cards_json"], r["followups_json"],
                        r["model_meta_json"], r["created_at"],
                    ),
                )
            new_row = conn.execute(_SELECT_SESSION_BY_ID, (new_sid,)).fetchone()
        return self._row_to_session(new_row) if new_row else None

    # --- Messages ---

    def append_message(
        self,
        session_id: str,
        role: str,
        content: str = "",
        reasoning: str = "",
        tool_calls: Optional[List[Dict[str, Any]]] = None,
        proposal_ids: Optional[List[str]] = None,
        usage: Optional[Dict[str, Any]] = None,
        cards: Optional[List[Dict[str, Any]]] = None,
        followups: Optional[List[str]] = None,
        model_meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        now = _now_text()
        tc_json = json.dumps(tool_calls or [], ensure_ascii=False)
        prop_json = json.dumps(proposal_ids or [], ensure_ascii=False)
        usage_json = json.dumps(usage or {}, ensure_ascii=False)
        cards_json = json.dumps(cards or [], ensure_ascii=False)
        followups_json = json.dumps(followups or [], ensure_ascii=False)
        meta_json = json.dumps(model_meta or {}, ensure_ascii=False)
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO agent_messages(session_id, role, content, reasoning, tool_calls_json, "
                "proposal_ids_json, usage_json, cards_json, followups_json, model_meta_json, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (session_id, role, content or "", reasoning or "", tc_json, prop_json, usage_json,
                 cards_json, followups_json, meta_json, now),
            )
            msg_id = int(cur.lastrowid)
            conn.execute("UPDATE agent_sessions SET updated_at = ? WHERE id = ?", (now, session_id))
            row = conn.execute(_SELECT_MESSAGE_BY_ID, (msg_id,)).fetchone()
        return self._row_to_message(row)

    def list_messages(self, session_id: str, limit: int = 200) -> List[Dict[str, Any]]:
        lim = max(1, min(int(limit), 500))
        with self.connect() as conn:
            rows = conn.execute(_LIST_MESSAGES_SQL, (session_id, lim)).fetchall()
        return [self._row_to_message(r) for r in rows]

    def truncate_messages_from(self, session_id: str, from_message_id: int) -> Dict[str, Any]:
        """Truncate messages with id >= from_message_id unless protected by applied proposals."""
        with self.connect() as conn:
            sess = conn.execute(_SELECT_SESSION_BY_ID, (session_id,)).fetchone()
            if not sess:
                raise KeyError(f"Session not found: {session_id}")
            to_delete = conn.execute(
                "SELECT id, proposal_ids_json FROM agent_messages WHERE session_id = ? AND id >= ?",
                (session_id, int(from_message_id)),
            ).fetchall()
            if not to_delete:
                return {"deleted_messages": 0, "deleted_proposals": 0}

            candidate_pids: set[str] = set()
            for r in to_delete:
                for pid in _json_loads(r["proposal_ids_json"], []):
                    if pid:
                        candidate_pids.add(str(pid))

            protected: List[str] = []
            removable_pending: List[str] = []
            for pid in sorted(candidate_pids):
                prow = conn.execute(
                    "SELECT id, status FROM agent_proposals WHERE id = ? AND session_id = ?",
                    (pid, session_id),
                ).fetchone()
                if not prow:
                    continue
                if str(prow["status"]) in ("applied", "partially_applied"):
                    protected.append(str(prow["id"]))
                elif str(prow["status"]) == "pending":
                    removable_pending.append(str(prow["id"]))

            if protected:
                raise AppliedProposalConflictError(
                    "Subsequent turns include applied proposals; fork a new session to preserve the audit trail.",
                    protected,
                )

            cur = conn.execute(
                "DELETE FROM agent_messages WHERE session_id = ? AND id >= ?",
                (session_id, int(from_message_id)),
            )
            deleted_props = 0
            for pid in removable_pending:
                pcur = conn.execute(
                    "DELETE FROM agent_proposals WHERE id = ? AND session_id = ? AND status = 'pending'",
                    (pid, session_id),
                )
                deleted_props += int(pcur.rowcount)

            if int(sess["summary_upto_msg_id"] or 0) >= int(from_message_id):
                conn.execute(
                    "UPDATE agent_sessions SET summary_text = '', summary_upto_msg_id = 0, updated_at = ? WHERE id = ?",
                    (_now_text(), session_id),
                )
            else:
                conn.execute("UPDATE agent_sessions SET updated_at = ? WHERE id = ?", (_now_text(), session_id))
            return {"deleted_messages": int(cur.rowcount), "deleted_proposals": deleted_props}

    # --- Proposals ---

    def create_proposal(
        self,
        session_id: str,
        title: str,
        items: List[Dict[str, Any]],
        summary: str = "",
        actor: str = "",
    ) -> Dict[str, Any]:
        pid = f"prop_{uuid.uuid4().hex[:12]}"
        now = _now_text()
        items_json = json.dumps(items or [], ensure_ascii=False)
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO agent_proposals(id, session_id, title, summary, status, items_json, actor, created_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (pid, session_id, (title or "策略变更提案")[:120], summary or "", "pending", items_json, actor or "", now),
            )
            conn.execute("UPDATE agent_sessions SET updated_at = ? WHERE id = ?", (now, session_id))
            row = conn.execute(_SELECT_PROPOSAL_BY_ID, (pid,)).fetchone()
        return self._row_to_proposal(row)

    def get_proposal(self, proposal_id: str) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute(_SELECT_PROPOSAL_BY_ID, (proposal_id,)).fetchone()
        return self._row_to_proposal(row) if row else None

    def list_proposals(self, session_id: str) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(_LIST_PROPOSALS_SQL, (session_id,)).fetchall()
        rows_sorted = sorted(
            rows,
            key=lambda r: (
                dt.timestamp() if (dt := parse_instant(r["created_at"])) is not None else 0.0,
                int(r["_rid"]),
            ),
        )
        return [self._row_to_proposal(r) for r in rows_sorted]

    def total_pending_proposals(self) -> int:
        with self.connect() as conn:
            row = conn.execute("SELECT COUNT(1) AS cnt FROM agent_proposals WHERE status = 'pending'").fetchone()
        return int(row["cnt"]) if row else 0

    def update_proposal(
        self,
        proposal_id: str,
        status: str,
        *,
        snapshot_hash: str = "",
        pre_state: Optional[Dict[str, Any]] = None,
        applied_result: Optional[Dict[str, Any]] = None,
        items: Optional[List[Dict[str, Any]]] = None,
        actor: str = "",
    ) -> Optional[Dict[str, Any]]:
        now = _now_text()
        with self.connect() as conn:
            existing = conn.execute(_SELECT_PROPOSAL_BY_ID, (proposal_id,)).fetchone()
            if not existing:
                return None
            pre_json = json.dumps(
                pre_state if pre_state is not None else _json_loads(existing["pre_state_json"], {}),
                ensure_ascii=False,
            )
            res_json = json.dumps(
                applied_result if applied_result is not None else _json_loads(existing["applied_result_json"], {}),
                ensure_ascii=False,
            )
            items_json = (
                json.dumps(items, ensure_ascii=False)
                if items is not None
                else str(existing["items_json"] or "[]")
            )
            snap = snapshot_hash or str(existing["snapshot_hash"] or "")
            act = actor or str(existing["actor"] or "")
            conn.execute(
                "UPDATE agent_proposals "
                "SET status = ?, snapshot_hash = ?, pre_state_json = ?, applied_result_json = ?, "
                "items_json = ?, actor = ?, resolved_at = ? WHERE id = ?",
                (status, snap, pre_json, res_json, items_json, act, now, proposal_id),
            )
            row = conn.execute(_SELECT_PROPOSAL_BY_ID, (proposal_id,)).fetchone()
        return self._row_to_proposal(row) if row else None

    # --- Team Operational Preferences (Long-Term Memory) ---

    def list_preferences(self, *, active_only: bool = True) -> List[Dict[str, Any]]:
        sql = _LIST_PREFS_ACTIVE_SQL if active_only else _LIST_PREFS_ALL_SQL
        with self.connect() as conn:
            rows = conn.execute(sql).fetchall()
        return [self._row_to_pref(r) for r in rows]

    def add_preference(self, content: str, actor: str, category: str = "general") -> Dict[str, Any]:
        clean = (content or "").strip()[:500]
        if not clean:
            raise ValueError("Preference content cannot be empty")
        cat = (category or "general").strip().lower()[:32] or "general"
        pid = f"pref_{uuid.uuid4().hex[:10]}"
        now = _now_text()
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO agent_preferences(id, content, category, created_by, updated_by, created_at, updated_at, active) "
                "VALUES (?,?,?,?,?,?,?,1)",
                (pid, clean, cat, actor or "admin", actor or "admin", now, now),
            )
            row = conn.execute(_SELECT_PREF_BY_ID, (pid,)).fetchone()
        return self._row_to_pref(row)

    def update_preference(
        self,
        pref_id: str,
        actor: str,
        *,
        content: Optional[str] = None,
        category: Optional[str] = None,
        active: Optional[bool] = None,
    ) -> Optional[Dict[str, Any]]:
        now = _now_text()
        with self.connect() as conn:
            existing = conn.execute(_SELECT_PREF_BY_ID, (pref_id,)).fetchone()
            if not existing:
                return None
            new_content = content.strip()[:500] if (isinstance(content, str) and content.strip()) else str(existing["content"])
            new_cat = category.strip().lower()[:32] if (isinstance(category, str) and category.strip()) else str(existing["category"])
            new_active = int(bool(active)) if active is not None else int(existing["active"])
            conn.execute(
                "UPDATE agent_preferences SET content = ?, category = ?, active = ?, updated_by = ?, updated_at = ? WHERE id = ?",
                (new_content, new_cat, new_active, actor or "admin", now, pref_id),
            )
            row = conn.execute(_SELECT_PREF_BY_ID, (pref_id,)).fetchone()
        return self._row_to_pref(row) if row else None

    def delete_preference(self, pref_id: str) -> bool:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM agent_preferences WHERE id = ?", (pref_id,))
        return cur.rowcount > 0

    # --- Export ---

    def export_session_markdown(self, session_id: str) -> Optional[str]:
        session = self.get_session(session_id)
        if not session:
            return None
        messages = self.list_messages(session_id, limit=500)
        proposals = {p["id"]: p for p in self.list_proposals(session_id)}
        lines = [
            f"# {session['title']}",
            "",
            f"- Session ID: `{session['id']}`",
            f"- Model: `{session['model_id']}`",
            f"- Created: {session['created_at']}",
            f"- Updated: {session['updated_at']}",
            "",
            "---",
            "",
        ]
        for msg in messages:
            role_hdr = "User" if msg["role"] == "user" else "Astra Agent"
            ts = msg.get("created_at") or ""
            lines.append(f"## {role_hdr}" + (f" · `{ts}`" if ts else ""))
            lines.append("")
            if msg.get("reasoning"):
                lines.append("<details><summary>Reasoning</summary>")
                lines.append("")
                lines.append(msg["reasoning"])
                lines.append("")
                lines.append("</details>")
                lines.append("")
            tcs = msg.get("tool_calls") or []
            if tcs:
                lines.append("**Tool Calls:**")
                for tc in tcs:
                    lines.append(f"- `{tc.get('name', 'tool')}` ({tc.get('status', 'ok')}): {tc.get('summary', '')}")
                lines.append("")
            if msg.get("content"):
                lines.append(msg["content"])
                lines.append("")
            for pid in msg.get("proposal_ids") or []:
                prop = proposals.get(str(pid))
                if prop:
                    lines.append(f"> **Proposal `{prop['id']}` [{prop['status']}]**: {prop['title']}")
                    lines.append("")
        return "\n".join(lines).strip() + "\n"
