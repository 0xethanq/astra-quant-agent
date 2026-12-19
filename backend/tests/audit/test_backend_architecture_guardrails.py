"""Structural and Harness Engineering guardrails for the AstraQuant backend.

Enforces layer boundaries, SQL parameterization, silent-exception prohibition,
strict Pydantic request validation, and decomposed facade line-count ceilings.
"""
from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PRODUCTION_DIRS = ("astra_backend", "astra_gateway", "scripts")
ROUTERS_DIR = BACKEND_ROOT / "astra_backend" / "routers"
SQL_SELECT_STAR_RE = re.compile(r"\bSELECT\s+\*\s+FROM\b", re.IGNORECASE)
SQL_FSTRING_EXEC_RE = re.compile(
    r"\.execute\(\s*f[\"']\s*(?:SELECT|INSERT|UPDATE|DELETE|ALTER|DROP|CREATE)\b",
    re.IGNORECASE,
)


def _iter_production_files():
    for pkg in PRODUCTION_DIRS:
        base = BACKEND_ROOT / pkg
        if not base.exists():
            continue
        for path in sorted(base.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            yield path


class BackendArchitectureGuardrailsTest(unittest.TestCase):
    def test_routers_do_not_access_sqlite_directly(self):
        """Routers handle HTTP validation and orchestration; database I/O belongs in store/repository layers."""
        violations: list[str] = []
        for path in sorted(ROUTERS_DIR.rglob("*.py")):
            src = path.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if node.func.attr == "connect" and isinstance(node.func.value, ast.Name) and node.func.value.id == "sqlite3":
                        violations.append(f"{path.relative_to(BACKEND_ROOT)}:{node.lineno} calls sqlite3.connect()")
                    elif node.func.attr in {"execute", "executemany", "executescript"}:
                        violations.append(
                            f"{path.relative_to(BACKEND_ROOT)}:{node.lineno} calls .{node.func.attr}()"
                        )
        self.assertEqual(
            violations,
            [],
            "Boundary violation — move SQL queries out of routers/ into store or repository modules:\n"
            + "\n".join(violations),
        )

    def test_no_select_star_or_fstring_execute_in_production_backend(self):
        """All backend SQL queries must enumerate explicit columns and avoid f-strings passed into .execute()."""
        violations: list[str] = []
        for path in _iter_production_files():
            rel = path.relative_to(BACKEND_ROOT)
            for idx, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if SQL_SELECT_STAR_RE.search(line):
                    violations.append(f"[SELECT *] {rel}:{idx}")
                if SQL_FSTRING_EXEC_RE.search(line):
                    violations.append(f"[SQL f-string] {rel}:{idx}")
        self.assertEqual(
            violations,
            [],
            "SQL safety violation — list columns explicitly and parameterize queries:\n"
            + "\n".join(violations),
        )

    def test_request_models_explicitly_configure_extra_handling(self):
        """Every Pydantic BaseModel in schemas.py and routers/ must configure `extra=` explicitly."""
        missing: list[str] = []
        targets = [BACKEND_ROOT / "astra_backend" / "schemas.py", *sorted(ROUTERS_DIR.rglob("*.py"))]
        for path in targets:
            src = path.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(path))
            for node in tree.body:
                if not isinstance(node, ast.ClassDef):
                    continue
                if any("BaseModel" in ast.unparse(base) for base in node.bases):
                    cls_src = ast.get_source_segment(src, node) or ""
                    if "extra=" not in cls_src:
                        missing.append(f"{path.relative_to(BACKEND_ROOT)}:{node.name}")
                    if (
                        node.name not in {"CompatRequestModel", "RiskConfigUpdate"}
                        and 'extra="forbid"' not in cls_src
                        and "extra='forbid'" not in cls_src
                    ):
                        missing.append(f"{path.relative_to(BACKEND_ROOT)}:{node.name} (must forbid extra fields)")
        self.assertEqual(
            missing,
            [],
            "Pydantic models missing ConfigDict(extra='forbid'):\n" + "\n".join(missing),
        )

    def test_no_silent_except_pass_or_continue_in_production_backend(self):
        """All except blocks in backend/gateway/scripts must log, handle, or re-raise (zero pass/continue)."""
        violations: list[str] = []
        for path in _iter_production_files():
            rel = path.relative_to(BACKEND_ROOT)
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(rel))
            for node in ast.walk(tree):
                if not isinstance(node, ast.ExceptHandler):
                    continue
                meaningful = [
                    stmt
                    for stmt in node.body
                    if not (
                        isinstance(stmt, ast.Expr)
                        and isinstance(stmt.value, ast.Constant)
                        and isinstance(stmt.value.value, str)
                    )
                ]
                if not meaningful or all(isinstance(stmt, (ast.Pass, ast.Continue)) for stmt in meaningful):
                    violations.append(f"{rel}:{node.lineno}")
        self.assertEqual(
            violations,
            [],
            "Silent exception swallowing detected — log or handle explicitly instead of pass/continue:\n"
            + "\n".join(violations),
        )

    def test_stage5_split_god_files_stay_within_line_ceilings(self):
        """Prevent re-growth of the 6 decomposed Stage 5 facades and packages."""
        ceilings = {
            "astra_backend/routers/system/__init__.py": 250,
            "astra_backend/routers/system/health.py": 260,
            "astra_backend/routers/system/config_routes.py": 650,
            "astra_backend/routers/system/logs_audit.py": 100,
            "astra_backend/routers/system/updates.py": 200,
            "astra_backend/routers/system/channels.py": 120,
            "astra_backend/trace_store.py": 300,
            "astra_backend/llm/store.py": 150,
            "scripts/trader/order_submit.py": 500,
            "astra_backend/strategy_replay.py": 200,
            "scripts/ai_factor_trader.py": 1400,
        }
        over: list[str] = []
        for rel, cap in ceilings.items():
            line_count = len((BACKEND_ROOT / rel).read_text(encoding="utf-8").splitlines())
            if line_count > cap:
                over.append(f"{rel}: {line_count} lines > ceiling {cap}")
        self.assertEqual(over, [], "Split facade/module exceeded line ceiling:\n" + "\n".join(over))

    def test_all_production_backend_files_stay_under_800_lines(self):
        """All production modules across astra_backend/, astra_gateway/, and scripts/ must remain under 800 lines."""
        oversized = [
            f"{path.relative_to(BACKEND_ROOT)}: {len(path.read_text(encoding='utf-8').splitlines())} lines"
            for path in _iter_production_files()
            if len(path.read_text(encoding="utf-8").splitlines()) >= 800
        ]
        self.assertEqual(
            oversized,
            [],
            "Production backend files must stay modular (< 800 lines):\n" + "\n".join(oversized),
        )


if __name__ == "__main__":
    unittest.main()
