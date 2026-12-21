"""Unified Market Data Bus: pooled HTTP transport, cross-process Rubik cache/rate-gate, and canonical snapshot schema."""
from __future__ import annotations

from .http_pool import fetch_json, get_pooled_session, reset_http_pool
from .rubik_cache import (
    acquire_cross_process_rate_slot,
    load_ttl_cache_locked,
    merge_and_save_ttl_cache_locked,
)
from .snapshot_schema import (
    atomic_write_snapshot,
    compute_bb_width_history,
    enrich_trigger_fields,
    normalize_regime_direction,
)

__all__ = [
    "fetch_json",
    "get_pooled_session",
    "reset_http_pool",
    "acquire_cross_process_rate_slot",
    "load_ttl_cache_locked",
    "merge_and_save_ttl_cache_locked",
    "atomic_write_snapshot",
    "compute_bb_width_history",
    "enrich_trigger_fields",
    "normalize_regime_direction",
]
