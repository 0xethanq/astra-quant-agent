"""Persistent overrides shared by the control plane and trading processes."""
from __future__ import annotations

import json
from astra_backend.env_loader import env_value, pop_env, set_env
from collections.abc import Iterable, Mapping
from pathlib import Path

CONTROL_KEYS = frozenset({"ASTRA_ORDER_MODE", "ASTRA_TRADING_PAUSED"})
_PINNED_OVERRIDE_KEYS: set[str] = set()


def config_path(root: Path, *, use_data_dir: bool = True) -> Path:
    data_dir = env_value("ASTRA_DATA_DIR") if use_data_dir else None
    return (Path(data_dir) if data_dir else root / "data") / "trading_settings.json"


def read(path: Path) -> dict[str, str | None]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    values = json.loads(raw)
    if not isinstance(values, dict) or any(v is not None and not isinstance(v, str) for v in values.values()):
        raise ValueError(f"Invalid trading settings file: {path}")
    return values


def load_into_environment(path: Path, keys: Iterable[str]) -> None:
    _apply_values(read(path), keys)


def _apply_values(values: Mapping[str, str | None], keys: Iterable[str]) -> None:
    for key in keys:
        if key in _PINNED_OVERRIDE_KEYS or key not in values:
            continue
        value = values[key]
        if value is None:
            pop_env(key)
        else:
            set_env(key, value)


def save(path: Path, changes: Mapping[str, str | None], initial: Mapping[str, str | None] | None = None) -> None:
    from .file_locks import file_lock
    from .policy.io import _atomic_write_json

    with file_lock(path):
        existing = read(path)
        values: dict[str, str | None] = dict(existing)
        if not existing and initial:
            # On the first write, capture only explicitly configured legacy values
            # rather than snapshotting every untouched code default.
            for key, value in initial.items():
                if value is not None:
                    values.setdefault(key, value)
        values.update(changes)
        _atomic_write_json(path, values)
        apply_keys = set(changes) | set(initial or ())
        _apply_values(values, apply_keys)


def delete_keys(path: Path, keys: Iterable[str]) -> None:
    """Remove persisted overrides so those keys fall back to current code defaults."""
    from .file_locks import file_lock
    from .policy.io import _atomic_write_json

    target_keys = set(keys)
    if not target_keys:
        return
    with file_lock(path):
        existing = read(path)
        changed = False
        for key in target_keys:
            if key in existing:
                existing.pop(key, None)
                changed = True
        if changed and path.exists():
            _atomic_write_json(path, existing)
        for key in target_keys:
            pop_env(key)
