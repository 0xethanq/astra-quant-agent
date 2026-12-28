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
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from astra_backend.agent.project import allowed, render


def prepare(task: dict, work: Path):
    revision = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, timeout=10
    ).strip()
    if (
        task.get("kind") != "source_patch"
        or task["revision"] != revision
        or task.get("status") != "draft"
    ):
        raise ValueError("Check out the exact base commit in a trusted checkout")
    if not 1 <= len(task["edits"]) <= 12:
        raise ValueError("Invalid edit count")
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
    for name, new in changes.items():
        (work / name).write_bytes(new.encode())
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
        "--cpu=150",
        "--nofile=512",
        "--fsize=33554432",
        "--nproc=256",
        "--",
        *cmd,
    ]
    with tempfile.TemporaryFile() as output:
        result = subprocess.run(
            args,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            timeout=180,
            check=False,
        )
        output.seek(max(0, output.tell() - 1500))
        return {
            "command": cmd,
            "exit_code": result.returncode,
            "tail": output.read().decode(errors="replace"),
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", type=Path)
    parser.add_argument(
        "--patch", type=Path, help="Write the tested patch to a NEW file on success"
    )
    args = parser.parse_args()
    if args.task.stat().st_size > 512000:
        raise ValueError("Task too large")
    raw = args.task.read_bytes()
    with tempfile.TemporaryDirectory(prefix="astra-task-") as folder:
        work = Path(folder)
        revision, patch = prepare(json.loads(raw), work)
        checks = [
            run_check(
                work,
                "backend",
                [
                    "/venv/bin/python",
                    "-m",
                    "pytest",
                    "-q",
                    "-o",
                    "cache_dir=/tmp/pytest-cache",
                    "tests/agent",
                ],
            ),
            run_check(
                work,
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
            ),
        ]
        ok = all(c["exit_code"] == 0 for c in checks)
        report = {
            "task_sha256": hashlib.sha256(raw).hexdigest(),
            "revision": revision,
            "checks": checks,
            "status": "checks_passed" if ok else "checks_failed",
            "deployed": False,
        }
        sys.stdout.write(json.dumps(report, indent=2) + "\n")
        if ok and args.patch:
            with args.patch.open("x", encoding="utf8") as out:
                out.write(patch)
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
