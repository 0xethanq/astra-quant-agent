"""Unit tests verifying V3 strategy custom prompt instructions flow into live, replay, and shadow veto prompts."""
from __future__ import annotations

import json

from astra_backend.brain.veto import (
    build_v3_veto_prompts,
    extract_v3_custom_instruction,
    parse_v3_veto_response,
)


def test_extract_v3_custom_instruction_merges_override_and_snapshot_within_budget() -> None:
    version = {
        "prompt_override": "Prefer VETO when funding rate > 0.08% and 14D return > 40%.",
        "prompt_snapshot": {
            "trading_system": "Always protect capital during extreme volatility spikes.",
        },
    }
    text = extract_v3_custom_instruction(version)
    assert "Prefer VETO when funding rate > 0.08%" in text
    assert "Always protect capital during extreme volatility spikes." in text

    # Duplicate content in snapshot should not be repeated
    dup_version = {
        "prompt_override": "Protect capital first.",
        "prompt_snapshot": {"trading_system": "Protect capital first."},
    }
    assert extract_v3_custom_instruction(dup_version) == "Protect capital first."

    # Oversized instructions are safely bounded to protect the <2k token Veto budget
    huge = {"prompt_override": "X" * 4000}
    bounded = extract_v3_custom_instruction(huge, max_chars=200)
    assert len(bounded) <= 200
    assert bounded.endswith("…")


def test_build_v3_veto_prompts_appends_custom_instruction_below_hard_invariants() -> None:
    candidates = [
        {
            "inst_id": "BTC-USDT-SWAP",
            "playbook": "S4_DONCHIAN_BREAKOUT",
            "timeframe": "4h",
            "direction": "BUY_LONG",
            "entry_price": 95000.0,
            "invalidation_price": 91000.0,
            "target_price": 103000.0,
            "expected_net_edge_bps": 120.0,
            "net_rr_after_cost": 1.9,
            "hold_horizon_hours": 24,
            "confidence": 82.0,
        }
    ]
    packages = [{"instId": "BTC-USDT-SWAP", "fundingRate": "0.0001", "oiUsd": "1000000"}]
    sys_default, _ = build_v3_veto_prompts(candidates, [], packages, {}, 4.2, "2026-12-25 12:00")
    assert "策略附加风控审查准则" not in sys_default

    custom = "VETO altcoin breakout if BTC 14D momentum is negative."
    sys_custom, _ = build_v3_veto_prompts(
        candidates, [], packages, {}, -3.5, "2026-12-25 12:00", custom_instruction=custom
    )
    assert "策略附加风控审查准则" in sys_custom
    assert custom in sys_custom
    # Hard invariant must appear before custom instruction so it always takes precedence
    assert sys_custom.index("无权修改任何价格、方向或杠杆") < sys_custom.index(custom)


def test_opposing_theses_never_share_approval() -> None:
    iid = "BTC-USDT-SWAP"
    rows = [
        {"inst_id": iid, "candidate_id": "breakout", "direction": "BUY_LONG"},
        {"inst_id": iid, "candidate_id": "reversal", "direction": "SELL_SHORT"},
    ]
    for candidates in (rows, rows[::-1]):
        _, user = build_v3_veto_prompts(candidates, [], [], {}, None, "t")
        assert {c["review_key"] for c in json.loads(user)["candidates"]} == {
            "breakout",
            "reversal",
        }
        answers = {
            iid: {"verdict": "APPROVE"},
            "BTC": {"verdict": "APPROVE"},
            "breakout": {"verdict": "REDUCE", "entry_price": 1},
            "invented": {"verdict": "APPROVE"},
        }
        result = parse_v3_veto_response({"veto_reviews": answers}, candidates)[
            "veto_reviews"
        ]
        assert set(result) == {"breakout", "reversal"}
        assert result["breakout"]["verdict"] == "REDUCE"
        assert "entry_price" not in result["breakout"]
        assert result["reversal"]["verdict"] == "VETO"


