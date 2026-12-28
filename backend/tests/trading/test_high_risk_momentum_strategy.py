"""Tests for the high-risk high-reward momentum strategy suite, sizing, budget, API, and prompts."""
from __future__ import annotations

import json
import os
from pathlib import Path
from unittest import mock

import pytest
from fastapi.testclient import TestClient

import astra_backend.app as app_module
import astra_backend.config as backend_config
import astra_backend.settings_store as settings_store
from astra_backend import risk_config
from astra_backend.admin_auth import AdminAuthStore
from astra_backend.schemas import PromptLibraryUpdate
from scripts import instrument_pool as ip
from scripts import prompt_library as pl
from scripts import risk_constants as rc
from scripts.brain import risk_budget
from scripts.trader.confidence_sizing import apply_confidence_tier, confidence_tier_plan
from scripts.trader.sizing import size_for_stop_risk


def test_high_risk_momentum_suite_schema_consistency_and_high_risk_gates():
    vals = risk_config.suite_values("high_risk_momentum")
    assert risk_config.suite_order_mode("high_risk_momentum") == "smart"

    normalized = risk_config.normalize(vals)
    assert normalized["ASTRA_RISK_PER_TRADE_RATIO"] == "0.055"
    assert normalized["ASTRA_MAX_LEVERAGE"] == "15.0"
    assert normalized["ASTRA_SCALE_OUT_ENABLED"] == "0"
    assert normalized["ASTRA_CHANDELIER_4H_EXIT"] == "1"

    audit = risk_config.audit_risk_consistency({**rc.DEFAULTS, **vals}, order_mode="smart")
    assert audit["ok"] is True
    assert audit["status"] == "healthy"
    assert audit["issues"] == []
    assert audit["theoretical_max_rr"] == round(8.5 / 1.6, 4)

    flagged = {item["key"] for item in risk_config.high_risk_changes(vals)}
    assert {"ASTRA_MAX_LEVERAGE", "ASTRA_SINGLE_ASSET_EQUITY_RATIO"} <= flagged


def test_high_risk_momentum_tiers_and_sizing_expand_notional():
    hrm = risk_config.suite_values("high_risk_momentum")
    balanced = risk_config.suite_values("balanced")

    tiers = confidence_tier_plan(hrm)
    assert [row["leverage_range"] for row in tiers] == [[5, 8], [10, 10], [13, 15]]
    assert [row["risk_scale_r"] for row in tiers] == [0.70, 0.85, 1.0]

    high_decision = apply_confidence_tier(
        {"confidence": 82.0, "leverage": 15, "execution_style": "market_ioc"},
        values=hrm,
        instrument_cap=15,
    )
    assert high_decision["confidence_tier"] == "high"
    assert high_decision["leverage"] == 15
    assert high_decision["risk_weight_r"] == 1.0
    assert high_decision["execution_style"] == "market_ioc"

    # Compare BTC-like 2.5% stop distance: high_risk_momentum high tier vs balanced low tier
    hrm_sz, hrm_risk, hrm_margin = size_for_stop_risk(
        equity_usdt=10_000.0,
        entry_px=100.0,
        stop_px=97.5,
        ct_val=1.0,
        leverage=15.0,
        step_sz=0.01,
        min_sz=0.01,
        max_margin_usdt=4_800.0,
        risk_per_trade_ratio=float(hrm["ASTRA_RISK_PER_TRADE_RATIO"]),
        max_risk_per_trade_usdt=float(hrm["ASTRA_MAX_RISK_PER_TRADE_USDT"]),
        risk_scale=1.0,
    )
    bal_sz, _, _ = size_for_stop_risk(
        equity_usdt=10_000.0,
        entry_px=100.0,
        stop_px=97.5,
        ct_val=1.0,
        leverage=4.0,
        step_sz=0.01,
        min_sz=0.01,
        max_margin_usdt=3_000.0,
        risk_per_trade_ratio=float(balanced["ASTRA_RISK_PER_TRADE_RATIO"]),
        max_risk_per_trade_usdt=0.0,
        risk_scale=float(balanced["ASTRA_LOW_CONF_RISK_SCALE"]),
    )
    hrm_notional = hrm_sz * 100.0
    bal_notional = bal_sz * 100.0
    assert hrm_risk == pytest.approx(550.0, abs=1.0)
    assert 15_000.0 <= hrm_notional <= 25_000.0  # 1.5x–2.5x equity
    assert hrm_margin <= 4_800.0
    assert hrm_notional > bal_notional * 6.0


