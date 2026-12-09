"""Unit tests for v9.5 E7: multi-venue WS sidecar, latest_prices persistence, and sentinel/watchdog advisory hooks."""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import market_stream as ms
from scripts.protection_watchdog import check_ws_protection_proximity
from scripts.trader.trigger_scanner import scan_factor_triggers


GATE_ACK = json.dumps({
    "time": 1789893869,
    "time_ms": 1789893869774,
    "channel": "futures.tickers",
    "event": "subscribe",
    "payload": ["BTC_USDT"],
    "result": {"status": "success"},
})
GATE_TICK = json.dumps({
    "time": 1789893869,
    "time_ms": 1789893869795,
    "channel": "futures.tickers",
    "event": "update",
    "result": [{
        "contract": "BTC_USDT",
        "last": "80236.0",
        "mark_price": "80237.1",
        "highest_bid": "80235.5",
        "lowest_ask": "80236.5",
        "time_ms": 1789893869795,
    }],
})
GATE_REJECT = json.dumps({
    "channel": "futures.tickers",
    "event": "subscribe",
    "error": {"code": 2, "message": "Unknown channel"},
    "result": {"status": "fail"},
})
BINANCE_COMBINED_MINI = json.dumps({
    "stream": "btcusdt@miniTicker",
    "data": {"e": "24hrMiniTicker", "E": 1789893896000, "s": "BTCUSDT", "c": "80230.5"},
})
BINANCE_COMBINED_MARK = json.dumps({
    "stream": "btcusdt@markPrice@1s",
    "data": {"e": "markPriceUpdate", "E": 1789893896500, "s": "BTCUSDT", "p": "80231.2"},
})


def test_multi_venue_symbol_url_and_subscribe():
    assert ms.venue_symbol("okx", "BTCUSDT") == "BTC-USDT-SWAP"
    assert ms.venue_symbol("gate", "BTC-USDT-SWAP") == "BTC_USDT"
    assert ms.venue_symbol("binance", "ETH-USDT-SWAP") == "ETHUSDT"

    bn_url = ms.stream_url("binance", "BTC-USDT-SWAP", symbols=("BTC-USDT-SWAP", "ETH-USDT-SWAP"))
    assert "wss://fstream.binance.com/stream?streams=" in bn_url
    assert "btcusdt@miniTicker" in bn_url
    assert "ethusdt@markPrice@1s" in bn_url
    assert ms.subscribe_payload("binance", "BTCUSDT") is None

    gate_pl = ms.subscribe_payload("gate", "BTC_USDT")
    assert gate_pl is not None and gate_pl["channel"] == "futures.tickers" and gate_pl["payload"] == ["BTC_USDT"]


def test_gate_and_binance_frame_parsing():
    ack = ms.parse_frame("gate", GATE_ACK)
    assert ack["ticks"] == [] and ack["error"] is None and "subscribe" in str(ack["control"])

    rej = ms.parse_frame("gate", GATE_REJECT)
    assert rej["ticks"] == [] and rej["error"]

    gt = ms.parse_frame("gate", GATE_TICK, now_ms=1789893869800)
    assert len(gt["ticks"]) == 1
    assert gt["ticks"][0]["symbol"] == "BTC_USDT"
    assert gt["ticks"][0]["price"] == 80236.0
    assert gt["ticks"][0]["mark"] == 80237.1

    bm = ms.parse_frame("binance", BINANCE_COMBINED_MINI, now_ms=1789893896100)
    assert len(bm["ticks"]) == 1 and bm["ticks"][0]["symbol"] == "BTCUSDT" and bm["ticks"][0]["price"] == 80230.5

    bmk = ms.parse_frame("binance", BINANCE_COMBINED_MARK, now_ms=1789893896600)
    assert len(bmk["ticks"]) == 1 and bmk["ticks"][0]["kind"] == "mark" and bmk["ticks"][0]["mark"] == 80231.2