def test_duplicate_review_keys_are_not_approved() -> None:
    candidate = {"inst_id": "BTC-USDT-SWAP", "candidate_id": "same"}
    raw = {"veto_reviews": {"same": {"verdict": "APPROVE"}}}
    result = parse_v3_veto_response(raw, [candidate, candidate])
    assert result["veto_reviews"]["same"]["verdict"] == "VETO"


def test_review_evidence_preserves_zero_and_omits_unavailable_fields() -> None:
    candidates = [{"inst_id": "BTC", "evidence": {"shock_atr": 2, "private": "hidden"}}]
    holdings = [
        {"inst_id": "ETH", "invalidation_triggered": True, "thesis_intact": False}
    ]
    packages = [
        {
            "instId": "BTC",
            "funding_rate_available": False,
            "fundingRate": 0,
            "price": float("nan"),
        },
        {
            "instId": "ETH",
            "funding_rate_available": True,
            "fundingRate": 0,
            "features_4h": {"adx_4h": 19},
        },
    ]
    _, user = build_v3_veto_prompts(candidates, holdings, packages, {}, None, "t")
    payload = json.loads(user)
    assert payload["btc_14d_pct"] is None
    assert payload["market"]["BTC"] == {}
    assert payload["market"]["ETH"] == {"funding_pct": 0, "adx_4h": 19}
    assert payload["positions"] == holdings
    assert payload["candidates"][0]["evidence"] == {"shock_atr": 2}
    assert payload["candidates"][0]["review_key"] == "BTC"


def test_singleton_rejects_forged_or_conflicting_aliases() -> None:
    iid = "BTC-USDT-SWAP"
    candidates = [{"inst_id": iid, "candidate_id": "breakout"}]
    for reviews in (
        {"invented:BTC": {"verdict": "APPROVE"}},
        {"BTC": {"verdict": "APPROVE"}, iid: {"verdict": "VETO"}},
    ):
        parsed = parse_v3_veto_response({"veto_reviews": reviews}, candidates)
        assert parsed["veto_reviews"][iid]["verdict"] == "VETO"


def test_shock_review_uses_closed_bars_and_does_not_invent_volume() -> None:
    from scripts.factors.opportunity_bundle import evaluate_1h_shock_candidates

    bars = [[i * 3600000, 100, 101, 99, 100, 0] for i in range(22)]
    bars.extend(
        [
            [22 * 3600000, 100, 106, 99.8, 105.5, 0],
            [23 * 3600000, 105.5, 105.6, 101, 101.5, 0],
            [24 * 3600000, 101.5, 102, 100.5, 100.8, 0],
        ]
    )
    candidates = evaluate_1h_shock_candidates("SOL-USDT-SWAP", "SOL", bars, 100.8)
    _, user = build_v3_veto_prompts(candidates, [], [], {}, None, "t")
    evidence = json.loads(user)["candidates"][0]["evidence"]
    assert evidence["shock_close"] > evidence["prior_high"] > evidence["close_1h"]
    assert "vol_ratio" not in evidence


def test_position_actions_are_limited_to_supplied_holdings() -> None:
    raw = {
        "position_reviews": {
            "made-up:BTC": {"verdict": "CLOSE_THESIS_INVALIDATED"},
            "SOL": {"verdict": "CLOSE_THESIS_INVALIDATED"},
            "ETH": {"verdict": "REDUCE_PARTIAL", "reduce_pct": 0.25},
        }
    }
    holdings = [{"inst_id": "BTC-USDT-SWAP"}, {"inst_id": "ETH-USDT-SWAP"}]
    parsed = parse_v3_veto_response(raw, [{"inst_id": "SOL"}], open_positions=holdings)
    assert set(parsed["position_reviews"]) == {"ETH-USDT-SWAP"}
    assert parsed["position_reviews"]["ETH-USDT-SWAP"]["reduce_pct"] == 0.25
