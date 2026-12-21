"""Backward-compatible module alias for `astra_backend.brain.portfolio_allocator`."""
from __future__ import annotations

import sys

from astra_backend.brain import portfolio_allocator as _canonical

sys.modules[__name__] = _canonical
