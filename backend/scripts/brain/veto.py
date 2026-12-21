"""Backward-compatible module alias for `astra_backend.brain.veto`."""
from __future__ import annotations

import sys

from astra_backend.brain import veto as _canonical

sys.modules[__name__] = _canonical
