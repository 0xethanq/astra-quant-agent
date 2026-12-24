"""Atomic local store for reusable declarative `factor` and `factor_set` building blocks."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from pathlib import Path
from typing import Any, Literal
import uuid

from astra_backend.file_locks import file_lock
from astra_backend.policy.io import _atomic_write_json
from astra_backend.strategy_hub.schema import (
    BUILTIN_FEATURE_CATALOG,
    FactorPayload,
    FactorSetPayload,
)
from astra_backend.trading_settings import config_path

_logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]
MAX_STORED_ITEMS = 200


def factor_store_path(root: Path | None = None) -> Path:
    """Resolve persistent path for ``factor_sets.json`` respecting ``ASTRA_DATA_DIR``."""
    return config_path(root or ROOT, use_data_dir=(root is None)).with_name("factor_sets.json")


def _read_store(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raw = {}
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        _logger.warning("Failed to parse %s; falling back to empty factor store: %s", path, exc)
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    items = raw.get("items")
    if not isinstance(items, dict):
        raw["items"] = {}
    return raw


def get_builtin_features() -> list[dict[str, Any]]:
    """Return read-only catalog of built-in closed-bar 4H features."""
    return [dict(item) for item in BUILTIN_FEATURE_CATALOG]


def list_factor_items(
    *,
    kind: Literal["factor", "factor_set"] | None = None,
    root: Path | None = None,
) -> list[dict[str, Any]]:
    """List locally saved factors and/or factor sets, newest updated first."""
    state = _read_store(factor_store_path(root))
    items = [
        dict(entry)
        for entry in state["items"].values()
        if isinstance(entry, dict) and (kind is None or entry.get("kind") == kind)
    ]
    items.sort(key=lambda row: str(row.get("updated_at") or ""), reverse=True)
    return items


def get_factor_item(item_id: str, *, root: Path | None = None) -> dict[str, Any]:
    """Fetch a single saved factor or factor set by ID."""
    clean_id = str(item_id or "").strip()
    state = _read_store(factor_store_path(root))
    entry = state["items"].get(clean_id)
    if not isinstance(entry, dict):
        raise ValueError(f"Factor item not found: {clean_id}")
    return dict(entry)


def upsert_factor_item(
    kind: Literal["factor", "factor_set"],
    payload: dict[str, Any],
    *,
    item_id: str | None = None,
    actor: str = "operator",
    source_meta: dict[str, Any] | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Validate and atomically save a reusable ``factor`` or ``factor_set`` item."""
    if kind == "factor":
        validated = FactorPayload.model_validate(payload).model_dump(exclude_none=True)
    elif kind == "factor_set":
        validated = FactorSetPayload.model_validate(payload).model_dump(exclude_none=True)
    else:
        raise ValueError(f"Unsupported factor store kind: {kind!r}")

    path = factor_store_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    now_iso = datetime.now(timezone.utc).isoformat()

    with file_lock(path):
        state = _read_store(path)
        items = state["items"]
        resolved_id = str(item_id or validated.get("id") or "").strip()
        if not resolved_id:
            prefix = "fac" if kind == "factor" else "fset"
            resolved_id = f"{prefix}-{uuid.uuid4().hex[:10]}"
        if resolved_id not in items and len(items) >= MAX_STORED_ITEMS:
            raise ValueError(f"Local factor store limit reached ({MAX_STORED_ITEMS} items)")

        existing = items.get(resolved_id) if isinstance(items.get(resolved_id), dict) else {}
        validated["id"] = resolved_id
        record: dict[str, Any] = {
            "id": resolved_id,
            "kind": kind,
            "name": validated["name"],
            "description": validated.get("description") or "",
            "payload": validated,
            "created_at": existing.get("created_at") or now_iso,
            "updated_at": now_iso,
            "updated_by": str(actor or "operator")[:64],
        }
        if source_meta:
            record["source_meta"] = dict(source_meta)
        elif existing.get("source_meta"):
            record["source_meta"] = existing["source_meta"]

        items[resolved_id] = record
        _atomic_write_json(path, state)
        return dict(record)


def delete_factor_item(item_id: str, *, root: Path | None = None) -> dict[str, Any]:
    """Atomically remove a saved local factor or factor set."""
    clean_id = str(item_id or "").strip()
    path = factor_store_path(root)
    with file_lock(path):
        state = _read_store(path)
        if clean_id not in state["items"]:
            raise ValueError(f"Factor item not found: {clean_id}")
        removed = state["items"].pop(clean_id)
        _atomic_write_json(path, state)
    return {"deleted": True, "id": clean_id, "kind": removed.get("kind")}
