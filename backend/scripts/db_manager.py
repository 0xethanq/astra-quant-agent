import sqlite3
import os
import re
import json
import datetime
import sys

WORKSPACE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if WORKSPACE_DIR not in sys.path:
    sys.path.insert(0, WORKSPACE_DIR)

from astra_backend.config import env_str

DATA_DIR = os.path.join(WORKSPACE_DIR, "data")
#: 库路径。可选环境覆盖 `ASTRA_QUANT_DB`：生产**从不设置**它 ⇒ 行为逐位不变；
#: 测试会话把它指向临时目录即可覆盖**两种拼写**（`scripts.db_manager` 与
#: 顶层 `db_manager` 是两个模块实例——`ai_factor_trader` 走的是 `from db_manager import`，
#: 只 patch 其中一个会漏另一个，实测漏了 2 次生产连接）。
DB_PATH = env_str("ASTRA_QUANT_DB") or os.path.join(DATA_DIR, "astra_quant.db")
LEDGER_JSON_FILE = os.path.join(DATA_DIR, "trading_ledger.json")

# ---- 台账环境身份轴常量 ------------------------------------------------------
#: 历史无法证明环境来源的行标记为 unknown_legacy，不按当前运行环境盲目回填，
#: 以保留原记录与迁移可追溯性。环境轴有效值为 live / demo（与运行环境同源），
#: 无法确认来源的记录统一归入 unknown_legacy。
UNKNOWN_LEGACY = "unknown_legacy"

#: 迁移可观测日志文件名。路径跟随 DB_PATH 所在目录：生产即
#: data/ledger_migration_log.json；测试 patch DB_PATH 钉临时库时日志自动落临时
#: 目录——绝不误写生产 data/（封闭三律）。
MIGRATION_LOG_NAME = "ledger_migration_log.json"


def migration_log_path():
    """迁移日志落点（DB 同目录，随 DB_PATH patch 联动）。"""
    return os.path.join(os.path.dirname(os.path.abspath(DB_PATH)) or ".", MIGRATION_LOG_NAME)


def get_db():
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)) or ".", exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000;")
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


# trades v2 身份模型：新增 environment / account_id / source_bill_id 三列。
# 旧表将 bill_id 设为列级 UNIQUE，而 SQLite 不支持通过 ALTER TABLE 删除列约束；
# 若不重建表，同一 bill_id 无法在不同环境或场所间共存。
# 因此迁移采用 trades_new 拷贝校验后原位改名的方式：
# 1) 全程在单一事务内执行，拷贝后比对前后行数，不一致即整体回滚，确保零丢失；
# 2) 重建后再次执行检测为幂等 noop，并将真实迁移摘要写入迁移日志；
# 3) 保留 bill_id 列以兼容旧读取路径，唯一性改由复合索引
#    (venue, environment, source_bill_id, action) 约束。
_TRADES_DDL_V2 = """CREATE TABLE {table} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bill_id TEXT NOT NULL,
    time TEXT NOT NULL,
    inst TEXT NOT NULL,
    action TEXT NOT NULL,
    direction TEXT NOT NULL,
    size REAL,
    price REAL,
    fee REAL,
    gross_pnl REAL,
    pnl REAL,
    comment TEXT,
    venue TEXT NOT NULL DEFAULT 'okx',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    environment TEXT NOT NULL DEFAULT 'unknown_legacy',
    account_id TEXT NOT NULL DEFAULT '',
    source_bill_id TEXT
);"""

#: 拷贝/写入的完整列序（v2 单一事实）
_COLS_V2 = ["id", "bill_id", "time", "inst", "action", "direction", "size",
            "price", "fee", "gross_pnl", "pnl", "comment", "venue",
            "created_at", "environment", "account_id", "source_bill_id"]

#: 旧表 bill_id 列级 UNIQUE 的形态（sqlite_master.sql 检测用）
_LEGACY_BILL_UNIQUE_RE = re.compile(r"\bbill_id\b[^,()]*\bUNIQUE\b", re.I)


