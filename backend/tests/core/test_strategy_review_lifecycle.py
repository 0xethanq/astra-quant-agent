"""Exercise the Pure-AI strategy review, handoff preview, activation, and rollback lifecycle offline."""
from __future__ import annotations

from datetime import date
import json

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
    monkeypatch.setattr(wb, "resolve_strategy_model", lambda _: {"model": "mock-ai"})

    # Starter suites are Pure-AI and can be inspected, imported inactive, replayed, and shadowed.
    starters = client_capabilities_payload()["starter_packages"]
    assert len(starters) == 3
    core_pkg = next(pkg for pkg in starters if pkg["package_id"].endswith("/ai-portfolio-core"))
    swing_pkg = next(pkg for pkg in starters if pkg["package_id"].endswith("/ai-portfolio-swing-4h"))
    assert inspect_package(core_pkg)["ok"]
    assert inspect_package(swing_pkg)["ok"]

    imp_base = import_package(core_pkg)
    imp_cand = import_package(swing_pkg)
    assert not imp_base["activated"]
    assert not imp_cand["activated"]
    baseline = imp_base["imported_id"]
    candidate = imp_cand["imported_id"]

    wb.activate(account, baseline, expected=None)
    before = wb._path().read_bytes()
    assert "review" not in wb.list_versions(account)["activation_history"][0]
    assert wb.list_versions(account)["active_version"] == baseline

    start, end = date(2026, 1, 1), date(2026, 1, 3)
    warehouse = MarketReplayWarehouse(tmp_path / DEFAULT_DB_PATH.name)
    for interval, step, warmup in (("15m", BAR_MS, 0), ("4h", FOUR_HOURS_MS, 100)):
        bars = []
        for ts in range(_ms(start) - warmup * step, _ms(end), step):
            price = 100 + ((ts - _ms(start)) // FOUR_HOURS_MS) % 17
            bars.append([ts, price, price + 1, price - 1, price, 100])
        warehouse.ingest_candles(edition.venue, symbol, interval, bars)

    def _mock_llm(*_a, **_kw):
        return (
            json.dumps({"macro_assessment": "ok", "decisions": {symbol: {"action": "WAIT", "confidence": 50}}}),
            "stop",
            {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
            10,
        )

    from astra_backend import llm_manager
    rt = {
        "model": "deepseek-chat",
        "api_key": "test-secret",
        "provider_id": "offline",
        "base_url": "https://x.invalid",
        "reasoning_effort": "low",
        "api_format": "openai_chat",
    }
    monkeypatch.setattr(llm_manager, "get_active_llm_runtime", lambda: dict(rt))
    monkeypatch.setattr(llm_manager, "resolve_model_runtime", lambda _m: dict(rt))
    monkeypatch.setattr(llm_manager, "execute_llm_request", _mock_llm)

    request = ReplayRequest(
        version_ids=[baseline, candidate],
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

    start_shadow_session(account, candidate, venue=edition.venue)
    step_shadow_for_account(
        account,
        as_of_ms=_ms(end),
        warehouse=warehouse,
        all_factors=[{"instId": symbol, "price": 105, "ema21_4h": 105, "ema55_4h": 100}],
        llm_call_fn=lambda **_kw: ({"macro_assessment": "ok", "decisions": {symbol: {"action": "WAIT"}}}, {}),
    )
    review = strategy_review(account, candidate, job_id)
    assert review["shadow"]["cycles_evaluated"] == 1
    assert review["handoff_preview"]["auto_close_disabled"] is True
    assert review["handoff_preview"]["rollback_target"] == baseline

    activate_reviewed(
        account,
        candidate,
        expected=baseline,
        actor="test",
        reason="reviewed",
        job_id=job_id,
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
