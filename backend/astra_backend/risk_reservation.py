"""组合风险预算原子预留层（SQLite BEGIN IMMEDIATE + threading.Lock 串行写；pending/partial/unknown 均占预算，rejected/closed 释放）。"""
from __future__ import annotations

from contextlib import contextmanager
import os
import sqlite3
import threading
from typing import Iterable, Iterator, Optional

from astra_backend.config import resolve_db_path
from astra_backend.sqlite_kit import connect_sqlite, write_transaction

_RESERVATION_COLS = (
    "id, account_key, venue, environment, intent_id, amount_usdt, "
    "state, released, created_at, updated_at"
)

#: 状态词表（验收标准 1）
STATE_PENDING = "pending"
STATE_PARTIAL = "partial"
STATE_UNKNOWN = "unknown"
STATE_CONFIRMED = "confirmed"
STATE_REJECTED = "rejected"
STATE_CLOSED = "closed"

#: 占用中的状态：unknown / confirmed 均不释放（确认成交后到平仓前仍占预算）
OCCUPYING_STATES = frozenset({STATE_PENDING, STATE_PARTIAL, STATE_UNKNOWN,
                              STATE_CONFIRMED})
#: 确认终态：到达才释放
TERMINAL_STATES = frozenset({STATE_REJECTED, STATE_CLOSED})
#: 合法状态全集
VALID_STATES = OCCUPYING_STATES | TERMINAL_STATES

#: 孤儿预留标记（recovery 时无对应开放意图；仍占用，不自动释放）
STATE_PENDING_CLEANUP = "pending_cleanup"


class ReservationError(Exception):
    """预留层基础异常。"""


class ReservationExceeded(ReservationError):
    """组合 total_usdt 上限越界：拒绝新预留，绝不部分占用。"""


def _normalize_account_key(account_key) -> tuple:
    """AccountKey / (venue, environment, fingerprint) / "v:e:f" 串 →
    (key_str, venue, environment)。key_str 为稳定唯一键。"""
    if hasattr(account_key, "venue") and hasattr(account_key, "environment"):
        venue = str(account_key.venue)
        environment = str(account_key.environment)
        fingerprint = str(getattr(account_key, "fingerprint", "") or "")
        return f"{venue}:{environment}:{fingerprint}", venue, environment
    if isinstance(account_key, (tuple, list)) and len(account_key) == 3:
        venue, environment, fingerprint = (str(x) for x in account_key)
        return f"{venue}:{environment}:{fingerprint}", venue, environment
    s = str(account_key)
    parts = s.split(":")
    if len(parts) == 3:
        return s, parts[0], parts[1]
    # 退化字符串：无法拆出 venue/environment，诚实记空，不冒充
    return s, "", ""


