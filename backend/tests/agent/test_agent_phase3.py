"""End-to-end local evidence tests with real trace, gateway and candle databases."""

from datetime import UTC, datetime
from decimal import Decimal
import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from astra_backend.agent import capabilities, context, diagnostics, exit_replay
from astra_backend.agent.write_tools.prompt_and_ops import _propose_llm_settings_update
from astra_backend.evolution.what_if_exit import run_what_if_exit_lab
from astra_backend.execution.profit_guard import record_stop_observation
from astra_backend.sandbox.data_warehouse import CandleWarehouse
from astra_backend.trace_store import TraceStore
from astra_gateway.store import GatewayStore


@pytest.fixture
def scope(monkeypatch, tmp_path):
    env = SimpleNamespace(identity="acct", mode="demo")
    monkeypatch.setattr("scripts.okx_runtime.current_environment", lambda: env)
    monkeypatch.setattr(diagnostics, "active_venue", lambda: "okx")
    monkeypatch.setattr(exit_replay, "active_venue", lambda: "okx")
    store = TraceStore(tmp_path / "trace.db")
    monkeypatch.setattr(exit_replay, "get_trace_store", lambda: store)
    monkeypatch.setattr(
        exit_replay.trading_settings,
        "config_path",
        lambda root: tmp_path / "settings.json",
    )
    return store


def _position(store, i, *, side="long", account="acct", price=99, scaled=0, start=None):
    start = start or (i + 1) * 600000
    uid = store.open_or_resolve_position(
        account_key=account,
        venue="okx",
        environment="demo",
        inst_id="BTC-USDT-SWAP",
        pos_side=side,
        open_ts_ms=start,
        open_px=100,
        initial_sz=1,
        initial_sl_px=99 if side == "long" else 101,
        scale_out_phase=scaled,
    )
    store.close_position_lifecycle(uid, close_ts_ms=start + 120000, close_px=price)
    return uid


def _bars(wh, i, *, side="long", gap=False, source="okx-mark"):
    start = (i + 1) * 600000
    if side == "long":
        rows = [
            [start, 100, 101, 99, 101],
            [start + 60000, 99 if gap else 101, 101, 99, 99],
        ]
    else:
        rows = [[start, 100, 101, 99, 99], [start + 60000, 99, 101, 99, 101]]
    wh.ingest_candles(source, "BTC-USDT-SWAP", "1m", rows)


def test_paired_exit_replay(scope, tmp_path):
    wh = CandleWarehouse(tmp_path / "candle_warehouse.db")
    for i in range(5):
        side = "long" if i != 1 else "short"
        _position(scope, i, side=side, price=101 if i in (1, 4) else 99)
        _bars(wh, i, side=side, gap=i == 2)
    _position(scope, 5, scaled=1)
    _position(scope, 6)
    other = _position(scope, 7, account="other")
    _bars(wh, 7)
    box = capabilities.Toolbox("analysis", False, "离场回放")
    assert len(box.tools) <= 10
    assert "replay_exit_protection" in {x["name"] for x in box.tools}
    result = box.extra("replay_exit_protection", {"symbol": "BTC"})
    assert result["sampled"] == 7
    assert result["excluded"] == {"scaled": 1, "incomplete_bars": 1}
    assert result["missing_pct"] == "28.57"
    assert result["source"] == dict(feed="okx-mark", bar="1m")
    train, test = result["in_sample"], result["holdout"]
    assert (train["n"], test["n"], train["gaps"]) == (3, 2, 1)
    assert Decimal(train["simulated"]["net_r"]) == Decimal("-.76")
    assert Decimal(train["actual"]["max_drawdown_r"]) == Decimal("3.36")
    assert Decimal(test["early_loss_r"]) == Decimal(".7")
    assert Decimal(test["cost_r"]) == Decimal(".24")
    assert other not in json.dumps(result)
    assert box.extra("replay_exit_protection", {"position_uid": other})["sampled"] == 0
    assert box.extra("replay_exit_protection", {"days": 7})["sampled"] == 0
    with pytest.raises(ValidationError):
        box.extra("replay_exit_protection", {"account_key": "other"})
    with pytest.raises(ValidationError):
        box.extra("replay_exit_protection", {"cost_bps": -1})
    assert (
        context.extract_rich_cards("replay_exit_protection", result)[0]["holdout"]
        == test
    )


def test_missing_warehouse_and_no_intrabar_lookahead(scope, tmp_path):
    uid = _position(scope, 0)
    db = tmp_path / "candle_warehouse.db"
    report = exit_replay.replay_exit_protection()
    assert not db.exists() and report["excluded"] == {"missing_warehouse": 1}
    assert report["in_sample"] is None and report["holdout"] is None
    wh = CandleWarehouse(db)
    wh.ingest_candles(
        "okx",
        "BTC-USDT-SWAP",
        "1m",
        [[600000, 100, 101, 99, 101], [660000, 101, 102, 101, 101]],
    )
    report = exit_replay.replay_exit_protection(position_uid=uid)
    assert report["in_sample"]["changed"] == 0
    assert report["in_sample"]["actual"] == report["in_sample"]["simulated"]
    assert report["holdout"] is None
    legacy = run_what_if_exit_lab(
        trace_store=scope, warehouse=wh, account_key="acct", venue="okx"
    )
    assert legacy["evaluated_positions"] == 1


