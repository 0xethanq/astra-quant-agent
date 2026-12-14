"""Single-source-of-truth `.env` file parser shared across backend modules."""
from __future__ import annotations

from pathlib import Path


def parse_dotenv_file(path: Path, *, include_empty: bool = False) -> dict[str, str]:
    """Parse KEY=VALUE lines from a `.env` file, stripping optional surrounding quotes.

    Raises ``IsADirectoryError`` if ``path`` points to a directory (fail-closed for broken bind mounts).
    Returns an empty dict when ``path`` does not exist.
    """
    if path.is_dir():
        raise IsADirectoryError(f"Expected a configuration file: {path}")
    if not path.exists():
        return {}
    result: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        cleaned = value.strip().strip('"').strip("'")
        if not include_empty and not cleaned:
            continue
        result[key] = cleaned
    return result
