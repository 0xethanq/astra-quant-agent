"""Incident lifecycle, scoped opt-in delivery, and bounded scheduled checks."""

import json
import logging
import threading
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

from astra_backend.config import resolve_data_dir
from astra_backend.notifications import notify
from astra_backend.schedule_store import load_schedule
from astra_backend.strategy_workbench import account_key
from astra_backend.trace_store import get_trace_store
from .reports import DAY, now_ms, quality, summary
from .repository import Records, evidence, pending_orders

log = logging.getLogger(__name__)


@contextmanager
def model_request():
    """Measure completed model calls, including failures before a trace exists."""
    try:
        scope = account_key()
    except Exception as exc:
        log.warning("model_scope_unavailable", extra={"reason": type(exc).__name__})
        scope = None
    outcome = "error"
    try:
        yield
        outcome = "ok"
    except TimeoutError:
        outcome = "timeout"
        raise
    finally:
        if scope:
            try:
                with Records(scope).transaction() as db:
                    now = now_ms()
                    old = db.get("source", "model") or {}
                    count = old.get("count", 0) + 1 if outcome == "timeout" else 0
                    db.put("source", "model", now, dict(count=count, outcome=outcome))
                    # A different error breaks the streak but does not establish recovery.
                    if count >= 3 or outcome == "ok":
                        transition(
                            db,
                            "model_timeout",
                            int(count >= 3),
                            now,
                            bool(db.get("settings", "enabled")),
                        )
            except Exception as exc:
                log.warning(
                    "model_health_write_failed", extra={"reason": type(exc).__name__}
                )


def observe_exchange(scope, failed):
    try:
        now = now_ms()
        with Records(scope).transaction() as db:
            old = db.get("source", "exchange") or {}
            db.put(
                "source",
                "exchange",
                now,
                dict(
                    failed=failed,
                    observed=now,
                    success=old.get("success") if failed else now,
                ),
            )
    except Exception as exc:
        log.warning(
            "exchange_health_write_failed", extra={"reason": type(exc).__name__}
        )


def sources(scope, now):
    market = resolve_data_dir() / "factor_library_snapshot.json"
    market_at = market.stat().st_mtime_ns // 1000000 if market.is_file() else None
    with Records(scope).transaction() as db:
        exchange = db.get("source", "exchange") or {}
    return [
        quality("market", market_at, now, 1800000),
        quality(
            "exchange", exchange.get("success"), now, 300000, not exchange.get("failed")
        ),
    ]


def transition(db, key, level, now, send=False):
    """Level 0 is explicit recovery. An unavailable measurement must not call this."""
    old = db.get("incident", key) or {}
    if level == old.get("level", 0):
        return
    item = dict(
        key=key,
        level=level,
        at=now,
        first=old.get("first", now) if old.get("level") else now,
        ack=False,
    )
    db.put("incident", key, now, item)
    if send and (not level or level > old.get("level", 0)):
        enqueue(
            db,
            f"{key}:{now}:{level}",
            now,
            f"{key} · " + ("已恢复" if not level else "严重" if level == 2 else "异常"),
        )


def enqueue(db, key, now, text):
    if not db.get("delivery", key):
        db.put("delivery", key, now, dict(id=key, text=text, state="pending", at=now))