def _ensure_indexes(cur):
    """幂等索引：旧三索引 + 新 (venue, environment) + 身份唯一索引。"""
    cur.execute("CREATE INDEX IF NOT EXISTS idx_trades_time ON trades(time);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_trades_inst ON trades(inst);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_trades_venue ON trades(venue);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_trades_venue_env ON trades(venue, environment);")
    # 身份唯一：同 venue+environment+source_bill_id+action 至多一行（upsert 冲突目标）；
    # 跨环境/跨所同 ID 是不同身份，互不覆盖。
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_trades_identity "
                "ON trades(venue, environment, source_bill_id, action);")


def _copy_expr(col, have):
    """v1*/v1.5/v2 混合旧列形态 → v2 拷贝 SELECT 表达式（缺列给诚实默认）。"""
    if col in ("bill_id", "time", "inst", "action", "direction", "id"):
        return col if col in have else "NULL"
    if col in ("size", "price", "fee", "gross_pnl", "pnl", "comment", "created_at"):
        return col if col in have else "NULL"
    if col == "venue":
        return "COALESCE(NULLIF(venue, ''), 'okx')" if col in have else "'okx'"
    if col == "environment":
        if col in have:
            return f"COALESCE(NULLIF(environment, ''), '{UNKNOWN_LEGACY}')"
        return f"'{UNKNOWN_LEGACY}'"  # 历史行无环境证据 → 诚实 unknown_legacy，不冒充
    if col == "account_id":
        return "COALESCE(account_id, '')" if col in have else "''"
    if col == "source_bill_id":
        # 从 bill_id 回填：旧行 bill_id 即其「原生 ID」语义（或合成回退串）
        return "COALESCE(source_bill_id, bill_id)" if col in have else "bill_id"
    return col if col in have else "NULL"


def _rebuild_to_v2(conn, cur, cols):
    """trades_new 拷贝→零丢失校验→改名。任一环节异常整体回滚，原表原样。"""
    before = cur.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
    exprs = ", ".join(_copy_expr(c, cols) for c in _COLS_V2)
    collist = ", ".join(_COLS_V2)
    after = defaulted = 0
    try:
        cur.execute("BEGIN IMMEDIATE")  # DDL+DML 同事务：crash 不留半迁移态
        cur.execute(_TRADES_DDL_V2.format(table="trades_new"))
        insert_sql = f"INSERT INTO trades_new ({collist}) SELECT {exprs} FROM trades"
        cur.execute(insert_sql)
        after = cur.execute("SELECT COUNT(*) FROM trades_new").fetchone()[0]
        if after != before:
            raise RuntimeError(f"trades 迁移行数不一致 before={before} after={after}"
                               "——零丢失红线，回滚放弃改名")
        defaulted = cur.execute(
            "SELECT COUNT(*) FROM trades_new WHERE environment = ?",
            (UNKNOWN_LEGACY,)).fetchone()[0]
        cur.execute("DROP TABLE trades")
        cur.execute("ALTER TABLE trades_new RENAME TO trades")
        _ensure_indexes(cur)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"mode": "rebuild", "migrated": after, "defaulted": defaulted,
            "before": before, "after": after}


def _write_migration_log(stats):
    """仅真实迁移事件（rebuild/alter）落日志；noop/fresh 不写——重跑幂等零 diff。"""
    entry = dict(stats)
    # 显式使用 Asia/Shanghai（UTC+8）时区输出时间戳，
    # 保持与全仓其他台账和观测日志的时间口径一致。
    entry["ts"] = datetime.datetime.now(
        datetime.timezone(datetime.timedelta(hours=8))).isoformat(timespec="seconds")
    entry["db"] = DB_PATH
    try:
        path = migration_log_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(entry, f, ensure_ascii=False, indent=2)
    except Exception as e:
        from astra_backend.logging_setup import get_stdout_logger

        # 观测日志不进关键路径：写失败不炸台账
        get_stdout_logger(__name__).warning("[db_manager] migration log write failed: %s", e)


