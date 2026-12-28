"""Version-bound source search and patch drafts. No runtime writes or model-supplied commands."""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
import re
import subprocess
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
INDEX = ROOT / ".astra-source.json"
SOURCE = re.compile(
    r"(?:backend/(?:astra_backend|astra_gateway|scripts|tests|docs)|frontend/(?:src|tests))/[\w./-]+\.(?:py|md|ts|js|mjs|css|vue)"
)
PRIVATE = re.compile(
    r"(?i)(?:^|/)(?:\.|__pycache__|node_modules|data/|logs/|backups/)|(?:secret|credential|private_key|password)"
)
SENSITIVE = re.compile(
    r"(?i)-----BEGIN .*PRIVATE KEY|\b(?:sk-|ghp_|github_pat_)[\w-]{10,}|(?:api_?key|token|passphrase|webhook|secret|password)['\"]?\s*[:=]\s*['\"]?[^\s'\"]{6,}|://[^ /]+:[^ /]+@"
)
MAX_FILE = 512_000


def allowed(path: str) -> bool:
    return bool(
        SOURCE.fullmatch(path)
        and not PRIVATE.search(path)
        and Path(path).as_posix() == path
    )


def _read(path: str) -> str:
    if not allowed(path):
        raise ValueError("Source path not available")
    target = ROOT / path
    if (
        target.resolve() != target
        or not target.is_file()
        or target.stat().st_size > MAX_FILE
    ):
        raise ValueError("Source path not available")
    return target.read_text(encoding="utf-8")  # Git source paths use LF even on CRLF workstations.


def build_index(names) -> dict:
    entries = {}
    for path in names:
        if not allowed(path):
            continue
        try:
            raw = _read(path)
        except (OSError, ValueError) as exc:
            logging.getLogger(__name__).debug(
                "Index skipped unreadable source (%s)", type(exc).__name__
            )
            continue
        entries[path] = hashlib.sha256(raw.encode()).hexdigest()
    return entries


@lru_cache(maxsize=1)
def catalog() -> tuple[str, dict]:
    if INDEX.is_file() and not INDEX.is_symlink() and not (ROOT / ".git").exists():
        revision = (ROOT / ".astra-revision").read_text().strip()
        return revision, json.loads(INDEX.read_text())

    def git(*args):
        return subprocess.run(
            ["git", *args],
            cwd=ROOT,
            check=True,
            timeout=8,
            capture_output=True,
            text=True,
        ).stdout.strip()

    revision = git("rev-parse", "HEAD")
    names = git("ls-tree", "-r", "--name-only", revision, "--", "backend", "frontend")
    dirty = set(
        git(
            "diff", "--no-renames", "--name-only", revision, "--", "backend", "frontend"
        ).splitlines()
    )
    return revision, build_index(
        path for path in names.splitlines() if path not in dirty
    )


def source(path: str) -> str:
    _, index = catalog()
    if path not in index:
        raise ValueError("Path not in project index")
    raw = _read(path)
    if hashlib.sha256(raw.encode()).hexdigest() != index[path]:
        raise ValueError("Source changed since indexing")
    return raw


def _safe_line(line: str) -> str:
    return "[redacted]" if SENSITIVE.search(line) else line[:350]


def inspect_source(query: str = "", path: str = "", start: int = 1) -> dict:
    rev, index = catalog()
    if path:
        lines = source(path).splitlines()
        chunk = []
        size = 0
        for i, line in enumerate(lines[start - 1 : start + 59], start):
            text = f"{i} {_safe_line(line)}"
            if size + len(text) > 6500:
                break
            size += len(text)
            chunk.append(text)
        return dict(
            revision=rev,
            path=path,
            lines=chunk,
            total=len(lines),
            next_line=start + len(chunk) if start + len(chunk) <= len(lines) else None,
        )
    term = query.strip().casefold()
    if not 2 <= len(term) <= 100:
        raise ValueError("Search by a symbol, route or file name")
    hits = []
    for name in sorted(index, key=lambda n: (term not in n.casefold(), len(n), n)):
        if term in name.casefold():
            hits.append(dict(path=name, line=1))
        else:
            for i, line in enumerate(source(name).splitlines(), 1):
                if term in line.casefold() and not SENSITIVE.search(line):
                    hits.append(dict(path=name, line=i, excerpt=_safe_line(line)))
                    break
        if len(hits) == 12:
            break
    return dict(revision=rev, files_indexed=len(index), hits=hits)


def draft_patch(edits: list[dict], summary: str, reproduction: str = "", acceptance: str = "") -> dict:
    if SENSITIVE.search(reproduction) or SENSITIVE.search(acceptance):
        raise ValueError("Sensitive task description")
    rev, index = catalog()
    if not re.fullmatch("[0-9a-f]{40}", rev):
        raise ValueError("A build revision is required to prepare patches")
    patch, changes = render(edits, summary, source)
    return dict(
        kind="source_patch",
        summary=summary,
        reproduction=reproduction,
        acceptance=acceptance,
        revision=rev,
        edits=edits,
        files={p: index[p] for p in changes},
        patch=patch,
        status="draft",
    )


def render(edits, summary, read):
    originals, changes = {}, {}
    for edit in edits:
        name, before, after = edit["path"], edit["before"], edit["after"]
        if name not in originals:
            originals[name] = read(name)
        raw = changes.get(name, originals[name])
        if (
            raw.count(before) != 1
            or before == after
            or SENSITIVE.search(before + after)
            or "\x00" in after
            or "\r" in after
        ):
            raise ValueError("Use a unique, non-sensitive replacement")
        changes[name] = raw.replace(before, after, 1)
    patch = ""
    for name, new in changes.items():
        old = originals[name]
        if (
            not new.endswith("\n")
            or not old.endswith("\n")
            or old == new
            or len(new.encode()) > MAX_FILE
        ):
            raise ValueError("Expected a changed text file with trailing newline")
        patch += "".join(
            difflib.unified_diff(
                old.splitlines(True), new.splitlines(True), "a/" + name, "b/" + name
            )
        )
    if not patch or len(patch) > 48000 or SENSITIVE.search(patch + summary):
        raise ValueError("Unsafe or oversized patch")
    return patch, changes


if __name__ == "__main__":
    # Image build only. No untracked files are indexed in checkout mode.
    INDEX.write_text(
        json.dumps(
            build_index(
                p.relative_to(ROOT).as_posix()
                for prefix in ("backend", "frontend/src")
                for p in (ROOT / prefix).rglob("*")
                if p.is_file()
            )
        )
    )
