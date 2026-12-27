import argparse
import importlib.util
import json
from pathlib import Path
import subprocess
from unittest.mock import Mock

import pytest

from astra_backend import deployment_updates as updates
from astra_backend.deployment_updates import fetch_manifest


def manifest(edition="okx", version="9.4.0", **changes):
    return json.dumps({
        "schema_version": 1, "edition": edition, "version": version, "tag": f"v{version}",
        "commit": "b" * 40, "published_at": "2026-12-09T12:00:00Z",
        "notes_url": updates.notes_url(edition, version), "withdrawn": [], **changes,
    }).encode()


@pytest.fixture
def check(monkeypatch):
    monkeypatch.setattr(updates, "_checks", {e: updates._ManifestCheck() for e in updates.EDITIONS})
    fetch = Mock(side_effect=lambda edition: manifest(edition, "9.4.0" if edition == "okx" else "9.3.1"))
    monkeypatch.setattr(updates, "fetch_manifest", fetch)
    return fetch


def test_notice_compares_versions_and_isolates_editions(check):
    assert updates.stable_update_status("okx", "9.3.1")["update_available"]
    assert not updates.stable_update_status("okx", "9.4.0")["update_available"]
    assert updates.stable_update_status("okx", "9.4.0-rc.2")["update_available"]
    assert not updates.stable_update_status("okx", "9.10.0")["update_available"]
    assert not updates.stable_update_status("binance", "9.3.1")["update_available"]
    assert [call.args for call in check.call_args_list] == [("okx",), ("binance",)]


def test_failure_keeps_last_success_but_removes_notice_until_recovery(check):
    success = updates.stable_update_status("okx", "9.3.1")
    check.side_effect = OSError("offline")
    failure = updates.stable_update_status("okx", "9.3.1", force=True)
    assert failure["latest_version"] == success["latest_version"]
    assert failure["last_success_at"] == success["last_success_at"]
    assert not failure["check_ok"] and not failure["update_available"]
    updates.stable_update_status("okx", "9.3.1")
    assert check.call_count == 2
    check.side_effect = None
    check.return_value = manifest()
    assert updates.stable_update_status("okx", "9.3.1", force=True)["update_available"]


def test_withdrawal_supports_previous_or_no_release(check):
    check.side_effect = None
    check.return_value = manifest(version="9.3.1", withdrawn=["9.4.0"])
    status = updates.stable_update_status("okx", "9.4.0")
    assert status["current_withdrawn"] and not status["update_available"]
    check.return_value = manifest(version=None, tag=None, commit=None, published_at=None, notes_url=None, withdrawn=["9.4.0"])
    status = updates.stable_update_status("okx", "9.3.1", force=True)
    assert status["check_ok"] and status["latest_version"] is None and not status["update_available"]


@pytest.mark.parametrize("changes", [
    {"version": "9.4.0-rc.1"}, {"tag": "main"}, {"commit": "short"}, {"schema_version": True},
    {"epoch": True}, {"epoch": -1},
    {"published_at": "2026-12-09"}, {"notes_url": "https://github.com/unofficial/repo/releases/tag/v9.4.0"},
    {"edition": "gate"}, {"withdrawn": ["9.4.0"]},
])
def test_rejects_invalid_release_metadata(changes):
    data = json.loads(manifest()) | changes
    with pytest.raises(ValueError):
        updates.parse_manifest(json.dumps(data).encode(), "okx")


