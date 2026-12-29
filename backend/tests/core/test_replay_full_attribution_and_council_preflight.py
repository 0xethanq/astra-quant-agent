"""Tests for full-trade replay attribution, multi-seat council preflight, V2 anonymizer & Stage-5 reeval."""
from __future__ import annotations

from collections import Counter
from datetime import date
import json

from astra_backend.agent.tools_trace import build_replay_attribution
from astra_backend.replay import preflight as preflight_mod
from astra_backend.replay.anonymizer import AnonymizationContext
from astra_backend.replay.loader import ReplayRequest
from astra_backend.replay.metrics import build_trade_breakdowns


def test_full_trade_breakdown_survives_100_trade_truncation() -> None:
    full_trades = []
    for i in range(150):
        full_trades.append({
            "symbol": "BTC-USDT-SWAP" if i < 60 else "ETH-USDT-SWAP",
            "exit_reason": "TAKE_PROFIT" if i % 3 == 0 else "STOP_LOSS",
            "net_pnl": 10.0 if i % 3 == 0 else -4.0,
            "fee": 0.5,
            "entry_fee": 0.5,
        })
    by_sym, by_exit = build_trade_breakdowns(full_trades)
    assert by_sym["BTC-USDT-SWAP"]["trades"] == 60
    assert by_sym["ETH-USDT-SWAP"]["trades"] == 90
    assert by_exit["TAKE_PROFIT"]["trades"] == 50
    assert by_exit["STOP_LOSS"]["trades"] == 100

    # Simulate persisted job where metrics.trades was truncated to last 100 rows
    job = {
        "id": "a" * 32,
        "status": "completed",
        "report": {
            "venue": "okx",
            "symbols": ["BTC-USDT-SWAP", "ETH-USDT-SWAP"],
            "arms": [{
                "version_id": "v1",
                "name": "Full Breakdown Arm",
                "mode": "candidate_portfolio_v3",
                "metrics": {"total_trades": 150, "trades": full_trades[-100:]},
                "by_symbol_breakdown": by_sym,
                "by_exit_reason_breakdown": by_exit,
                "total_trades_recorded": 150,
                "trades_truncated": True,
                "inference_health": {"inference_coverage_pct": 98.5, "attempted_batches": 40, "failed_batches": 1},
                "cutoff_exposure": {"status": "post_cutoff_clean", "cutoff_date": "2024-07-01"},
                "blind_audit": {"verdict_flip_rate_pct": 4.2, "contamination_warning": False},
                "repeat_stability": {"trials": 3, "verdict_agreement_pct": 96.0},
            }],
        },
    }
    attr = build_replay_attribution(job)
    arm = attr["arms"][0]
    assert arm["total_trades_recorded"] == 150
    assert arm["trade_count_sampled"] == 100
    assert arm["trades_truncated"] is True
    assert arm["by_symbol"]["BTC-USDT-SWAP"]["trades"] == 60
    assert arm["by_exit_reason"]["TAKE_PROFIT"]["trades"] == 50
    assert arm["inference_health"]["inference_coverage_pct"] == 98.5
    assert arm["cutoff_exposure"]["status"] == "post_cutoff_clean"
    assert arm["blind_audit"]["verdict_flip_rate_pct"] == 4.2
    assert arm["repeat_stability"]["trials"] == 3


