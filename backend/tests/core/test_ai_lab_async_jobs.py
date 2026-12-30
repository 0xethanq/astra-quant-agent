"""Tests for persistent async AI Attribution Lab jobs, review lab_job_id binding, and activation idempotency."""
from __future__ import annotations

from datetime import date
import time
from pathlib import Path

import pytest

from astra_backend import strategy_workbench
from astra_backend.attribution import jobs as lab_jobs
from astra_backend.attribution.lab import AIAttributionLabRequest
from astra_backend.strategy_review import activate_reviewed, strategy_review
from astra_backend.strategy_workbench import OnlineStrategyDraft, StrategyChanged, freeze_draft, save_version


def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, acct: str = "okx:demo:acct1") -> None:
    cfg = tmp_path / "data" / "trading_settings.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(strategy_workbench, "ROOT", tmp_path)
    monkeypatch.setattr(lab_jobs, "ROOT", tmp_path)
    monkeypatch.setattr(strategy_workbench, "config_path", lambda _root=None, **_kw: cfg)
    monkeypatch.setattr(lab_jobs, "config_path", lambda _root=None, **_kw: cfg)
    monkeypatch.setattr(strategy_workbench, "account_key", lambda: acct)
    monkeypatch.setenv("ASTRA_REPLAY_EXECUTION_MODE", "inprocess")


def test_async_lab_job_lifecycle_account_isolation_and_review_binding(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path, "okx:demo:acct1")
    from astra_backend import llm_manager
    monkeypatch.setattr(llm_manager, "get_active_llm_runtime", lambda: {
        "model": "mock-ai", "api_key": "k", "provider_id": "p", "base_url": "https://x.invalid", "api_format": "openai_chat",
    })
    ver = save_version(freeze_draft(OnlineStrategyDraft(name="AI Async Candidate")))

    def _fake_lab(request, *, venue, risk, account_scope=None, pinned_version=None, progress_cb=None, **_kw):
        if callable(progress_cb):
            progress_cb({"pct": 50, "stage": "running_ai_full"})
        return {
            "account_scope": account_scope,
            "venue": venue,
            "version_id": request.version_id,
            "attribution_schema": 3,
            "attributions": {"ai_full": {
                "inference_health": {"attempted_batches": 10, "inference_coverage_pct": 100},
                "net_ai_value_usdt": "142.50",
                "actual_llm_cost_usd": "0.120000",
            }},
            "blind_audit": {"contamination_warning": False},
            "cost_efficiency_frontier": [],
        }

    monkeypatch.setattr(lab_jobs, "run_ai_attribution_lab", _fake_lab)
    req = AIAttributionLabRequest(
        version_id=ver["id"],
        symbols=["BTC-USDT-SWAP"],
        start=date(2025, 1, 1),
        end=date(2025, 1, 2),
        modes=["ai_full"],
    )
    started = lab_jobs.start_ai_lab_job(req, actor="admin")
    assert started["status"] in {"running", "completed"}
    job_id = started["id"]

    deadline = time.time() + 5.0
    detail = lab_jobs.get_ai_lab_job(job_id)
    while detail["status"] == "running" and time.time() < deadline:
        time.sleep(0.05)
        detail = lab_jobs.get_ai_lab_job(job_id)

    assert detail["status"] == "completed"
    assert detail["report"]["version_id"] == ver["id"]
    assert "pinned_version" not in detail

    listing = lab_jobs.list_ai_lab_jobs()
    assert any(row["id"] == job_id for row in listing)

    # Review cites completed persisted AI lab job cleanly
    review = strategy_review("okx:demo:acct1", ver["id"], None, lab_job_id=job_id)
    assert review["lab_job_id"] == job_id
    assert review["ai_lab"]["net_ai_value_usdt"] == "142.50"
    assert "ai_lab_negative_net_value" not in review["gaps"]

    # Account isolation: another account cannot see or read this job
    monkeypatch.setattr(strategy_workbench, "account_key", lambda: "okx:live:acct2")
    assert lab_jobs.list_ai_lab_jobs() == []
    with pytest.raises(ValueError, match="not found"):
        lab_jobs.get_ai_lab_job(job_id)


def test_activation_idempotency_replays_cleanly_and_rejects_mismatched_intent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _isolate(monkeypatch, tmp_path, "okx:demo:acct1")
    monkeypatch.setattr(strategy_workbench, "resolve_strategy_model", lambda _: {})
    v1 = save_version({"name": "Candidate One", "mode": "llm_portfolio_v2"})
    v2 = save_version({"name": "Candidate Two", "mode": "llm_portfolio_v2"})

    rev1 = strategy_review("okx:demo:acct1", v1["id"], None)
    first = activate_reviewed(
        "okx:demo:acct1",
        v1["id"],
        expected=None,
        actor="superadmin",
        reason="initial deploy",
        job_id=None,
        review_id=rev1["review_id"],
        idempotency_key="idem-key-0001",
    )
    assert first["to_version"] == v1["id"]

    # Retrying exact same idempotency_key + candidate + review_id succeeds as idempotent replay
    replay = activate_reviewed(
        "okx:demo:acct1",
        v1["id"],
        expected=None,
        actor="superadmin",
        reason="retry after timeout",
        job_id=None,
        review_id=rev1["review_id"],
        idempotency_key="idem-key-0001",
    )
    assert replay["idempotent_replay"] is True
    assert replay["changed"] is False

    # Reusing same idempotency_key for a different version fails closed with StrategyChanged (409)
    rev2 = strategy_review("okx:demo:acct1", v2["id"], None)
    with pytest.raises(StrategyChanged, match="Idempotency key"):
        activate_reviewed(
            "okx:demo:acct1",
            v2["id"],
            expected=v1["id"],
            actor="superadmin",
            reason="wrong reuse",
            job_id=None,
            review_id=rev2["review_id"],
            idempotency_key="idem-key-0001",
        )
