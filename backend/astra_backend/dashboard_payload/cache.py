"""仪表盘缓存持久化与 STALE 降级本地数据注入（路径与读取回调由调用方注入）。"""
from __future__ import annotations

from collections import deque
import hashlib
import json
import logging
import os
import tempfile
from typing import Any, Callable

from fastapi.responses import JSONResponse as _JSONResponse

from scripts.trader.entry_outcomes import with_entry_outcomes

from astra_backend.dashboard_payload.market import _is_meaningful_dashboard_snapshot

__all__ = [
    "load_persisted_dashboard_cache",
    "persist_dashboard_cache",
    "_inject_local_data_into_stale",
    "PreSerializedJSONResponse",
    "get_serialized_all_payload",
]
_logger = logging.getLogger(__name__)
_LAST_PERSISTED_DIGEST: dict[str, str] = {}
_SERIALIZED_CACHE: dict[bool, tuple[Any, Any, int, bytes, str]] = {}


class PreSerializedJSONResponse(_JSONResponse):
    """JSONResponse carrying already-serialized UTF-8 bytes to avoid re-encoding per request."""

    def render(self, content: Any) -> bytes:
        return content if isinstance(content, (bytes, bytearray)) else super().render(content)


def get_serialized_all_payload(
    data: dict[str, Any],
    *,
    full: bool,
    slim_fn: Callable[[dict[str, Any]], dict[str, Any]],
) -> tuple[bytes, str]:
    ts = data.get("timestamp") if isinstance(data, dict) else None
    size = len(data) if isinstance(data, dict) else -1
    cached = _SERIALIZED_CACHE.get(full)
    if cached is not None and cached[0] is data and cached[1] == ts and cached[2] == size:
        return cached[3], cached[4]
    payload = data if full else slim_fn(data)
    body = _JSONResponse(payload).body
    etag = f'W/"{hashlib.blake2b(body, digest_size=12).hexdigest()}"'
    _SERIALIZED_CACHE[full] = (data, ts, size, body, etag)
    return body, etag