def test_overlap_is_purged_and_feeds_never_spliced(scope, tmp_path):
    wh = CandleWarehouse(tmp_path / "candle_warehouse.db")
    for i in range(5):
        _position(scope, i, start=2400000 if i == 2 else None)
        _bars(wh, i)
    _position(scope, 5)
    for ts, venue in [(3600000, "okx"), (3660000, "okx-mark")]:
        wh.ingest_candles(venue, "BTC-USDT-SWAP", "1m", [[ts, 100, 101, 99, 100]])
    result = exit_replay.replay_exit_protection()
    assert result["overlap_excluded"] == 1
    assert result["excluded"] == {"incomplete_bars": 1}
    assert result["in_sample"]["n"] == 2


def test_cost_drag_and_last_readback(scope, monkeypatch):
    tracker = {"profit_guard": {"peak_r": "1.1"}}
    record_stop_observation(tracker, "100.3", 10, None)
    assert tracker["profit_guard"]["stop_status"] == "requested"
    record_stop_observation(tracker, "100.3", 11, True)
    record_stop_observation(tracker, "100.4", 12, False)
    record_stop_observation(tracker, "100.3", 11, True)
    row = dict(
        status="closed",
        position_uid="p",
        account_key="acct",
        inst="BTC",
        net_pnl="-0.02",
        gross_pnl="0.01",
        exit_slippage_bps="2.5",
        close_time=datetime.now(UTC).isoformat(),
        **tracker,
    )
    monkeypatch.setattr(
        diagnostics,
        "_read_data_json",
        lambda *_: [row, dict(row, position_uid="older", close_time="")],
    )
    result = diagnostics.exit_losses(days=7)
    assert result["costs_flipped"] == result["excluded_missing_dates"] == 1
    case = result["cases"][0]
    assert case["cost_drag"] == "0.03" and case["peak_source"] == "mark"
    assert (case["stop_status"], case["stop_px"]) == ("unverified", "100.4")


def test_model_costs_and_failover_validation(tmp_path, monkeypatch):
    db = tmp_path / "gateway.db"
    monkeypatch.setenv("ASTRA_GATEWAY_DB", str(db))
    cfg = dict(
        active_model_id="a",
        fallback_model_ids=["b"],
        models=[
            dict(id=k, has_key=k != "dead", base_url="https://hidden.invalid")
            for k in ("a", "b", "dead")
        ],
    )
    monkeypatch.setattr(
        "astra_backend.llm_manager.load_llm_config", lambda mask_keys: cfg
    )
    monkeypatch.setattr(
        "astra_backend.agent.config.load_agent_config",
        lambda: {"effective_model_id": "agent"},
    )
    assert diagnostics.model_routing()["estimated_usd"] is None and not db.exists()
    store = GatewayStore(db)
    store.record_model_call(
        dict(
            caller="hidden",
            model="a",
            status="failed",
            duration_ms=30,
            reasoning_effort="",
            input_chars=20,
            output_chars=0,
            prompt_fingerprint="hidden",
            prompt_transport="local",
            cached_tokens=3,
            cache_status="",
            usage_keys="",
            error_type="",
            total_tokens=7,
            input_tokens=7,
            started_at=datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%SZ"),
        )
    )
    result = diagnostics.model_routing()
    assert result["usage"][0]["failed"] == 1 and result["usage"][0]["cached"] == 3
    assert "hidden" not in json.dumps(result)
    for ids in (["a"], ["b", "b"], ["dead"], ["missing"]):
        with pytest.raises(ValueError):
            _propose_llm_settings_update({"fallback_model_ids": ids})
    item = _propose_llm_settings_update(
        {"active_model_id": "b", "fallback_model_ids": ["a"]}
    )
    assert item["payload"]["active_model_id"] == "b" and cfg["active_model_id"] == "a"


