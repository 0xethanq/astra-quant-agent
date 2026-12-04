"""策略快照与归档目录路径常量。"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = ROOT / "data"
ARCHIVE_DIR = DATA_DIR / "policy_archives"
ARCHIVE_INDEX_FILE = ARCHIVE_DIR / "index.json"
