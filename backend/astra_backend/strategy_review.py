"""Read-only evidence for a proposed account strategy change."""
from __future__ import annotations

import re

from astra_backend.shadow_runner import get_shadow_report
from astra_backend.strategy_replay_jobs import read_review_job
from astra_backend.strategy_workbench import diff_versions, get_version, list_versions


def _pick(record: dict, *keys: str) -> dict:
    return {key: record.get(key) for key in keys}


def _version(version_id: str) -> dict:
    version = get_version(version_id)
    return {
        **_pick(version, "id", "name", "mode"),
        "source": _pick(version.get("source_meta") or {}, "package_id", "package_version", "signature_status"),
    }


def _shadow(account: str, candidate: str) -> dict | None:
    report = get_shadow_report(account) or {}
    runs = [
        row for row in [report, *(report.get("arms") or [])]
        if row.get("account_key") == account and row.get("candidate_version_id") == candidate
        and (row.get("cycles_evaluated") or 0) > 0 and (row.get("last_step_at_ms") or 0) > 0
    ]
    if not runs:
        return None
    latest = max(runs, key=lambda row: row["last_step_at_ms"])
    return {
        **_pick(latest, "session_id", "started_at_ms", "last_step_at_ms", "cycles_evaluated",
                "virtual_return_pct", "max_drawdown_pct", "divergence_count"),
        "recent_divergences": [
            _pick(row, "cycle", "instId", "shadow_action", "live_action")
            for row in (latest.get("recent_divergences") or [])[-10:]
        ],
    }


def _arm(row: dict) -> dict:
    return {
        **_pick(row, "version_id", "news_events_enabled"),
        **_pick(row.get("metrics") or {}, "total_return_pct", "max_drawdown_pct", "total_trades", "fees_usdt"),
        "estimated_cost_usd": (row.get("token_usage") or {}).get("estimated_cost_usd"),
        "windows": [_pick(w, "test_start", "train_pct", "test_pct") for w in row.get("rolling_validation") or []],
    }


def _replay(account: str, base: str | None, candidate: str, job_id: str, gaps: list[str]) -> dict | None:
    job = read_review_job(job_id, account)
    report = job.get("report") or {}
    if job.get("status") != "completed" or not report:
        gaps.append("incomplete")
        return None
    if report.get("venue") != account.partition(":")[0]:
        gaps.append("venue")
        return None
    arms = [_arm(a) for a in report.get("arms", []) if a.get("version_id") in {base, candidate}]
    if not any(a["version_id"] == candidate for a in arms):
        gaps.append("candidate")
        return None
    if base and not any(a["version_id"] == base for a in arms):
        gaps.append("baseline")
    news = {a["news_events_enabled"] for a in arms}
    if len(news) != 1 or None in news:
        gaps.append("news")
    symbols = report.get("symbols") or []
    manifest = report.get("market_manifest") or {}
    fingerprints = {symbol: manifest.get(symbol, {}).get("sha256") for symbol in symbols}
    if not symbols or not all(re.fullmatch("[a-f0-9]{64}", value or "") for value in fingerprints.values()):
        gaps.append("market")
    request = job.get("request") or {}
    if not request.get("start") or not request.get("end") or (
        report.get("data_from"), report.get("data_until_exclusive")
    ) != (request["start"], request["end"]):
        gaps.append("dates")
    costs = report.get("cost_model") or {}
    profile = _pick(costs.get("default") or {}, "maker_fee_bps", "taker_fee_bps", "slippage_bps", "stop_slippage_bps")
    if None in profile.values():
        gaps.append("costs")
    if any(not a["windows"] for a in arms):
        gaps.append("windows")
    if any(not a["total_trades"] for a in arms):
        gaps.append("trades")
    return {
        "job_id": job_id, "arms": arms, "fingerprints": fingerprints,
        **_pick(report, "data_from", "data_until_exclusive"),
        "costs": {"source": costs.get("source"), **profile},
    }


def strategy_review(account: str, candidate: str, job_id: str | None) -> dict:
    base = list_versions(account)["active_version"]
    target = _version(candidate)
    diff = diff_versions(base, candidate) if base else None
    gaps = []
    replay = _replay(account, base, candidate, job_id, gaps) if job_id else None
    if not job_id:
        gaps.append("replay")
    shadow = _shadow(account, candidate)
    if not shadow:
        gaps.append("shadow")
    return {
        "account_scope": account, "baseline": _version(base) if base else None, "candidate": target,
        "diff": _pick(diff, "field_diffs", "risk_diffs", "summary") if diff else None,
        "replay": replay, "shadow": shadow, "gaps": gaps,
    }