class RiskReservationManager:
    """单进程内共享的组合风险预留台账（SQLite 持久化 + 线程锁）。"""

    _DDL = """CREATE TABLE IF NOT EXISTS risk_reservations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        account_key TEXT NOT NULL,
        venue TEXT NOT NULL DEFAULT '',
        environment TEXT NOT NULL DEFAULT '',
        intent_id TEXT NOT NULL,
        amount_usdt REAL NOT NULL,
        state TEXT NOT NULL,
        released INTEGER NOT NULL DEFAULT 0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(account_key, intent_id)
    );"""

    def __init__(self, db_path: str, total_limit_usdt: Optional[float] = None):
        self.db_path = str(db_path)
        self.total_limit_usdt = total_limit_usdt
        self._lock = threading.Lock()
        parent = os.path.dirname(os.path.abspath(self.db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with self._open() as conn:
            conn.execute(self._DDL)
            conn.commit()

    def _connect(self) -> sqlite3.Connection:
        return connect_sqlite(self.db_path, timeout=10.0, synchronous="FULL", foreign_keys=False)

    @contextmanager
    def _open(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    # ---- 内部读取（调用方须已持锁或只读快照场景）----
    def _active_total(self, conn, key_str: str) -> float:
        row = conn.execute(
            "SELECT COALESCE(SUM(amount_usdt), 0) FROM risk_reservations "
            "WHERE account_key = ? AND released = 0", (key_str,)).fetchone()
        return float(row[0] or 0.0)

    # ---- 核心原子预留 ----
    def reserve(self, account_key, intent_id: str, amount_usdt: float,
                state: str, total_limit_usdt: Optional[float] = None) -> dict:
        """原子预留/状态推进。同 (account_key, intent_id) 幂等：
        - 新意图：state 须为占用态（pending/partial/unknown），预算足够则插入，
          越界抛 ReservationExceeded；
        - 已存在且占用中：推进状态（confirmed 仍占用；rejected/closed 释放），
          amount_usdt 变化时按差额重查上限；
        - 已释放（终态）的意图不可复活：后续调用原样返回当前记录（终态幂等）。
        返回该预留的当前快照 dict。
        """
        state = str(state).strip().lower()
        if state not in VALID_STATES:
            raise ReservationError(f"非法预留状态: {state!r}，允许 {sorted(VALID_STATES)}")
        amount_usdt = float(amount_usdt)
        if amount_usdt < 0:
            raise ReservationError("amount_usdt 不可为负")
        key_str, venue, environment = _normalize_account_key(account_key)
        intent_id = str(intent_id)
        limit = self.total_limit_usdt if total_limit_usdt is None else total_limit_usdt

        with self._lock:
            with self._open() as conn:
                with write_transaction(conn):
                    row = conn.execute(
                        f"SELECT {_RESERVATION_COLS} FROM risk_reservations "
                        "WHERE account_key = ? AND intent_id = ?",
                        (key_str, intent_id),
                    ).fetchone()
                    if row is None:
                        if state not in OCCUPYING_STATES:
                            raise ReservationError(
                                f"新预留 {intent_id} 初始状态须为占用态，收到 {state!r}"
                            )
                        if limit is not None:
                            cur_total = self._active_total(conn, key_str)
                            if cur_total + amount_usdt > float(limit) + 1e-9:
                                raise ReservationExceeded(
                                    f"预算越界: 已占 {cur_total} + 新增 {amount_usdt} "
                                    f"> 上限 {limit} (account_key={key_str})"
                                )
                        conn.execute(
                            "INSERT INTO risk_reservations "
                            "(account_key, venue, environment, intent_id, amount_usdt, state, released)"
                            " VALUES (?, ?, ?, ?, ?, ?, 0)",
                            (key_str, venue, environment, intent_id, amount_usdt, state),
                        )
                    else:
                        released = int(row["released"])
                        if released or row["state"] in TERMINAL_STATES:
                            # 终态幂等：不可复活、不改写，原样返回
                            return self._snapshot(row)
                        prev_amount = float(row["amount_usdt"])
                        new_amount = amount_usdt if amount_usdt > 0 else prev_amount
                        if state in TERMINAL_STATES:
                            conn.execute(
                                "UPDATE risk_reservations SET amount_usdt = ?, state = ?, "
                                "released = 1, updated_at = CURRENT_TIMESTAMP "
                                "WHERE id = ?",
                                (new_amount, state, row["id"]),
                            )
                        else:
                            if limit is not None and new_amount > prev_amount + 1e-9:
                                others = self._active_total(conn, key_str) - prev_amount
                                if others + new_amount > float(limit) + 1e-9:
                                    raise ReservationExceeded(
                                        f"预算越界: 其他占用 {others} + 调整后 {new_amount} "
                                        f"> 上限 {limit} (account_key={key_str})"
                                    )
                            conn.execute(
                                "UPDATE risk_reservations SET amount_usdt = ?, state = ?, "
                                "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                (new_amount, state, row["id"]),
                            )
                    row2 = conn.execute(
                        f"SELECT {_RESERVATION_COLS} FROM risk_reservations "
                        "WHERE account_key = ? AND intent_id = ?",
                        (key_str, intent_id),
                    ).fetchone()
                    return self._snapshot(row2)

    def release(self, account_key, intent_id: str,
                state: str = STATE_CLOSED) -> dict:
        """显式释放（等价 reserve(..., state=终态) 的语义糖）。"""
        if state not in TERMINAL_STATES:
            raise ReservationError(f"release 只接受终态 {sorted(TERMINAL_STATES)}")
        return self.reserve(account_key, intent_id, 0.0, state)

    def release_for_position(
        self,
        *,
        environment: Optional[str] = None,
        venue: Optional[str] = None,
        inst_id: str = "",
        pos_side: str = "",
        state: str = STATE_CLOSED,
    ) -> int:
        """平仓确认后立即释放对应标的/方向的已确认预留，避免预算锁死至 TTL 到期。"""
        if state not in TERMINAL_STATES:
            raise ReservationError(f"release_for_position 只接受终态 {sorted(TERMINAL_STATES)}")
        from astra_backend.exchanges.base import canonical_base

        target_base = canonical_base(inst_id)
        if not target_base:
            return 0
        side_norm = str(pos_side or "").strip().lower()
        venue_norm = str(venue or "").strip().lower()
        env_norm = str(environment or "").strip().lower()
        released_count = 0
        with self._lock:
            with self._open() as conn:
                with write_transaction(conn):
                    if env_norm:
                        rows = conn.execute(
                            "SELECT id, venue, intent_id FROM risk_reservations "
                            "WHERE released = 0 AND environment = ? AND state IN (?, ?)",
                            (env_norm, STATE_CONFIRMED, STATE_PENDING_CLEANUP),
                        ).fetchall()
                    else:
                        rows = conn.execute(
                            "SELECT id, venue, intent_id FROM risk_reservations "
                            "WHERE released = 0 AND state IN (?, ?)",
                            (STATE_CONFIRMED, STATE_PENDING_CLEANUP),
                        ).fetchall()
                    match_ids = []
                    for r in rows:
                        if venue_norm and str(r["venue"] or "").strip().lower() != venue_norm:
                            continue
                        intent_raw = str(r["intent_id"] or "")
                        intent_inst = intent_raw.split(":", 1)[0]
                        if canonical_base(intent_inst) != target_base:
                            continue
                        if side_norm in ("long", "short"):
                            intent_upper = intent_raw.upper()
                            intent_side = "long" if "LONG" in intent_upper else ("short" if "SHORT" in intent_upper else "net")
                            if intent_side in ("long", "short") and intent_side != side_norm:
                                continue
                        match_ids.append(r["id"])
                    for rid in match_ids:
                        conn.execute(
                            "UPDATE risk_reservations SET state = ?, amount_usdt = 0.0, "
                            "released = 1, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                            (state, rid),
                        )
                        released_count += 1
        return released_count

    def confirm(self, account_key, intent_id: str) -> dict:
        """成交后将预留状态从 pending 推进为 confirmed（传 0.0 保持原预留额不变，仍占预算至终态）。"""
        return self.reserve(account_key, intent_id, 0.0, STATE_CONFIRMED)

    # ---- 组合查询 ----
    def total_reserved(self, account_key) -> float:
        """单 AccountKey 维度的当前占用合计（released=0，含 pending_cleanup）。"""
        key_str, _, _ = _normalize_account_key(account_key)
        with self._open() as conn:
            return self._active_total(conn, key_str)

    def total_reserved_by_venue(self, environment: str) -> dict:
        """同环境按所聚合的占用视图（§5 合看风险，不混资金）。"""
        with self._open() as conn:
            rows = conn.execute(
                "SELECT venue, SUM(amount_usdt) AS total FROM risk_reservations "
                "WHERE environment = ? AND released = 0 GROUP BY venue",
                (str(environment),),
            ).fetchall()
            return {r["venue"]: float(r["total"] or 0) for r in rows}

    def gross_exposure(self, environment: str) -> float:
        """同环境跨所聚合总敞口（含每所明细见 total_reserved_by_venue）。"""
        return round(sum(self.total_reserved_by_venue(environment).values()), 10)

    def reservations(self, account_key=None) -> list:
        """预留快照列表（诊断/测试用）。"""
        with self._open() as conn:
            if account_key is None:
                rows = conn.execute(
                    f"SELECT {_RESERVATION_COLS} FROM risk_reservations ORDER BY id"
                ).fetchall()
            else:
                key_str, _, _ = _normalize_account_key(account_key)
                rows = conn.execute(
                    f"SELECT {_RESERVATION_COLS} FROM risk_reservations WHERE account_key = ? ORDER BY id",
                    (key_str,),
                ).fetchall()
            return [self._snapshot(r) for r in rows]

    def list_unreleased(self, environment: str) -> list:
        """未释放预留明细（含时间戳，供周期对账释放器判 TTL；只读零副作用）。"""
        with self._open() as conn:
            rows = conn.execute(
                f"SELECT {_RESERVATION_COLS} FROM risk_reservations WHERE released = 0 "
                "AND environment = ? ORDER BY id",
                (str(environment),),
            ).fetchall()
            out = []
            for r in rows:
                snap = self._snapshot(r)
                snap["created_at"] = str(r["created_at"] or "")
                snap["updated_at"] = str(r["updated_at"] or "")
                out.append(snap)
            return out

    @staticmethod
    def _snapshot(row) -> dict:
        return {
            "account_key": row["account_key"],
            "venue": row["venue"],
            "environment": row["environment"],
            "intent_id": row["intent_id"],
            "amount_usdt": float(row["amount_usdt"]),
            "state": row["state"],
            "released": bool(row["released"]),
        }

    # ---- 重启恢复 ----
    def recovery(
        self,
        known_open_intents: Optional[Iterable[str]] = None,
        *,
        environment: Optional[str] = None,
    ) -> dict:
        """从持久化库重建占用视图（进程重启后调用一次）。

        - known_open_intents=None：保守恢复——所有未释放预留继续全额占用
          （§6：不能假定本地追踪器消失 = 交易所仓位消失）；
        - 传入已知开放意图集合：占用中且不在集合内的标记 pending_cleanup，
          **仍计入占用、不自动释放**，等人工/对账确认后显式 release；
        - 传入 environment 时仅在当前环境内恢复，避免 demo/live 跨环境误伤。
        """
        with self._lock:
            with self._open() as conn:
                with write_transaction(conn):
                    open_set = ({str(i) for i in known_open_intents}
                                if known_open_intents is not None else None)
                    if environment:
                        rows = conn.execute(
                            "SELECT id, intent_id, state FROM risk_reservations "
                            "WHERE released = 0 AND environment = ?",
                            (str(environment),),
                        ).fetchall()
                    else:
                        rows = conn.execute(
                            "SELECT id, intent_id, state FROM risk_reservations "
                            "WHERE released = 0"
                        ).fetchall()
                    orphan_ids = []
                    for r in rows:
                        if open_set is not None and r["intent_id"] not in open_set \
                                and r["state"] != STATE_PENDING_CLEANUP:
                            orphan_ids.append((r["id"], r["intent_id"]))
                    for rid, _iid in orphan_ids:
                        conn.execute(
                            "UPDATE risk_reservations SET state = ? WHERE id = ?",
                            (STATE_PENDING_CLEANUP, rid))
                    return {"recovered_active": len(rows) - len(orphan_ids),
                            "orphans_marked": len(orphan_ids),
                            "orphan_intent_ids": [i for _, i in orphan_ids]}


# ---- 模块级默认实例（对齐 db_manager 的模块级 DB_PATH 用法）----
#: 默认落点跟随 data/（生产）；测试一律自建 manager 传临时路径，绝不写 data/**
#: 可选环境覆盖 `ASTRA_RISK_RESERVATION_DB`（生产从不设置 ⇒ 行为逐位不变；
#: 测试会话指向临时目录，避免"忘加沙箱就写生产风控台账"）。
DEFAULT_DB_PATH = str(
    resolve_db_path(
        "ASTRA_RISK_RESERVATION_DB",
        "risk_reservation.db",
        root=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    )
)

_default_manager: Optional[RiskReservationManager] = None
_manager_pool: dict[str, RiskReservationManager] = {}
_default_manager_lock = threading.Lock()


def reset_default_manager() -> None:
    """清空进程级默认管理器缓存，供测试沙箱重定向 DEFAULT_DB_PATH 后重建实例。"""
    global _default_manager
    with _default_manager_lock:
        _default_manager = None
        _manager_pool.clear()


def get_manager(db_path: Optional[str] = None,
                total_limit_usdt: Optional[float] = None) -> RiskReservationManager:
    """取按 db_path 缓存的管理器单例（避免每次调用重复建表 DDL 与新建锁）。"""
    global _default_manager
    target_path = os.path.abspath(str(db_path)) if db_path is not None else os.path.abspath(DEFAULT_DB_PATH)
    with _default_manager_lock:
        mgr = _manager_pool.get(target_path)
        if mgr is None or not os.path.exists(target_path):
            mgr = RiskReservationManager(target_path, total_limit_usdt)
            _manager_pool[target_path] = mgr
        elif total_limit_usdt is not None:
            mgr.total_limit_usdt = float(total_limit_usdt)
        if db_path is None:
            _default_manager = mgr
        return mgr


def release_closed_position_reservation(
    inst_id: str,
    pos_side: str = "",
    *,
    venue: Optional[str] = None,
    environment: Optional[str] = None,
) -> int:
    """确认平仓或过期持仓清理后，即时释放对应已确认风险预留。"""
    try:
        env_name = environment
        if not env_name:
            try:
                from scripts.okx_runtime import current_environment

                env_name = str(getattr(current_environment(), "mode", None) or "") or None
            except Exception:
                env_name = None
        venue_name = venue
        if not venue_name:
            try:
                from astra_backend.editions import active_venue

                venue_name = active_venue()
            except Exception:
                venue_name = None
        mgr = get_manager()
        return mgr.release_for_position(
            environment=env_name,
            venue=venue_name,
            inst_id=inst_id,
            pos_side=pos_side,
            state=STATE_CLOSED,
        )
    except Exception as exc:
        import logging

        logging.getLogger(__name__).warning("Failed to release reservation for closed position %s: %s", inst_id, exc)
        return 0
