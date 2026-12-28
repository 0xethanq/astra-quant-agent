"""Regression coverage for event intake, time-correct context and trader wakeups."""
from dataclasses import replace
import json
from pathlib import Path
from unittest.mock import Mock, patch

from astra_backend.strategy_replay import ReplayRequest
from scripts import event_sentinel
from scripts.brain.snapshot_builder import build_canonical_market_snapshot
from scripts.news.event_sources import ingest_news_items, parse_x_post, verify_wallet_transactions
from scripts.news.events import NewsEventStore, live_news_events, normalize_report, render_event_context

T0 = 1796468000000
TXID = "a" * 64


def report(source_id, headline, at=T0, *, primary=False, origin="author", related_text=""):
    item = normalize_report(
        source_id=source_id, source="test", text=headline,
        url=f"https://example.org/{source_id}", published_ms=at, seen_ms=at,
        primary=primary, origin=origin, related_text=related_text,
    )
    assert item is not None
    return item


def test_rumor_reposts_official_update_and_correction_as_of(tmp_path):
    store = NewsEventStore(tmp_path / "news.db")
    rumor = report("original", "Elon Musk has heard the RSA-2048 rumor")
    copies = [replace(rumor, source_id=f"copy-{i}") for i in range(30)]
    assert store.ingest([rumor, *copies]) == 31
    assert store.ingest([rumor]) == 0
    start = store.current(as_of_ms=T0)
    assert len(start) == 1
    assert start[0]["reason"] == "first_report"
    assert {row["kind"] for row in start[0]["evidence"]} == {"reported"}
    official = report("nsa", "NSA urges transition to post-quantum cryptography",
                      T0 + 1_000, primary=True, origin="nsa")
    clarify = report("lab", "Joint statement: these cryptography findings are not an immediate threat",
                     T0 + 2_000, primary=True, origin="labs", related_text="RSA rumors")
    store.ingest([official, clarify])
    latest, = store.current(as_of_ms=T0 + 2_000)
    earlier, = store.current(as_of_ms=T0 + 1_999)
    assert latest["event_id"] == earlier["event_id"] == start[0]["event_id"]
    assert latest["revision"] > earlier["revision"] > start[0]["revision"]
    assert latest["reason"] == "correction"
    assert earlier["reason"] == "official_statement"
    assert "lab" not in {row["source_id"] for row in earlier["evidence"]}
    with patch.dict("os.environ", {"ASTRA_NEWS_EVENT_DIR": str(tmp_path)}):
        (tmp_path / "news.db").rename(tmp_path / "news_events.db")
        shown = live_news_events(T0 + 2_001, [{"instId": "BTC_USDT"}], "gate")
    assert shown[0]["evidence_ref"] == latest["evidence_ref"]
    assert latest["evidence_ref"] in render_event_context(shown)
    before = build_canonical_market_snapshot(as_of_ms=T0, news_events=start)
    after = build_canonical_market_snapshot(as_of_ms=T0 + 2_000, news_events=shown)
    assert before["snapshot_hash"] != after["snapshot_hash"]
    assert after["context"]["news_events"] == shown


def test_x_author_origin_retweets_and_existing_feeds(tmp_path):
    base = {
        "id": "1", "author_id": "7",
        "created_at": "2026-12-05T10:53:20.000Z",
        "text": "Satoshi era wallet moved",
        "entities": {"urls": [{"expanded_url": f"https://mempool.space/tx/{TXID}"}]},
    }
    first = parse_x_post({"data": base}, T0, set())
    assert first.txid == TXID
    assert first.kind == "reported"
    assert first.source_id == "x:1"
    repost = {"data": {**base, "id": "2", "referenced_tweets": [{"type": "retweeted", "id": "1"}]}}
    assert parse_x_post(repost, T0, set()) is None
    reply = {
        "data": {"id": "3", "author_id": "19", "text": "Clarification: not the same owner",
                 "referenced_tweets": [{"type": "replied_to", "id": "1"}]},
        "includes": {"tweets": [base]},
    }
    corrected = parse_x_post(reply, T0 + 1_000, {"19"})
    assert corrected.kind == "correction" and corrected.parent_id == first.source_id
    store = NewsEventStore(tmp_path / "news.db")
    store.ingest([first, corrected])
    assert len(store.current(as_of_ms=T0 + 1_000)) == 1
    feed = [{"url": "https://www.anthropic.com/news/rumor", "title": "report says RSA could be cracked", "cTime": str(T0)}]
    with patch("scripts.news.event_sources.now_ms", return_value=T0):
        assert ingest_news_items(feed, store=store) == 1
    assert {event["evidence"][0]["kind"] for event in store.current(as_of_ms=T0 + 1_000)} == {"reported", "correction"}


