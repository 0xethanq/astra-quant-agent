"""Convert official X and existing news feeds into evidence, and confirm cited BTC spends."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import sys
from threading import Event
from urllib.parse import urlsplit

import requests
import logging
_logger = logging.getLogger(__name__)

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astra_backend.config import env_str
from astra_backend.file_locks import NonBlockingFileLock
from astra_backend.logging_setup import get_stdout_logger
from scripts.news.events import Evidence, NewsEventStore, normalize_report, now_ms, source_time_ms

_out_log = get_stdout_logger(__name__)

X_STREAM = "https://api.x.com/2/tweets/search/stream"
X_FIELDS = "author_id,created_at,entities,referenced_tweets,edit_history_tweet_ids"
BTC_EXPLORER = "https://mempool.space"


def ingest_news_items(items: list[dict], *, store: NewsEventStore | None = None,
                      official: bool = False) -> int:
    seen = now_ms()
    records = []
    for item in items:
        url = str(item.get("sourceUrl") or item.get("url") or "")
        try:
            source = urlsplit(url).hostname or "news_feed"
        except ValueError as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            continue
        ref = normalize_report(
            source_id=f"feed:{url or item.get('id')}" if (url or item.get("id")) else "",
            source=source,
            text=f"{item.get('title') or ''} {item.get('summary') or ''}",
            url=url,
            published_ms=source_time_ms(item.get("cTime")),
            seen_ms=seen,
            primary=official,
        )
        if ref:
            records.append(ref)
    return (store or NewsEventStore()).ingest(records)


def parse_x_post(message: dict, seen_ms: int, primary_ids: set[str]) -> Evidence | None:
    post = message.get("data")
    if not isinstance(post, dict) or not str(post.get("id") or "").isdigit():
        return None
    refs = post.get("referenced_tweets") or []
    if any(ref.get("type") == "retweeted" for ref in refs):
        return None
    post_id = str(post["id"])
    author_id = str(post.get("author_id") or "")
    parents = post.get("edit_history_tweet_ids") or []
    prior = next((str(ref.get("id") or "") for ref in refs if ref.get("type") in ("quoted", "replied_to")), "")
    root_id = str(parents[0]) if parents and str(parents[0]) != post_id else prior
    referenced = (message.get("includes") or {}).get("tweets") or []
    related = next((str(row.get("text") or "") for row in referenced if str(row.get("id")) == prior), "")
    links = [
        str(row.get("unwound_url") or row.get("expanded_url") or "")
        for row in (post.get("entities") or {}).get("urls", [])
    ]
    return normalize_report(
        source_id=f"x:{post_id}", source="x",
        text=" ".join((str(post.get("text") or ""), *links)),
        url=f"https://x.com/i/web/status/{post_id}",
        published_ms=source_time_ms(post.get("created_at")),
        seen_ms=seen_ms,
        primary=bool(author_id and author_id in primary_ids),
        origin=f"x:{author_id}" if author_id else "x",
        parent_id=f"x:{root_id}" if root_id else "",
        related_text=related,
    )


def run_x_stream(stop: Event, token: str) -> None:
    store = NewsEventStore()
    store.path.parent.mkdir(parents=True, exist_ok=True)
    lock = NonBlockingFileLock(store.path.with_name(".news_x_collector.lock"))
    primary_ids = {value.strip() for value in env_str("ASTRA_X_PRIMARY_AUTHOR_IDS").split(",") if value.strip()}
    def mark(status: str, *, received: bool = False) -> None:
        try:
            store.mark_source("x", status, received=received)
        except (OSError, sqlite3.Error) as exc:
            _out_log.warning("[NewsEvents] X collector health write failed: %s", type(exc).__name__)

    delay = 1
    while not stop.is_set():
        if not lock.try_acquire():
            stop.wait(15)
            continue
        try:
            with requests.get(
                X_STREAM, params={"tweet.fields": X_FIELDS, "expansions": "referenced_tweets.id"},
                headers={"Authorization": f"Bearer {token}"},
                stream=True, timeout=(5, 30),
            ) as response:
                response.raise_for_status()
                mark("connected")
                last_heartbeat = 0
                for line in response.iter_lines(chunk_size=None):
                    if stop.is_set():
                        break
                    seen = now_ms()
                    if not line:
                        if seen - last_heartbeat >= 30_000:
                            mark("connected")
                            last_heartbeat = seen
                        delay = 1
                        continue
                    try:
                        message = json.loads(line)
                        row = parse_x_post(message, seen, primary_ids)
                    except (AttributeError, TypeError, ValueError) as exc:
                        _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
                        continue
                    if row:
                        store.ingest([row])
                        mark("connected", received=True)
                    delay = 1
            mark("stopped" if stop.is_set() else "disconnected")
        except requests.RequestException as exc:
            status = exc.response.status_code if exc.response is not None else None
            mark(f"http_{status}" if status else "disconnected")
            if status in (401, 403, 429):
                delay = max(delay, 60)
        except (OSError, sqlite3.Error) as exc:
            _out_log.warning("[NewsEvents] X collector storage error: %s", type(exc).__name__)
        finally:
            lock.release()
        stop.wait(delay)
        delay = min(delay * 2, 300)


def verify_wallet_transactions(store: NewsEventStore | None = None) -> int:
    store = store or NewsEventStore()
    confirmed = []
    failures = 0
    for txid in store.pending_wallet_transactions(now_ms(), limit=3):
        store.mark_wallet_checked(txid, now_ms())
        try:
            response = requests.get(f"{BTC_EXPLORER}/api/tx/{txid}", timeout=(3, 4))
            if response.status_code == 404:
                continue
            response.raise_for_status()
            transaction = response.json()
            status = transaction["status"]
            if transaction["txid"] != txid or status.get("confirmed") is not True:
                continue
            inputs = sum(int(row["prevout"]["value"]) for row in transaction["vin"] if row.get("prevout"))
            outputs = sum(int(row["value"]) for row in transaction["vout"])
            height = int(status["block_height"])
            block_time_ms = int(status["block_time"]) * 1000
            if min(inputs, outputs, height, block_time_ms) <= 0:
                continue
            block_time = datetime.fromtimestamp(block_time_ms / 1000, tz=timezone.utc).isoformat()
        except (requests.RequestException, KeyError, TypeError, ValueError, OverflowError):
            failures += 1
            continue
        confirmed.append(Evidence(
            source_id=f"btc:{txid}", source="bitcoin_mainnet", topic="old_btc_wallet", assets=("BTC",),
            text=(f"Bitcoin mainnet 确认交易，区块 {height}，区块时间 {block_time}，"
                  f"总输入 {inputs / 100_000_000:.8f} BTC，总输出 {outputs / 100_000_000:.8f} BTC。"
                  "链上确认范围为该笔转账。钱包控制人、资金用途与交易所归属未知。"),
            url=f"{BTC_EXPLORER}/tx/{txid}", published_ms=block_time_ms, seen_ms=now_ms(),
            kind="onchain_confirmed", origin="bitcoin_mainnet", txid=txid,
        ))
    count = store.ingest(confirmed)
    if confirmed or failures:
        store.mark_source("bitcoin_mainnet", "partial_error" if failures else "available", received=bool(confirmed))
    return count


if __name__ == "__main__":
    store = NewsEventStore()
    if store.path.is_file():
        lock = NonBlockingFileLock(store.path.with_name(".news_chain_collector.lock"))
        if lock.try_acquire():
            try:
                _out_log.info(
                    "[NewsEvents] confirmed BTC transactions: %s",
                    verify_wallet_transactions(store),
                )
            finally:
                lock.release()