def scan(scope, root):
    store = get_trace_store()
    now = now_ms()
    source = sources(scope, now)
    data = evidence(store, scope, now - DAY, now)
    metrics = summary(data, now - DAY, now)
    pending = pending_orders(store, scope, now - 300000)
    levels = {"market": int(source[0]["status"] != "current")}
    for row in pending:
        key = "order:" + row["inst_id"]
        levels[key] = max(
            levels.get(key, 0), 2 if row["updated_ms"] < now - 1800000 else 1
        )
    manifests = root / "backups" / "manifests"
    latest_backup_failed = None
    for path in sorted(
        manifests.glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True
    )[:50]:
        if path.stat().st_size > 1000000:
            continue
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.warning("unreadable_backup_manifest")
            continue
        if isinstance(job, dict) and job.get("status") in (
            "failed",
            "partial",
            "success",
        ):
            latest_backup_failed = int(job["status"] != "success")
            break
    if latest_backup_failed is not None:
        levels["backup"] = latest_backup_failed
    schedule = load_schedule()
    local = datetime.fromtimestamp(now // 1000, ZoneInfo(schedule["timezone"]))
    with Records(scope).transaction() as db:
        enabled = bool(db.get("settings", "enabled"))
        exchange = db.get("source", "exchange")
        if exchange:
            levels["exchange"] = int(exchange["failed"])
        existing_events = db.listing("incident", 500)
        if len(pending) < 200:
            for event in existing_events:
                if event["key"].startswith("order:"):
                    levels.setdefault(event["key"], 0)
        if latest_backup_failed == 0:
            # Recover legacy per-job backup:<job_id> incidents once a newer backup succeeds.
            for event in existing_events:
                if event["key"].startswith("backup:") and event.get("level"):
                    levels.setdefault(event["key"], 0)
        for key, level in levels.items():
            transition(db, key, level, now, enabled)
        events = db.listing("incident", 500)
        active = sum(bool(i["level"]) for i in events)
        if enabled and local.strftime("%H:%M") in schedule.get("briefing_times", []):
            text = (
                f"近24小时 · 决策周期 {metrics['cycles']} · 已关联订单 {metrics['orders']} · "
                f"拦截 {sum(metrics['blocks'].values())} · 区间内开平净额 {metrics['net'] or '—'} · "
                f"未恢复 {active} · 详见后台通知设置"
            )
            enqueue(db, local.strftime("daily:%Y%m%d%H%M"), now, text)
        for old in db.listing("delivery", 500):
            if old["at"] < now - 30 * DAY and old["state"] != "pending":
                db.remove("delivery", old["id"])
        return dict(
            metrics=metrics,
            sources=source,
            enabled=enabled,
            events=events,
            delivery=[
                {
                    k: r[k]
                    for k in ("state", "at", "detail")
                    if k in r and r[k] is not None
                }
                for r in db.listing("delivery", 10)
            ],
        )


def _sanitize_delivery_detail(result):
    if not isinstance(result, dict) or not result:
        return "no_channels"
    failed = []
    for ch, status in sorted(result.items()):
        text = str(status or "")
        if not text.startswith("accepted:"):
            code = text.split(":", 1)[0].strip()[:24] or "error"
            failed.append(f"{str(ch)[:24]}:{code}")
    return ", ".join(failed[:6]) if failed else None


def deliver(records):
    with records.transaction() as db:
        if not db.get("settings", "enabled"):
            return
        batch = [r for r in db.listing("delivery", 500) if r["state"] == "pending"][
            -10:
        ]
        for item in batch:
            item["state"] = "sending"
            db.put("delivery", item["id"], item["at"], item)
    if not batch:
        return
    prefix = " / ".join(records.scope.split(":")[:2])
    detail = None
    try:
        result = notify(prefix + "\n" + "\n".join(i["text"] for i in reversed(batch)))
        ok = bool(result) and all(
            str(v).startswith("accepted:") for v in result.values()
        )
        if not ok:
            detail = _sanitize_delivery_detail(result)
    except Exception as exc:
        log.warning("operations_delivery_failed", extra={"reason": type(exc).__name__})
        ok = False
        detail = type(exc).__name__
    with records.transaction() as db:
        for item in batch:
            item["state"] = "sent" if ok else "failed"
            if detail:
                item["detail"] = detail
            else:
                item.pop("detail", None)
            db.put("delivery", item["id"], item["at"], item)


def start_worker(root):
    stop = threading.Event()

    def run():
        while not stop.wait(30):
            try:
                scope = account_key()
                records = Records(scope)
                with records.transaction() as db:
                    enabled = db.get("settings", "enabled")
                if enabled:
                    scan(scope, root)
                    if scope == account_key():
                        deliver(records)
            except Exception as exc:
                log.warning(
                    "operations_tick_failed", extra={"reason": type(exc).__name__}
                )

    def review_fills():
        from . import recovery

        while not stop.wait(30):
            try:
                recovery.run(Records(account_key()), automatic=True)
            except Exception as exc:
                log.warning("fill_review_tick_failed", extra={"reason": type(exc).__name__})

    # Slow venue requests must not delay the incident outbox or the trading loop.
    threading.Thread(target=review_fills, daemon=True, name="fill-review").start()
    threading.Thread(target=run, daemon=True, name="operations-monitor").start()
    return stop
