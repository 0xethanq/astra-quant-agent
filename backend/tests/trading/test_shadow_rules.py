"""B/C simulation rules use full closed evidence and never loosen a stop."""
from decimal import Decimal as D

import pytest

from astra_backend.sandbox.adapter import SandboxExchangeAdapter
from astra_backend.sandbox.data_warehouse import MarketReplayWarehouse
from astra_backend.shadow_matching import advance_shadow_market, load_trade_minutes
from astra_backend.shadow_report import _adapter_report_summary
from astra_backend.shadow_rules import QUARTER, confirm_pullbacks, lock_price

T = 1_800_000_000_000
M = 60_000
IID = "BTC-USDT-SWAP"


@pytest.mark.parametrize("move,locked", [
    ("7.49", None), ("7.50", "0.30"), ("12", "4"), ("18", "9"), ("25", "15"), ("29", "19"),
])
@pytest.mark.parametrize("sign", [1, -1])
def test_lock_staircase(sign, move, locked):
    price = lock_price(100, 100 - 10 * sign, 100 + sign * D(move), ".1", long=sign == 1)
    assert price == (None if locked is None else 100 + sign * D(locked))


@pytest.mark.parametrize("missing,stronger", [(False, False), (True, False), (False, True)])
def test_lock_on_mark_close_only_and_never_retroactive(tmp_path, missing, stronger):
    wh = MarketReplayWarehouse(tmp_path / "bars.db")
    adapter = SandboxExchangeAdapter(instrument_specs={"BTC": {"tickSz": "0.1"}}, slippage=0)
    adapter.step({IID: dict(ts_ms=T, close=100)})
    adapter.place_order(IID, "buy", 1, order_type="market", atr=2, exit_policy="shadow_lock", attached_sl_px=90, attached_tp_px=130)
    adapter.step({IID: dict(ts_ms=T + 1, close=104)})
    if stronger:
        assert adapter.amend_protection(IID, "long", sl_px=101, tighten_only=True)
    session = dict(last_step_at_ms=T + 1, adapter_state=adapter.export_state())
    arm = _adapter_report_summary(session)
    # A higher trade close must never manufacture 1.8R protection.
    wh.ingest_candles("okx", IID, "1m", [[T + i*M, 105, 119, 104, 119] for i in range(1, 6)])
    marks = [[T + i*M, 105, 119, 104, 118] for i in range(1, 4)]
    if not missing:
        marks.append([T + 4*M, 105, 109, 102 if stronger else 99, 108])
    marks.append([T + 5*M, 108, 109, 98, 99])
    wh.ingest_candles("okx-mark", IID, "1m", marks)
    now = T + 5*M
    def data(mark):
        return load_trade_minutes([arm], [IID], now, "okx", wh, marks=mark)
    gap = advance_shadow_market(adapter, session, now, {IID: dict(ts_ms=now, close=108)},
                                data(False), marks=data(True))
    assert gap == missing
    assert len(adapter.positions()) == 1
    assert session.get("lock_count", 0) == int(not missing and not stronger)
    assert D(str(adapter.list_protective_orders(IID)[0]["sl_trigger_px"])) == (
        101 if stronger else 90 if missing else D("100.3")
    )
    session.update(last_step_at_ms=now, adapter_state=adapter.export_state())
    arm = _adapter_report_summary(session)
    now += M
    advance_shadow_market(adapter, session, now, {IID: dict(ts_ms=now, close=107)}, data(False), marks=data(True))
    assert bool(adapter.positions()) == missing


def _trial(watches, now, rows, *, short=False, net="1.6", flow=0, price=100):
    decision = dict(action="SELL_SHORT" if short else "BUY_LONG", playbook="trend_continuation",
                    execution_style="pullback_limit", entry_price=price, net_rr_after_cost=net,
                    stop_loss_price=110 if short else 90, take_profit_price=80 if short else 120)
    pkg = dict(instId=IID, range_bars_15m=rows, volume_money_flow={"cvd_5m_usd": flow})
    return confirm_pullbacks({"decisions": {IID: decision}}, [pkg], watches, now_ms=now,
                             min_rr="1.4", quotes={IID: {"adjusted": str(price)}})


@pytest.mark.parametrize("short", [False, True])
def test_watch_requires_two_votes_fresh_price_and_net_rr(short):
    bars = [[T - QUARTER, 101, 104, 96, 101, 1], [T, 100, 103, 97, 99 if short else 101, 1]]
    for net in ("1.39", "1.4"):
        watch = {}
        plan, _ = _trial(watch, T, bars, short=short)
        assert plan["decisions"][IID]["action"] == "WAIT"
        _, audit = _trial(watch, T + QUARTER - 1, bars, short=short)
        assert audit[IID]["result"] == "await_close"
        plan, audit = _trial(watch, T + QUARTER, bars, short=short, price=101, net=net)
        assert audit[IID]["votes"] == ["reclaim", "structure"]
        assert not watch
        d = plan["decisions"][IID]
        if net == "1.39":
            assert d["action"] == "WAIT" and audit[IID]["result"] == "net_rr"
        else:
            assert d["entry_price"] == 101 and d["action"] == ("SELL_SHORT" if short else "BUY_LONG")


def test_watch_gaps_invalidation_timeout_and_too_few_votes():
    prev = [T - QUARTER, 101, 102, 100, 101, 1]
    for bar, reason in [(None, "missing_bars"), ([T, 101, 102, 89, 101, 1], "invalidated"),
                        ([T, 101, 102, 99, 101, 1], "await_votes"),
                        ([T, 101, 103, 101, 102, 1], "await_touch")]:
        watch = {}
        _trial(watch, T, [])
        rows = [prev, bar] if bar else [prev]
        plan, audit = _trial(watch, T + QUARTER, rows)
        assert plan["decisions"][IID]["action"] == "WAIT"
        assert audit[IID]["result"] == reason
        _, audit = _trial(watch, T + 4*QUARTER + 1, rows, flow=10)
        assert audit[IID]["result"] == "watch"
