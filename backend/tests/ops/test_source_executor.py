"""Trust boundaries for the independent source-task verifier."""

import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

from astra_backend.agent import config, project

ROOT = Path(__file__).resolve().parents[3]
NAME = "backend/astra_backend/agent/demo.py"


@pytest.fixture
def executor(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "verify_agent_task", ROOT / "tools/verify_agent_task.py"
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def draft(tmp_path, monkeypatch, executor):
    root = tmp_path / "source"
    path = root / NAME
    path.parent.mkdir(parents=True)
    path.write_text("value = 1\n")
    for folder in ("frontend", "tools", "backend/config"):
        (root / folder).mkdir()
        (root / folder / "example").write_text("local")
    (root / "backend/.env").write_text("private")
    for args in (
        ["init", "-q"],
        ["add", "."],
        [
            "-c",
            "user.name=local",
            "-c",
            "user.email=test@example.org",
            "commit",
            "-qm",
            "base",
        ],
    ):
        subprocess.run(["git", *args], cwd=root, timeout=10, check=True)
    rev = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=root, text=True, timeout=10
    ).strip()
    monkeypatch.setattr(executor, "ROOT", root)
    monkeypatch.setattr(project, "ROOT", root)
    path.write_bytes(b"value = 1\r\n")
    monkeypatch.setattr(project, "catalog", lambda: (rev, project.build_index([NAME])))
    return project.draft_patch(
        [dict(path=NAME, before="value = 1", after="value = 2")],
        "one change",
        "open demo",
        "value is 2",
    )


def test_verifier_reproduces_exact_changes_without_mutating_checkout(
    executor, draft, tmp_path
):
    target = tmp_path / "extracted"
    executor.prepare(draft, target)
    assert (target / NAME).read_bytes() == b"value = 2\n"
    assert (executor.ROOT / NAME).read_bytes() == b"value = 1\r\n"
    assert not (target / "backend/.env").exists()
    assert not (target / "backend/config").exists()
    assert draft["files"][NAME] == hashlib.sha256(b"value = 1\n").hexdigest()
    for modified in (
        dict(command="run"),
        dict(revision="a" * 40),
        dict(patch="bad"),
        dict(files={NAME: "0" * 64}),
        dict(status="deployed"),
        dict(edits=[dict(path="../a", before="a", after="b")]),
    ):
        with pytest.raises(ValueError):
            executor.prepare({**draft, **modified}, tmp_path / "invalid")


def test_fixed_checks_and_signed_receipt(executor, monkeypatch):
    plan = list(
        executor.check_plan(
            [
                "backend/scripts/ledger/evidence_join.py",
                "backend/tests/ops/test_demo.py",
            ]
        )
    )
    assert "tests/trading/test_ledger_evidence_join.py" in plan[1][1]
    assert "tests/ops/test_demo.py" in plan[1][1]
    assert "tests/ledgerFormat.test.mjs" in plan[-1][1]
    key = Ed25519PrivateKey.generate()
    value = key.public_key().public_bytes_raw().hex()
    monkeypatch.setenv("ASTRA_AGENT_EXECUTOR_PUBLIC_KEY", value)
    assert config.load_agent_config()["executor_public_key"] == value
    monkeypatch.setenv("ASTRA_AGENT_EXECUTOR_PUBLIC_KEY", "invalid")
    assert not config.load_agent_config()["executor_public_key"]
    receipt = executor.sign_receipt(
        dict(checks=[dict(exit_code=1, tail="private")]), key
    )
    assert "private" not in receipt["payload"]
    key.public_key().verify(
        bytes.fromhex(receipt["signature"]), receipt["payload"].encode()
    )
    assert json.loads(receipt["payload"])["checks"] == [dict(exit_code=1)]
