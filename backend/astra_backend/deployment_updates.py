"""Compare the commit embedded in a Docker image to the official release branch."""
from functools import lru_cache
import re
import time
from typing import Any

import httpx

from astra_backend.version import APP_REPO


_API = "https://api.github.com/repos/" + APP_REPO.removeprefix("https://github.com/")
_BRANCH = "main"
_SHA = re.compile(r"[a-f0-9]{40}")


@lru_cache(maxsize=1)
def _compare(revision: str, _time_bucket: int) -> tuple[str, int, int]:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "AstraQuant-updater"}
    with httpx.Client(headers=headers, timeout=5.0) as client:
        response = client.get(f"{_API}/git/ref/heads/{_BRANCH}")
        response.raise_for_status()
        head = response.json()["object"]["sha"]
        if not isinstance(head, str) or not _SHA.fullmatch(head):
            raise ValueError("Invalid upstream revision")
        if head == revision:
            return head, 0, 0

        response = client.get(f"{_API}/compare/{revision}...{head}", params={"per_page": 1})
        response.raise_for_status()
        comparison = response.json()
        # GitHub reports the difference from the perspective of the remote head.
        ahead, behind = comparison["behind_by"], comparison["ahead_by"]
        if any(type(n) is not int or n < 0 for n in (ahead, behind)):
            raise ValueError("Invalid upstream comparison")
        return head, ahead, behind


def clear_docker_update_cache() -> None:
    _compare.cache_clear()


def docker_update_status(revision: str) -> dict[str, Any]:
    status: dict[str, Any] = {
        "deployment": "docker", "branch": _BRANCH, "local": "", "remote": "",
        "ahead": 0, "behind": 0, "dirty": False,
    }
    if not _SHA.fullmatch(revision):
        return {**status, "error": "镜像缺少构建提交号，无法检查更新"}

    status["local"] = revision[:8]
    try:
        remote, ahead, behind = _compare(revision, int(time.monotonic()) // 300)
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        return {**status, "error": "无法与 GitHub 主分支比较当前镜像"}
    return {**status, "remote": remote[:8], "ahead": ahead, "behind": behind}
