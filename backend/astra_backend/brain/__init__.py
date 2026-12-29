"""Pure decision-brain domain kernels migrated out of `scripts/brain/`.

| Module | Responsibility |
|---|---|
| `trend_enhanced.py` | Closed 4H breakout and channel retest confirmation |
| `intraday.py` | Closed 15-minute VWAP reclaim signals with 4-hour trend confirmation |
| `portfolio_allocator.py` | Deterministic V3 / QuantPure portfolio allocation & position re-evaluation |
| `portfolio_v2.py` | Portfolio Plan v2 JSON schema, normalization & cost-adjusted net R:R |
| `veto.py` | Deterministic & LLM/Council veto prompt construction and merging |
| `entry_watches.py` | Entry watch trigger persistence & invalidation checks |
| `calibration.py` | Empirical Beta-Binomial confidence calibration & expected value R |
| `shared_signal.py` | Cross-venue Shared Signal Bus (publisher/subscriber) & price/sizing adaptation |
| `shared_signal_hub.py` | Shared Signal Bus runtime control overrides, follower heartbeats & status aggregation |
- `portfolio_screening.py` — Candidate validation, pricing and portfolio eligibility.
"""
from __future__ import annotations

from astra_backend.brain import (
    calibration,
    entry_watches,
    intraday,
    portfolio_allocator,
    portfolio_v2,
    shared_signal,
    shared_signal_hub,
    veto,
)

__all__ = [
    "calibration",
    "entry_watches",
    "intraday",
    "portfolio_allocator",
    "portfolio_v2",
    "shared_signal",
    "shared_signal_hub",
    "veto",
]
