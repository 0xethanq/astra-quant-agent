"""Milestone 3 regression suite: market_data bus, WS depth/hot-reload, smart amend & L2 liquidity gate."""
from __future__ import annotations

import json
import threading
import time
from unittest.mock import MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# 1. Unified HTTP pool & cross-process locked Rubik TTL cache + rate slot
# ---------------------------------------------------------------------------

def test_http_pool_reuses_session_and_retries_429():
    from astra_backend.market_data.http_pool import fetch_json, get_pooled_session, reset_http_pool

    reset_http_pool()
    s1 = get_pooled_session(proxy_url="")
    s2 = get_pooled_session(proxy_url="")
    assert s1 is s2

    s_proxy = get_pooled_session(proxy_url="http://127.0.0.1:7890")
    assert s_proxy is not s1
    assert s_proxy.proxies.get("https") == "http://127.0.0.1:7890"

    resp_429 = MagicMock(status_code=429, headers={"Retry-After": "0.01"})
    resp_ok = MagicMock(status_code=200, headers={})
    resp_ok.json.return_value = {"code": "0", "data": [{"ok": True}]}
    fake_sess = MagicMock()
    fake_sess.get.side_effect = [resp_429, resp_ok]

    out = fetch_json("https://example.invalid/test", session=fake_sess, max_429_retries=2)
    assert out == {"code": "0", "data": [{"ok": True}]}
    assert fake_sess.get.call_count == 2
    reset_http_pool()


def test_rubik_cache_merges_without_lost_updates_and_rate_slot_paces(tmp_path):
    from astra_backend.market_data.rubik_cache import (
        acquire_cross_process_rate_slot,
        load_ttl_cache_locked,
        merge_and_save_ttl_cache_locked,
    )

    cache_path = str(tmp_path / "rubik_cache.json")
    now = 1_700_000_000.0
    assert merge_and_save_ttl_cache_locked(cache_path, {"k1": (now, {"v": 1})}, now=now) is True
    assert merge_and_save_ttl_cache_locked(cache_path, {"k2": (now + 1.0, {"v": 2})}, now=now + 1.0) is True

    loaded = load_ttl_cache_locked(cache_path, now=now + 2.0)
    assert set(loaded.keys()) == {"k1", "k2"}
    assert loaded["k1"][1] == {"v": 1}
    assert loaded["k2"][1] == {"v": 2}

    slot_file = str(tmp_path / "rubik_slot.json")
    slept = []
    clock = [1000.0]

    def _now():
        return clock[0]

    def _sleep(sec):
        slept.append(sec)
        clock[0] += sec

    w1 = acquire_cross_process_rate_slot(slot_file, min_interval_s=0.4, sleep_fn=_sleep, now_fn=_now)
    w2 = acquire_cross_process_rate_slot(slot_file, min_interval_s=0.4, sleep_fn=_sleep, now_fn=_now)
    assert w1 == pytest.approx(0.0)
    assert w2 == pytest.approx(0.4)
    assert slept == [pytest.approx(0.4)]


# ---------------------------------------------------------------------------
# 2. Factor snapshot enrichment & 4-state regime flip bridging
# ---------------------------------------------------------------------------

def test_snapshot_schema_enriches_triggers_and_bridges_4state_regime_flip():
    from astra_backend.market_data.snapshot_schema import enrich_trigger_fields, normalize_regime_direction
    from scripts.factors.opportunity_bundle import OpportunityBundle, OpportunityCandidate, evaluate_position_reeval

    bars_15m = [[1700000000000, 100.0, 104.0, 99.5, 103.5]]
    # 25 monotonically rising 1H closes => BULLISH structure_1h + rolling bb_width_history
    bars_1h = [[1700000000000 + i * 3600_000, 100 + i, 101 + i, 99 + i, 100.5 + i] for i in range(25)]
    entry = {"instId": "BTC-USDT-SWAP", "price": 124.5}
    enrich_trigger_fields(entry, bars_15m=bars_15m, bars_1h=bars_1h)

    assert entry["chg_15m_pct"] == pytest.approx(3.5)
    assert entry["ret_1h_pct"] > 0
    assert entry["structure_1h"] == "BULLISH"
    assert isinstance(entry["bb_width_history"], list) and len(entry["bb_width_history"]) >= 5

    # Verify 4-state regime bridging works in OpportunityBundle position reeval
    assert normalize_regime_direction("TREND_EXPANSION", macro_4h_regime="4H_MACRO_BEAR") == "BEAR"
    assert normalize_regime_direction("BULL_TREND") == "BULL"

    opp_cand = OpportunityCandidate(
        candidate_id="c1",
        inst_id="BTC-USDT-SWAP",
        name="BTC",
        playbook="breakout_4h",
        direction="SELL_SHORT",
        timeframe="4H",
        entry_price=100.0,
        invalidation_price=104.0,
        target_price=88.0,
        expected_gross_edge_bps=1200.0,
        cost_bps=16.0,
        expected_net_edge_bps=1184.0,
        net_rr_after_cost=2.9,
        confidence=84.0,
        hold_horizon_hours=24.0,
        structure_state="4h_bear_break",
    )
    bundle = OpportunityBundle(as_of_ms=1700000000000, candidates=(opp_cand,), shadow_candidates=(), reevals=())
    reeval = evaluate_position_reeval(
        position={
            "instId": "BTC-USDT-SWAP",
            "side": "long",
            "entry_regime": "BULL_TREND",
            "current_regime": "TREND_EXPANSION",
            "macro_4h_regime": "4H_MACRO_BEAR",
            "entry_price": 102.0,
            "mark_price": 100.0,
        },
        bundle=bundle,
        round_trip_cost_bps=16.0,
    )
    assert reeval.thesis_intact is False
    assert reeval.recommended_action in ("CLOSE_THESIS_INVALIDATED", "REVERSE_AFTER_CLOSE")