def test_risk_budget_text_reflects_proportional_margin_band():
    # Balanced (30% max ratio) keeps existing 3%~21% wording untouched
    with mock.patch.object(rc, "MAX_MARGIN_EQUITY_RATIO", 0.30):
        bal_text = risk_budget.build_risk_budget_text(10_000.0)
    assert "可用余额 3%~21%" in bal_text

    # High-risk momentum (48% max ratio) adapts regular margin band to 12%~36%
    hrm = risk_config.suite_values("high_risk_momentum")
    with (
        mock.patch.object(rc, "MAX_MARGIN_EQUITY_RATIO", hrm["ASTRA_MAX_MARGIN_EQUITY_RATIO"]),
        mock.patch.object(rc, "SINGLE_ASSET_EQUITY_RATIO", hrm["ASTRA_SINGLE_ASSET_EQUITY_RATIO"]),
        mock.patch.object(rc, "MAX_SINGLE_ASSET_MARGIN", hrm["ASTRA_MAX_SINGLE_ASSET_MARGIN_USDT"]),
        mock.patch.object(rc, "MIN_LEVERAGE", hrm["ASTRA_MIN_LEVERAGE"]),
        mock.patch.object(rc, "MAX_LEVERAGE", hrm["ASTRA_MAX_LEVERAGE"]),
        mock.patch.object(rc, "MAX_SCALE_IN_COUNT", hrm["ASTRA_MAX_SCALE_IN_COUNT"]),
        mock.patch.object(rc, "SCALE_OUT_ENABLED", False),
        mock.patch.object(rc, "trading_parameter", side_effect=lambda k, values=None: hrm.get(k, rc.DEFAULTS[k])),
    ):
        hrm_text = risk_budget.build_risk_budget_text(10_000.0)
    assert "可用余额 12%~36%" in hrm_text
    assert "5x ~ 15x" in hrm_text
    assert "最多 3 次" in hrm_text
    assert "纯 4H 吊灯追踪退出: 已开启" in hrm_text


def test_high_risk_momentum_prompt_profiles_exist_and_validate():
    baseline = json.loads(pl.BASELINE_FILE.read_text(encoding="utf-8"))
    assert baseline["active_profile_id"] == "allpattern_swing"
    for pid in ("high_risk_momentum", "high_risk_momentum_en"):
        assert pid in pl.PRESETS
        assert pid in baseline["profiles"]
        check = pl.validate_profile(baseline["profiles"][pid])
        assert check["valid"] is True, f"{pid} invalid: {check}"
        assert check["errors"] == []
        assert check["warnings"] == []
        model = PromptLibraryUpdate(active_style=pid)
        assert model.active_style == pid


def test_control_plane_and_risk_api_gate_high_risk_suite_and_sync_pool(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(app_module, "admin_auth", AdminAuthStore(tmp_path / "admin.db"))
    app_module.admin_auth.initialize_from_legacy("InitialAdmin123456")
    monkeypatch.setattr(settings_store, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(settings_store, "trading_settings_path", lambda: tmp_path / "trading_settings.json")
    monkeypatch.setattr(backend_config, "load_dotenv", lambda _path: None)

    pool_file = tmp_path / "instrument_pool.json"
    pool_file.write_text(
        json.dumps({"version": 1, "instruments": ip.default_instruments_for("okx")}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    monkeypatch.setattr(ip, "POOL_FILE", pool_file)

    saved_env = {k: os.environ.pop(k, None) for k in (*rc.RISK_ENV_KEYS, "ASTRA_ORDER_MODE")}
    try:
        with TestClient(app_module.app) as client:
            login = client.post("/api/v1/admin/auth/login", json={"username": "admin", "password": "InitialAdmin123456"})
            assert login.status_code == 200
            headers = {"X-Astra-Session": login.json()["session_token"]}

            # Preview flags HIGH RISK items
            preview = client.post(
                "/api/v1/admin/control-plane/risk/preview",
                headers=headers,
                json={"suite_id": "high_risk_momentum", "values": {}},
            )
            assert preview.status_code == 200, preview.text
            pdata = preview.json()
            assert pdata["valid"] is True
            assert pdata["high_risk_phrase"] == "HIGH RISK"
            assert pdata["order_mode"] == "smart"
            assert len(pdata["high_risk"]) >= 2

            # Save without confirmation is rejected fail-closed
            denied_cp = client.post(
                "/api/v1/admin/control-plane/risk/save",
                headers=headers,
                json={"suite_id": "high_risk_momentum", "values": {}, "auto_snapshot": False},
            )
            assert denied_cp.status_code == 400

            denied_direct = client.post(
                "/api/v1/admin/risk",
                headers=headers,
                json={"suite_id": "high_risk_momentum"},
            )
            assert denied_direct.status_code == 400

            # Save with explicit HIGH RISK phrase succeeds and syncs pool leverage caps
            ok = client.post(
                "/api/v1/admin/control-plane/risk/save",
                headers=headers,
                json={
                    "suite_id": "high_risk_momentum",
                    "values": {},
                    "confirmation": "HIGH RISK",
                    "auto_snapshot": False,
                },
            )
            assert ok.status_code == 200, ok.text
            body = ok.json()
            assert body["values"]["ASTRA_MAX_LEVERAGE"] == 15.0
            assert body["values"]["ASTRA_RISK_PER_TRADE_RATIO"] == 0.055
            assert body["values"]["ASTRA_SCALE_OUT_ENABLED"] == 0
            assert body["values"]["ASTRA_CHANDELIER_4H_EXIT"] == 1
            assert body["risk_audit"]["status"] == "healthy"

            synced = {item["name"]: item["max_leverage"] for item in ip.load_instruments()}
            assert synced["BTC"] == 15
            assert synced["ETH"] == 15
            assert synced["SOL"] == 9
            assert synced["BNB"] == 9
    finally:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        risk_config.reload_risk_constants()
