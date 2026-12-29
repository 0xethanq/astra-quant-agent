"""Regression tests for VPS strategy release rollout, delta trading settings, and prompt baseline isolation."""
from __future__ import annotations

import json
import os
from pathlib import Path
from unittest import mock

import pytest

from astra_backend import settings_store as SS
from astra_backend import strategy_migration as SM
from astra_backend import strategy_workbench as WB
from astra_backend import trading_settings as TS
from scripts import prompt_library as PL
from scripts import risk_constants as RC


def test_delta_trading_settings_does_not_snapshot_untouched_defaults_and_remove_deletes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("ASTRA_AI_CLOSE_MIN_HOLD_MINUTES=45\n", encoding="utf-8")
    monkeypatch.setattr(SS, "ENV_FILE", env_file)
    monkeypatch.setattr(SS, "refresh_settings", lambda: None)

    # Clear unrelated trading keys from os.environ so only explicit key + updated key exist
    for k in list(os.environ):
        if k in RC.DEFAULTS or k == "ASTRA_ORDER_MODE":
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ASTRA_AI_CLOSE_MIN_HOLD_MINUTES", "45")

    SS.update_env({"ASTRA_ORDER_MODE": "smart"})
    ts_path = SS.trading_settings_path()
    saved = TS.read(ts_path)

    assert saved["ASTRA_ORDER_MODE"] == "smart"
    assert saved["ASTRA_AI_CLOSE_MIN_HOLD_MINUTES"] == "45"
    # Untouched defaults must NOT be snapshotted into trading_settings.json
    assert "ASTRA_STOP_LOSS_ATR_MULT" not in saved
    assert "ASTRA_DAILY_MAX_LOSS_PCT" not in saved
    assert len(saved) <= 3

    # remove_env must delete the key from trading_settings.json rather than writing DEFAULTS back
    SS.remove_env(["ASTRA_AI_CLOSE_MIN_HOLD_MINUTES"])
    saved_after = TS.read(ts_path)
    assert "ASTRA_AI_CLOSE_MIN_HOLD_MINUTES" not in saved_after
    assert saved_after["ASTRA_ORDER_MODE"] == "smart"


def test_prompt_library_baseline_fingerprint_and_shipped_path_exists() -> None:
    assert hasattr(PL, "SHIPPED_BASELINE_FILE")
    fp = PL.baseline_fingerprint()
    assert isinstance(fp, str)
    assert len(fp) == 12