# ---------------------------------------------------------------------------
# 3. WS sidecar L2 depth parsing, Binance depth5 & pool hot-reload
# ---------------------------------------------------------------------------

def test_market_stream_binance_depth5_and_l2_depth_usdt():
    from scripts import market_stream as ms

    url = ms.stream_url("binance", "BTC-USDT-SWAP", symbols=("BTC-USDT-SWAP",))
    assert "btcusdt@depth5@500ms" in url

    frame = json.dumps({
        "stream": "btcusdt@depth5@500ms",
        "data": {
            "e": "depthUpdate",
            "E": 1700000000000,
            "s": "BTCUSDT",
            "b": [["60000.0", "1.5"], ["59990.0", "2.0"]],
            "a": [["60006.0", "1.0"], ["60012.0", "3.0"]],
        },
    })
    parsed = ms.parse_frame("binance", frame, now_ms=1700000000100)
    assert parsed["error"] is None
    assert len(parsed["ticks"]) == 1
    buf = ms.TickBuffer()
    buf.put(parsed["ticks"][0])
    lp = buf.latest_prices()["BTCUSDT"]
    assert lp["bid"] == pytest.approx(60000.0)
    assert lp["ask"] == pytest.approx(60006.0)
    assert lp["spread_bps"] == pytest.approx(1.0)
    assert lp["bid_depth_usdt"] == pytest.approx(60000.0 * 1.5 + 59990.0 * 2.0)
    assert lp["ask_depth_usdt"] == pytest.approx(60006.0 * 1.0 + 60012.0 * 3.0)


def test_market_stream_hot_reloads_when_instrument_pool_mtime_changes(tmp_path):
    from scripts import instrument_pool, market_stream as ms

    pool_file = tmp_path / "instrument_pool.json"
    pool_file.write_text("[]", encoding="utf-8")
    connected_urls = []
    stop_evt = threading.Event()
    call_idx = [0]

    class _FakeWS:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def send(self, _msg):
            return None

        def recv(self, timeout=1.0):
            call_idx[0] += 1
            if call_idx[0] == 1:
                # Bump pool_file mtime to trigger hot-reload reconnect on next loop tick!
                time.sleep(0.02)
                pool_file.write_text('[{"instId": "ETH-USDT-SWAP"}]', encoding="utf-8")
                raise TimeoutError()
            stop_evt.set()
            raise TimeoutError()

    def _connect(url, **_kw):
        connected_urls.append(url)
        return _FakeWS()

    with (
        patch.object(instrument_pool, "POOL_FILE", str(pool_file)),
        patch.object(ms, "_resolve_pool_symbols", side_effect=[("BTCUSDT",), ("ETHUSDT",)]),
    ):
        ms.run_stream_sidecar(
            venue="binance",
            symbols=None,
            stop_event=stop_evt,
            connect_factory=_connect,
            max_reconnects=3,
            recv_timeout_s=0.05,
        )
    assert len(connected_urls) == 2
    assert "btcusdt@" in connected_urls[0]
    assert "ethusdt@" in connected_urls[1]


# ---------------------------------------------------------------------------
# 4. Watchdog WS proximity hits surfacing
# ---------------------------------------------------------------------------

def test_protection_watchdog_surfaces_ws_proximity_hits(tmp_path):
    from scripts.protection_watchdog import run_protection_watchdog

    tracker_path = tmp_path / "position_trackers.json"
    tracker_path.write_text(json.dumps({
        "BTC-USDT-SWAP_long": {
            "instId": "BTC-USDT-SWAP",
            "side": "long",
            "trailingStopPx": 59900.0,
            "scale_out_tp": 62000.0,
        }
    }), encoding="utf-8")
    ws_path = tmp_path / "market_stream_health.json"
    ws_path.write_text(json.dumps({
        "latest_prices": {
            "BTC-USDT-SWAP": {"mark": 60000.0, "ts_ms": int(time.time() * 1000)}
        }
    }), encoding="utf-8")

    fake_rest = MagicMock()
    fake_rest.positions.return_value = []
    fake_rest.pending_algo_orders.return_value = []

    rep = run_protection_watchdog(
        okx_rest_mod=fake_rest,
        state_path=tmp_path / "watchdog_state.json",
        tracker_path=tracker_path,
    )
    assert len(rep["ws_proximity_hits"]) == 1
    assert rep["ws_proximity_hits"][0]["boundary"] == "sl"