def test_preflight_multiplies_calls_and_cost_by_council_seat_count(monkeypatch) -> None:
    council_cfg = {
        "enabled": True,
        "roles": {
            "trend": {"enabled": True, "model_id": "deepseek-chat", "weight": 1.0},
            "risk": {"enabled": True, "model_id": "deepseek-chat", "weight": 1.0},
            "macro": {"enabled": False, "model_id": "deepseek-chat", "weight": 1.0},
            "cio": {"enabled": True, "model_id": "gpt-4o", "weight": 1.0},
        },
    }
    ver = {
        "id": "ver-council",
        "name": "Council V3",
        "mode": "candidate_portfolio_v3",
        "veto_mode": "council_veto",
        "council_enabled": True,
        "cadence_minutes": 60,
    }
    monkeypatch.setattr(preflight_mod, "replay_attr", lambda _n, default: default)
    monkeypatch.setattr(preflight_mod, "get_version", lambda _vid: dict(ver))
    monkeypatch.setattr(preflight_mod, "_series", lambda *_a, **_kw: (["BTC-USDT-SWAP"], {}, None, {}))
    monkeypatch.setattr(preflight_mod, "_load_replay_instrument_specs", lambda _s: {})
    monkeypatch.setattr(preflight_mod, "_load_replay_oi", lambda *_a, **_kw: {})
    monkeypatch.setattr(preflight_mod, "_load_replay_sub_bars_1m", lambda *_a, **_kw: {})
    monkeypatch.setattr(preflight_mod, "resolve_strategy_model", lambda _v: {"model": "deepseek-chat"})
    monkeypatch.setattr(
        preflight_mod,
        "count_v3_eligible_windows",
        lambda *_a, **_kw: {"regular_windows": 24, "eligible_windows": 10, "idle_windows": 14, "candidates_total": 15},
    )
    monkeypatch.setattr(preflight_mod, "resolve_replay_council_config", lambda _v: council_cfg)

    req = ReplayRequest(
        version_ids=["ver-council"],
        symbols=["BTC-USDT-SWAP"],
        start=date(2025, 1, 1),
        end=date(2025, 1, 2),
        use_calibrated_costs=False,
        max_llm_calls=200,
    )
    out = preflight_mod.run_replay_preflight(
        req,
        venue="okx",
        risk={"max_positions": 3, "max_direction": 2, "min_rr": 1.6, "max_rr": 2.8, "leverage": 3},
        warehouse=object(),
        account_scope="okx:demo:test",
    )
    arm = out["arms"][0]
    # 2 enabled trader seats + 1 enabled CIO = 3 seats; base_window_calls = ceil(10 * 1.2) + 2 = 14 -> 14 * 3 = 42
    assert arm["council_seats_count"] == 3
    assert arm["estimated_calls_upper"] == 42
    assert not any("single-model approximation" in w for w in out["warnings"])


def test_v2_anonymizer_masks_symbols_prices_and_restores_plan() -> None:
    start_ms = 1_735_689_600_000
    anon = AnonymizationContext(
        ["BTC-USDT-SWAP", "ETH-USDT-SWAP"],
        start_ms=start_ms,
        initial_prices={"BTC-USDT-SWAP": 100_000.0, "ETH-USDT-SWAP": 4_000.0},
        seed=42,
    )
    payload = {
        "canonical_snapshot": {
            "as_of_ms": start_ms + 3_600_000,
            "instruments": [
                {"instId": "BTC-USDT-SWAP", "name": "BTC", "price": 105_000.0, "oiUsd": 9_999_999},
                {"instId": "ETH-USDT-SWAP", "name": "ETH", "price": 4_200.0, "takerNetUsd": 123_456},
            ],
        },
        "risk_budget": {"leverage": 3},
    }
    blind_json, masked_insts = anon.anonymize_v2_payload(payload, as_of_ms=start_ms + 3_600_000)
    assert "BTC" not in blind_json and "ETH" not in blind_json
    assert "105000" not in blind_json and "9999999" not in blind_json
    assert set(masked_insts) == set(anon.alias_to_inst.keys())

    btc_alias = anon.inst_to_alias["BTC-USDT-SWAP"]
    parsed = json.loads(blind_json)
    assert parsed["canonical_snapshot"]["blind_mode"] == "masked_price_normalized_v1"

    restored = anon.de_anonymize_v2_response({
        "decisions": {
            btc_alias: {"action": "BUY_LONG", "entry_price": 105.0, "stop_loss_price": 102.0, "take_profit_price": 112.0},
        },
        "position_management": [
            {"symbol": btc_alias, "action": "MOVE_SL", "new_stop_loss": 103.5},
        ],
    })
    assert "BTC-USDT-SWAP" in restored["decisions"]
    assert abs(restored["decisions"]["BTC-USDT-SWAP"]["entry_price"] - 105_000.0) < 1e-4
    assert restored["position_management"][0]["symbol"] == "BTC-USDT-SWAP"
    assert abs(restored["position_management"][0]["new_stop_loss"] - 103_500.0) < 1e-4
