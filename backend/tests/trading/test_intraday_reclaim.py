"""Synthetic closed candles and offline model verdicts only."""

from decimal import Decimal

import pytest

from astra_backend.brain.intraday import (
    BAR_MS,
    PLAYBOOK,
    reclaim_signal,
    valid_reclaim_entry,
)
from astra_backend.brain.portfolio_allocator import allocate_portfolio_v3
from astra_backend.brain.veto import (
    build_v3_veto_prompts,
    extract_v3_custom_instruction,
)
from astra_backend.playbook_registry import effective_playbook_policy
from astra_backend.strategy_hub import (
    client_capabilities_payload,
    export_strategy_version,
    import_package,
    inspect_package,
)
from astra_backend.strategy_workbench import get_version
from scripts.factors.opportunity_bundle import build_opportunity_bundle

END = 1_800_000_000_000
IID = "SOL-USDT-SWAP"


def market(long=True):
    rows = [[END - (21 - i) * BAR_MS, 100, 100.5, 99.5, 100, 100] for i in range(20)]
    rows.append(
        [END - BAR_MS, 100, 100.8, 99.8, 100.6, 150]
        if long
        else [END - BAR_MS, 100, 100.2, 99.2, 99.4, 150]
    )
    return dict(
        instId=IID,
        name="SOL",
        precision=2,
        range_bars_15m=rows,
        price=rows[-1][4],
        bidPx=100.59 if long else 99.39,
        askPx=100.61 if long else 99.41,
        features_4h=dict(ema21_4h=102 if long else 98, ema55_4h=100, atr_4h=4),
        atr_1h=1.5,
        market_data_valid=True,
    )


@pytest.mark.parametrize("long", [True, False])
def test_closed_signal_and_second_quote_check(long):
    pkg = market(long)
    pkg["range_bars_15m"].append([END, 100, 150, 50, 70, 10000])
    sig = reclaim_signal(pkg, END)
    assert sig["action"] == ("BUY_LONG" if long else "SELL_SHORT")
    assert Decimal(sig["stop_loss_price"]) == Decimal("98.60" if long else "101.40")
    assert Decimal(sig["take_profit_price"]) == (105 if long else 95)
    guard = sig["evidence"]
    assert valid_reclaim_entry(guard, pkg, pkg["price"], long, END + 100)
    assert not valid_reclaim_entry(guard, pkg, pkg["price"], long, END + BAR_MS)
    assert not valid_reclaim_entry(guard, pkg, 100, long, END)
    assert not valid_reclaim_entry(guard, dict(pkg, askPx=101), pkg["price"], long, END)
    assert not valid_reclaim_entry(None, pkg, pkg["price"], long, END)


def test_reject_incomplete_or_unconfirmed():
    for override in [
        dict(market_data_valid=False),
        dict(features_4h={}),
        dict(price=101),
        dict(atr_1h=None),
        dict(bidPx=100),
        dict(askPx="nan"),
    ]:
        assert reclaim_signal({**market(), **override}, END) is None
    for idx, val in [(0, END), (5, 119), (4, 99), (2, 104)]:
        pkg = market()
        pkg["range_bars_15m"][-1][idx] = val
        assert reclaim_signal(pkg, END) is None


