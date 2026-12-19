"""Single-owner ASTRA Gateway delivery worker."""
from __future__ import annotations
from concurrent.futures import Future, ThreadPoolExecutor
import logging
import os
import re
import signal
import time
from pathlib import Path
from threading import Event, Thread

from astra_backend.config import env_bool, env_str, resolve_data_dir
from astra_backend.file_locks import NonBlockingFileLock
from astra_backend.time_utils import BJ_TZ as _CORE_BJ_TZ, business_text, now_business, parse_instant, timezone_offset_label
from astra_gateway.channels import NotificationChannelAdapter
from astra_gateway.publisher import DB_PATH
from astra_gateway.scheduler import GatewayScheduler
from astra_gateway.store import GatewayStore
_logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
from astra_gateway.pidfile import PID_FILE

DATA_DIR = resolve_data_dir(ROOT)
LOCK_FILE = DATA_DIR / ".astra_gateway.lock"

#: Worker 调度循环存活心跳文件（每轮更新时间戳，供容器健康检查判定调度是否停滞）
HEARTBEAT_FILE = DATA_DIR / ".astra_gateway_heartbeat"

#: 心跳写入失败只报第一次，避免磁盘故障时每秒钟刷一条日志。
_heartbeat_failed_once = False


def write_heartbeat(path: Path | None = None) -> bool:
    """把当前时间戳写进存活心跳文件，返回是否写成功。

    ⚠️ 心跳**绝不能拖垮调度**：任何写入异常都被吞掉（只记一次日志）——
    "心跳写不进去"远不如"调度因此停摆"严重。
    """
    global _heartbeat_failed_once
    target = path or HEARTBEAT_FILE
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(int(time.time())), encoding="utf-8")
        return True
    except OSError as exc:
        if not _heartbeat_failed_once:
            _heartbeat_failed_once = True
            log(f"存活心跳写入失败（不影响调度，仅外部看护失效）: {type(exc).__name__}: {exc}")
        return False
LOG_FILE = ROOT / "logs" / "astra_gateway.log"
BJ_TZ = _CORE_BJ_TZ
RUNNING = True


def log(message: str) -> None:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    now = now_business()
    stamp = f"{now.strftime('%Y-%m-%d %H:%M:%S')} {timezone_offset_label(now)}"
    with LOG_FILE.open("a", encoding="utf-8") as handle:
        handle.write(f"[{stamp}] {message}\n")


def _deliver_one(store: GatewayStore, delivery: dict[str, object]) -> None:
    """Execute one notification delivery inside the dedicated delivery worker pool."""
    try:
        result = NotificationChannelAdapter(str(delivery["channel"])).send(format_message(delivery))
        if result.success:
            store.complete(int(delivery["id"]), result.status, result.detail)
            log(f"{result.status} event={delivery['event_id']} channel={delivery['channel']} detail={result.detail}")
        else:
            store.fail(int(delivery["id"]), int(delivery["attempts"]), result.detail)
            log(f"delivery failed event={delivery['event_id']} channel={delivery['channel']} detail={result.detail}")
    except Exception as exc:
        store.fail(int(delivery["id"]), int(delivery["attempts"]), str(exc))
        log(f"delivery exception event={delivery['event_id']} channel={delivery['channel']} type={type(exc).__name__}")


def stop(*_: object) -> None:
    global RUNNING
    RUNNING = False


#: 作业历史清理周期（worker 启动时清一次，之后每 6 小时一次）。
PRUNE_INTERVAL_SECONDS = 6 * 3600


def _prune_job_history(store: GatewayStore) -> None:
    """定期清理过期 job_runs 历史记录（失败仅记日志，不中断调度循环）。"""
    try:
        result = store.prune_job_runs()
    except Exception as exc:
        log(f"job_runs 清理失败（不影响调度）: {type(exc).__name__}: {exc}")
        return
    if result.get("deleted"):
        log(f"job_runs 清理：删除 {result['deleted']} 条"
            f"（保留 {result['keep_days']} 天，VACUUM={'是' if result['vacuumed'] else '否'}）")


def sanitize_message_content(text: str) -> str:
    """去除可能混入的 SVG、HTML 标签及富文本乱码，保障通道纯文本投递安全。"""
    if not text:
        return ""
    cleaned = re.sub(r"<svg[\s\S]*?</svg>", "", text, flags=re.IGNORECASE)
    cleaned = re.sub(r"<img[\s\S]*?>", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"</?[a-zA-Z][^>]*>", "", cleaned)
    return cleaned.strip()


def format_message(row: dict[str, object]) -> str:
    created = str(row.get("created_at", ""))
    if created.endswith("Z") or re.search(r"[+-]\d{2}:?\d{2}$", created):
        formatted = business_text(created)
        parsed = parse_instant(created)
        if formatted:
            created = f"{formatted} {timezone_offset_label(dt=parsed)}"
    elif "T" in created:
        created = created.replace("T", " ")[:19]
    title = sanitize_message_content(str(row.get("title", "")).strip())
    body = sanitize_message_content(str(row.get("message", "")).strip())
    if title.startswith("【ASTRA") or "【ASTRA" in title or title.startswith("【Astra"):
        header = title
    else:
        header = f"【AstraQuant】{title}"
    return f"{header}\n时间：{created}\n━━━━━━━━━━━━━━\n{body}"