# ---------------------------------------------------------------------------
# 5. Smart Amend repricing & L2 Liquidity Impact Gate
# ---------------------------------------------------------------------------

def test_smart_amend_candidate_reprices_within_constraints_and_order_lifecycle_uses_it(monkeypatch):
    from astra_backend.execution.smart_amend import evaluate_smart_amend_candidate
    from scripts.trader.order_lifecycle import cancel_expired_or_drifted_limit_orders

    # Safe buy repricing: order=100, bid=101, ask=101.2, sl=97, tp=110 -> new_px=101, rr=(9/4)=2.25 >= 1.35
    dec = evaluate_smart_amend_candidate(
        side="buy", order_px=100.0, cur_px=101.1, bid_px=101.0, ask_px=101.2,
        stop_loss_px=97.0, take_profit_px=110.0, atr_val=1.5, tick_size=0.1,
        reprice_count=0, max_reprices=2, post_only=True,
    )
    assert dec.should_amend is True
    assert dec.new_price == pytest.approx(101.0)
    assert dec.new_rr == pytest.approx(2.25)

    # Blocked when max_reprices reached
    dec_max = evaluate_smart_amend_candidate(
        side="buy", order_px=100.0, cur_px=101.1, bid_px=101.0, ask_px=101.2,
        stop_loss_px=97.0, take_profit_px=110.0, atr_val=1.5, tick_size=0.1,
        reprice_count=2, max_reprices=2, post_only=True,
    )
    assert dec_max.should_amend is False and dec_max.reason == "max_reprices_reached"

    # Integration through cancel_expired_or_drifted_limit_orders with ASTRA_SMART_AMEND_ENABLED=1
    monkeypatch.setenv("ASTRA_SMART_AMEND_ENABLED", "1")
    monkeypatch.setenv("ASTRA_SMART_AMEND_MAX_REPRICES", "2")
    fake_rest = MagicMock()
    fake_rest.pending_orders.return_value = [{
        "instId": "BTC-USDT-SWAP",
        "ordId": "ord-99",
        "side": "buy",
        "state": "live",
        "ordType": "post_only",
        "px": "100.0",
        "cTime": str(int(time.time() * 1000)),
    }]
    actions = []
    with patch("scripts.trader.brackets.instrument_price_tick", return_value=0.1):
        cancelled = cancel_expired_or_drifted_limit_orders(
            all_factors=[{"instId": "BTC-USDT-SWAP", "price": 102.0, "bid": 101.8, "ask": 102.0, "atr": 1.0}],
            okx_rest=fake_rest,
            executed_actions=actions,
            open_intents=[{
                "instId": "BTC-USDT-SWAP",
                "side": "buy",
                "entry_plan": {
                    "account": "acct1",
                    "order_id": "ord-99",
                    "stop_loss": 97.0,
                    "take_profit": 112.0,
                },
            }],
            account="acct1",
            ttl_minutes=90.0,
            drift_atr=1.5,
        )
    assert cancelled == []
    fake_rest.amend_order.assert_called_once_with("BTC-USDT-SWAP", "ord-99", new_px=101.8)
    fake_rest.cancel_order.assert_not_called()
    assert any("智能追价改单" in a for a in actions)


def test_l2_liquidity_impact_gate_blocks_thin_book_and_wide_spread():
    from astra_backend.execution.smart_amend import check_l2_liquidity_impact

    # Wide spread blocked
    r_spread = check_l2_liquidity_impact(
        order_notional_usdt=1000.0,
        side="buy",
        depth_snapshot={"ask_depth_usdt": 50_000.0, "spread_bps": 35.0},
        max_spread_bps=25.0,
    )
    assert r_spread.ok is False and "l2_spread_too_wide" in r_spread.reason

    # Thin book blocked (ask depth 2000 < 3x * 1000)
    r_thin = check_l2_liquidity_impact(
        order_notional_usdt=1000.0,
        side="buy",
        depth_snapshot={"ask_depth_usdt": 2000.0, "spread_bps": 4.0},
        min_depth_coverage_ratio=3.0,
    )
    assert r_thin.ok is False and "l2_depth_insufficient" in r_thin.reason

    # Healthy book allowed
    r_ok = check_l2_liquidity_impact(
        order_notional_usdt=1000.0,
        side="buy",
        depth_snapshot={"ask_depth_usdt": 10_000.0, "spread_bps": 3.0},
        min_depth_coverage_ratio=3.0,
    )
    assert r_ok.ok is True and r_ok.coverage_ratio == pytest.approx(10.0)
