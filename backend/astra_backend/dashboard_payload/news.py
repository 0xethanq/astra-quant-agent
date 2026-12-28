"""Public market events and non-sensitive collector status."""
from __future__ import annotations

import logging
import sqlite3

from astra_backend.config import env_bool
from astra_backend.editions import active_venue
from scripts.news import events as news

_logger = logging.getLogger(__name__)


def public_news_events(limit: int, window: str, topic: str, asset: str, event_id: str, revision: int | None) -> dict:
    venue = active_venue()
    as_of = news.now_ms()
    events, sources = [], []
    shared = None
    degraded = False
    try:
        store = news.NewsEventStore()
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

    return {
        "events": events, "sources": sources, "window": window, "edition": venue,
        "wakeup_enabled": env_bool("ASTRA_NEWS_EVENT_WAKEUP", False),
        "x_stream_configured": any(row["source"] == "x" and row["status"] != "unconfigured" for row in sources),
        "degraded": degraded,
        **({"shared_event": shared} if event_id else {}),
    }
