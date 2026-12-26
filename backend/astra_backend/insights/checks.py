"""Read-only historical input checks and offline archive rehearsal."""

import gzip
import json
import re
import sqlite3
import tarfile
import tempfile
import threading
import time
from pathlib import Path

from astra_backend.editions import get_edition
from astra_backend.trace.market_context import BAR_MS, cycle_market_context
from astra_backend.version import __version__
from .repository import inspect_database

_DRILL = threading.BoundedSemaphore(1)
LIMIT = 512 * 1024 * 1024


def archive_version(value):
    """Stable releases sort after all RCs of the same version."""
    match = re.fullmatch(
        r"([0-9]{1,9})\.([0-9]{1,9})\.([0-9]{1,9})(?:-rc\.([1-9][0-9]{0,8}))?", value
    )
    if not match:
        raise ValueError("incompatible_version")
    return (
        int(match[1]),
        int(match[2]),
        int(match[3]),
        match[4] is None,
        int(match[4] or 0),
    )


def archive_headers():
    return {"astra.venue": get_edition().venue, "astra.version": __version__}


def _copy(source, target, deadline):
    size = 0
    with target.open("xb") as dest:
        while chunk := source.read(256 * 1024):
            size += len(chunk)
            if size > LIMIT or time.monotonic() > deadline:
                raise ValueError("archive_limit")
            dest.write(chunk)


def drill(root, name):
    if not re.fullmatch(r"(?:local/)?[a-zA-Z0-9_.-]+\.tar\.gz(?:\.aes256)?", name):
        raise ValueError("invalid_archive")
    folder = (root / "backups").resolve()
    path = (folder / name).resolve()
    if (
        not path.is_relative_to(folder)
        or not path.is_file()
        or path.stat().st_size > LIMIT
    ):
        raise ValueError("invalid_archive")
    if not _DRILL.acquire(False):
        raise ValueError("drill_busy")
    try:
        deadline = time.monotonic() + 20
        with tempfile.TemporaryDirectory(prefix="astra-drill-") as tmp:
            temp = Path(tmp)
            if name.endswith(".aes256"):
                from scripts.backup_runtime import decrypt_archive
                from cryptography.exceptions import InvalidTag

                try:
                    path = decrypt_archive(
                        path, "ASTRA_BACKUP_ENCRYPTION_KEY", temp / "decrypted"
                    )
                except (InvalidTag, RuntimeError) as exc:
                    raise ValueError("decryption_failed") from exc
            with gzip.open(path, "rb") as src:
                _copy(src, temp / "archive.tar", deadline)
            return _inspect(temp, deadline)
    except (
        OSError,
        EOFError,
        tarfile.TarError,
        sqlite3.Error,
        UnicodeError,
        json.JSONDecodeError,
    ) as exc:
        raise ValueError("invalid_archive") from exc
    finally:
        _DRILL.release()


def _inspect(temp, deadline):
    files = 0
    dbs = []
    seen = set()
    with tarfile.open(temp / "archive.tar", "r:") as tar:
        headers = tar.pax_headers
        venue = headers.get("astra.venue")
        version = headers.get("astra.version")
        if venue and venue != get_edition().venue:
            raise ValueError("wrong_venue")
        if version is not None and archive_version(version) > archive_version(
            __version__
        ):
            raise ValueError("incompatible_version")
        for member in tar:
            key = Path(member.name)
            if (
                len(seen) >= 10000
                or time.monotonic() > deadline
                or member.size > LIMIT
                or member.issparse()
            ):
                raise ValueError("archive_limit")
            if (
                key.is_absolute()
                or ".." in key.parts
                or "\\" in member.name
                or key in seen
                or not (member.isfile() or member.isdir())
            ):
                raise ValueError("unsafe_member")
            seen.add(key)
            if member.isdir():
                continue
            files += 1
            if key.suffix in (".db", ".sqlite", ".sqlite3", ".json"):
                target = temp / f"entry-{files}"
                with tar.extractfile(member) as source:
                    _copy(source, target, deadline)
                if key.suffix == ".json":
                    if member.size > 16 * 1024 * 1024:
                        raise ValueError("archive_limit")
                    json.loads(target.read_bytes())
                else:
                    if member.size < 100 or len(dbs) >= 32:
                        raise ValueError("invalid_database")
                    dbs.append(inspect_database(target, deadline))
                target.unlink()
        if not files:
            raise ValueError("invalid_archive")
    return dict(
        files=files,
        databases=dbs,
        venue=venue,
        version=version,
        status="verified" if venue and version and dbs else "partial",
    )


def prefix_check(rows, compute):
    """Compare the full-series output to the last value of each causal prefix."""
    if len(rows) < 16:
        return {"status": "insufficient", "samples": 0}
    full = compute(rows)
    for i in range(14, len(rows) - 1):
        if rows[i + 1][0] - rows[i][0] != BAR_MS:
            return dict(status="gap", at=rows[i][0], samples=i - 14)
        current = compute(rows[: i + 1])[-1]
        for field in full[i].keys() | current.keys():
            if full[i].get(field) != current.get(field):
                return dict(
                    status="diverged", at=rows[i][0], field=field, samples=i - 13
                )
    return dict(status="consistent", samples=len(rows) - 15)


def indicators(rows):
    from scripts.factors.dual_engine import _calc_ema, _calc_wilder_rsi

    closes = []
    out = []
    for row in rows:
        closes.append(float(row[4]))
        ema = _calc_ema(closes, 12)
        out.append(
            dict(
                ema=ema,
                rsi=_calc_wilder_rsi(closes),
                above_ema=bool(ema and closes[-1] > ema),
            )
        )
    return out


def check_cycle(store, scope, cycle_id, symbol):
    context = cycle_market_context(store, scope, cycle_id, symbol)
    if not context:
        raise ValueError("missing_input")
    cutoff = context["as_of_ms"]
    cycle = store.get_cycle(cycle_id, include_snapshot=False, include_news=True)
    if not cycle or cycle["account_key"] != scope:
        raise ValueError("missing_input")
    news = cycle.get("news_events") or []
    late = sum(int(n.get("updated_at_ms") or 0) > cutoff for n in news)
    rows = [r for r in context["candles"] if r[0] + BAR_MS <= cutoff]
    result = prefix_check(rows, indicators)
    for left, right in zip(rows, rows[1:]):
        if right[0] - left[0] != BAR_MS:
            result = dict(status="gap", at=left[0], samples=0)
            break
    if rows and cutoff - rows[-1][0] >= 2 * BAR_MS:
        result["status"] = "gap"
    if late:
        result["status"] = "future_news"
    return dict(
        **result,
        cutoff=cutoff,
        symbol=symbol,
        closed_bars=len(rows),
        late_news=late,
        news_unknown=sum(not n.get("updated_at_ms") for n in news),
        checked=["EMA12", "RSI14", "close>EMA12"],
    )