def init_database():
    """幂等建库/升账。返回本次观测统计 {mode, migrated, defaulted, before, after}。

    mode: fresh（新库直建 v2）| rebuild（旧表拷贝重建，含补列）| noop（已 v2）。
    """
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = get_db()
    try:
        cur = conn.cursor()
        trow = cur.execute("SELECT name, sql FROM sqlite_master WHERE type='table' "
                           "AND name='trades'").fetchone()
        stats = {"mode": "noop", "migrated": 0, "defaulted": 0, "before": 0, "after": 0}
        if trow is None:
            cur.execute(_TRADES_DDL_V2.format(table="trades"))
            _ensure_indexes(cur)
            conn.commit()
            stats["mode"] = "fresh"
        else:
            cols = [r[1] for r in cur.execute("PRAGMA table_info(trades)").fetchall()]
            table_sql = trow["sql"] or ""
            legacy_unique = bool(_LEGACY_BILL_UNIQUE_RE.search(table_sql))
            missing = [c for c in ("venue", "environment", "account_id", "source_bill_id")
                       if c not in cols]
            if legacy_unique or missing:
                stats = _rebuild_to_v2(conn, cur, cols)
            else:
                # 已 v2：索引兜底（若历史版本缺 uq_trades_identity 则此幂等补齐）
                _ensure_indexes(cur)
                conn.commit()
    finally:
        conn.close()
    if stats.get("mode") == "rebuild":
        _write_migration_log(stats)
    return stats


def _normalize_row(t: dict):
    """dict → trades v2 全列值。environment 缺省诚实 unknown_legacy，绝不冒充。"""
    t_time = str(t.get("time", ""))
    inst = str(t.get("inst", t.get("name", "")))
    act = str(t.get("action", t.get("action_type", "")))
    px = float(t.get("price", 0.0) or 0.0)
    bill_id = t.get("bill_id") or t.get("id") or f"{t_time}_{inst}_{act}_{px}"
    environment = str(t.get("environment") or "").strip() or UNKNOWN_LEGACY
    account_id = str(t.get("account_id") or "").strip()
    return (
        str(bill_id),
        t_time,
        inst,
        act,
        str(t.get("direction", t.get("side", ""))),
        float(t.get("size") or t.get("sz") or 0.0),
        px,
        float(t.get("fee", 0.0) or 0.0),
        float(t.get("gross_pnl", 0.0) or t.get("pnl", 0.0) or 0.0),
        float(t.get("pnl", 0.0) or 0.0),
        str(t.get("comment") or t.get("remark") or t.get("exit_reason") or ""),
        str(t.get("venue") or "okx"),
        environment,
        account_id,
        str(t.get("source_bill_id") or bill_id),  # 原生 ID 身份轴
    )


# 身份元组 (venue, environment, source_bill_id, action) 冲突 → REPLACE 原位更新
# （upsert 语义：同账户同流水重复上报收敛为一行，不产生重复计费行；id 会重排，
# 消费方按身份/时间读取，不依赖 id 稳定性）。
_UPSERT_SQL = """
    INSERT OR REPLACE INTO trades
    (bill_id, time, inst, action, direction, size, price, fee, gross_pnl, pnl,
     comment, venue, environment, account_id, source_bill_id)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """


_AUTH_BILL_PREFIXES = ("pos_hist_", "okx_", "gate_", "binance_")


def _norm_base_inst(inst: str) -> str:
    s = str(inst or "").strip().upper()
    for suf in ("-USDT-SWAP", "_USDT", "-USD-SWAP", "_USD"):
        if s.endswith(suf):
            return s[:-len(suf)]
    if "-" in s:
        return s.split("-", 1)[0]
    if "_" in s:
        return s.split("_", 1)[0]
    if s.endswith("USDT") and len(s) > 4:
        return s[:-4]
    return s


