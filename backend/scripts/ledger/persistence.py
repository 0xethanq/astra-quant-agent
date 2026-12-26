"""Lifecycle ledger persistence, backfill, trace reconciliation, and status helpers."""
from __future__ import annotations

import datetime
import json
import os
import tempfile
from typing import Any, Callable

from astra_backend.time_utils import parse_instant


def fetch_sqlite_traded_names(data_dir: str, *, logger: Any) -> set[str]:
    """Return all distinct instrument base names recorded in SQLite ``trades``."""
    names: set[str] = set()
    try:
        from astra_backend.sqlite_kit import open_sqlite

        db = os.path.join(data_dir, "astra_quant.db")
        if os.path.exists(db):
            with open_sqlite(db, timeout=5.0, readonly=True, row_factory=None) as con:
                for (inst,) in con.execute("SELECT DISTINCT inst FROM trades"):
                    if inst:
                        names.add(str(inst))
    except Exception as exc:
        logger.warning("Failed to read traded names from SQLite: %s", exc)
    return names


def write_sync_status_file(
    *,
    data_dir: str,
    env: Any,
    fetch_status: dict[str, Any],
    unmanaged_live: list[Any],
    unmanaged_payload_fn: Callable[[list[Any]], dict[str, Any]],
    out_log: Any,
    logger: Any,
) -> None:
    """Atomically write ``ledger_sync_status.json`` into ``data_dir``."""
    target = os.path.join(data_dir, "ledger_sync_status.json")
    payload: dict[str, Any] = {
        "generated_at": datetime.datetime.now(
            datetime.timezone(datetime.timedelta(hours=8)),
        ).isoformat(),
        "environment": "demo" if getattr(env, "simulated", False) else "live",
        "venues": dict(fetch_status),
    }
    unmanaged = unmanaged_payload_fn(unmanaged_live)
    if unmanaged["count"]:
        payload["unmanaged_positions"] = unmanaged
    fd, tmp = tempfile.mkstemp(prefix=".lss-", suffix=".tmp", dir=data_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except Exception as exc:
        out_log.warning("[sync_full_ledger] warn 台账同步状态旁车写入失败: %s", exc)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError as exc:
                logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)


def load_reset_time(
    initial_state_file: str,
    *,
    fallback_env_fn: Callable[[], str],
    logger: Any,
) -> str:
    """Resolve lifecycle ledger reset timestamp from initial state or evolution start."""
    reset_time = "1970-01-01 00:00:00"
    acc: dict[str, Any] = {}
    if os.path.exists(initial_state_file):
        try:
            with open(initial_state_file, "r", encoding="utf-8") as f:
                acc = json.load(f)
                reset_time = acc.get("reset_time", "1970-01-01 00:00:00")
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            logger.warning("Failed to read initial state reset_time: %s", exc)
    if not reset_time or str(reset_time) <= "2026-01-01 00:00:00":
        evo_fallback = str(acc.get("evolution_start_time") or fallback_env_fn() or "")
        if evo_fallback and evo_fallback > "2026-01-01 00:00:00":
            reset_time = evo_fallback
    return reset_time


def load_existing_ledger_trades(ledger_json_file: str, *, logger: Any) -> tuple[list[dict[str, Any]], set[str]]:
    """Load existing ``trading_ledger.json`` rows and previously closed trade IDs."""
    old_trades: list[dict[str, Any]] = []
    existing_closed_ids: set[str] = set()
    if os.path.exists(ledger_json_file):
        try:
            with open(ledger_json_file, "r", encoding="utf-8") as f:
                from astra_backend.execution.ledger_amounts import lifecycle_rows
                old_trades = lifecycle_rows(json.load(f))
                existing_closed_ids = {t["id"] for t in old_trades if t.get("status") == "closed" and t.get("id")}
        except (OSError, TypeError, ValueError) as exc:
            logger.error("Unreadable ledger, refusing to overwrite: %s", type(exc).__name__)
            raise
    return old_trades, existing_closed_ids