def run() -> None:
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    lock_guard = NonBlockingFileLock(LOCK_FILE)
    if not lock_guard.try_acquire():
        log("gateway worker already running; exiting")
        return
    try:
        from astra_backend.config import load_dotenv, load_encrypted_secrets

        load_dotenv(ROOT / ".env")
        load_encrypted_secrets()
        try:
            from astra_backend.strategy_migration import reconcile_deployed_strategy_release
            reconcile_deployed_strategy_release()
        except Exception as _mig_exc:
            log(f"策略发版对账异常（继续启动）: {_mig_exc}")
        # 抢到文件锁的子进程负责写入权威 PID_FILE，确保 supervisor 与锁状态一致
        try:
            PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
            os.chmod(PID_FILE, 0o600)
        except OSError as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        store = GatewayStore(DB_PATH)
        store.recover_processing()
        _adopted = store.recover_stale_job_runs()
        if _adopted:
            log(f"收编僵尸 running 作业行 {_adopted} 条（→ interrupted）")
        scheduler = GatewayScheduler(store)
        scheduler.initialize_migration_baseline()
        try:
            from scripts.instrument_pool import POOL_FILE, default_instruments_for, save_instruments
            if not POOL_FILE.exists():
                save_instruments(default_instruments_for())
                log("初始化生成出厂默认标的池 data/instrument_pool.json")
        except Exception as _init_exc:
            log(f"标的池初始化检查异常: {_init_exc}")
        log("gateway worker started with scheduler ownership")
        # 抢到锁后**立刻**写一次心跳：否则看护进程可能在重启瞬间读到上一代留下的旧时间戳，
        # 误判"刚起来的这个 worker 已经卡死"而把它杀掉（互相打架的经典形状）。
        write_heartbeat()
        _prune_job_history(store)                       # 启动清一次
        _next_prune_at = time.time() + PRUNE_INTERVAL_SECONDS
        delivery_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="astra-delivery")
        housekeep_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="astra-housekeep")
        delivery_future: Future[None] | None = None
        prune_future: Future[None] | None = None
        stream_stop = Event()
        x_token = env_str("ASTRA_X_BEARER_TOKEN").strip()
        stream_thread = None
        if x_token:
            from scripts.news.event_sources import run_x_stream

            def _supervised_x_stream() -> None:
                backoff = 5.0
                while not stream_stop.is_set():
                    started_at = time.time()
                    try:
                        run_x_stream(stream_stop, x_token)
                        if stream_stop.is_set():
                            break
                        log(f"x_stream exited unexpectedly; restarting in {int(backoff)}s")
                    except Exception as exc:
                        log(f"x_stream crashed ({type(exc).__name__}: {exc}); restarting in {int(backoff)}s")
                    if time.time() - started_at > 60.0:
                        backoff = 5.0
                    stream_stop.wait(backoff)
                    backoff = min(60.0, backoff * 2.0)

            stream_thread = Thread(target=_supervised_x_stream, name="astra-news-x", daemon=True)
            stream_thread.start()

        ws_sidecar_enabled = env_bool("ASTRA_WS_SIDECAR_ENABLED", False)
        ws_stream_thread = None
        if ws_sidecar_enabled:
            def _supervised_market_stream() -> None:
                from scripts.market_stream import run_stream_sidecar

                backoff = 5.0
                ws_snap = str(DATA_DIR / "market_stream_health.json")
                while not stream_stop.is_set():
                    started_at = time.time()
                    try:
                        run_stream_sidecar(snapshot_path=ws_snap, stop_event=stream_stop)
                        if stream_stop.is_set():
                            break
                        log(f"ws_market_stream exited unexpectedly; restarting in {int(backoff)}s")
                    except Exception as exc:
                        log(f"ws_market_stream crashed ({type(exc).__name__}: {exc}); restarting in {int(backoff)}s")
                    if time.time() - started_at > 60.0:
                        backoff = 5.0
                    stream_stop.wait(backoff)
                    backoff = min(60.0, backoff * 2.0)

            ws_stream_thread = Thread(target=_supervised_market_stream, name="astra-ws-stream", daemon=True)
            ws_stream_thread.start()
            log("ws_market_stream sidecar thread started (read-only advisory mode)")
        try:
            while RUNNING:
                # 存活心跳：只要循环还在转就保持新鲜，供容器看护判定"循环是否卡死"。
                write_heartbeat()
                # 每轮至多投递 1 条通知任务，并通过单线程执行器异步派发，避免慢 webhook/VACUUM 阻塞 scheduler.tick()
                launched = scheduler.tick()
                for job_name in launched:
                    log(f"scheduled job={job_name}")
                try:
                    # 缓存预热默认关闭；仅当 ASTRA_CACHE_WARMUP_MODE=jit 时执行预热
                    from astra_gateway.cache_warmer import check_and_warmup_cache
                    check_and_warmup_cache()
                except Exception as exc:
                    logging.getLogger(__name__).debug("Cache warmup tick skipped: %s", exc)
                if time.time() >= _next_prune_at and (prune_future is None or prune_future.done()):
                    _next_prune_at = time.time() + PRUNE_INTERVAL_SECONDS
                    prune_future = housekeep_pool.submit(_prune_job_history, store)
                if delivery_future is not None and not delivery_future.done():
                    time.sleep(1)
                    continue
                deliveries = store.claim_due(1)
                if not deliveries:
                    time.sleep(1)
                    continue
                delivery_future = delivery_pool.submit(_deliver_one, store, deliveries[0])
        finally:
            stream_stop.set()
            if stream_thread is not None:
                stream_thread.join(timeout=1)
            if ws_stream_thread is not None:
                ws_stream_thread.join(timeout=2)
            scheduler.shutdown()
            delivery_pool.shutdown(wait=True)
            housekeep_pool.shutdown(wait=True)
        log("gateway worker stopped")
    finally:
        lock_guard.release()


if __name__ == "__main__":
    run()