def load_script(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ROOT = Path(__file__).resolve().parents[3]


def test_host_prepare_pins_annotated_tag_even_after_main_advances(tmp_path, monkeypatch):
    host = load_script(ROOT / "backend" / "deploy" / "stable_release.py")
    repo = tmp_path / "origin"
    repo.mkdir()
    host.git(repo, "init", "-b", "main")
    host.git(repo, "config", "user.email", "test@example.invalid")
    host.git(repo, "config", "user.name", "Stable Release Test")
    host.git(repo, "commit", "--allow-empty", "-m", "previous")
    previous = host.git(repo, "rev-parse", "HEAD")
    host.git(repo, "commit", "--allow-empty", "-m", "release")
    target = host.git(repo, "rev-parse", "HEAD")
    host.git(repo, "tag", "-a", "v9.4.0", "-m", "release")
    host.git(repo, "commit", "--allow-empty", "-m", "work in progress")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{repo.as_uri()}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", f"https://github.com/{updates.official_repository('okx')}.git")
    fetch = Mock(return_value=manifest(commit=target))
    monkeypatch.setattr(host, "fetch_manifest", fetch)
    release = host.checked_target("okx", "9.4.0", target)
    args = argparse.Namespace(edition="okx", from_checkout=None, from_revision=previous,
                              destination=tmp_path / "prepared", build="none")
    host.prepare(args, release)
    assert host.git(args.destination, "rev-parse", "HEAD") == target
    assert host.git(repo, "rev-parse", "HEAD") != target
    assert fetch.call_count == 2

    host.git(repo, "tag", "-f", "v9.4.0")
    args.destination = tmp_path / "moved"
    with pytest.raises(ValueError, match="different commit"):
        host.prepare(args, release)

    fetch.return_value = manifest(commit="c" * 40)
    with pytest.raises(ValueError, match="changed or been withdrawn"):
        host.checked_target("okx", "9.4.0", target)


def test_publisher_requires_candidate_checks_and_preserves_release_on_retry(monkeypatch):
    release = load_script(ROOT / "tools" / "publish_stable_release.py")
    commit = "b" * 40
    args = argparse.Namespace(edition="gate", operation="publish", version="9.4.0", commit=commit, fallback="")
    ci = Mock(side_effect=subprocess.CalledProcessError(1, ["gh", "run", "list"]))
    tags = Mock(return_value=commit)
    monkeypatch.setattr(release, "check_candidate", ci)
    monkeypatch.setattr(release, "tag_commit", tags)
    with pytest.raises(subprocess.CalledProcessError):
        release.new_manifest(args, None)
    tags.assert_not_called()

    ci.side_effect = None
    monkeypatch.setattr(release, "release_details", Mock(return_value={"publishedAt": "2026-12-09T12:00:00Z"}))
    previous = release.new_manifest(args, None)
    assert release.new_manifest(args, previous) == previous
    args.operation = "withdraw"
    withdrawn = release.new_manifest(args, previous)
    assert updates.parse_manifest(withdrawn, "gate").release is None
    assert release.new_manifest(args, withdrawn) == withdrawn
    args.operation = "publish"
    with pytest.raises(ValueError, match="eligible version"):
        release.new_manifest(args, withdrawn)


def test_epoch_reset_upgrades_legacy_test_versions_to_ga_v101(monkeypatch):
    monkeypatch.setattr(updates, "_checks", {e: updates._ManifestCheck() for e in updates.EDITIONS})
    monkeypatch.setattr(
        updates,
        "fetch_manifest",
        Mock(side_effect=lambda edition: manifest(edition, "1.0.1", epoch=1)),
    )
    # Pre-GA test nodes (v9.4.0) see v1.0.1 GA as an eligible upgrade; GA nodes never downgrade to v9.4.0.
    legacy_node = updates.stable_update_status("okx", "9.4.0")
    assert legacy_node["update_available"] is True
    assert legacy_node["release_epoch"] == 1
    ga_current = updates.stable_update_status("gate", "1.0.1")
    assert ga_current["update_available"] is False

    monkeypatch.setattr(
        updates,
        "fetch_manifest",
        Mock(side_effect=lambda edition: manifest(edition, "9.4.0")),
    )
    ga_vs_old = updates.stable_update_status("binance", "1.0.1")
    assert ga_vs_old["update_available"] is False

    release = load_script(ROOT / "tools" / "publish_stable_release.py")
    monkeypatch.setattr(release, "check_candidate", Mock())
    monkeypatch.setattr(release, "tag_commit", Mock(return_value="b" * 40))
    monkeypatch.setattr(release, "release_details", Mock(return_value={"publishedAt": "2026-12-09T12:00:00Z"}))
    legacy_manifest = manifest("okx", "9.4.0")
    ga_args = argparse.Namespace(edition="okx", operation="publish", version="1.0.1", commit="b" * 40, fallback="")
    ga_payload = release.new_manifest(ga_args, legacy_manifest)
    parsed = updates.parse_manifest(ga_payload, "okx")
    assert parsed.release is not None
    assert parsed.release.version == "1.0.1"
    assert parsed.release.epoch == 1


def test_manifest_retry_is_bounded_and_skips_invalid_responses(monkeypatch):
    request = Mock(side_effect=[TimeoutError(), manifest(), TimeoutError(), TimeoutError(), ValueError("bad response")])
    monkeypatch.setattr(updates, "_request_manifest", request)
    monkeypatch.setattr(updates.time, "sleep", Mock())
    assert fetch_manifest("okx") == manifest()
    with pytest.raises(TimeoutError):
        fetch_manifest("okx")
    with pytest.raises(ValueError):
        fetch_manifest("okx")
    assert request.call_count == 5