def load_brain_council_map(
    data_dir: str,
    *,
    canonical_base_fn: Callable[[Any], str],
    logger: Any,
) -> dict[str, Any]:
    """Load latest per-symbol council badges from ``ai_brain_decisions.json``."""
    council_by_inst: dict[str, Any] = {}
    try:
        with open(os.path.join(data_dir, "ai_brain_decisions.json"), "r", encoding="utf-8") as f:
            brain_cache = json.load(f)
        for k, v in (brain_cache or {}).items():
            if not isinstance(v, dict):
                continue
            council = v.get("council")
            if isinstance(council, dict):
                name = str(v.get("name") or canonical_base_fn(k) or str(k).split("-")[0])
                council_by_inst[name] = council
    except Exception as exc:
        logger.debug("Brain council map unavailable: %s", exc)
        council_by_inst = {}
    return council_by_inst


def enrich_and_backfill_combined_trades(
    combined_trades: list[dict[str, Any]],
    *,
    close_evidence_file: str,
    data_dir: str,
    canonical_base_fn: Callable[[Any], str],
    load_close_evidence_fn: Callable[[str], Any],
    enrich_fn: Callable[..., tuple[list[dict[str, Any]], dict[str, Any]]],
    out_log: Any,
    logger: Any,
) -> list[dict[str, Any]]:
    """Enrich closed trades with close-evidence sidecar and order-intent snapshots."""
    try:
        evidence_rows = load_close_evidence_fn(close_evidence_file)
        combined_trades, evidence_stats = enrich_fn(
            trades=combined_trades,
            evidence=evidence_rows,
        )
        if evidence_stats["closed_rows"]:
            out_log.info(
                "[sync_full_ledger] 平仓证据 join: %s/%s 行命中（机制确认 %s、推断 %s）",
                evidence_stats["matched"],
                evidence_stats["closed_rows"],
                evidence_stats["mechanism"],
                evidence_stats["inferred"],
            )
    except Exception as evidence_exc:
        out_log.warning("[sync_full_ledger] 平仓证据 join 跳过（不影响台账落盘）: %s", evidence_exc)

    try:
        intents_file = os.path.join(data_dir, "open_order_intents.json")
        if os.path.exists(intents_file):
            with open(intents_file, "r", encoding="utf-8") as ifh:
                intents_raw = json.load(ifh)
            intents = [x for x in (intents_raw if isinstance(intents_raw, list) else []) if isinstance(x, dict)]
            for row in combined_trades:
                if not isinstance(row, dict) or row.get("status") != "closed" or row.get("entry_snapshot"):
                    continue
                r_inst = canonical_base_fn(row.get("inst") or "")
                r_side = "long" if str(row.get("side") or "") in ("多", "long") else "short"
                try:
                    r_open_dt = parse_instant(row.get("open_time") or "")
                    if r_open_dt is None:
                        raise ValueError("unparsable open_time")
                    r_open_ts = r_open_dt.timestamp()
                except (TypeError, ValueError) as exc:
                    logger.debug("Skipped open_time parse for backfill: %s", exc)
                    continue
                best_intent = None
                best_gap = None
                for it in intents:
                    if canonical_base_fn(it.get("instId") or "") != r_inst:
                        continue
                    it_side = "long" if str(it.get("side") or "").lower() in ("buy", "long") else "short"
                    if it_side != r_side:
                        continue
                    ep = it.get("entry_plan")
                    if not isinstance(ep, dict) or not isinstance(ep.get("signal_snapshot"), dict):
                        continue
                    it_ts = float(it.get("ts") or 0) / 1000.0
                    gap = r_open_ts - it_ts
                    if -120 <= gap <= 6 * 3600 and (best_gap is None or abs(gap) < abs(best_gap)):
                        best_gap = gap
                        best_intent = ep
                if best_intent is not None:
                    row["entry_snapshot"] = best_intent["signal_snapshot"]
                    if not str(row.get("lever") or "").strip() and float(best_intent.get("leverage") or 0) > 0:
                        row["lever"] = f"{int(round(float(best_intent['leverage'])))}x"
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        logger.warning("Failed to backfill open_order_intents snapshots: %s", exc)

    return combined_trades


