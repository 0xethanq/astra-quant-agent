"""Exercise the strategy review lifecycle against the installed edition, offline."""

from datetime import date
import json

import pytest

from astra_backend import strategy_replay_jobs as jobs
from astra_backend import strategy_workbench as wb
from astra_backend.editions import get_edition
from astra_backend.sandbox.data_warehouse import DEFAULT_DB_PATH, MarketReplayWarehouse
from astra_backend.shadow_runner import start_shadow_session, step_shadow_for_account
from astra_backend.strategy_hub import (
    client_capabilities_payload,
    import_package,
    inspect_package,
)
from astra_backend.strategy_replay import BAR_MS, FOUR_HOURS_MS, ReplayRequest, _ms
from astra_backend.strategy_review import activate_reviewed, strategy_review
from scripts import instrument_pool


def test_upgrade_review_and_restore_simulated_strategy(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    edition = get_edition()
    account = f"{edition.venue}:demo:review"
    monkeypatch.setattr(wb, "account_key", lambda: account)
    symbol = edition.btc_symbol
    monkeypatch.setattr(
        instrument_pool, "load_instruments", lambda: [{"instId": symbol}]
    )

    # Quantitative examples can be inspected, replayed, and shadowed offline, but cannot be published online.
    examples = client_capabilities_payload()["examples"]
    baseline_qp = import_package(
        next(pkg for pkg in examples if pkg["metadata"]["name"] == "RSI 4H")
    )["imported_id"]
    with pytest.raises(ValueError, match="Only AI portfolio versions can be published"):
        wb.activate(account, baseline_qp, expected=None)

    sample = next(pkg for pkg in examples if pkg["metadata"]["name"] == "EMA 4H")
    assert inspect_package(sample)["ok"]
    imported = import_package(sample)
    candidate_qp = imported["imported_id"]
    assert not imported["activated"]

    # Online activation + reviewed upgrade + rollback uses AI portfolio V2 versions.
    monkeypatch.setattr(wb, "resolve_strategy_model", lambda _: {})
    baseline = wb.save_version({"name": "AI Baseline", "mode": "llm_portfolio_v2"})["id"]
    candidate = wb.save_version({"name": "AI Candidate", "mode": "llm_portfolio_v2", "cadence_minutes": 60})["id"]
    wb.activate(account, baseline, expected=None)
    before = wb._path().read_bytes()
    assert "review" not in wb.list_versions(account)["activation_history"][0]
    assert wb.list_versions(account)["active_version"] == baseline

    start, end = date(2026, 1, 1), date(2026, 2, 5)
    warehouse = MarketReplayWarehouse(tmp_path / DEFAULT_DB_PATH.name)
    for interval, step, warmup in (("15m", BAR_MS, 0), ("4h", FOUR_HOURS_MS, 100)):
        bars = []
        for ts in range(_ms(start) - warmup * step, _ms(end), step):
            price = 100 + ((ts - _ms(start)) // FOUR_HOURS_MS) % 17
            bars.append([ts, price, price + 1, price - 1, price, 100])
        warehouse.ingest_candles(edition.venue, symbol, interval, bars)

    request = ReplayRequest(
        version_ids=[baseline_qp, candidate_qp],
        symbols=[symbol],
        start=start,
        end=end,
        use_calibrated_costs=False,
    )
    job_id = "a" * 32
    jobs._dir().mkdir(exist_ok=True)
    path = jobs._dir() / f"{job_id}.json"
    path.write_text(
        json.dumps(
            {
                "id": job_id,
                "status": "running",
                "account_scope": account,
                "venue": edition.venue,
                "request": request.model_dump(mode="json"),
            }
        )
    )
    jobs._execute_job_on_disk(path)
    job = jobs.get_replay_job(job_id)
    assert job["status"] == "completed", job.get("error")
    assert job["report"]["symbols"] == [symbol]
    start_shadow_session(account, candidate_qp, venue=edition.venue)
    step_shadow_for_account(
        account,
        as_of_ms=_ms(end),
        warehouse=warehouse,
        all_factors=[
            {"instId": symbol, "price": 105, "ema21_4h": 105, "ema55_4h": 100}
        ],
    )
    qp_review = strategy_review(account, candidate_qp, job_id)
    assert qp_review["shadow"]["cycles_evaluated"] == 1
    assert qp_review["shadow"]["last_step_at_ms"] == _ms(end)
    assert len(job["report"]["arms"]) == 2
    assert len(qp_review["replay"]["arms"]) == 1
    arm = qp_review["replay"]["arms"][0]
    original = next(a for a in job["report"]["arms"] if a["version_id"] == arm["version_id"])
    assert arm["version_id"] == candidate_qp
    assert arm["windows"] == original["rolling_validation"] and len(arm["windows"]) == 1
    for metric in ("total_return_pct", "max_drawdown_pct", "total_trades", "fees_usdt"):
        assert arm[metric] == original["metrics"][metric]
    assert arm["estimated_cost_usd"] == 0

    review = strategy_review(account, candidate, None)
    activate_reviewed(
        account,
        candidate,
        expected=baseline,
        actor="test",
        reason="reviewed",
        job_id=None,
        review_id=review["review_id"],
    )
    path.unlink()
    active = wb.list_versions(account)
    assert active["active_version"] == candidate
    assert active["activation_history"][0]["review"]["review_id"] == review["review_id"]
    wb.rollback_to_version(account, baseline, expected=candidate)
    assert wb.list_versions(account)["active_version"] == baseline
    assert (
        wb.list_versions(account)["activation_history"][-1]
        == json.loads(before)["activation_history"][account][0]
    )
