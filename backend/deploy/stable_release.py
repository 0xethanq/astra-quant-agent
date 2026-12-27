#!/usr/bin/env python3
"""Verify or prepare an official stable release without touching running services."""

import argparse
from http.client import HTTPException
import logging
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "astra_backend"))
from env_loader import env_value
from deployment_updates import (  # noqa: E402
    EDITIONS, StableRelease, fetch_manifest, official_repository, parse_manifest, valid_commit,
)


_logger = logging.getLogger(__name__)


def checked_target(edition: str, version: str, commit: str) -> StableRelease:
    payload = fetch_manifest(edition)
    if payload is None:
        raise ValueError("The stable release manifest is unavailable")
    target = parse_manifest(payload, edition).release
    if not target or (target.version, target.commit) != (version, commit):
        raise ValueError("The stable release has changed or been withdrawn. Check for updates again.")
    return target


def git(directory: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(directory), *args], text=True, timeout=600).strip()


def build_source(destination: Path) -> None:
    venv = destination / "backend" / ".venv"
    subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True, timeout=1800)
    venv_python = venv / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    subprocess.run([str(venv_python), "-m", "pip", "install", "-r", str(destination / "backend/requirements.txt")], check=True, timeout=1800)
    frontend = destination / "frontend"
    npm = shutil.which("npm")
    if npm is None:
        raise ValueError("npm is required to build the frontend")
    subprocess.run([npm, "ci"], cwd=frontend, check=True, timeout=1800)
    build = [npm, "run", "build"]
    images = frontend / "public" / "images"
    if not images.is_file() or images.read_text(encoding="utf-8").strip() != "../../backend/docs/images":
        subprocess.run(build, cwd=frontend, check=True, timeout=1800)
        return

    # Git with core.symlinks=false stores the documentation symlink as a text file.
    # Restore that tracked file after building so later upgrades see a clean checkout.
    with TemporaryDirectory(dir=frontend) as temporary:
        placeholder = Path(temporary) / "image-link"
        images.rename(placeholder)
        try:
            shutil.copytree(destination / "backend" / "docs" / "images", images)
            subprocess.run(build, cwd=frontend, check=True, timeout=1800)
        finally:
            if images.exists():
                images.rename(Path(temporary) / "copied-images")
            placeholder.rename(images)


def build_docker(destination: Path, edition: str, target: StableRelease) -> None:
    image = f"astraquant:{edition}-{target.tag}-{target.commit}"
    command = [
        "docker", "build", "--tag", image,
        "--build-arg", f"ASTRA_EDITION={edition}",
        "--build-arg", f"ASTRA_BUILD_REVISION={target.commit}",
    ]
    for key in ("ASTRA_SITE_URL", "ASTRA_REPO_URL", "ASTRA_STRICT_PROMO_MODE"):
        if env_value(key) is not None:
            command.extend(("--build-arg", key))
    subprocess.run([*command, str(destination)], check=True, timeout=1800)
    _logger.info("Prepared image: %s", image)


def prepare(args: argparse.Namespace, target: StableRelease) -> None:
    current = args.from_revision
    if args.from_checkout:
        if git(args.from_checkout, "status", "--porcelain"):
            raise ValueError("The current source checkout has local changes")
        current = git(args.from_checkout, "rev-parse", "HEAD")
    if current is not None and not valid_commit(current):
        raise ValueError("Expected a full SHA for the current revision")

    destination = args.destination.resolve()
    destination.mkdir()
    try:
        git(destination, "init", "--quiet")
        repository = f"https://github.com/{official_repository(args.edition)}.git"
        git(destination, "remote", "add", "origin", repository)
        git(destination, "fetch", "--no-tags", "origin", f"refs/tags/{target.tag}")
        if git(destination, "rev-parse", "FETCH_HEAD^{commit}") != target.commit:
            raise ValueError("The official tag points to a different commit")
        if current:
            try:
                git(destination, "merge-base", "--is-ancestor", current, target.commit)
            except subprocess.CalledProcessError as exc:
                raise ValueError("The installed commit is outside the target history. Review the migration on the host.") from exc
        git(destination, "checkout", "--quiet", "--detach", target.commit)
        if args.build == "source":
            build_source(destination)
        elif args.build == "docker":
            build_docker(destination, args.edition, target)
        checked_target(args.edition, target.version, target.commit)
    except Exception:
        _logger.error("Preparation stopped. No services were changed. Staging directory: %s", destination)
        raise
    _logger.info("Prepared %s (%s) in %s", target.tag, target.commit, destination)


def main() -> int:
    logging.basicConfig(stream=sys.stdout, format="%(message)s", level=logging.INFO)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("verify", "prepare"):
        subparser = commands.add_parser(command)
        subparser.add_argument("--edition", choices=EDITIONS, required=True)
        subparser.add_argument("--version", required=True)
        subparser.add_argument("--commit", required=True)
        if command == "prepare":
            subparser.add_argument("--destination", type=Path, required=True)
            subparser.add_argument("--build", choices=("source", "docker", "none"), default="none")
            previous = subparser.add_mutually_exclusive_group()
            previous.add_argument("--from-checkout", type=Path)
            previous.add_argument("--from-revision")
    args = parser.parse_args()
    try:
        target = checked_target(args.edition, args.version, args.commit)
        if args.command == "prepare":
            prepare(args, target)
        else:
            _logger.info("Confirmed %s (%s) is still available for %s", target.tag, target.commit, args.edition)
    except (OSError, HTTPException, KeyError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Stable release: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
