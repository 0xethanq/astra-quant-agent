"""ASTRA standalone backend package.
- `strategy_suite.py` — Version-scoped strategy configuration, factor and execution gates.
- `market_evidence.py` — Closed-hour evidence and market fingerprints.
- `shadow_experiments.py` — Simulation-only versions and passive quote trials.
- `shadow_rules.py` — Isolated profit protection and pullback confirmation trials.
- `shadow_worker.py` — Bounded trader snapshot queue and background shadow evaluation.
- `shadow_portfolio.py` — Account selection, transitions and cost reservations.
- `shadow_comparison.py` — Matched observations, returns and daily reports.
- `shadow_matching.py` — Replay closed trade minutes between shadow decisions.
- `shadow_report.py` — Summarize sandbox accounting and shadow risk.
- `strategy_tracker_migration.py` — Reconcile active strategy attributes on persisted positions.
- `strategy_models.py` — Strategy draft contracts and mode validation.
- `risk_incidents.py` — Scoped risk incident recording and review.
- `trade_archive.py` — Scoped trade lifecycle archive and execution quality analytics.
- `evolution_eval.py` — Post-publish observation, rollback advisories, and 6-dimension AI evaluation scorecard.
- `fault_drills.py` — Isolated offline fault-injection and disaster-recovery drill suite.
- `health_center.py` — Read-only operational diagnostics and status prioritization.
- `health_repo.py` — Account order and instance gateway aggregates.
- `market_guard.py` — Public market endpoint allowlist and per-IP rate limiting.
- `strategy_clone.py` — Server-side full strategy cloning and effective settings view.
- `attribution/` — Dual-layer AI value attribution, random veto placebo, and factorial lab.
"""
from .config import settings
from .version import __version__, APP_VERSION, APP_NAME, APP_NAME_EN

__all__ = ["settings", "__version__", "APP_VERSION", "APP_NAME", "APP_NAME_EN"]
