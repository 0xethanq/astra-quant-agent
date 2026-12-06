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
