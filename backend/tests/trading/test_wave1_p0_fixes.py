"""Regression tests for Wave 1 P0 stabilization fixes."""
from __future__ import annotations

import inspect
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


# ---------------------------------------------------------------------------
# (a) position_exit: do not advance trailingStopPx if sync fails; reconcile_stop
# ---------------------------------------------------------------------------

def _position_exit_kwargs(*, sync_returns: bool = True, floor: float = 69500.0):
    protect_calls = []
    sync_calls = []

    def _ensure(inst_id, pos_side, pos_sz, tp_px, sl_px, **kwargs):
        protect_calls.append((inst_id, pos_side, pos_sz, tp_px, sl_px, kwargs))
        return True, "ok"

    def _sync(*args, **kwargs):
        sync_calls.append((args, kwargs))
        return sync_returns

    kwargs = dict(
        _float_or_zero=lambda v: float(v or 0.0),
        add_stop_cooldown=lambda *a, **k: None,
        build_signal_snapshot=lambda f: {"snap": True},
        close_position_confirmed=lambda *a, **k: (True, "ok"),
        ensure_cloud_position_protection=_ensure,
        evaluate_asset_signal=lambda f: (0.9, "BUY_LONG", [], "tag", ""),
        record_signal_snapshot=lambda payload: None,
        record_trade=lambda payload: None,
        sync_cloud_algo_stop=_sync,
        venue_registry=None,
        ASSET_CLASS_PROFILES={"crypto": {"sl_atr_mult": 1.0, "tp_atr_mult": 2.0, "min_profit_ratio": 0.01}},
        TAKER_FEE_RATE=0.0005,
        TIME_STOP_ATR_BAND=0.5,
        TIME_STOP_HOURS=24.0,
        _close_fee=lambda *a: 1.0,
        _close_trade_payload=lambda **k: k,
        notify_trade_close=lambda **k: None,
        protection_signals=lambda **k: False,
        ratcheted_trailing_stop=lambda **_k: (floor, "阶梯保本"),
        resolve_decision_attribution=lambda inst_id: ("unknown", None),
    )
    return kwargs, protect_calls, sync_calls


def test_position_exit_holds_trailing_sl_on_sync_failure_and_reconciles_tightened_managed_stop():
    from scripts.trader.position_exit import manage_position_tp_and_trailing

    f = {
        "name": "BTC",
        "instId": "BTC-USDT-SWAP",
        "price": 71500.0,
        "atr": 700.0,
        "precision": 1,
        "ctVal": 0.01,
        "type": "crypto",
        "market_data_valid": True,
    }
    curr_pos = {"pos": 1.0, "side": "long", "avgPx": 70000.0, "upl": 15.0}

    # Case 1: sync returns False -> trailingStopPx MUST stay at 69200.0, NOT advance to 70100.0,
    # AND because 69200.0 > initialStopPx (69000.0), reconcile_stop=True must be sent to ensure().
    trackers_fail = {
        "BTC-USDT-SWAP_long": {
            "instId": "BTC-USDT-SWAP",
            "name": "BTC",
            "side": "long",
            "strategy_exit_policy": "managed",
            "entryPx": 70000.0,
            "entryTs": int(time.time()) - 300,
            "entryTime": "2026-10-01 10:00:00",
            "initialSz": 1.0,
            "currentSz": 1.0,
            "highWaterMark": 71500.0,
            "lowWaterMark": 70000.0,
            "initialStopPx": 69000.0,
            "trailingStopPx": 69200.0,
            "takeProfitPx": 76000.0,
            "stage_desc": "持有监控中",
        }
    }
    kw_fail, protect_calls_fail, sync_calls_fail = _position_exit_kwargs(sync_returns=False, floor=70100.0)
    exited, detail = manage_position_tp_and_trailing(f, curr_pos, trackers_fail, "2026-10-01 10:05:00", [], **kw_fail)
    assert exited is False
    assert detail == "持仓监控中"
    assert len(sync_calls_fail) == 1
    assert trackers_fail["BTC-USDT-SWAP_long"]["trailingStopPx"] == 69200.0
    assert protect_calls_fail[-1][5].get("reconcile_stop") is True

    # Case 2: sync returns True -> trailingStopPx advances to 70100.0.
    trackers_ok = {
        "BTC-USDT-SWAP_long": dict(trackers_fail["BTC-USDT-SWAP_long"])
    }
    kw_ok, _, sync_calls_ok = _position_exit_kwargs(sync_returns=True, floor=70100.0)
    exited2, detail2 = manage_position_tp_and_trailing(f, curr_pos, trackers_ok, "2026-10-01 10:05:00", [], **kw_ok)
    assert exited2 is False
    assert detail2 == "持仓监控中"
    assert len(sync_calls_ok) == 1
    assert trackers_ok["BTC-USDT-SWAP_long"]["trailingStopPx"] == 70100.0


