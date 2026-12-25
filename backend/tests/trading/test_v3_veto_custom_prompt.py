"""Unit tests verifying V3 strategy custom prompt instructions flow into live, replay, and shadow veto prompts."""
from __future__ import annotations

from astra_backend.brain.veto import build_v3_veto_prompts, extract_v3_custom_instruction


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
