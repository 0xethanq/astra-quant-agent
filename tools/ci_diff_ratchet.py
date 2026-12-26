#!/usr/bin/env python3
"""PR diff-only backend smell ratchet for CI (zero third-party dependencies)."""
from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from pathlib import Path

SQL_SELECT_STAR_RE = re.compile(r"\bSELECT\s+\*\s+FROM\b", re.IGNORECASE)
SQL_FSTRING_RE = re.compile(
    r"\.execute\(\s*f[\"']\s*(?:SELECT|INSERT|UPDATE|DELETE|ALTER|DROP|CREATE)\b",
    re.IGNORECASE,
)
CLI_PARTS = {"scripts", "tools"}


def _changed_lines(repo: Path, base_ref: str) -> dict[Path, set[int]]:
    res = subprocess.run(
        ["git", "-C", str(repo), "diff", "-U0", "--no-color", base_ref, "--", "backend/*.py", "backend/**/*.py", "tools/*.py"],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"git diff failed: {res.stderr.strip()}")
    changed: dict[Path, set[int]] = {}
    current: Path | None = None
    hunk_re = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
    for line in res.stdout.splitlines():
        if line.startswith("+++ b/"):
            current = (repo / line[6:]).resolve()
        elif line.startswith("@@") and current is not None:
            m = hunk_re.match(line)
            if not m:
                continue
            start = int(m.group(1))
            count = int(m.group(2)) if m.group(2) is not None else 1
            if count > 0:
                changed.setdefault(current, set()).update(range(start, start + count))
    return changed


def _is_excluded(rel: Path) -> bool:
    return any(part in {"tests", ".venv", "__pycache__", "data"} for part in rel.parts) or rel.name.startswith("test_")


def check_diff(repo: Path, base_ref: str) -> list[str]:
    violations: list[str] = []
    for file_path, added in sorted(_changed_lines(repo, base_ref).items()):
        if not file_path.is_file():
            continue
        rel = file_path.relative_to(repo)
        if _is_excluded(rel):
            continue
        src = file_path.read_text(encoding="utf-8", errors="replace")
        lines = src.splitlines()
        for ln in sorted(added):
            if 1 <= ln <= len(lines):
                text = lines[ln - 1]
                if SQL_SELECT_STAR_RE.search(text):
                    violations.append(f"[SQL_SELECT_STAR] {rel}:{ln} — avoid SELECT *; list columns explicitly.")
                if SQL_FSTRING_RE.search(text):
                    violations.append(f"[SQL_FSTRING] {rel}:{ln} — parameterize SQL instead of f-string .execute().")
        try:
            tree = ast.parse(src, filename=str(rel))
        except SyntaxError as exc:
            violations.append(f"[SYNTAX_ERROR] {rel}:{exc.lineno or 1} — {exc.msg}")
            continue
        is_cli = bool(set(rel.parts) & CLI_PARTS)
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler):
                body_lines = {node.lineno} | {getattr(s, "lineno", node.lineno) for s in node.body}
                if not (body_lines & added):
                    continue
                if node.type is None:
                    violations.append(f"[BARE_EXCEPT] {rel}:{node.lineno} — avoid bare `except:`.")
                else:
                    meaningful = [
                        s
                        for s in node.body
                        if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and isinstance(s.value.value, str))
                    ]
                    if not meaningful or all(isinstance(s, (ast.Pass, ast.Continue)) for s in meaningful):
                        violations.append(
                            f"[SILENT_EXCEPT] {rel}:{node.lineno} — do not silently swallow exceptions (`pass`/`continue`)."
                        )
            elif (
                not is_cli
                and isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "print"
                and node.lineno in added
            ):
                violations.append(f"[RAW_PRINT] {rel}:{node.lineno} — use logging instead of print() in runtime modules.")
    return violations


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--diff", required=True)
    parser.add_argument("--strict", action="store_true")
    args = parser.parse_args()
    violations = check_diff(args.repo.resolve(), args.diff)
    if not violations:
        print("OK: No new backend smells in diff.")
        return 0
    for item in violations:
        print(item, file=sys.stderr)
    return 1 if args.strict else 0


if __name__ == "__main__":
    raise SystemExit(main())