def test_starter_to_model_and_order(monkeypatch, tmp_path):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    starter = client_capabilities_payload()["starter_packages"][0]
    assert starter["payload"]["advisory_risk"]["ASTRA_MID_CONF_THRESHOLD"] > 70
    assert starter["payload"]["advisory_risk"]["ASTRA_HIGH_CONF_THRESHOLD"] > 82
    result = import_package(starter, actor="root")
    assert not result["activated"]
    version = get_version(result["imported_id"])
    exported = export_strategy_version(result["imported_id"])
    assert inspect_package(exported)["ok"]
    assert exported["compatibility"]["min_client_version"] == "1.7.2"
    assert exported["payload"]["suite"]["max_spread_bps"] == 8
    assert exported["metadata"]["timeframe"] == "15m"
    assert (
        exported["payload"]["prompt_instruction"]
        == starter["payload"]["prompt_instruction"]
    )
    pkg = market()
    legacy = effective_playbook_policy({}, root=tmp_path)
    assert legacy[PLAYBOOK]["disabled"]
    policy = effective_playbook_policy(version, root=tmp_path)
    bundle = build_opportunity_bundle([pkg], as_of_ms=END, playbook_policy=policy)
    assert [c.playbook for c in bundle.candidates] == [PLAYBOOK]
    system, user = build_v3_veto_prompts(
        bundle.candidates,
        [],
        [pkg],
        {},
        None,
        str(END),
        custom_instruction=extract_v3_custom_instruction(version),
    )
    assert "仅审查 trend_reclaim_15m" in system
    assert "volume_ratio_15m" in user and "close_strength" in user
    for verdict, weight in [("APPROVE", 0.5), ("REDUCE", 0.25), ("VETO", 0)]:
        out = allocate_portfolio_v3(
            bundle=bundle,
            packages=[pkg],
            equity_usdt=10000,
            risk={"min_rr": 1.6, "max_rr": 3.5},
            instrument_specs={"SOL": {"lotSz": 0.01, "ctVal": 1, "minSz": 0.01}},
            playbook_policy=policy,
            veto_reviews={IID: {"verdict": verdict}},
        )
        if weight:
            assert out["orders"], out
            decision = out["decisions"][IID]
            assert decision["execution_style"] == "market_ioc"
            assert decision["risk_weight_r"] == weight
            assert decision["reclaim_guard"]["closed_at_ms"] == END
        else:
            assert not out["orders"]


def test_suite_roundtrip_score_spread_and_routing(monkeypatch, tmp_path):
    from astra_backend.strategy_hub import ImportOptions
    from astra_backend.strategy_workbench import OnlineStrategyDraft, freeze_draft, save_version
    from astra_backend.strategy_workbench_risk import resolve_version_risk_dict

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    version = save_version(freeze_draft(OnlineStrategyDraft(
        name="Suite tests", mode="quant_pure", playbook_overrides={PLAYBOOK: "canary"},
        risk_overrides={"ASTRA_LIMIT_ORDER_TTL_MINUTES": 20},
        suite={"routing": "maker_only", "max_spread_bps": 4, "weights": {PLAYBOOK: 0.5},
               "min_score": 75, "long": [
                   {"feature": "ema21_4h", "op": ">", "value": "ema55_4h", "weight": 3},
                   {"feature": "rsi_4h", "op": "<", "value": 40, "weight": 1},
               ]},
    )))
    packet = export_strategy_version(version["id"], include_advisory_risk=True)
    assert inspect_package(packet)["ok"]
    imported = import_package(packet, ImportOptions(apply_advisory_risk=True))
    assert not imported["activated"]
    frozen = get_version(imported["imported_id"])
    assert frozen["suite"] == version["suite"]
    policy = effective_playbook_policy(frozen, root=tmp_path)
    assert policy[PLAYBOOK]["risk_multiplier"] == 0.25
    risk, _ = resolve_version_risk_dict({}, frozen)
    assert risk["suite_ttl_minutes"] == 20
    pkg = market()
    bundle = build_opportunity_bundle([pkg], as_of_ms=END, playbook_policy=policy)

    def plan():
        return allocate_portfolio_v3(
            bundle=bundle, packages=[pkg], equity_usdt=10000, timestamp_ms=END,
            risk={**risk, "min_rr": 1.6, "max_rr": 3.5}, playbook_policy=policy,
            instrument_specs={"SOL": {"lotSz": 0.01, "ctVal": 1, "minSz": 0.01}},
        )

    assert plan()["funnel"][0]["reject_code"] == "factor_score"
    pkg["features_4h"]["rsi_4h"] = 52
    decision = plan()
    assert decision["orders"][0]["order_type"] == "post_only"
    assert decision["orders"][0]["expires_at_ms"] == END + 1_200_000
    assert decision["decisions"][IID]["suite_quote"] == {"max_spread_bps": 4, "maker_only": True}
    pkg["askPx"] = 101
    assert plan()["funnel"][0]["reject_code"] == "quote_limit"
    pkg["askPx"] = 100.61
    pkg["features_4h"]["ema21_4h"] = 99
    assert not plan()["orders"]
