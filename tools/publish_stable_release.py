#!/usr/bin/env python3
"""Publish or withdraw a stable release from the corresponding official repository."""

import argparse
from hashlib import sha256
from http.client import HTTPException
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend" / "astra_backend"))
from deployment_updates import (  # noqa: E402
    EDITIONS, fetch_manifest, infer_release_epoch, notes_url, official_repository,
    parse_manifest, release_version_key, valid_commit, version_key,
)


# Run on the portal host. The digest prevents an older workflow run from overwriting
# a release or withdrawal that was published after it read the current manifest.
_WRITE_MANIFEST = """
import fcntl, hashlib, os, pathlib, sys, tempfile

edition, expected = sys.argv[1:]
if edition not in ('okx', 'gate', 'binance'):
    raise SystemExit('Unknown edition')
directory = pathlib.Path('/opt/1panel/www/sites/astraquant.top/updates/v1') / edition
os.umask(0o022)
directory.mkdir(parents=True, exist_ok=True)
target = directory / 'stable.json'
payload = sys.stdin.buffer.read(32769)
if not payload or len(payload) > 32768:
    raise SystemExit('Invalid manifest size')
with (directory / '.publish.lock').open('a') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    current = target.read_bytes() if target.exists() else b''
    if current == payload:
        raise SystemExit(0)
    if hashlib.sha256(current).hexdigest() != expected:
        raise SystemExit('Stable manifest changed concurrently. Recheck and rerun the workflow.')
    fd, name = tempfile.mkstemp(dir=directory, prefix='.stable-')
    try:
        with os.fdopen(fd, 'wb') as output:
            os.fchmod(output.fileno(), 0o644)
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        os.replace(name, target)
    finally:
        pathlib.Path(name).unlink(missing_ok=True)
"""


def run(*args: str) -> str:
    return subprocess.check_output(args, text=True).strip()


def tag_commit(tag: str) -> str | None:
    ref = f"refs/tags/{tag}"
    refs = {name: commit for commit, name in (
        line.split() for line in run("git", "ls-remote", "origin", ref, f"{ref}^{{}}").splitlines()
    )}
    return refs.get(f"{ref}^{{}}", refs.get(ref))


def release_details(repo: str, tag: str, *, create: bool = False) -> dict:
    result = subprocess.run([
        "gh", "release", "view", tag, "--repo", repo,
        "--json", "isDraft,isPrerelease,publishedAt,tagName,url",
    ], text=True, capture_output=True)
    if result.returncode:
        if not create or "release not found" not in result.stderr.lower():
            raise ValueError(f"Could not read published release {tag}: {result.stderr.strip()}")
        run("gh", "release", "create", tag, "--repo", repo, "--verify-tag", "--title", tag, "--generate-notes")
        return release_details(repo, tag)
    release = json.loads(result.stdout)
    if release["isDraft"] or release["isPrerelease"] or release["tagName"] != tag or not release["publishedAt"]:
        raise ValueError(f"{tag} must be a published, non-prerelease GitHub release")
    return release


def check_candidate(repo: str, version: str, commit: str) -> None:
    if not valid_commit(commit):
        raise ValueError("Expected the candidate's full SHA")
    run("git", "fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main")
    run("git", "merge-base", "--is-ancestor", commit, "origin/main")
    for path, expected in (
        ("backend/astra_backend/version.py", f'__version__ = "{version}"'),
        ("frontend/src/config/version.ts", f"export const APP_VERSION_RAW = '{version}'"),
    ):
        if expected not in (line.strip().rstrip(";") for line in run("git", "show", f"{commit}:{path}").splitlines()):
            raise ValueError(f"{path} does not declare version {version} at {commit}")
    ci_runs = json.loads(run(
        "gh", "run", "list", "--repo", repo, "--workflow", "ci.yml", "--branch", "main",
        "--commit", commit, "--status", "success", "--limit", "1", "--json", "conclusion,headSha",
    ))
    if not any(ci["headSha"] == commit and ci["conclusion"] == "success" for ci in ci_runs):
        raise ValueError("The exact candidate SHA must have a successful CI run on main")


def new_manifest(args: argparse.Namespace, previous: bytes | None) -> bytes:
    version_key(args.version)
    repo = official_repository(args.edition)
    manifest = parse_manifest(previous, args.edition) if previous else None
    current = manifest.release if manifest else None
    withdrawn = set(manifest.withdrawn if manifest else ())
    if args.operation == "publish":
        target_epoch = infer_release_epoch(args.version)
        if args.version in withdrawn or (
            current and release_version_key(args.version, target_epoch) < release_version_key(current.version, current.epoch)
        ):
            raise ValueError("Publishing requires an eligible version at or above the current stable release")
        if current and current.version == args.version and current.commit != args.commit:
            raise ValueError("A stable version cannot be assigned a different commit")
        check_candidate(repo, args.version, args.commit)
        version = args.version
        tag = f"v{version}"
        commit = tag_commit(tag)
        if commit is None:
            run("git", "push", "origin", f"{args.commit}:refs/tags/{tag}")
            commit = tag_commit(tag)
        if commit != args.commit:
            raise ValueError("The tag does not point to the verified candidate SHA")
        release = release_details(repo, tag, create=True)
    else:
        version = args.fallback or None
        if args.version in withdrawn and (current.version if current else None) == version and previous:
            return previous
        if not current or current.version != args.version:
            raise ValueError("Only the current stable release can be withdrawn")
        withdrawn.add(args.version)
        tag = f"v{version}" if version else None
        commit = None
        release = None
        if version:
            if release_version_key(version) >= release_version_key(args.version, current.epoch) or version in withdrawn:
                raise ValueError("The fallback must be an older, non-withdrawn release")
            commit = tag_commit(tag)
            if not valid_commit(commit):
                raise ValueError("The fallback must have an official release tag")
            check_candidate(repo, version, commit)
            release = release_details(repo, tag)
    manifest_epoch = infer_release_epoch(version) if version else None
    payload = json.dumps({
        "schema_version": 1, "edition": args.edition,
        **({"epoch": manifest_epoch} if manifest_epoch is not None else {}),
        "version": version, "tag": tag, "commit": commit,
        "published_at": release["publishedAt"] if release else None,
        "notes_url": notes_url(args.edition, version) if release else None,
        "withdrawn": sorted(withdrawn, key=release_version_key),
    }, indent=2).encode() + b"\n"
    parse_manifest(payload, args.edition)
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("publish", "withdraw"))
    parser.add_argument("--edition", choices=EDITIONS, required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--commit", default="")
    parser.add_argument("--fallback", default="")
    args = parser.parse_args()
    if os.environ.get("GITHUB_REPOSITORY", "").lower() != official_repository(args.edition):
        parser.error("Run this workflow in the official repository for the selected edition")
    try:
        previous = fetch_manifest(args.edition, allow_missing=True)
        payload = new_manifest(args, previous)
        if payload != previous:
            remote = shlex.join(["python3", "-c", _WRITE_MANIFEST, args.edition, sha256(previous or b"").hexdigest()])
            subprocess.run([
                "ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "IdentitiesOnly=yes",
                "--", os.environ["PORTAL_SSH_TARGET"], remote,
            ], input=payload, check=True)
        if fetch_manifest(args.edition) != payload:
            raise ValueError("The new manifest is not visible at the public URL. Verify portal routing and cache settings.")
    except (OSError, HTTPException, KeyError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"Stable release: {exc}\n")
    print(f"{args.edition}: {args.operation} {args.version} completed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
