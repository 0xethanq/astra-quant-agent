from astra_backend.council.consensus import trace_votes


def test_trace_votes_only_for_unambiguous_market():
    counts = {"BUY_LONG": 2, "SELL_SHORT": 1, "WAIT": 0}
    symbols = {"BTCUSDT": {"actions_count": {**counts, "content": "private"}}}
    output = {"consensus_metrics": {"by_symbol": symbols}}
    assert trace_votes(output, "BTC-USDT-SWAP") == counts
    assert trace_votes(output, "ETHUSDT") is None
    assert trace_votes({}, "BTCUSDT") is None
    symbols["BTCUSDT"]["actions_count"]["WAIT"] = -1
    assert trace_votes(output, "BTCUSDT") is None
    symbols.update({"BTCUSDT": {"actions_count": counts}, "BTC_USDT": {"actions_count": counts}})
    assert trace_votes(output, "BTCUSDT") is None