def load_persisted_dashboard_cache(cache_file: str | os.PathLike[str], ):
    try:
        with open(cache_file, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if _is_meaningful_dashboard_snapshot(data) else {}
    except Exception:
        return {}


def persist_dashboard_cache(cache_file: str | os.PathLike[str], data_dir: str | os.PathLike[str], data):
    if not _is_meaningful_dashboard_snapshot(data):
        return
    raw_text = json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n"
    cache_key = str(cache_file)
    digest = hashlib.blake2b(raw_text.encode("utf-8"), digest_size=12).hexdigest()
    if _LAST_PERSISTED_DIGEST.get(cache_key) == digest and os.path.exists(cache_file):
        return
    cache_dir = os.path.dirname(cache_file) or data_dir
    os.makedirs(cache_dir, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".dashboard-cache-", suffix=".json", dir=cache_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(raw_text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, cache_file)
        os.chmod(cache_file, 0o600)
        _LAST_PERSISTED_DIGEST[cache_key] = digest
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)


def _inject_local_data_into_stale(load_factor_lib: Callable[..., Any], load_cross_venue: Callable[..., Any], load_portfolio_risk: Callable[..., Any], build_factors: Callable[..., Any], build_health: Callable[..., Any], load_memory_md: Callable[..., Any], news_file: str | os.PathLike[str], history_file: str | os.PathLike[str], report_file: str | os.PathLike[str], last_prompt_file: str | os.PathLike[str], log_file: str | os.PathLike[str], ledger_file: str | os.PathLike[str], stale, positions, timestamp_full):
    """Inject local-only data (factor library, factors, news, review) into a stale cache.

    When OKX private endpoints are unavailable, the dashboard enters STALE mode
    and returns the last-known-good snapshot. However, local files like
    factor_library_snapshot.json, trading_state.json, ai_brain_decisions.json,
    news_sentiment.json and the review report do NOT depend on OKX private API
    and should always reflect their latest on-disk state.
    """
    # 7 梯队量化因子库
    stale["factor_library"] = load_factor_lib()

    # 行情/健康快照读取自本地文件，在 STALE 模式下仍保持更新
    stale["cross_venue"] = load_cross_venue()
    stale["portfolio_risk"] = load_portfolio_risk()

    # Factors list — rebuilt from local trading_state + ai_brain_decisions
    factors_list, state_data = build_factors(positions, timestamp_full)
    if factors_list:
        stale["factors"] = factors_list
        stale["state_snapshot"] = state_data

    # News intelligence — local file, no OKX dependency
    if os.path.exists(news_file):
        try:
            with open(news_file, "r", encoding="utf-8") as f:
                stale["news_intelligence"] = json.load(f)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            _logger.debug("Failed to read stale news file: %s", exc)

    # AI brain history — local file
    if os.path.exists(history_file):
        try:
            with open(history_file, "r", encoding="utf-8") as f:
                stale["ai_brain_history"] = with_entry_outcomes(json.load(f), os.path.dirname(history_file))
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            _logger.debug("Failed to read stale history file: %s", exc)

    # AI 决策健康度同为本地口径：STALE 模式下也必须新鲜（决策停更的原因正在这里）
    try:
        stale["ai_health"] = build_health(stale.get("ai_brain_history") or [])
    except Exception as exc:
        _logger.debug("Failed to compute stale ai_health: %s", exc)

    # Review report — local file
    if os.path.exists(report_file):
        try:
            with open(report_file, "r", encoding="utf-8") as f:
                stale["review"] = json.load(f)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            _logger.debug("Failed to read stale review report: %s", exc)

    # AI last prompt — local file
    if os.path.exists(last_prompt_file):
        try:
            with open(last_prompt_file, "r", encoding="utf-8") as f:
                stale["ai_last_prompt"] = f.read()
        except OSError as exc:
            _logger.debug("Failed to read stale last prompt: %s", exc)

    # AI trading memory — structured store first, legacy markdown as fallback
    try:
        stale["ai_trading_memory_md"] = load_memory_md()
    except Exception as exc:
        _logger.debug("Failed to load stale memory md: %s", exc)

    # Log lines — local file (bounded tail-read & redact just like live mode)
    if os.path.exists(log_file):
        try:
            from astra_backend.logging_setup import redact_sensitive_text
            tail: deque[str] = deque(maxlen=60)
            with open(log_file, "r", encoding="utf-8", errors="replace") as f:
                for raw_line in f:
                    stripped = raw_line.strip()
                    if stripped:
                        tail.append(redact_sensitive_text(stripped))
            stale["logs"] = list(tail)
        except OSError as exc:
            _logger.debug("Failed to read stale log lines: %s", exc)

    # Trades table — local ledger file
    if os.path.exists(ledger_file):
        try:
            with open(ledger_file, "r", encoding="utf-8") as f:
                raw_trades = json.load(f)
            if isinstance(raw_trades, list):
                rows = list(raw_trades)
                try:
                    from astra_backend.dashboard_payload.reset_state import read_reset_initial_state
                    from astra_backend.time_utils import parse_instant
                    reset_time_str, _ = read_reset_initial_state(os.path.dirname(str(ledger_file)))
                    reset_dt = parse_instant(reset_time_str)
                    if reset_dt is not None and reset_dt.year >= 2026:
                        filtered = []
                        for row in rows:
                            if not isinstance(row, dict) or row.get("status") == "holding":
                                filtered.append(row)
                                continue
                            dt = (
                                parse_instant(row.get("close_time"))
                                or parse_instant(row.get("open_time"))
                                or parse_instant(row.get("time"))
                            )
                            if dt is None or dt >= reset_dt:
                                filtered.append(row)
                        rows = filtered
                except Exception as exc:
                    _logger.debug("Failed to filter stale trades by reset time: %s", exc)
                try:
                    from scripts.ledger.canonical import canonicalize_ledger_rows
                    canonicalize_ledger_rows(rows)
                except Exception as exc:
                    _logger.debug("Failed to canonicalize stale trades: %s", exc)
                stale["trades"] = rows[:60]
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            _logger.debug("Failed to read stale ledger file: %s", exc)

    return stale
