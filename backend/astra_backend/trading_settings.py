"""Persistent overrides shared by the control plane and trading processes."""
from __future__ import annotations

import json
import os
from collections.abc import Iterable, Mapping
from pathlib import Path

CONTROL_KEYS = frozenset({"ASTRA_ORDER_MODE", "ASTRA_TRADING_PAUSED"})


def config_path(root: Path, *, use_data_dir: bool = True) -> Path:
    data_dir = os.environ.get("ASTRA_DATA_DIR") if use_data_dir else None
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
        if key not in values:
            continue
        value = values[key]
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def save(path: Path, changes: Mapping[str, str | None], initial: Mapping[str, str | None]) -> None:
    from .file_locks import file_lock
    from .policy.io import _atomic_write_json

    with file_lock(path):
        existing = read(path)
        # On the first write, capture the effective legacy configuration.
        values = {key: existing.get(key, value) for key, value in initial.items()}
        values.update(changes)
        _atomic_write_json(path, values)
        _apply_values(values, initial)
