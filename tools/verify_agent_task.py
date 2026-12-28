"""Verify an exported source task in a disposable, offline Linux sandbox."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import BaseModel, ConfigDict, Field, ValidationError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend/astra_backend"))
from agent.project import SENSITIVE, allowed, render


class Edit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str = Field(min_length=1, max_length=240)
    before: str = Field(min_length=1, max_length=5000)
    after: str = Field(max_length=8000)


class Task(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: str
    status: str
    revision: str = Field(pattern="^[0-9a-f]{40}$")
    summary: str = Field(min_length=1, max_length=240)
    reproduction: str = Field(default="", max_length=800)
    acceptance: str = Field(default="", max_length=800)
    edits: list[Edit] = Field(min_length=1, max_length=12)
    files: dict[str, str] = Field(min_length=1, max_length=12)
    patch: str = Field(min_length=1, max_length=48000)


def validate_task(data):
    try:
        task = Task.model_validate(data).model_dump()
    except ValidationError:
        raise ValueError("Invalid source task") from None
    if task["kind"] != "source_patch" or task["status"] != "draft":
        raise ValueError("Expected a source draft")
    if any(
        SENSITIVE.search(task[k]) for k in ("reproduction", "acceptance", "summary")
    ):
        raise ValueError("Sensitive task description")
    paths = {e["path"] for e in task["edits"]}
    if paths != set(task["files"]) or not all(allowed(p) for p in paths):
        raise ValueError("Unexpected source paths")
    return task


def prepare(task: dict, work: Path):
    task = validate_task(task)
    revision = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, timeout=10
    ).strip()
    if task["revision"] != revision:
        raise ValueError("Check out the exact base commit in a trusted checkout")
    with tempfile.TemporaryFile() as stream:
        subprocess.run(
            ["git", "archive", revision, "backend", "frontend", "tools"],
            cwd=ROOT,
            stdout=stream,
            timeout=60,
            check=True,
        )
        stream.seek(0)
        with tarfile.open(fileobj=stream) as archive:
            for item in archive:
                if item.isfile() and not any(
                    p.startswith(".env")
                    or p in {"logs", "backups", "node_modules", ".git"}
                    for p in Path(item.name).parts
                ):
                    if item.name.startswith("backend/config/"):
                        continue
                    if (
                        item.name.startswith("backend/data/")
                        and item.name != "backend/data/prompt_library.json"
                    ):
                        continue
                    archive.extract(item, work, filter="data")

    def read(name):
        if not allowed(name):
            raise ValueError("Path is outside approved sources")
        data = (work / name).read_bytes()
        if hashlib.sha256(data).hexdigest() != task["files"][name]:
            raise ValueError("Source baseline mismatch")
        return data.decode()

    patch, changes = render(task["edits"], task["summary"], read)
    if patch != task["patch"] or set(task["files"]) != set(changes):
        raise ValueError("Edited content differs from the review diff")
    # Exercise the actual deliverable, then compare with the reviewed replacements.
    subprocess.run(
        ["git", "apply", "--whitespace=nowarn", "-"],
        input=patch.encode(),
        cwd=work,
        env={
            "PATH": "/usr/bin:/bin",
            "GIT_CEILING_DIRECTORIES": str(work.parent),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        },
        check=True,
        timeout=10,
        capture_output=True,
    )
    if any((work / name).read_bytes() != new.encode() for name, new in changes.items()):
        raise ValueError("Applied content differs from the reviewed edits")
    (work / "frontend/node_modules").mkdir(exist_ok=True)
    (work / "backend/data").mkdir(exist_ok=True)
    return revision, patch


def run_check(work: Path, folder: str, cmd: list[str]):
    node = shutil.which("node")
    if not node or not shutil.which("bwrap"):
        raise RuntimeError("Node and Bubblewrap required. No unsandboxed fallback.")
    args = [
        "bwrap",
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--ro-bind",
        "/usr",
        "/usr",
        "--symlink",
        "usr/bin",
        "/bin",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib64",
        "/lib64",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--size",
        "268435456",
        "--tmpfs",
        "/tmp",
        "--ro-bind",
        str(ROOT / ".venv"),
        "/venv",
        "--ro-bind",
        node,
        "/node/bin/node",
        "--ro-bind",
        str(work),
        "/repo",
        "--size",
        "67108864",
        "--tmpfs",
        "/repo/backend/data",
        "--ro-bind",
        str(ROOT / "frontend/node_modules"),
        "/repo/frontend/node_modules",
        "--setenv",
        "PATH",
        "/node/bin:/venv/bin:/usr/bin",
        "--setenv",
        "HOME",
        "/tmp",
        "--setenv",
        "ASTRA_TESTING",
        "1",
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--chdir",
        "/repo/" + folder,
        "--",
        "/usr/bin/prlimit",
        "--core=0",
        "--cpu=150",
        "--nofile=512",
        "--fsize=33554432",
        "--nproc=256",
        "--",
        *cmd,
    ]
    started = time.monotonic()
    with tempfile.TemporaryFile() as output:
        try:
            result = subprocess.run(
                args,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                timeout=180,
                check=False,
            )
            code = result.returncode
        except subprocess.TimeoutExpired:
            code = 124
        output.seek(max(0, output.tell() - 1500))
        return {
            "command": cmd,
            "folder": folder,
            "exit_code": code,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
            "tail": output.read(1500).decode(errors="replace"),
        }


def check_plan(files):
    """Only the trusted checkout defines commands. A task may select test files, never flags."""
    py = sorted(p for p in files if p.endswith(".py"))
    if py:
        yield ".", ["/venv/bin/ruff", "check", "--no-cache", "--", *py]
    tests = {"tests/agent"}
    ui = {"tests/agentConsole.test.mjs"}
    if any("ledger" in p.lower() or "profit_guard" in p for p in files):
        tests.update(
            (
                "tests/core/test_public_ledger_api.py",
                "tests/trading/test_ledger_evidence_join.py",
                "tests/trading/test_v170_profit_guard.py",
            )
        )
        ui.add("tests/ledgerFormat.test.mjs")
    for path in files:
        p = Path(path)
        if (
            path.startswith("backend/tests/")
            and p.match("test_*.py")
            and not path.startswith("backend/tests/agent/")
        ):
            tests.add(path.removeprefix("backend/"))
        if path.startswith("frontend/tests/") and path.endswith(".test.mjs"):
            ui.add(path.removeprefix("frontend/"))
    yield (
        "backend",
        [
            "/venv/bin/python",
            "-m",
            "pytest",
            "-q",
            "-o",
            "cache_dir=/tmp/pytest-cache",
            *sorted(tests),
        ],
    )
    yield "frontend", ["node", "scripts/lint.mjs"]
    yield (
        "frontend",
        [
            "node",
            "node_modules/vue-tsc/bin/vue-tsc.js",
            "--noEmit",
            "--pretty",
            "false",
            "-p",
            "tsconfig.app.json",
        ],
    )
    yield "frontend", ["node", "--test", *sorted(ui)]


def sign_receipt(report, key):
    # Never carry code-controlled command output into dashboard sessions.
    public = {
        **report,
        "checks": [
            {k: v for k, v in c.items() if k != "tail"} for c in report["checks"]
        ],
    }
    payload = json.dumps(public, sort_keys=True, separators=(",", ":"))
    return {"payload": payload, "signature": key.sign(payload.encode()).hex()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", type=Path)
    parser.add_argument(
        "--patch", type=Path, help="Write the tested patch to a NEW file on success"
    )
    parser.add_argument(
        "--receipt", type=Path, help="Write a signed receipt to a NEW file"
    )
    parser.add_argument(
        "--signing-key",
        type=Path,
        help="Local Ed25519 PEM key, never mounted in the sandbox",
    )
    args = parser.parse_args()
    if bool(args.receipt) != bool(args.signing_key):
        parser.error("--receipt and --signing-key must be supplied together")
    if any(
        p and (p.exists() or p.is_symlink()) for p in (args.patch, args.receipt)
    ) or (
        args.patch and args.receipt and args.patch.resolve() == args.receipt.resolve()
    ):
        parser.error("Use distinct new output paths")
    key = None
    if args.signing_key:
        path = args.signing_key.resolve(strict=True)
        if (
            path.stat().st_mode & 0o077
            or not path.is_file()
            or path.stat().st_size > 8192
            or any(
                path.is_relative_to(root.resolve())
                for root in (
                    ROOT,
                    Path("/usr"),
                    ROOT / ".venv",
                    ROOT / "frontend/node_modules",
                )
            )
        ):
            parser.error(
                "Use a private key outside the repository and sandbox mounts with mode 0600"
            )
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            parser.error("Expected Ed25519 key")
    if not args.task.is_file() or args.task.stat().st_size > 512000:
        parser.error("Invalid or oversized task")
    raw = args.task.read_bytes()
    task = json.loads(raw)
    with tempfile.TemporaryDirectory(prefix="astra-task-") as folder:
        work = Path(folder)
        revision, patch = prepare(task, work)
        checks = [
            run_check(work, folder, cmd) for folder, cmd in check_plan(task["files"])
        ]
        ok = all(c["exit_code"] == 0 for c in checks)
        report = {
            "format": "astra-checks-v1",
            "checked_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "task_sha256": hashlib.sha256(raw).hexdigest(),
            "patch_sha256": hashlib.sha256(patch.encode()).hexdigest(),
            "revision": revision,
            "files": sorted(task["files"]),
            "checks": checks,
            "status": "checks_passed" if ok else "checks_failed",
            "deployed": False,
        }
        if args.receipt:
            with args.receipt.open("x", encoding="utf8") as out:
                json.dump(sign_receipt(report, key), out)
        if ok and args.patch:
            with args.patch.open("xb") as out:
                out.write(patch.encode())
        sys.stdout.write(json.dumps(report, indent=2) + "\n")
        return 0 if ok else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (
        OSError,
        ValueError,
        RuntimeError,
        subprocess.SubprocessError,
        RecursionError,
    ) as exc:
        sys.stderr.write(
            f"Task rejected or executor unavailable ({type(exc).__name__}). No checks attested.\n"
        )
        sys.exit(2)