def test_sidecar_writes_latest_prices_and_freshness_helpers(tmp_path: Path):
    snap_path = tmp_path / "market_stream_health.json"
    stop_ev = threading.Event()
    frames = [GATE_ACK, GATE_TICK]
    sent: list[str] = []

    class FakeWS:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def send(self, msg: str):
            sent.append(msg)

        def recv(self, timeout=2.0):
            if frames:
                return frames.pop(0)
            stop_ev.set()
            raise TimeoutError()

    now_ms = 1_789_893_870_000
    snap = ms.run_stream_sidecar(
        venue="gate",
        symbols=("BTC-USDT-SWAP",),
        snapshot_path=str(snap_path),
        stop_event=stop_ev,
        connect_factory=lambda url, **kw: FakeWS(),
        max_reconnects=0,
        flush_interval_s=0.0,
        now=lambda: now_ms,
    )
    assert sent and "futures.tickers" in sent[0]
    assert "BTC_USDT" in snap["latest_prices"]
    assert snap["latest_prices"]["BTC_USDT"]["last"] == 80236.0

    # Fresh read succeeds
    fresh = ms.read_fresh_stream_prices(max_age_s=30.0, path=str(snap_path), now_ms=now_ms + 5000)
    assert fresh["BTC_USDT"]["last"] == 80236.0

    # Stale read falls back cleanly to empty dict
    stale = ms.read_fresh_stream_prices(max_age_s=30.0, path=str(snap_path), now_ms=now_ms + 60_000)
    assert stale == {}

    # Missing file falls back cleanly to empty dict
    assert ms.read_fresh_stream_prices(path=str(tmp_path / "missing.json")) == {}


def test_sentinel_trigger_scanner_consumes_ws_advisory():
    snapshot = {
        "instruments": [
            {
                "instId": "BTC-USDT-SWAP",
                "price": 100000.0,
                "market_regime": "RANGE_CHOP",
                "trend_momentum": {"macro_4h_regime": "BULL", "ret_1h_pct": 0.2, "chg_15m_pct": 0.1},
                "volatility_channel": {"atr_1h_pct": 1.0},
            }
        ]
    }
    # Without WS: no trigger
    res_rest = scan_factor_triggers(snapshot, now_ts=1_700_000_000.0)
    assert res_rest["should_wake"] is False

    # With WS sub-minute jump (+2.5% vs REST 100000): triggers shock_move_detected
    res_ws = scan_factor_triggers(
        snapshot,
        now_ts=1_700_000_000.0,
        ws_prices={"BTC-USDT-SWAP": {"last": 102500.0, "ts_ms": 1_700_000_000_000}},
    )
    assert res_ws["should_wake"] is True
    assert any(t["type"] == "shock_move_detected" for t in res_ws["triggers"])

    # With WS flash alert: triggers ws_stream_alert
    res_alert = scan_factor_triggers(
        snapshot,
        now_ts=1_700_000_000.0,
        ws_alerts=[{"type": "btc_flash_crash", "symbol": "BTC-USDT-SWAP", "detail": "BTC -5.2% in 60s"}],
    )
    assert res_alert["should_wake"] is True
    assert any(t["type"] == "ws_stream_alert" for t in res_alert["triggers"])


def test_protection_watchdog_ws_proximity_check():
    trackers = {
        "BTC-USDT-SWAP_long": {
            "instId": "BTC-USDT-SWAP",
            "posSide": "long",
            "initialStopPx": 98000.0,
            "takeProfitPx": 105000.0,
        }
    }
    # Far from SL/TP -> empty
    assert check_ws_protection_proximity(trackers, {"BTC-USDT-SWAP": {"last": 101000.0}}, threshold_pct=0.35) == []

    # Within 0.2% of SL -> triggers early REST watchdog wakeup
    hits = check_ws_protection_proximity(trackers, {"BTC-USDT-SWAP": {"last": 98200.0}}, threshold_pct=0.35)
    assert len(hits) == 1
    assert hits[0]["boundary"] == "sl"

    # Within 0.2% of TP -> triggers early REST watchdog wakeup
    hits_tp = check_ws_protection_proximity(trackers, {"BTC-USDT-SWAP": {"last": 104800.0}}, threshold_pct=0.35)
    assert len(hits_tp) == 1
    assert hits_tp[0]["boundary"] == "tp"