# ---------------------------------------------------------------------------
# (b) protection_watchdog: repairs SL trigger price drift even at full size coverage
# ---------------------------------------------------------------------------

def test_protection_watchdog_repairs_drifted_sl_trigger_despite_full_coverage(tmp_path):
    from scripts.protection_watchdog import run_protection_watchdog

    tracker_data = {
        "BTC-USDT-SWAP_long": {
            "instId": "BTC-USDT-SWAP",
            "posSide": "long",
            "takeProfitPx": 76000.0,
            "trailingStopPx": 70100.0,  # Tightened locally, exchange still sits at 69000.0 (>0.15% drift)
        }
    }
    fake_rest = SimpleNamespace(
        positions=lambda inst_type="SWAP": [
            {"instId": "BTC-USDT-SWAP", "pos": "1.0", "posSide": "long", "avgPx": "70000.0"}
        ],
        pending_algo_orders=lambda *a, **k: [
            {
                "instId": "BTC-USDT-SWAP",
                "posSide": "long",
                "side": "sell",
                "reduceOnly": "true",
                "state": "live",
                "algoId": "oco-1",
                "tpAlgoId": "tp-1",
                "slAlgoId": "sl-1",
                "sz": "1.0",
                "tpTriggerPx": "76000.0",
                "slTriggerPx": "69000.0",
            }
        ],
    )
    ensure_calls = []

    def fake_ensure(inst_id, pos_side, size, tp_px, sl_px, **kwargs):
        ensure_calls.append((inst_id, pos_side, size, tp_px, sl_px, kwargs))
        return True, "stop updated"

    result = run_protection_watchdog(
        okx_rest_mod=fake_rest,
        load_trackers_fn=lambda: tracker_data,
        save_trackers_fn=lambda _t: None,
        ensure_protection_fn=fake_ensure,
        now_s=1_780_000_000.0,
        state_path=tmp_path / "wd_state.json",
        tracker_path=tmp_path / "position_trackers.json",
    )
    assert len(ensure_calls) == 1
    assert ensure_calls[0][4] == 70100.0
    assert ensure_calls[0][5].get("reconcile_stop") is True
    assert len(result["repaired"]) == 1
    assert result["repaired"][0]["instId"] == "BTC-USDT-SWAP"


# ---------------------------------------------------------------------------
# (c) event_sentinel -> GatewayStore wakeup & scheduler SAFETY_JOBS isolation
# ---------------------------------------------------------------------------

def test_event_sentinel_enqueues_gateway_wakeup_when_spawn_fn_omitted(tmp_path, monkeypatch):
    from astra_gateway.scheduler import SAFETY_JOBS
    from astra_gateway.store import GatewayStore
    from scripts import event_sentinel
    from scripts.news.events import NewsEventStore, normalize_report

    monkeypatch.setenv("ASTRA_TRADING_PAUSED", "0")
    monkeypatch.setenv("ASTRA_NEWS_EVENT_WAKEUP", "1")
    now_ts = 1_780_000_100.0
    news_store = NewsEventStore(tmp_path / "news.db")
    ev = normalize_report(
        source_id="item-1",
        source="reuters",
        text="NSA urges post-quantum transition for BTC cryptography",
        url="https://reuters.com/item-1",
        published_ms=int(now_ts * 1000) - 1000,
        seen_ms=int(now_ts * 1000),
        primary=True,
        origin="nsa",
    )
    assert ev is not None
    news_store.ingest([ev])

    state_path = tmp_path / "sentinel_state.json"
    snap_path = tmp_path / "latest_factor_snapshot.json"
    snap_path.write_text(json.dumps({"timestamp": now_ts, "instruments": []}), encoding="utf-8")

    res = event_sentinel.run_event_sentinel(
        snapshot_path=snap_path,
        trackers_path=tmp_path / "position_trackers.json",
        state_path=state_path,
        watch_path=tmp_path / "watch.json",
        trader_lock_path=tmp_path / ".trader.lock",
        spawn_trader_fn=None,
        now_s=now_ts,
        session_state_fn=lambda: {"mode": "full"},
        strategy={"wakeup_policy": {"enabled": True, "cooldown_seconds": 0, "max_per_hour": 4}},
        news_store=news_store,
        news_account="okx:demo:alpha",
    )
    assert res["woken"] is True
    raw_pending = GatewayStore(tmp_path / "astra_gateway.db").get_state("wakeup.trader.pending")
    assert raw_pending is not None
    payload = json.loads(raw_pending)
    assert "reason" in payload
    assert "protection_watchdog" in SAFETY_JOBS
    assert "event_sentinel" in SAFETY_JOBS