def reconcile_orphan_trace_lifecycles(
    *,
    holding_rows: list[dict[str, Any]],
    combined_trades: list[dict[str, Any]],
    venue: str,
    env_mode: str,
    canonical_base_fn: Callable[[Any], str],
    logger: Any,
) -> None:
    """Close orphan ``open`` lifecycle rows in ``astra_trace.db`` when exchange holds none."""
    try:
        from astra_backend.trace_store import get_trace_store

        ts_store = get_trace_store()
        live_keys = {
            (canonical_base_fn(r.get("inst") or ""), "long" if str(r.get("side") or "") in ("多", "long") else "short")
            for r in holding_rows
        }
        account_key = ""
        try:
            from scripts.okx_runtime import current_environment
            account_key = str(getattr(current_environment(), "identity", "") or "")
        except Exception as acc_exc:
            logger.debug("Trace reconcile account_key lookup skipped: %s", acc_exc)
        with ts_store._lock:
            tconn = ts_store._connect()
            try:
                if account_key:
                    open_rows = tconn.execute(
                        "SELECT position_uid, inst_id, pos_side, open_ts_ms, close_cause, close_reason "
                        "FROM position_lifecycle "
                        "WHERE venue = ? AND environment = ? AND account_key IN (?, 'default') AND state = 'open'",
                        (venue, env_mode, account_key),
                    ).fetchall()
                    null_pnl_closed_rows = tconn.execute(
                        "SELECT position_uid, inst_id, pos_side, open_ts_ms, close_cause, close_reason "
                        "FROM position_lifecycle "
                        "WHERE venue = ? AND environment = ? AND account_key IN (?, 'default') "
                        "AND state = 'closed' AND (net_pnl IS NULL OR close_fee IS NULL)",
                        (venue, env_mode, account_key),
                    ).fetchall()
                else:
                    open_rows = tconn.execute(
                        "SELECT position_uid, inst_id, pos_side, open_ts_ms, close_cause, close_reason "
                        "FROM position_lifecycle "
                        "WHERE venue = ? AND environment = ? AND state = 'open'",
                        (venue, env_mode),
                    ).fetchall()
                    null_pnl_closed_rows = tconn.execute(
                        "SELECT position_uid, inst_id, pos_side, open_ts_ms, close_cause, close_reason "
                        "FROM position_lifecycle "
                        "WHERE venue = ? AND environment = ? AND state = 'closed' AND (net_pnl IS NULL OR close_fee IS NULL)",
                        (venue, env_mode),
                    ).fetchall()
            finally:
                tconn.close()
        # Index closed trades by (base, side) and pick the temporally closest trade instead of newest-first.
        trades_by_key: dict[tuple[str, str], list[tuple[dict[str, Any], int, int]]] = {}
        for ct in combined_trades:
            if ct.get("status") != "closed" or str(ct.get("venue") or "").lower() != venue:
                continue
            tb = canonical_base_fn(ct.get("inst") or "")
            ts_side = "long" if str(ct.get("side") or "") in ("多", "long") else "short"
            try:
                c_open_dt = parse_instant(ct.get("open_time") or "")
                c_close_dt = parse_instant(ct.get("close_time") or "")
                if c_open_dt is None or c_close_dt is None:
                    raise ValueError("unparsable ledger timestamp")
                c_open_ms = int(c_open_dt.timestamp() * 1000)
                c_close_ms = int(c_close_dt.timestamp() * 1000)
            except (TypeError, ValueError) as exc:
                logger.debug("Skipped trade timestamp parse in trace reconcile: %s", exc)
                continue
            trades_by_key.setdefault((tb, ts_side), []).append((ct, c_open_ms, c_close_ms))

        def _opt_float(val: Any) -> float | None:
            if val is None or isinstance(val, bool):
                return None
            try:
                f = float(val)
                return None if f != f else f
            except (TypeError, ValueError):
                return None

        def _match_trade_for_row(orow: Any) -> tuple[dict[str, Any], int] | None:
            ob = canonical_base_fn(orow["inst_id"])
            os_side = str(orow["pos_side"] or "").lower()
            o_ms = int(orow["open_ts_ms"] or 0)
            best_match = None
            best_dist = None
            for ct, c_open_ms, c_close_ms in trades_by_key.get((ob, os_side), ()):
                if abs(c_open_ms - o_ms) <= 30 * 60 * 1000 or (o_ms <= c_close_ms <= o_ms + 48 * 3600 * 1000):
                    dist = abs(c_open_ms - o_ms) if abs(c_open_ms - o_ms) <= 30 * 60 * 1000 else (c_close_ms - o_ms)
                    if best_dist is None or dist < best_dist:
                        best_dist = dist
                        best_match = (ct, c_close_ms)
            return best_match

        def _fee_pair(mt: dict[str, Any]) -> tuple[float | None, float | None]:
            of = _opt_float(mt.get("open_fee"))
            cf = _opt_float(mt.get("close_fee"))
            if of is None and cf is None:
                tf = _opt_float(mt.get("fee"))
                if tf is not None:
                    return 0.0, tf
            return of, cf

        for orow in open_rows:
            ob = canonical_base_fn(orow["inst_id"])
            os_side = str(orow["pos_side"] or "").lower()
            if (ob, os_side) in live_keys:
                continue
            matched_trade = _match_trade_for_row(orow)
            if matched_trade is not None:
                mt, mc_ms = matched_trade
                _of, _cf = _fee_pair(mt)
                ts_store.close_position_lifecycle(
                    str(orow["position_uid"]),
                    close_ts_ms=mc_ms,
                    close_px=_opt_float(mt.get("close_px")) or None,
                    close_cause=str(mt.get("exit_cause") or "exchange_closed"),
                    close_reason=str(mt.get("exit_reason") or "exchange_closed"),
                    gross_pnl=_opt_float(mt.get("gross_pnl")),
                    open_fee=_of,
                    close_fee=_cf,
                    funding_fee=_opt_float(mt.get("funding_fee")),
                    net_pnl=_opt_float(mt.get("net_pnl") if mt.get("net_pnl") is not None else mt.get("pnl")),
                    mfe_r=_opt_float(mt.get("mfe_r")),
                    mae_r=_opt_float(mt.get("mae_r")),
                    give_back_r=_opt_float(mt.get("give_back_r")),
                    exit_efficiency_pct=_opt_float(mt.get("exit_efficiency_pct")),
                )
            else:
                ts_store.close_position_lifecycle(
                    str(orow["position_uid"]),
                    close_cause="exchange_closed",
                    close_reason="reconciled_orphan_flat",
                )

        # Backfill realized PnL/fees/MFE/MAE on already-closed lifecycle rows (e.g. ai_close) that lack net_pnl.
        for crow in null_pnl_closed_rows:
            matched_trade = _match_trade_for_row(crow)
            if matched_trade is None:
                continue
            mt, mc_ms = matched_trade
            realized_net = _opt_float(mt.get("net_pnl") if mt.get("net_pnl") is not None else mt.get("pnl"))
            if realized_net is None:
                continue
            _of, _cf = _fee_pair(mt)
            ts_store.close_position_lifecycle(
                str(crow["position_uid"]),
                close_ts_ms=mc_ms,
                close_px=_opt_float(mt.get("close_px")) or None,
                close_cause=str(crow["close_cause"] or mt.get("exit_cause") or "exchange_closed"),
                close_reason=str(crow["close_reason"] or mt.get("exit_reason") or "exchange_closed"),
                gross_pnl=_opt_float(mt.get("gross_pnl")),
                open_fee=_of,
                close_fee=_cf,
                funding_fee=_opt_float(mt.get("funding_fee")),
                net_pnl=realized_net,
                mfe_r=_opt_float(mt.get("mfe_r")),
                mae_r=_opt_float(mt.get("mae_r")),
                give_back_r=_opt_float(mt.get("give_back_r")),
                exit_efficiency_pct=_opt_float(mt.get("exit_efficiency_pct")),
            )
    except Exception as exc:
        logger.warning("Failed to reconcile orphan trace_store positions: %s", exc)


def atomic_write_ledger_json(
    combined_trades: list[dict[str, Any]],
    *,
    data_dir: str,
    target_file: str,
    logger: Any,
) -> None:
    """Atomically write ``trading_ledger.json`` preserving restrictive permissions and ownership."""
    fd, tmp_path = tempfile.mkstemp(prefix=".ledger-", suffix=".tmp", dir=data_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(combined_trades, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o600)
        geteuid = getattr(os, "geteuid", None)
        chown = getattr(os, "chown", None)
        if callable(geteuid) and callable(chown):
            try:
                if geteuid() == 0:
                    ref = target_file if os.path.exists(target_file) else data_dir
                    st = os.stat(ref)
                    if st.st_uid != 0 or st.st_gid != 0:
                        chown(tmp_path, st.st_uid, st.st_gid)
            except OSError as exc:
                logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
        os.replace(tmp_path, target_file)
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
