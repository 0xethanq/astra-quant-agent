"""Public market events and non-sensitive collector status."""
from __future__ import annotations

from collections import OrderedDict
import logging
import os
import sqlite3
import threading
import time

from astra_backend.config import env_bool
from astra_backend.editions import active_venue
from scripts.news import events as news

_logger = logging.getLogger(__name__)
_NEWS_CACHE_TTL = 5.0
_NEWS_CACHE_MAX = 64
_NEWS_CACHE_LOCK = threading.Lock()
_NEWS_CACHE: OrderedDict[tuple, tuple[float, dict]] = OrderedDict()


def _db_signature(store: news.NewsEventStore) -> tuple[str, int, int]:
    path = str(getattr(store, "path", None) or getattr(store, "db_path", None) or "")
    try:
        st = os.stat(path)
        wal_mtime = os.stat(f"{path}-wal").st_mtime_ns if os.path.exists(f"{path}-wal") else 0
        return (path, st.st_mtime_ns, wal_mtime)
    except OSError:
        return (path, 0, 0)


def public_news_events(limit: int, window: str, topic: str, asset: str, event_id: str, revision: int | None) -> dict:
    venue = active_venue()
    wakeup = env_bool("ASTRA_NEWS_EVENT_WAKEUP", False)
    events, sources = [], []
    shared = None
    degraded = False
    cache_key: tuple | None = None
    now_mono = time.monotonic()
    try:
        store = news.NewsEventStore()
        cache_key = (venue, _db_signature(store), int(limit), window, topic, asset, event_id, revision, wakeup)
        with _NEWS_CACHE_LOCK:
            cached = _NEWS_CACHE.get(cache_key)
            if cached is not None and (now_mono - cached[0]) < _NEWS_CACHE_TTL:
                _NEWS_CACHE.move_to_end(cache_key)
                return cached[1]
        as_of = news.now_ms()
        events = store.current(
            as_of_ms=as_of, assets={asset} if asset else None, venue=venue, topic=topic,
            lookback_ms=news.CLUSTER_MS if window == "7d" else news.FRESH_MS, limit=limit,
        )
        if event_id:
            matches = store.current(
                as_of_ms=as_of, venue=venue, event_id=event_id, revision=revision,
                lookback_ms=as_of, limit=1,
            )
            shared = matches[0] if matches else None
        sources = store.source_health()
    except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
        _logger.warning("News event query degraded (%s)", type(exc).__name__)
        degraded = True

    result = {
        "events": events, "sources": sources, "window": window, "edition": venue,
        "wakeup_enabled": wakeup,
        "x_stream_configured": any(row["source"] == "x" and row["status"] != "unconfigured" for row in sources),
        "degraded": degraded,
        **({"shared_event": shared} if event_id else {}),
    }
    if not degraded and cache_key is not None:
        with _NEWS_CACHE_LOCK:
            _NEWS_CACHE[cache_key] = (now_mono, result)
            _NEWS_CACHE.move_to_end(cache_key)
            while len(_NEWS_CACHE) > _NEWS_CACHE_MAX:
                _NEWS_CACHE.popitem(last=False)
    return result