def _parse_ts_sec(text: str):
    raw = str(text or "").strip()
    if not raw:
        return None
    from astra_backend.time_utils import parse_instant
    dt = parse_instant(raw)
    return dt.timestamp() if dt is not None else None


def _is_same_close_event(inst_a, time_a, px_a, pnl_a, inst_b, time_b, px_b, pnl_b) -> bool:
    if _norm_base_inst(inst_a) != _norm_base_inst(inst_b):
        return False
    ts_a = _parse_ts_sec(time_a)
    ts_b = _parse_ts_sec(time_b)
    if ts_a is None or ts_b is None or abs(ts_a - ts_b) > 180.0:
        return False
    pa, pb = float(px_a or 0.0), float(px_b or 0.0)
    if pa > 0 and pb > 0 and abs(pa - pb) <= 0.01 * max(pa, pb):
        return True
    pna, pnb = float(pnl_a or 0.0), float(pnl_b or 0.0)
    if abs(pna - pnb) <= max(0.5, 0.05 * max(abs(pna), abs(pnb))):
        return True
    return False


def _dedup_against_authoritative(cursor, norm: dict) -> bool:
    """Deduplicate provisional synthetic close rows against authoritative exchange closed rows.

    Returns True if `norm` itself is a synthetic close that is superseded by an
    already stored authoritative close (so caller should skip inserting `norm`).
    """
    src_id = str(norm.get("source_bill_id") or "")
    act = str(norm.get("action") or "").strip().lower()
    is_auth = act == "closed" and src_id.startswith(_AUTH_BILL_PREFIXES)
    venue = str(norm.get("venue") or "okx")
    env = str(norm.get("environment") or UNKNOWN_LEGACY)
    if is_auth:
        candidates = cursor.execute(
            """SELECT id, inst, time, price, pnl, source_bill_id FROM trades
               WHERE venue = ? AND environment = ? AND action IN ('平仓', 'closed')
                 AND COALESCE(source_bill_id, '') != ?""",
            (venue, env, src_id),
        ).fetchall()
        for row in candidates:
            csid = str(row["source_bill_id"] or "")
            if csid.startswith(_AUTH_BILL_PREFIXES):
                continue
            if _is_same_close_event(norm["inst"], norm["time"], norm["price"], norm["pnl"],
                                    row["inst"], row["time"], row["price"], row["pnl"]):
                cursor.execute("DELETE FROM trades WHERE id = ?", (row["id"],))
        return False
    if act in ("平仓", "closed") and not src_id.startswith(_AUTH_BILL_PREFIXES):
        candidates = cursor.execute(
            """SELECT inst, time, price, pnl, source_bill_id FROM trades
               WHERE venue = ? AND environment = ? AND action = 'closed'""",
            (venue, env),
        ).fetchall()
        for row in candidates:
            csid = str(row["source_bill_id"] or "")
            if not csid.startswith(_AUTH_BILL_PREFIXES):
                continue
            if _is_same_close_event(norm["inst"], norm["time"], norm["price"], norm["pnl"],
                                    row["inst"], row["time"], row["price"], row["pnl"]):
                return True
    return False


