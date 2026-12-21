"""Backward-compatible module alias for `astra_backend.brain.entry_watches`."""
from __future__ import annotations

import sys

from astra_backend.brain import entry_watches as _canonical

sys.modules[__name__] = _canonical
