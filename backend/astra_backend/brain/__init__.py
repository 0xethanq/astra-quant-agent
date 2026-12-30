"""Pure decision-brain domain kernels migrated out of `scripts/brain/`.

| Module | Responsibility |
|---|---|
| `portfolio_v2.py` | AI portfolio plan JSON schema & geometry/risk normalization |
| `entry_watches.py` | Entry watch trigger persistence & invalidation checks |
| `calibration.py` | Empirical Beta-Binomial confidence calibration & expected value R |
| `shared_signal.py` | Cross-venue Shared Signal Bus (publisher/subscriber) & price/sizing adaptation |
| `shared_signal_hub.py` | Shared Signal Bus runtime control overrides, follower heartbeats & status aggregation |
"""
from __future__ import annotations

from astra_backend.brain import (
    calibration,
    entry_watches,
    portfolio_v2,
    shared_signal,
    shared_signal_hub,
)

__all__ = [
    "calibration",
    "entry_watches",
    "portfolio_v2",
    "shared_signal",
    "shared_signal_hub",
]
