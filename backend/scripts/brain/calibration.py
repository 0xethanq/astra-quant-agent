"""Backward-compatible module alias for `astra_backend.brain.calibration`."""
from __future__ import annotations

import sys

from astra_backend.brain import calibration as _canonical

sys.modules[__name__] = _canonical