# ---------------------------------------------------------------------------
# (d) shadow_runner: hybrid veto receives all_signals + version risk_overrides
# ---------------------------------------------------------------------------

def test_shadow_runner_hybrid_arm_uses_all_signals_and_version_risk_overrides(tmp_path, monkeypatch):
    from astra_backend.sandbox import MarketReplayWarehouse
    from astra_backend.shadow_runner import get_shadow_report, start_shadow_session, step_shadow_for_account
    from scripts.factors import strategy_rules

    seen_risks = {}
    acct = "okx:demo:hybrid_test"
    state_dir = tmp_path / "shadow_runs"
    wh = MarketReplayWarehouse(tmp_path / "wh.db")

    candidate_version = {
        "id": "ver-hybrid-1",
        "name": "Hybrid P0",
        "mode": "hybrid",
        "cadence_minutes": 15,
        "rules": ["S4_DONCHIAN_BREAKOUT"],
        "risk_overrides": {
            "ASTRA_MIN_RISK_REWARD": 1.4,
            "ASTRA_RISK_PER_TRADE_RATIO": 0.025,
            "ASTRA_MAX_CONCURRENT_POSITIONS": 2,
        },
    }

    def fake_evaluate_rule_pool(packages, rules=None, *, min_net_rr=1.5, max_gross_rr=0.0, entry_policy="original"):
        seen_risks["min_net_rr"] = min_net_rr
        pkg = packages[0]
        iid = pkg["instId"]
        px = float(pkg["price"])
        row = {
            "instId": iid,
            "triggered": True,
            "action": "BUY_LONG",
            "entry_price": px,
            "stop_loss_price": round(px * 0.96, 2),
            "take_profit_price": round(px * 1.10, 2),
            "confidence": 85.0,
            "setup_type": "S4_DONCHIAN_BREAKOUT",
            "summary_reason": "4H Donchian breakout",
            "factor_evidence": "donchian_high_break",
            "trail_atr_mult": 3.0,
            "atr_4h": 600.0,
        }
        return {iid: row}, [row], 1.2

    monkeypatch.setattr(strategy_rules, "evaluate_rule_pool", fake_evaluate_rule_pool)

    start_shadow_session(
        acct,
        candidate_version["id"],
        initial_equity=10_000.0,
        candidate_version=candidate_version,
        state_dir=state_dir,
    )

    llm_calls = []

    def fake_llm(*, messages, **_kwargs):
        llm_calls.append(messages)
        return {
            "veto_reviews": {
                "BTC-USDT-SWAP": {
                    "verdict": "APPROVE",
                    "summary_reason": "trend intact",
                }
            }
        }

    report = step_shadow_for_account(
        acct,
        all_factors=[
            {
                "instId": "BTC-USDT-SWAP",
                "name": "BTC",
                "price": 60_000.0,
                "atr": 500.0,
                "oiUsd": "120M",
                "takerNetUsd": "+5M",
                "fundingRate": 0.0001,
            }
        ],
        live_brain_cache={"BTC-USDT-SWAP": {"decision": {"action": "WAIT"}}},
        live_equity_usdt=10_000.0,
        as_of_ms=1_780_000_000_000,
        state_dir=state_dir,
        llm_call_fn=fake_llm,
        warehouse=wh,
    )
    assert report is not None
    assert len(llm_calls) == 1
    assert seen_risks["min_net_rr"] == pytest.approx(1.4)
    assert "BTC-USDT-SWAP" in report["diverged_symbols"]
    full_rep = get_shadow_report(acct, state_dir=state_dir)
    assert len(full_rep["open_positions"]) == 1
    assert full_rep["open_positions"][0]["side"] == "long"