def test_reconcile_deployed_strategy_release_upgrades_stale_vps_state_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    ts_path = data_dir / "trading_settings.json"
    sv_path = data_dir / "strategy_versions.json"

    # Simulate an old VPS trading_settings.json that snapshotted 60+ legacy defaults
    # plus an explicit operator pause and a custom max open positions limit.
    stale_settings = {k: str(v) for k, v in RC.DEFAULTS.items()}
    stale_settings.update(
        {
            "ASTRA_CONFIDENCE_TIER_SIZING_ENABLED": "0",
            "ASTRA_MIN_LEVERAGE": "2.0",
            "ASTRA_MIN_ENTRY_CONFIDENCE": "70",
            "ASTRA_AI_DECISION_INTERVAL_MINUTES": "240",
            "ASTRA_CHANDELIER_4H_EXIT": "1",
            "ASTRA_SCALE_OUT_ENABLED": "0",
            "ASTRA_SCALE_OUT_LEGS_ENABLED": "0",
            "ASTRA_EVENT_WAKEUP_ENABLED": "0",
            "ASTRA_ORDER_MODE": "market",
            "ASTRA_TRADING_PAUSED": "1",
            "ASTRA_MAX_OPEN_POSITIONS": "3",  # explicit custom cap not equal to default/legacy
        }
    )
    ts_path.write_text(json.dumps(stale_settings, indent=2), encoding="utf-8")

    # Simulate an old VPS strategy_versions.json with 3 accounts:
    # - acc_legacy: stuck on non-V2 legacy strategy
    # - acc_old_v2: stuck on older V2 strategy with stale prompt_snapshot & isolate_legacy
    # - acc_pinned: V2 strategy explicitly pinned by operator
    sv_state = {
        "schema_version": 2,
        "versions": {
            "ver-legacy-1": {
                "id": "ver-legacy-1",
                "name": "Legacy 4H",
                "mode": "legacy",
                "schema_version": "legacy",
                "prompt_profile_id": "allpattern_swing",
                "prompt_snapshot": {"id": "allpattern_swing", "trading_system": "OLD_SYS", "trading_user": "OLD_USR"},
                "position_handoff": "isolate_legacy",
                "cadence_minutes": 60,
            },
            "ver-old-v2": {
                "id": "ver-old-v2",
                "name": "Old V2",
                "mode": WB.ONLINE_STRATEGY_MODE,
                "schema_version": WB.ONLINE_STRATEGY_MODE,
                "exit_policy": "chandelier",
                "risk_overrides": {"ASTRA_CHANDELIER_4H_EXIT": "1"},
                "prompt_profile_id": "allpattern_swing",
                "prompt_snapshot": {"id": "allpattern_swing", "trading_system": "OLD_SYS_V2", "trading_user": "OLD_USR_V2"},
                "position_handoff": "isolate_legacy",
                "cadence_minutes": 60,
                "release_id": "2026.01-old",
            },
            "ver-pinned-v2": {
                "id": "ver-pinned-v2",
                "name": "Custom Pinned V2",
                "mode": WB.ONLINE_STRATEGY_MODE,
                "schema_version": WB.ONLINE_STRATEGY_MODE,
                "exit_policy": "chandelier",
                "prompt_mode": "pinned",
                "prompt_profile_id": "allpattern_swing",
                "prompt_snapshot": {"id": "allpattern_swing", "trading_system": "MY_CUSTOM_PROMPT", "trading_user": "MY_CUSTOM_USR"},
                "position_handoff": "adopt_existing",
                "cadence_minutes": 60,
                "release_id": "2026.01-old",
            },
        },
        "active": {
            "okx:demo:acc_legacy": "ver-legacy-1",
            "okx:demo:acc_old_v2": "ver-old-v2",
            "okx:demo:acc_pinned": "ver-pinned-v2",
        },
        "history": [],
    }
    sv_path.write_text(json.dumps(sv_state, indent=2), encoding="utf-8")

    # Provide a clean fresh baseline prompt profile in tmp_path
    baseline = tmp_path / "prompt_library.json"
    local = tmp_path / "prompt_library.local.json"
    baseline.write_text(
        json.dumps(
            {
                "version": 2,
                "active_profile_id": "allpattern_swing",
                "profiles": {
                    "allpattern_swing": {
                        "id": "allpattern_swing",
                        "name": "New Balanced V2",
                        "trading_system": "NEW_BALANCED_SYSTEM_PROMPT",
                        "trading_user": "NEW_BALANCED_USER_PROMPT",
                        "evolution_system": "EVO_SYS",
                        "evolution_user": "EVO_USR",
                    }
                },
                "revisions": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(PL, "BASELINE_FILE", baseline)
    monkeypatch.setattr(PL, "LOCAL_FILE", local)
    monkeypatch.setattr(SM, "_archive_pre_upgrade_snapshot", lambda rel, prev: "snap-hash-1")

    # Guard os.environ against leaking mutated risk env keys outside this test
    env_backup = dict(os.environ)
    try:
        res1 = SM.reconcile_deployed_strategy_release(root=tmp_path, sync_mode="auto", allow_in_tests=True)
        assert res1["status"] == "synced"
        assert res1["release_id"] == RC.STRATEGY_RELEASE_ID
        assert res1["pre_upgrade_snapshot_hash"] == "snap-hash-1"

        # Verify trading_settings.json upgraded to balanced suite while preserving pause + custom limit
        new_ts = TS.read(ts_path)
        assert new_ts["ASTRA_CONFIDENCE_TIER_SIZING_ENABLED"] in {"1", "True", "true"}
        assert float(new_ts["ASTRA_MIN_LEVERAGE"]) == pytest.approx(2.0)
        assert float(new_ts["ASTRA_MAX_LEVERAGE"]) == pytest.approx(8.0)
        assert float(new_ts["ASTRA_MIN_ENTRY_CONFIDENCE"]) == pytest.approx(62.0)
        assert int(float(new_ts["ASTRA_AI_DECISION_INTERVAL_MINUTES"])) == 30
        assert new_ts["ASTRA_ORDER_MODE"] == "smart"
        assert new_ts["ASTRA_SCALE_OUT_ENABLED"] == "1"
        assert new_ts["ASTRA_EVENT_WAKEUP_ENABLED"] == "1"
        assert new_ts["ASTRA_CHANDELIER_4H_EXIT"] == "0"
        assert new_ts["ASTRA_SCALE_OUT_LEGS_ENABLED"] == "1"
        assert new_ts["ASTRA_TRADING_PAUSED"] == "1"
        assert new_ts["ASTRA_MAX_OPEN_POSITIONS"] == "3"
        # Untouched default keys that weren't in canonical suite should be stripped
        assert "ASTRA_FUNDING_EXTREME_THRESHOLD" not in new_ts

        # Verify strategy_versions.json upgraded acc_legacy and acc_old_v2, but left acc_pinned untouched
        new_sv = json.loads(sv_path.read_text(encoding="utf-8"))
        legacy_active = new_sv["versions"][new_sv["active"]["okx:demo:acc_legacy"]]
        assert legacy_active["mode"] == WB.ONLINE_STRATEGY_MODE
        assert legacy_active["position_handoff"] == "adopt_existing"
        assert legacy_active["prompt_mode"] == "follow_baseline"
        assert legacy_active["prompt_snapshot"]["trading_system"] == "NEW_BALANCED_SYSTEM_PROMPT"

        v2_active = new_sv["versions"][new_sv["active"]["okx:demo:acc_old_v2"]]
        assert v2_active["id"] != "ver-old-v2"
        assert v2_active["exit_policy"] == "managed"
        assert "ASTRA_CHANDELIER_4H_EXIT" not in (v2_active.get("risk_overrides") or {})
        assert v2_active["position_handoff"] == "adopt_existing"
        assert v2_active["prompt_mode"] == "follow_baseline"
        assert v2_active["cadence_minutes"] == 30
        assert v2_active["prompt_snapshot"]["trading_system"] == "NEW_BALANCED_SYSTEM_PROMPT"

        assert new_sv["active"]["okx:demo:acc_pinned"] == "ver-pinned-v2"
        assert new_sv["versions"]["ver-pinned-v2"]["exit_policy"] == "chandelier"

        # Second call with same release + same prompt baseline must be an idempotent no-op
        res2 = SM.reconcile_deployed_strategy_release(root=tmp_path, sync_mode="auto", allow_in_tests=True)
        assert res2["status"] == "up_to_date"

        # Force mode refreshes even pinned accounts and canonical settings, while STILL preserving pause
        res3 = SM.reconcile_deployed_strategy_release(root=tmp_path, sync_mode="force", allow_in_tests=True)
        assert res3["status"] == "synced"
        forced_ts = TS.read(ts_path)
        assert forced_ts["ASTRA_TRADING_PAUSED"] == "1"
        forced_sv = json.loads(sv_path.read_text(encoding="utf-8"))
        assert forced_sv["active"]["okx:demo:acc_pinned"] != "ver-pinned-v2"
        forced_pinned = forced_sv["versions"][forced_sv["active"]["okx:demo:acc_pinned"]]
        assert forced_pinned["exit_policy"] == "managed"

        # Disabled mode does nothing
        res_off = SM.reconcile_deployed_strategy_release(root=tmp_path, sync_mode="off", allow_in_tests=True)
        assert res_off["status"] == "disabled"
    finally:
        os.environ.clear()
        os.environ.update(env_backup)
        from astra_backend import risk_config
        risk_config.reload_risk_constants()


from scripts.factors.range_repricing import RANGE_PLAYBOOK


def test_reconcile_position_trackers_migrates_retired_chandelier_and_respects_isolate_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    ts_path = data_dir / "trading_settings.json"
    sv_path = data_dir / "strategy_versions.json"
    pt_path = data_dir / "position_trackers.json"

    ts_path.write_text(json.dumps({"ASTRA_CHANDELIER_4H_EXIT": "0"}), encoding="utf-8")
    sv_path.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "versions": {
                    "ver-managed-new": {
                        "id": "ver-managed-new",
                        "name": "Balanced V2",
                        "mode": WB.ONLINE_STRATEGY_MODE,
                        "schema_version": WB.ONLINE_STRATEGY_MODE,
                        "exit_policy": "managed",
                        "position_handoff": "adopt_existing",
                        "prompt_mode": "follow_baseline",
                        "prompt_profile_id": "allpattern_swing",
                        "prompt_snapshot": {"id": "allpattern_swing", "trading_system": "SYS", "trading_user": "USR"},
                        "cadence_minutes": 30,
                        "release_id": RC.STRATEGY_RELEASE_ID,
                    }
                },
                "active": {"gate:demo:acc1": "ver-managed-new"},
                "history": [],
            }
        ),
        encoding="utf-8",
    )
    pt_path.write_text(
        json.dumps(
            {
                "DOGE_USDT_short": {
                    "instId": "DOGE_USDT",
                    "side": "short",
                    "strategy_version": "ver-old-chandelier",
                    "strategy_exit_policy": "chandelier",
                    "dual_engine_setup": "S5_TREND_PULLBACK",
                    "stage_desc": "4H吊灯追踪(3×ATR4H)",
                },
                "XRP_USDT_short": {
                    "instId": "XRP_USDT",
                    "side": "short",
                    "strategy_version": "ver-managed-new",
                    "strategy_exit_policy": "chandelier",
                    "stage_desc": "4H吊灯保护中",
                },
                "RANGE_USDT_long": {
                    "instId": "RANGE_USDT",
                    "side": "long",
                    "strategy_version": "ver-old-chandelier",
                    "strategy_exit_policy": "chandelier",
                    "scenario_exit": {"playbook": RANGE_PLAYBOOK},
                    "stage_desc": "箱体回归目标及止损监控中",
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    baseline = tmp_path / "prompt_library.json"
    local = tmp_path / "prompt_library.local.json"
    baseline.write_text(
        json.dumps(
            {
                "version": 2,
                "active_profile_id": "allpattern_swing",
                "profiles": {
                    "allpattern_swing": {
                        "id": "allpattern_swing",
                        "name": "Baseline",
                        "trading_system": "SYS",
                        "trading_user": "USR",
                    }
                },
                "revisions": [],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(PL, "BASELINE_FILE", baseline)
    monkeypatch.setattr(PL, "LOCAL_FILE", local)
    monkeypatch.setattr(WB, "account_key", lambda: "gate:demo:acc1")
    monkeypatch.setattr(SM, "_archive_pre_upgrade_snapshot", lambda rel, prev: "snap-pt")

    env_backup = dict(os.environ)
    try:
        # Simulate already up-to-date release_state: startup self-heal MUST still migrate stale chandelier trackers
        (data_dir / "strategy_release_state.json").write_text(
            json.dumps(
                {
                    "applied_release_id": RC.STRATEGY_RELEASE_ID,
                    "prompt_baseline_sha": PL.baseline_fingerprint(),
                    "actions": [],
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("ASTRA_CHANDELIER_4H_EXIT", "0")
        from astra_backend import risk_config
        risk_config.reload_risk_constants()

        res = SM.reconcile_deployed_strategy_release(root=tmp_path, sync_mode="auto", allow_in_tests=True)
        assert res["status"] == "synced"
        assert any(a.startswith("position_trackers(2 -> managed:") for a in res["actions"])

        migrated = json.loads(pt_path.read_text(encoding="utf-8"))
        doge = migrated["DOGE_USDT_short"]
        assert doge["strategy_version"] == "ver-managed-new"
        assert doge["adopted_from_version"] == "ver-old-chandelier"
        assert doge["strategy_exit_policy"] == "managed"
        assert doge["adopted_from_exit_policy"] == "chandelier"
        assert "dual_engine_setup" not in doge
        assert doge["stage_desc"] == "持有监控中"

        xrp = migrated["XRP_USDT_short"]
        assert xrp["strategy_version"] == "ver-managed-new"
        assert xrp["strategy_exit_policy"] == "managed"
        assert xrp["adopted_from_exit_policy"] == "chandelier"
        assert xrp["stage_desc"] == "持有监控中"

        # Fixed-range scenario positions are untouched
        assert migrated["RANGE_USDT_long"]["strategy_exit_policy"] == "chandelier"

        # Second call is a clean idempotent no-op
        res2 = SM.reconcile_deployed_strategy_release(root=tmp_path, sync_mode="auto", allow_in_tests=True)
        assert res2["status"] == "up_to_date"

        # isolate_legacy strategy must NOT migrate open chandelier trackers
        sv_iso = json.loads(sv_path.read_text(encoding="utf-8"))
        sv_iso["versions"]["ver-managed-new"]["position_handoff"] = "isolate_legacy"
        sv_path.write_text(json.dumps(sv_iso), encoding="utf-8")
        pt_path.write_text(
            json.dumps(
                {
                    "SOL_USDT_short": {
                        "instId": "SOL_USDT",
                        "side": "short",
                        "strategy_version": "ver-old-chandelier",
                        "strategy_exit_policy": "chandelier",
                    }
                }
            ),
            encoding="utf-8",
        )
        res3 = SM.reconcile_deployed_strategy_release(root=tmp_path, sync_mode="auto", allow_in_tests=True)
        assert res3["status"] == "up_to_date"
        still_ch = json.loads(pt_path.read_text(encoding="utf-8"))
        assert still_ch["SOL_USDT_short"]["strategy_exit_policy"] == "chandelier"
    finally:
        os.environ.clear()
        os.environ.update(env_backup)
        from astra_backend import risk_config
        risk_config.reload_risk_constants()


def test_reconcile_upgrades_tiers3_deployment_while_preserving_custom_operator_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    ts_path = data_dir / "trading_settings.json"
    rel_path = data_dir / "strategy_release_state.json"

    # Simulate an existing VPS already on tiers.3 (confidence-tier sizing already ON),
    # with mostly stock tiers.3 values plus two explicit operator overrides (daily loss 3%, max leverage 4x).
    tiers3_settings = {
        "ASTRA_CONFIDENCE_TIER_SIZING_ENABLED": "1",
        "ASTRA_MIN_LEVERAGE": "1.0",
        "ASTRA_MAX_LEVERAGE": "4.0",  # explicit operator override -> MUST be preserved
        "ASTRA_MAX_SAME_DIRECTION_POSITIONS": "3",
        "ASTRA_MAX_MARGIN_EQUITY_RATIO": "0.2",
        "ASTRA_SINGLE_ASSET_EQUITY_RATIO": "0.3",
        "ASTRA_MAX_SINGLE_ASSET_MARGIN_USDT": "600.0",
        "ASTRA_RISK_PER_TRADE_RATIO": "0.02",
        "ASTRA_MIN_RISK_REWARD": "1.5",
        "ASTRA_MAX_RISK_REWARD": "2.8",
        "ASTRA_MIN_ENTRY_CONFIDENCE": "58.0",
        "ASTRA_LOW_CONF_RISK_SCALE": "0.35",
        "ASTRA_MID_CONF_THRESHOLD": "68.0",
        "ASTRA_HIGH_CONF_THRESHOLD": "78.0",
        "ASTRA_DAILY_LOSS_EQUITY_RATIO": "0.03",  # explicit operator override -> MUST be preserved
        "ASTRA_MAX_DAILY_LOSS_USDT": "150.0",
        "ASTRA_TIME_STOP_HOURS": "6.0",
        "ASTRA_STOP_COOLDOWN_MINUTES": "45",
        "ASTRA_WHIPSAW_REVERSE_COOLDOWN_MINUTES": "45",
        "ASTRA_MAX_SCALE_IN_COUNT": "0",
        "ASTRA_MIN_SCALE_IN_CONFIDENCE": "75.0",
        "ASTRA_SCALE_OUT_RATIO": "0.35",
        "ASTRA_MAX_TAKE_PROFIT_ATR": "3.6",
        "ASTRA_MAX_PORTFOLIO_OPEN_RISK_R": "3.0",
        "ASTRA_MAX_CORRELATED_RISK_R": "1.8",
        "ASTRA_COUNTER_4H_RISK_SCALE": "0.4",
        "ASTRA_COUNTER_4H_MIN_CONFIDENCE": "76.0",
        "ASTRA_AI_CLOSE_MIN_HOLD_MINUTES": "45.0",
        "ASTRA_MACRO_COUNTER_MIN_CONFIDENCE": "72.0",
        "ASTRA_ORDER_MODE": "smart",
    }
    ts_path.write_text(json.dumps(tiers3_settings, indent=2), encoding="utf-8")
    rel_path.write_text(
        json.dumps({"applied_release_id": "2026.12-balanced-v2-tiers.3", "prompt_baseline_sha": "old"}),
        encoding="utf-8",
    )

    baseline = tmp_path / "prompt_library.json"
    local = tmp_path / "prompt_library.local.json"
    baseline.write_text(
        json.dumps(
            {
                "version": 2,
                "active_profile_id": "allpattern_swing",
                "profiles": {
                    "allpattern_swing": {
                        "id": "allpattern_swing",
                        "name": "Baseline",
                        "trading_system": "SYS",
                        "trading_user": "USR",
                    }
                },
                "revisions": [],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(PL, "BASELINE_FILE", baseline)
    monkeypatch.setattr(PL, "LOCAL_FILE", local)
    monkeypatch.setattr(SM, "_archive_pre_upgrade_snapshot", lambda rel, prev: "snap-tiers4")

    env_backup = dict(os.environ)
    try:
        res1 = SM.reconcile_deployed_strategy_release(root=tmp_path, sync_mode="auto", allow_in_tests=True)
        assert res1["status"] == "synced"
        assert res1["release_id"] == RC.STRATEGY_RELEASE_ID

        upgraded = TS.read(ts_path)
        # Stock tiers.3 keys smoothly upgraded to tiers.5 balanced defaults
        assert float(upgraded["ASTRA_MIN_LEVERAGE"]) == pytest.approx(2.0)
        assert int(float(upgraded["ASTRA_MAX_SAME_DIRECTION_POSITIONS"])) == 2
        assert float(upgraded["ASTRA_MAX_MARGIN_EQUITY_RATIO"]) == pytest.approx(0.30)
        assert float(upgraded["ASTRA_SINGLE_ASSET_EQUITY_RATIO"]) == pytest.approx(0.40)
        assert float(upgraded["ASTRA_MAX_SINGLE_ASSET_MARGIN_USDT"]) == pytest.approx(1200.0)
        assert float(upgraded["ASTRA_RISK_PER_TRADE_RATIO"]) == pytest.approx(0.015)
        assert float(upgraded["ASTRA_MIN_ENTRY_CONFIDENCE"]) == pytest.approx(62.0)
        assert float(upgraded["ASTRA_LOW_CONF_RISK_SCALE"]) == pytest.approx(0.45)
        assert float(upgraded["ASTRA_MID_CONF_THRESHOLD"]) == pytest.approx(70.0)
        assert float(upgraded["ASTRA_HIGH_CONF_THRESHOLD"]) == pytest.approx(78.0)
        assert float(upgraded["ASTRA_MAX_DAILY_LOSS_USDT"]) == pytest.approx(300.0)
        assert float(upgraded["ASTRA_TIME_STOP_HOURS"]) == pytest.approx(8.0)
        assert int(float(upgraded["ASTRA_STOP_COOLDOWN_MINUTES"])) == 60
        assert int(float(upgraded["ASTRA_MAX_SCALE_IN_COUNT"])) == 1
        assert float(upgraded["ASTRA_SCALE_OUT_TRIGGER_ATR"]) == pytest.approx(1.60)
        assert float(upgraded["ASTRA_SCALE_OUT_RATIO"]) == pytest.approx(0.40)
        assert float(upgraded["ASTRA_MAX_TAKE_PROFIT_ATR"]) == pytest.approx(3.50)
        assert float(upgraded["ASTRA_MAX_PORTFOLIO_OPEN_RISK_R"]) == pytest.approx(2.5)
        assert float(upgraded["ASTRA_MAX_CORRELATED_RISK_R"]) == pytest.approx(1.5)
        # Legacy non-canonical default key stripped so new DEFAULTS (68.0) takes effect
        assert "ASTRA_MACRO_COUNTER_MIN_CONFIDENCE" not in upgraded
        # Explicit operator overrides MUST remain untouched
        assert float(upgraded["ASTRA_MAX_LEVERAGE"]) == pytest.approx(4.0)
        assert float(upgraded["ASTRA_DAILY_LOSS_EQUITY_RATIO"]) == pytest.approx(0.03)

        # Idempotent on second run
        res2 = SM.reconcile_deployed_strategy_release(root=tmp_path, sync_mode="auto", allow_in_tests=True)
        assert res2["status"] == "up_to_date"
    finally:
        os.environ.clear()
        os.environ.update(env_backup)
        from astra_backend import risk_config
        risk_config.reload_risk_constants()


def test_reconcile_heals_inverted_confidence_tier_thresholds_on_upgrade_and_up_to_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts.trader.confidence_sizing import thresholds_valid

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    ts_path = data_dir / "trading_settings.json"
    sv_path = data_dir / "strategy_versions.json"
    rel_path = data_dir / "strategy_release_state.json"

    # Case 1: Custom MIN=66 with legacy tiers.3 MID=68 / HIGH=78 upgrading to tiers.4 (MID=65 / HIGH=75)
    # Previously produced an inverted deadlock (66 >= 65).
    ts_path.write_text(
        json.dumps(
            {
                "ASTRA_CONFIDENCE_TIER_SIZING_ENABLED": "1",
                "ASTRA_MIN_ENTRY_CONFIDENCE": "66.0",
                "ASTRA_MID_CONF_THRESHOLD": "68.0",
                "ASTRA_HIGH_CONF_THRESHOLD": "78.0",
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    sv_path.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "versions": {
                    "ver-v2-old": {
                        "id": "ver-v2-old",
                        "name": "Balanced V2",
                        "mode": WB.ONLINE_STRATEGY_MODE,
                        "schema_version": WB.ONLINE_STRATEGY_MODE,
                        "exit_policy": "managed",
                        "risk_overrides": {"ASTRA_MIN_ENTRY_CONFIDENCE": "66.0"},
                        "prompt_mode": "follow_baseline",
                        "prompt_profile_id": "allpattern_swing",
                        "prompt_snapshot": {"id": "allpattern_swing", "trading_system": "SYS", "trading_user": "USR"},
                        "release_id": "2026.12-balanced-v2-tiers.3",
                    }
                },
                "active": {"gate:demo:acc1": "ver-v2-old"},
                "history": [],
            }
        ),
        encoding="utf-8",
    )
    rel_path.write_text(
        json.dumps({"applied_release_id": "2026.12-balanced-v2-tiers.3", "prompt_baseline_sha": "old"}),
        encoding="utf-8",
    )

    baseline = tmp_path / "prompt_library.json"
    local = tmp_path / "prompt_library.local.json"
    baseline.write_text(
        json.dumps(
            {
                "version": 2,
                "active_profile_id": "allpattern_swing",
                "profiles": {
                    "allpattern_swing": {
                        "id": "allpattern_swing",
                        "name": "Baseline",
                        "trading_system": "SYS",
                        "trading_user": "USR",
                    }
                },
                "revisions": [],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(PL, "BASELINE_FILE", baseline)
    monkeypatch.setattr(PL, "LOCAL_FILE", local)
    monkeypatch.setattr(SM, "_archive_pre_upgrade_snapshot", lambda rel, prev: "snap-heal")

    env_backup = dict(os.environ)
    try:
        res1 = SM.reconcile_deployed_strategy_release(root=tmp_path, sync_mode="auto", allow_in_tests=True)
        assert res1["status"] == "synced"
        upgraded = TS.read(ts_path)
        assert thresholds_valid(
            {
                "ASTRA_MIN_ENTRY_CONFIDENCE": float(upgraded["ASTRA_MIN_ENTRY_CONFIDENCE"]),
                "ASTRA_MID_CONF_THRESHOLD": float(upgraded["ASTRA_MID_CONF_THRESHOLD"]),
                "ASTRA_HIGH_CONF_THRESHOLD": float(upgraded["ASTRA_HIGH_CONF_THRESHOLD"]),
            }
        )
        assert float(upgraded["ASTRA_MIN_ENTRY_CONFIDENCE"]) == pytest.approx(66.0)
        assert float(upgraded["ASTRA_MID_CONF_THRESHOLD"]) > float(upgraded["ASTRA_MIN_ENTRY_CONFIDENCE"])

        # Case 2: Already on current release_id (up_to_date fast path) with inverted settings -> self-heals on startup
        ts_path.write_text(
            json.dumps(
                {
                    "ASTRA_CONFIDENCE_TIER_SIZING_ENABLED": "1",
                    "ASTRA_MIN_ENTRY_CONFIDENCE": "66.0",
                    "ASTRA_MID_CONF_THRESHOLD": "65.0",
                    "ASTRA_HIGH_CONF_THRESHOLD": "75.0",
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        res2 = SM.reconcile_deployed_strategy_release(root=tmp_path, sync_mode="auto", allow_in_tests=True)
        assert res2["status"] == "synced"
        assert any(a.startswith("healed_confidence_tier_thresholds(") for a in res2["actions"])
        healed = TS.read(ts_path)
        assert thresholds_valid(
            {
                "ASTRA_MIN_ENTRY_CONFIDENCE": float(healed["ASTRA_MIN_ENTRY_CONFIDENCE"]),
                "ASTRA_MID_CONF_THRESHOLD": float(healed["ASTRA_MID_CONF_THRESHOLD"]),
                "ASTRA_HIGH_CONF_THRESHOLD": float(healed["ASTRA_HIGH_CONF_THRESHOLD"]),
            }
        )
        res3 = SM.reconcile_deployed_strategy_release(root=tmp_path, sync_mode="auto", allow_in_tests=True)
        assert res3["status"] == "up_to_date"
    finally:
        os.environ.clear()
        os.environ.update(env_backup)
        from astra_backend import risk_config
        risk_config.reload_risk_constants()