def test_ops_redaction_and_failed_update_check(scope, tmp_path, monkeypatch):
    monkeypatch.setattr("scripts.backup_runtime.MANIFEST_DIR", tmp_path)
    monkeypatch.setattr(
        "astra_backend.backup_store.list_jobs", lambda: [dict(id="job", enabled=True)]
    )
    monkeypatch.setattr(
        "astra_backend.backup_store.validate_backup_job",
        lambda job: dict(valid=True, errors=[], warnings=[]),
    )
    monkeypatch.setattr(
        "astra_backend.notifications.enabled_channels", lambda: ["telegram"]
    )
    monkeypatch.setattr(
        "astra_backend.notifications.diagnose_channel",
        lambda c: dict(status="incomplete", detail="hidden"),
    )
    monkeypatch.setattr(
        "scripts.copilot_patrol.load_latest_patrol",
        lambda: dict(status="warning", details="hidden"),
    )
    (tmp_path / "job_20261228_000000.json").write_text(
        json.dumps(
            dict(
                job_id="job",
                status="partial",
                finished_at="2026-12-28T00:00:00+08:00",
                errors=["hidden"],
            )
        )
    )
    (tmp_path / "job_20261229_000000.json").symlink_to(
        tmp_path / "job_20261228_000000.json"
    )
    result = diagnostics.operations()
    assert result["backup_configuration"][0]["latest"] == dict(
        status="partial", finished_at="2026-12-27T16:00:00+00:00"
    )
    assert result["notifications"] == {
        "telegram": "incomplete"
    } and "hidden" not in json.dumps(result)
    monkeypatch.setattr(
        "astra_backend.deployment_updates.stable_update_status",
        lambda *_: dict(check_ok=False, latest_version="stale", update_available=False),
    )
    assert diagnostics.stable_release()["update_available"] is None
    assert diagnostics.stable_release()["latest_version"] is None


def test_pool_preflight_and_release_tool_scope(monkeypatch):
    from astra_backend.agent.write_tools import risk_and_market
    from astra_backend.editions import get_edition
    from scripts.instrument_pool import default_instruments_for

    box = capabilities.Toolbox("manage", True, "检查本站币池")
    names = {t["name"] for t in box.tools}
    assert {"inspect_operations", "propose_instrument_change"} <= names
    assert "check_stable_release" not in box.load("operations")["loaded"]
    release = capabilities.Toolbox("analysis", False, "检查稳定版更新")
    assert "check_stable_release" in {t["name"] for t in release.tools}
    pool = default_instruments_for()
    assert len(pool) == 4
    inst = next(p["instId"] for p in pool if p["instId"] != get_edition().btc_symbol)
    monkeypatch.setattr("scripts.instrument_pool.load_instruments", lambda: pool)
    monkeypatch.setattr(risk_and_market.deps, "read_json", lambda *_: {})
    monkeypatch.setattr(
        "astra_backend.routers.risk._holdings_report",
        lambda *_: dict(tracker_keys=[], held_live=False, holdings_unknown=None),
    )
    args = dict(action="remove", inst_id=inst)
    for pending in (None, [{"instId": inst}]):
        monkeypatch.setattr("scripts.okx_rest.pending_orders", lambda **_: pending)
        with pytest.raises(ValueError, match="挂单"):
            risk_and_market._propose_instrument_change(args)
    monkeypatch.setattr("scripts.okx_rest.pending_orders", lambda **_: [])
    item = risk_and_market._propose_instrument_change(args)
    assert item["high_risk"] and len(pool) == 4


def test_pool_addition_uses_current_venue_and_rechecks_before_mutation(monkeypatch):
    from astra_backend.agent import proposals, change_control
    from astra_backend.agent.write_tools import risk_and_market
    from astra_backend.editions import get_edition
    from scripts.instrument_pool import default_instruments_for

    ed = get_edition()
    pool = default_instruments_for()
    symbol = ed.format_symbol("AVAX")
    monkeypatch.setattr("scripts.instrument_pool.load_instruments", lambda: pool)
    monkeypatch.setattr(
        "scripts.instrument_pool.mutate_instruments",
        lambda _: pytest.fail("changed pool"),
    )
    ticks = ["0.01", "0.1"]

    def instruments(kind, inst_id):
        assert ed.venue == "okx" and kind == "SWAP" and inst_id == symbol
        return [
            dict(instId=inst_id, state="live", settleCcy="USDT", tickSz=ticks.pop(0))
        ]

    def adapter(venue, env):
        assert venue == ed.venue != "okx"

        def fetch(inst_id, refresh):
            assert refresh and inst_id == symbol
            return SimpleNamespace(
                venue=venue,
                inst_id=inst_id,
                status="trading",
                base="AVAX",
                tick_size=ticks.pop(0),
                step_size=1,
                min_size=1,
                ct_val=1,
            )

        return SimpleNamespace(fetch_instrument_spec=fetch)

    monkeypatch.setattr(risk_and_market.deps.okx, "instruments", instruments)
    monkeypatch.setattr("astra_backend.exchanges.registry.get_adapter", adapter)
    item = risk_and_market._propose_instrument_change(
        dict(action="add", inst_id=symbol)
    )
    assert item["payload"]["item"]["instId"] == symbol
    with pytest.raises(change_control.Conflict, match="合约规格"):
        proposals._apply_single_item(item, "admin")
    assert ticks == []