def sync_json_to_sqlite(default_environment=UNKNOWN_LEGACY):
    """JSON 台账 → SQLite。条目无环境证据保持 unknown_legacy，不冒充当前环境；
    可显式传 default_environment 供已知来源批量注入（默认诚实值）。"""
    init_database()
    if not os.path.exists(LEDGER_JSON_FILE):
        return 0

    try:
        with open(LEDGER_JSON_FILE, "r", encoding="utf-8") as f:
            trades = json.load(f)
    except Exception:
        trades = []

    conn = get_db()
    try:
        cursor = conn.cursor()

        # 清理永久残留的僵尸 holding 行（trades 表仅保存已平仓成交，避免平仓后持仓行永久虚增 db_total）
        cursor.execute("DELETE FROM trades WHERE lower(action) = 'holding' OR source_bill_id LIKE 'holding_%'")

        # 若当前台账已通过迁移清理旧 pos_hist_* 坏行，对账清理 SQLite 中同一场所下已不存在于 JSON 的旧 pos_hist_* 行
        valid_pos_hist_ids = {
            str(t.get("source_bill_id") or t.get("id") or t.get("bill_id") or "")
            for t in trades
            if isinstance(t, dict) and str(t.get("status") or "").lower() != "holding"
            and str(t.get("id") or t.get("source_bill_id") or "").startswith("pos_hist_")
        }
        synced_venues = {
            str(t.get("venue") or "").strip().lower()
            for t in trades
            if isinstance(t, dict) and str(t.get("id") or "").startswith("pos_hist_")
        }
        if valid_pos_hist_ids and synced_venues:
            for _v in synced_venues:
                existing_ph = cursor.execute(
                    "SELECT id, source_bill_id FROM trades WHERE lower(venue) = ? AND source_bill_id LIKE 'pos_hist_%'",
                    (_v,),
                ).fetchall()
                stale_row_ids = [
                    r[0] for r in existing_ph
                    if str(r[1] or "") not in valid_pos_hist_ids
                ]
                for sid in stale_row_ids:
                    cursor.execute("DELETE FROM trades WHERE id = ?", (sid,))

        inserted = 0
        for t in trades:
            if not isinstance(t, dict):
                continue
            if str(t.get("status") or t.get("action") or "").strip().lower() == "holding":
                continue
            # 逐字段保持旧 sync 的别名优先级（close_time/side/exit_reason...），
            # 统一在 v2 身份列上扩展 environment/account_id/source_bill_id。
            norm = {
                "time": str(t.get("close_time") or t.get("time") or t.get("open_time") or ""),
                "inst": str(t.get("inst") or t.get("name") or ""),
                "action": str(t.get("status") or t.get("action") or t.get("action_type") or "closed"),
                "price": t.get("close_px") or t.get("price") or t.get("open_px") or 0.0,
                "bill_id": t.get("id") or t.get("bill_id") or None,
                "direction": str(t.get("side") or t.get("direction") or ""),
                "size": t.get("sz") or t.get("size") or 0.0,
                "fee": t.get("fee", 0.0) or 0.0,
                "gross_pnl": t.get("gross_pnl", 0.0) or t.get("pnl", 0.0) or 0.0,
                "pnl": t.get("pnl", 0.0) or 0.0,
                "comment": str(t.get("exit_reason") or t.get("remark") or t.get("comment") or ""),
                "venue": str(t.get("venue") or "okx"),
                "environment": str(t.get("environment") or "").strip() or default_environment,
                "account_id": t.get("account_id") or "",
                "source_bill_id": t.get("source_bill_id") or t.get("id") or t.get("bill_id"),
            }
            if _dedup_against_authoritative(cursor, norm):
                continue
            cursor.execute(_UPSERT_SQL, _normalize_row(norm))
            if cursor.rowcount > 0:
                inserted += 1

        conn.commit()
        return inserted
    finally:
        conn.close()


def record_trade_sqlite(trade_data: dict):
    init_database()
    conn = get_db()
    try:
        cursor = conn.cursor()
        row_tuple = _normalize_row(trade_data)
        norm = {
            "source_bill_id": row_tuple[14],
            "time": row_tuple[1],
            "inst": row_tuple[2],
            "action": row_tuple[3],
            "price": row_tuple[6],
            "pnl": row_tuple[9],
            "venue": row_tuple[11],
            "environment": row_tuple[12],
        }
        if not _dedup_against_authoritative(cursor, norm):
            cursor.execute(_UPSERT_SQL, row_tuple)
        conn.commit()
    finally:
        conn.close()


if __name__ == "__main__":
    from astra_backend.logging_setup import get_stdout_logger

    st = init_database()
    ins = sync_json_to_sqlite()
    get_stdout_logger(__name__).info(
        "SQLite DB ready (%s, migrated=%s, defaulted=%s); synced %s trades.",
        st["mode"],
        st["migrated"],
        st["defaulted"],
        ins,
    )
