from unittest.mock import Mock

import pytest

from astra_backend.sandbox.adapter import SandboxExchangeAdapter
from astra_backend.sandbox.data_warehouse import MarketReplayWarehouse
from astra_backend.shadow_matching import advance_shadow_market, load_trade_minutes
from astra_backend.shadow_report import _adapter_report_summary

M = 60_000
T = 1_798_617_720_000
SYMBOL = "BTC-USDT-SWAP"


def pending(symbol=SYMBOL, *, expiry=T + 3 * M + 500):
    adapter = SandboxExchangeAdapter()
    adapter.step({symbol: dict(ts_ms=T + 500, close=101)})
    adapter.place_order(symbol=symbol, side="buy", contracts=1, price=100,
                        strict_limit_fill=True, expires_at_ms=expiry)
    session = dict(last_step_at_ms=T + 500, adapter_state=adapter.export_state())
    return adapter, session


def step(adapter, session, wh, now=T + 4 * M, venue="okx", iid=SYMBOL, online=False):
    snapshot = {iid: dict(ts_ms=now, open=102, high=103, low=80, close=102)}
    arm = _adapter_report_summary(session)
    data = load_trade_minutes([arm, arm], [iid, iid], now, venue, wh, online=online)
    return advance_shadow_market(adapter, session, now, snapshot, data)


@pytest.mark.parametrize("venue,symbol", [("okx", SYMBOL), ("binance", "BTCUSDT"), ("gate", "BTC_USDT")])
def test_intraperiod_cross_with_recovered_price_fills_before_expiry(tmp_path, venue, symbol):
    wh = MarketReplayWarehouse(tmp_path / "bars.db")
    wh.ingest_candles(venue, symbol, "1m", [[T + i * M, 101, 102, 99 if i == 2 else 101, 101] for i in range(4)])
    adapter, session = pending(symbol)
    assert not step(adapter, session, wh, venue=venue, iid=symbol)
    assert len(adapter.positions()) == 1
    assert session["minute_bars_replayed"] == 3
    assert not adapter.export_state()["open_orders"]


def test_no_preorder_touch_straddling_expiry_or_coarse_bar_fill(tmp_path):
    wh = MarketReplayWarehouse(tmp_path / "bars.db")
    wh.ingest_candles("okx", SYMBOL, "1m", [[T + i * M, 101, 102, low, 101]
                                           for i, low in enumerate([90, 100, 100, 90, 90])])
    adapter, session = pending()
    assert not step(adapter, session, wh)
    assert not adapter.positions()
    assert not adapter.export_state()["open_orders"]


def test_missing_prefix_and_unclosed_bars_are_not_bridged(tmp_path, monkeypatch):
    wh = MarketReplayWarehouse(tmp_path / "bars.db")
    adapter, session = pending()
    rows = [[T + M, 101, 103, "NaN", 101, 0], [T + 2 * M, 101, 102, 90, 101, 0]]
    fetch = Mock(return_value=rows)
    monkeypatch.setattr("scripts.market_data_service.fetch_candles", fetch)
    monkeypatch.setattr("astra_backend.shadow_matching.active_venue", lambda: "okx")
    assert step(adapter, session, wh, online=True)
    fetch.assert_called_once_with(SYMBOL, bar="1m", limit=62, timeout=3.0)
    assert not adapter.positions()
    assert session["minute_bars_replayed"] == 0 and session["minute_gaps"] == 1
    adapter, session = pending()
    rows[0][3] = 101
    assert not step(adapter, session, wh, now=T + 2 * M + 500, online=True)
    assert not adapter.positions()
    assert session["minute_bars_replayed"] == 1
    assert adapter.export_state()["open_orders"]


def test_no_other_venue_fetch_or_warehouse_leak(tmp_path, monkeypatch):
    wh = MarketReplayWarehouse(tmp_path / "bars.db")
    wh.ingest_candles("gate", SYMBOL, "1m", [[T + M, 101, 102, 90, 101]])
    adapter, session = pending()
    fetch = Mock()
    monkeypatch.setattr("scripts.market_data_service.fetch_candles", fetch)
    monkeypatch.setattr("astra_backend.shadow_matching.active_venue", lambda: "gate")
    assert step(adapter, session, wh, online=True)
    fetch.assert_not_called()
    assert not adapter.positions()


def test_mid_minute_snapshot_does_not_drop_a_resting_orders_next_cross(tmp_path):
    wh = MarketReplayWarehouse(tmp_path / "bars.db")
    wh.ingest_candles("okx", SYMBOL, "1m", [[T + M, 101, 102, 101, 101], [T + 2 * M, 101, 102, 99, 101]])
    adapter, session = pending()
    mid = T + 2 * M + 4_000
    assert not step(adapter, session, wh, now=mid)
    assert not adapter.positions()
    session.update(last_step_at_ms=mid, adapter_state=adapter.export_state())
    assert not step(adapter, session, wh, now=T + 3 * M)
    assert len(adapter.positions()) == 1
    assert session["minute_bars_replayed"] == 2
    assert adapter.positions()[0]["opened_ts_ms"] == T + 3 * M - 1