# ---------------------------------------------------------------------------
# (e) resolve_version_risk_dict purity & execute_entry_scan return value
# ---------------------------------------------------------------------------

def test_resolve_version_risk_dict_pure_and_entry_execution_returns_bool(monkeypatch):
    from astra_backend.strategy_workbench import resolve_version_risk_dict
    from scripts.trader import entry_execution

    monkeypatch.setenv("ASTRA_MIN_RISK_REWARD", "2.1")
    base = {
        "min_rr": 2.1,
        "max_rr": 8.0,
        "risk_usdt": 300.0,
        "max_positions": 5,
        "max_direction": 3,
    }
    base_snapshot = dict(base)
    out, ratio_override = resolve_version_risk_dict(
        base,
        {
            "risk_overrides": {
                "ASTRA_MIN_RISK_REWARD": 1.6,
                "ASTRA_RISK_PER_TRADE_RATIO": 0.02,
                "ASTRA_MAX_CONCURRENT_POSITIONS": 2,
                "ASTRA_MAX_SAME_DIRECTION_POSITIONS": 1,
            }
        },
        universe_size=10,
    )
    assert base == base_snapshot
    assert os.environ["ASTRA_MIN_RISK_REWARD"] == "2.1"
    assert out["min_rr"] == pytest.approx(1.6)
    assert ratio_override == pytest.approx(0.02)
    assert out["max_positions"] == 2
    assert out["max_direction"] == 1

    sig = inspect.signature(entry_execution.execute_entry_scan)
    kw = {name: None for name in sig.parameters}
    kw.update(all_factors=[], executed_actions=[], pending_inst_ids=set(), trackers={}, entries_blocked=False)
    assert entry_execution.execute_entry_scan(**kw) is False
    kw["entries_blocked"] = True
    assert entry_execution.execute_entry_scan(**kw) is True


# ---------------------------------------------------------------------------
# (f) seo: rewrites keywords/JSON-LD per edition & respects ASTRA_SITE_URL on OKX
# ---------------------------------------------------------------------------

def test_seo_rewrites_keywords_jsonld_and_respects_site_url(monkeypatch):
    import re
    from fastapi.responses import HTMLResponse
    from astra_backend.seo import inject_route_seo

    index_html = (Path(__file__).resolve().parents[3] / "frontend" / "index.html").read_text(encoding="utf-8")

    monkeypatch.setenv("ASTRA_EDITION", "gate")
    monkeypatch.delenv("ASTRA_SITE_URL", raising=False)
    monkeypatch.delenv("ASTRA_REPO_URL", raising=False)
    resp_gate = inject_route_seo(HTMLResponse(content=index_html), "/", is_public=True)
    body_gate = resp_gate.body.decode("utf-8")

    kw_match = re.search(r'<meta\s+name="keywords"\s+content="([^"]*)"', body_gate, re.I)
    assert kw_match is not None
    assert "Gate" in kw_match.group(1)
    assert "Gate V4" in kw_match.group(1)
    assert "OKX" not in kw_match.group(1)

    ld_match = re.search(r'<script\s+type="application/ld\+json">\s*(.*?)\s*</script>', body_gate, re.I | re.S)
    assert ld_match is not None
    payload = json.loads(ld_match.group(1))
    by_type = {node.get("@type"): node for node in payload["@graph"] if isinstance(node, dict)}

    app_node = by_type["SoftwareApplication"]
    assert app_node["codeRepository"] == "https://github.com/0xethanq/astra-quant-gate"
    assert app_node["license"] == "https://github.com/0xethanq/astra-quant-gate/blob/main/LICENSE"
    assert app_node["sameAs"] == ["https://github.com/0xethanq/astra-quant-gate"]
    assert app_node["screenshot"] == "https://gate.astraquant.top/images/dashboard_preview.png"

    site_node = by_type["WebSite"]
    assert "Gate" in site_node["description"]
    assert "OKX" not in site_node["description"]

    monkeypatch.setenv("ASTRA_EDITION", "okx")
    monkeypatch.setenv("ASTRA_SITE_URL", "https://custom.okx.example")
    resp_okx = inject_route_seo(HTMLResponse(content=index_html), "/", is_public=True)
    body_okx = resp_okx.body.decode("utf-8")
    assert '<link rel="canonical" href="https://custom.okx.example/"' in body_okx
    assert '<meta property="og:url" content="https://custom.okx.example/"' in body_okx
