"""Backward-compatible module alias for `astra_backend.brain.portfolio_v2`."""
from __future__ import annotations

import sys

from astra_backend.brain import portfolio_v2 as _canonical

sys.modules[__name__] = _canonical