def test_btc_verified_spend_and_rsa_rumor_remain_separate(tmp_path):
    store = NewsEventStore(tmp_path / "events.db")
    rsa = report("rsa", "RSA-2048 claimed broken by an AI lab")
    chain = replace(report("wallet", "Satoshi era wallet: 50 BTC moves"), txid=TXID)
    store.ingest([rsa, chain])
    response = Mock()
    response.status_code = 200
    response.json.return_value = {
        "txid": TXID, "status": {"confirmed": True, "block_height": 978871, "block_time": T0 // 1000},
        "vin": [{"prevout": {"value": 5_000_000_000}}],
        "vout": [{"value": 4_999_999_000}],
    }
    with patch("scripts.news.event_sources.requests.get", return_value=response) as query, \
         patch("scripts.news.event_sources.now_ms", return_value=T0 + 5_000):
        assert verify_wallet_transactions(store) == 1
        assert verify_wallet_transactions(store) == 0
    query.assert_called_once()
    before = store.current(as_of_ms=T0 + 4_999)
    after = store.current(as_of_ms=T0 + 5_000)
    assert len(before) == len(after) == 2
    assert {row["evidence"][0]["kind"] for row in before} == {"reported"}
    assert {row["evidence"][0]["kind"] for row in after} == {"reported", "onchain_confirmed"}


def test_wakes_shared_cycle_once_per_review_and_preserves_later_correction(tmp_path, monkeypatch):
    store = NewsEventStore(tmp_path / "news.db")
    monkeypatch.setenv("ASTRA_NEWS_EVENT_WAKEUP", "1")
    monkeypatch.setenv("ASTRA_TRADING_PAUSED", "0")
    state_path = tmp_path / "state.json"
    snapshot_path = tmp_path / "factor.json"
    snapshot_path.write_text(json.dumps({"timestamp": T0 / 1000, "instruments": []}))
    spawn = Mock()
    options = dict(
        snapshot_path=snapshot_path, state_path=state_path, trackers_path=tmp_path / "positions.json",
        watch_path=tmp_path / "watch.json", trader_lock_path=tmp_path / "trader.lock",
        strategy={"wakeup_policy": {"enabled": True, "cooldown_seconds": 0, "max_per_hour": 4}},
        news_store=store, news_account="gate:demo:alpha", session_state_fn=lambda: {"mode": "full"},
        spawn_trader_fn=spawn,
    )
    store.ingest([report("rumor", "RSA break rumor spreads")])
    assert not event_sentinel.run_event_sentinel(now_s=T0 / 1000, **options)["woken"]
    store.ingest([report("nsa", "NSA urges post-quantum transition", T0 + 1_000, primary=True)])
    from astra_backend.file_locks import NonBlockingFileLock

    lock = NonBlockingFileLock(Path(options["trader_lock_path"]))
    assert lock.try_acquire()
    try:
        assert event_sentinel.run_event_sentinel(now_s=T0 / 1000 + 1, **options)["skipped_reason"] == "trader_busy"
    finally:
        lock.release()
    assert event_sentinel.run_event_sentinel(now_s=T0 / 1000 + 2, **options)["woken"]
    _, env = spawn.call_args.args
    reviewed = store.current(as_of_ms=T0 + 2_000)
    assert env["ASTRA_NEWS_WAKE_REVISIONS"] == str(reviewed[0]["revision"])
    store.acknowledge(options["news_account"], "cycle_1", reviewed)
    assert not event_sentinel.run_event_sentinel(now_s=T0 / 1000 + 3, **options)["woken"]
    assert len(store.current(as_of_ms=T0 + 3_000, account="okx:demo:beta")) == 1
    store.ingest([report("labs", "RSA concern addressed: no immediate threat",
                         T0 + 4_000, primary=True, origin="labs")])
    assert event_sentinel.run_event_sentinel(now_s=T0 / 1000 + 5, **options)["woken"]
    assert spawn.call_count == 2


def test_live_prompt_records_the_same_event_evidence(tmp_path, monkeypatch):
    from scripts import ai_brain_trader

    monkeypatch.setenv("ASTRA_NEWS_EVENT_DIR", str(tmp_path))
    monkeypatch.setattr("scripts.news.events.now_ms", lambda: T0 + 1)
    store = NewsEventStore()
    store.ingest([report("rsa", "RSA-2048 rumor draws attention")])
    context = {}
    prompt = ai_brain_trader.construct_full_market_prompt(
        [{"instId": "BTC-USDT-SWAP", "name": "BTC", "price": 100, "chg24h": 0,
          "bidPx": 99, "askPx": 101, "fundingRate": 0, "oiUsd": "100M",
          "lsRatio": 1, "takerNetUsd": "0"}],
        usdt_available=1000, runtime_context_out=context,
    )
    event, = context["news_events"]
    assert event["evidence_ref"] in prompt
    assert event["evidence"][0]["kind"] == "reported"
    assert context["as_of_ms"] == T0 + 1


def test_replay_accepts_single_version_ablation():
    request = ReplayRequest.model_validate({
        "version_ids": ["v1"], "start": "2026-12-05", "end": "2026-12-06", "news_events": "compare",
    })
    assert request.news_events == "compare"


def test_public_news_events_endpoint_returns_clusters_and_sources(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from astra_backend.app import app

    monkeypatch.setenv("ASTRA_NEWS_EVENT_DIR", str(tmp_path))
    monkeypatch.setattr("scripts.news.events.now_ms", lambda: T0 + 10_000)
    store = NewsEventStore()
    store.ingest([report("r1", "Bitcoin RSA-2048 rumor spreads", T0), report("c1", "Federal Reserve cuts rates on FOMC", T0 + 500)])
    store.mark_source("news_feeds", "available", received=True)

    client = TestClient(app)
    res = client.get("/api/v1/news/events?topic=macro")
    assert res.status_code == 200
    payload = res.json()
    assert len(payload["events"]) == 1
    assert payload["events"][0]["topic"] == "macro"
    assert any(src["source"] == "news_feeds" and src["status"] == "available" for src in payload["sources"])


def test_harvester_isolates_okx_announcements_on_gate_edition(tmp_path, monkeypatch):
    from scripts import news_sentiment_harvester as harvester

    monkeypatch.setenv("ASTRA_EDITION", "gate")
    monkeypatch.setenv("ASTRA_NEWS_EVENT_DIR", str(tmp_path))
    monkeypatch.setattr(harvester, "NEWS_CACHE_FILE", str(tmp_path / "news_sentiment.json"))
    monkeypatch.setattr(harvester, "CIRCUIT_BREAKER_FILE", str(tmp_path / "circuit_breaker.json"))
    okx_calls = []
    monkeypatch.setattr(harvester, "fetch_okx_announcements", lambda limit=20: okx_calls.append(limit) or [])
    monkeypatch.setattr(harvester, "fetch_crypto_rss_news", lambda limit=30: [{
        "id": "feed-1", "title": "FOMC surprise rate cut pushes BTC higher", "summary": "Macro flash",
        "cTime": str(T0), "url": "https://www.coindesk.com/macro", "platforms": ["CoinDesk"], "importance": "mid",
    }])
    monkeypatch.setattr(harvester, "fetch_jin10_macro_news", lambda limit=25: [])
    monkeypatch.setattr(harvester, "fetch_okx_rubik_sentiment", lambda ccy: None)
    monkeypatch.setattr(harvester, "load_instruments", lambda: [{"name": "BTC", "instId": "BTC_USDT"}])

    harvester.fetch_and_analyze_news_sentiment()
    assert okx_calls == []
    store = NewsEventStore()
    assert any(s["source"] == "news_feeds" and s["status"] == "available" for s in store.source_health())


def test_trace_by_cycle_surfaces_lightweight_news_summary(tmp_path):
    from astra_backend.trace_store import TraceStore

    store = TraceStore(tmp_path / "trace.db")
    event = NewsEventStore(tmp_path / "news.db")
    event.ingest([report("r1", "Bitcoin RSA-2048 alert", T0)])
    current_events = event.current(as_of_ms=T0 + 100)
    cyc_id = store.record_cycle(
        account_key="okx:demo:test", venue="okx", environment="demo", trigger_type="news_event",
        as_of_ms=T0 + 100, snapshot={"context": {"news_events": current_events}}, status="completed",
    )
    detail = store.trace_by_cycle(cyc_id, include_snapshot=False, include_news=True)
    assert detail is not None
    assert "snapshot" not in detail["cycle"]
    assert len(detail["cycle"]["news_events"]) == 1
    assert detail["cycle"]["news_events"][0]["evidence_ref"] == current_events[0]["evidence_ref"]


def test_pinned_public_event_keeps_revision_after_leaving_first_page(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from astra_backend.app import app

    monkeypatch.setenv("ASTRA_NEWS_EVENT_DIR", str(tmp_path))
    monkeypatch.setattr("scripts.news.events.now_ms", lambda: T0 + 10_000)
    monkeypatch.setattr("astra_backend.editions.active_venue", lambda: "okx")
    store = NewsEventStore()
    item = report("first", "FOMC interest rate announcement")
    store.ingest([item])
    first, = store.current(as_of_ms=T0)
    correction = replace(item, source_id="update", seen_ms=T0 + 1, kind="correction", parent_id="first")
    store.ingest([correction])
    client = TestClient(app)
    path = "/api/v1/news/events"
    query = {"event_id": first["event_id"]}
    before = client.get(path, params={**query, "revision": first["revision"]}).json()
    assert before["shared_event"]["reason"] == "first_report"
    assert before["events"][0]["reason"] == "correction"
    store.ingest([
        report(f"post{i}", f"FOMC topic{i} update{i}", T0 + 2 + i) for i in range(14)
    ])
    with patch("astra_gateway.secrets.load_secrets", side_effect=AssertionError("public read touched secrets")):
        latest = client.get(path, params=query).json()
        assert len(latest["events"]) == 12
        assert first["event_id"] not in {row["event_id"] for row in latest["events"]}
        assert latest["shared_event"]["reason"] == "correction"
        pinned = client.get(path, params={**query, "revision": first["revision"]}).json()
        assert pinned["shared_event"] == first
        other = latest["events"][0]
        assert client.get(path, params={**query, "revision": other["revision"]}).json()["shared_event"] is None
        assert client.get(path, params={"revision": 1}).status_code == 422
        assert client.get(path, params={"event_id": "invalid"}).status_code == 422
        store.ingest([replace(item, venue="gate", source_id="foreign", seen_ms=T0 + 50)])
        foreign = store.current(as_of_ms=T0 + 50, venue="gate")[0]
        assert foreign["venue"] == "gate"
        assert client.get(path, params={
            "event_id": foreign["event_id"], "revision": foreign["revision"],
        }).json()["shared_event"] is None


def test_news_replay_rejects_unsupported_arms_before_job_or_model_calls(monkeypatch):
    import pytest
    from astra_backend import strategy_replay, strategy_replay_jobs

    def version(key):
        return {"mode": key}

    monkeypatch.setattr(strategy_replay_jobs, "get_version", version)
    monkeypatch.setattr(strategy_replay, "get_version", version)
    for mode in ("candidate_portfolio_v3", "quant_pure"):
        for news, ids in (("compare", [mode]), ("context", ["llm_portfolio_v2", mode])):
            request = ReplayRequest(version_ids=ids, start="2026-05-29", end="2026-05-30", news_events=news)
            with pytest.raises(ValueError, match="PortfolioPlanV2"):
                strategy_replay_jobs.start_replay_job(request)
            with pytest.raises(ValueError, match="PortfolioPlanV2"):
                strategy_replay.run_strategy_replay(request, venue="okx", risk={}, progress=None)
