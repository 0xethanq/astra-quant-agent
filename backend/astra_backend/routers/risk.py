"""Risk constants, instrument pool, baseline capital, and position close routes."""
from __future__ import annotations
from contextlib import contextmanager
from contextvars import ContextVar
import logging
from typing import Any, Iterator
from fastapi import APIRouter, Body, Header, HTTPException, Query

from astra_backend.config import settings, refresh_settings
from astra_backend.editions import get_edition
from astra_backend.exchanges.base import canonical_base
from astra_backend.i18n import http_error, request_locale, tr
from astra_backend.settings_store import update_env, remove_env
from astra_backend.account_baseline import update_initial_capital, update_reset_time
from astra_backend.audit import record as audit_record
from astra_backend import risk_config
from astra_backend.dependencies import (
    DATA_DIR, MAX_POOL_SIZE, MIN_POOL_SIZE, REQUEST_SESSION,
    app_attr, okx, read_json, require_admin_header, require_superadmin,
)
from astra_backend.schemas import (
    RiskConfigUpdate,
    RiskResetRequest,
    InitialCapitalUpdate,
    ResetTimeUpdate,
    InstrumentAddRequest,
    InstrumentDeleteRequest,
    ManualCloseRequest,
)
from astra_backend.okx_trade_service import fast_close_confirmed
from scripts.okx_rest import OKXNotConfigured
from scripts.instrument_pool import from_okx_instrument, load_instruments, mutate_instruments

router = APIRouter(tags=["risk"])

# 持仓快照由 dashboard 后台线程每 2s 刷新；超过此年龄视为"未知"，
# 未知 ≠ 无持仓（缺失≠0 红线）→ 删除标的这种破坏性操作在未知态必须 fail-closed。
HELD_SNAPSHOT_MAX_AGE_S = 90.0

_HOLDINGS_LOCALE: ContextVar[str | None] = ContextVar("_HOLDINGS_LOCALE", default=None)


@contextmanager
def _holdings_locale(locale: str) -> Iterator[None]:
    token = _HOLDINGS_LOCALE.set(locale)
    try:
        yield
    finally:
        _HOLDINGS_LOCALE.reset(token)


def _tracker_keys_for(inst_id: str, trackers: dict[str, Any]) -> list[str]:
    """真实 tracker key 形如 `BTC-USDT-SWAP_long` 或 `BTC_USDT_long`（ai_factor_trader 写入）。"""
    coin = canonical_base(inst_id)
    hits = []
    for key in trackers or {}:
        k = str(key).strip().upper()
        if k == inst_id or k.startswith(f"{inst_id}_") or k == coin or k.startswith(f"{coin}_"):
            hits.append(str(key))
    return sorted(hits)


def _live_holdings(inst_id: str, *, locale: str | None = None) -> tuple[bool, list[str], str]:
    """多所合一实时持仓判定（只读 dashboard 缓存，零网络）。

    返回 (是否持仓, 持仓场所列表, 未知原因)。未知原因非空 = 无法确认持仓，调用方须 fail-closed。
    """
    loc = locale if isinstance(locale, str) and locale else (_HOLDINGS_LOCALE.get() or request_locale())
    coin = canonical_base(inst_id)
    try:
        import astra_backend.dashboard_cache as dashboard_app
        cache = getattr(dashboard_app, "CACHE_DATA", None)
    except Exception as exc:  # 模块不可用/导入失败
        return False, [], tr("risk.holdings_module_unavailable", locale=loc, error=exc)
    if not isinstance(cache, dict):
        return False, [], tr("risk.holdings_unavailable", locale=loc)
    positions = cache.get("positions")
    if not isinstance(positions, list):
        return False, [], tr("risk.holdings_missing", locale=loc)
    health = cache.get("data_health") if isinstance(cache.get("data_health"), dict) else {}
    age = health.get("cache_age_seconds")
    if isinstance(age, (int, float)) and float(age) > HELD_SNAPSHOT_MAX_AGE_S:
        return False, [], tr("risk.holdings_stale", locale=loc, age=f"{float(age):.0f}")
    venues = set()
    active_venue = get_edition().venue
    for item in positions:
        if not isinstance(item, dict):
            continue
        held = str(item.get("instId") or "").strip().upper()
        if not held:
            continue
        if held == inst_id or canonical_base(held) == coin:
            venues.add(str(item.get("venue") or active_venue).strip().lower())
    return bool(venues), sorted(venues), ""


def _holdings_report(inst_id: str, trackers: dict[str, Any]) -> dict[str, Any]:
    keys = _tracker_keys_for(inst_id, trackers)
    held_live, venues, unknown = _live_holdings(inst_id)
    return {
        "tracker_keys": keys,
        "has_tracker": bool(keys),
        "held_live": held_live,
        "held_venues": venues,
        "holdings_unknown": unknown or None,
        "held": held_live or bool(keys),
    }


@router.get("/api/v1/admin/risk")
def admin_risk_get(equity: float | None = Query(default=None, description="可用权益（USDT），用于派生引擎当前口径"),
                   x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
                   accept_language: str | None = Header(default=None)) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    refresh_settings()
    require_admin_header(x_astra_session=x_astra_session)
    return {
        "schema": risk_config.schema(),
        "suites": risk_config.SUITES,
        "values": risk_config.current_values(),
        # 并排返回配置文件值与交易进程当前生效值
        "process_values": risk_config.process_values(),
        "process_freshness": risk_config.process_freshness(),
        "file_vs_process": risk_config.file_vs_process_diff(),
        "engine_values": risk_config.effective_engine_values(equity),
        "effect": tr("risk.effect_get", locale=loc),
    }


@router.post("/api/v1/admin/risk")
def admin_risk_update(payload: RiskConfigUpdate, x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"), accept_language: str | None = Header(default=None)) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    merged: dict[str, Any] = {}
    if payload.suite_id:
        try:
            merged.update(risk_config.suite_values(payload.suite_id))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    merged.update(payload.values)
    if not merged:
        raise http_error(400, "risk.no_changes", locale=loc)
    # 极端值（单标的占比≥50% / 日亏≥25% 权益 / 杠杆≥10x 等）必须逐字确认，
    # 否则一次误触即把硬风控放松到接近失效。阈值不是硬上限——显式确认后仍可越过。
    high_risk = risk_config.high_risk_changes(merged)
    if high_risk:
        if str(payload.confirmation or "").strip().upper() != risk_config.HIGH_RISK_PHRASE:
            audit_record("risk.config.update", "rejected_high_risk", {
                "actor": actor["username"], "items": high_risk,
            })
            sep = "; " if loc == "en-US" else "；"
            detail = sep.join(
                f"{i['label']} = {i['value'] * 100 if 'RATIO' in i['key'] else i['value']:g}"
                f"{' (threshold ' if loc == 'en-US' else '（阈值 '}{i['threshold'] * 100 if 'RATIO' in i['key'] else i['threshold']:g}{')' if loc == 'en-US' else '）'}"
                for i in high_risk
            )
            raise http_error(400, "risk.high_risk_confirm", locale=loc, phrase=risk_config.HIGH_RISK_PHRASE, detail=detail)
    before = risk_config.current_values()
    try:
        env_updates = risk_config.normalize(merged)
    except ValueError as exc:
        audit_record("risk.config.update", "failed", {"actor": actor["username"], "suite": payload.suite_id, "reason": str(exc)})
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    suite_mode = risk_config.suite_order_mode(payload.suite_id) if payload.suite_id else None
    update_env({**env_updates, **({"ASTRA_ORDER_MODE": suite_mode} if suite_mode else {})})
    refresh_settings()
    risk_config.reload_risk_constants()
    try:
        from scripts.instrument_pool import sync_pool_leverage_caps
        cur_v = risk_config.current_values()
        _sync_min = float(env_updates.get("ASTRA_MIN_LEVERAGE", cur_v.get("ASTRA_MIN_LEVERAGE", 2.0)))
        _sync_max = float(env_updates.get("ASTRA_MAX_LEVERAGE", cur_v.get("ASTRA_MAX_LEVERAGE", 5.0)))
        sync_pool_leverage_caps(min_leverage=_sync_min, max_leverage=_sync_max)
    except Exception as exc:
        logging.getLogger(__name__).warning("Failed to sync pool leverage caps after risk update: %s", exc)
    audit_record("risk.config.update", "success", {
        "actor": actor["username"],
        "suite": payload.suite_id or None,
        "changed": {k: {"before": before.get(k), "after": float(v)} for k, v in env_updates.items()},
        "high_risk_confirmed": [i["key"] for i in high_risk],
    })
    return {
        "updated": sorted(env_updates.keys()),
        "applied_suite": payload.suite_id or None,
        "order_mode": settings.order_mode,
        "values": risk_config.current_values(),
        "effect": tr("risk.effect_save", locale=loc),
    }


@router.post("/api/v1/admin/risk/reset")
def admin_risk_reset(payload: RiskResetRequest, x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"), accept_language: str | None = Header(default=None)) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    if payload.confirmation.strip().upper() != "RESET RISK":
        raise http_error(400, "risk.confirm_reset", locale=loc)
    remove_env(set(risk_config.reset_keys()))
    refresh_settings()
    risk_config.reload_risk_constants()
    try:
        from scripts.instrument_pool import sync_pool_leverage_caps
        cur_v = risk_config.current_values()
        sync_pool_leverage_caps(min_leverage=float(cur_v.get("ASTRA_MIN_LEVERAGE", 2.0)),
                                max_leverage=float(cur_v.get("ASTRA_MAX_LEVERAGE", 5.0)))
    except Exception as exc:
        logging.getLogger(__name__).warning("Failed to sync pool leverage caps after risk reset: %s", exc)
    audit_record("risk.config.reset", "success", {"actor": actor["username"]})
    return {
        "reset": True,
        "values": risk_config.current_values(),
        "effect": tr("risk.effect_reset", locale=loc),
    }


@router.put("/api/v1/admin/account-baseline")
def admin_update_account_baseline(payload: InitialCapitalUpdate, x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"), accept_language: str | None = Header(default=None)) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    actor = require_superadmin(x_astra_session)
    if payload.confirmation.strip().upper() != "UPDATE CAPITAL":
        raise http_error(400, "risk.confirm_capital", locale=loc)
    try:
        fn_update = app_attr("update_initial_capital", update_initial_capital)
        result = fn_update(payload.initial_capital)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    rec_audit = app_attr("audit_record", audit_record)
    rec_audit("account.baseline.update", "success", {
        "actor": actor["username"],
        "previous_initial_capital": result["previous_initial_capital"],
        "initial_capital": result["initial_capital"],
        "reset_time_preserved": result["reset_time"],
    })
    return {
        "updated": True,
        **result,
        "effect": tr("risk.effect_capital", locale=loc),
    }


@router.put("/api/v1/admin/account-baseline/reset-time")
def admin_update_reset_time(payload: ResetTimeUpdate, x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"), accept_language: str | None = Header(default=None)) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    actor = require_superadmin(x_astra_session)
    if payload.confirmation.strip().upper() != "UPDATE RESET TIME":
        raise http_error(400, "risk.confirm_reset_time", locale=loc)
    try:
        fn_update = app_attr("update_reset_time", update_reset_time)
        result = fn_update(payload.reset_time)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    rec_audit = app_attr("audit_record", audit_record)
    rec_audit("account.reset_time.update", "success", {
        "actor": actor["username"],
        "previous_reset_time": result["previous_reset_time"],
        "reset_time": result["reset_time"],
    })
    return {
        "updated": True,
        **result,
        "effect": tr("risk.effect_reset_time", locale=loc),
    }


@router.get("/api/v1/admin/instruments")
def admin_instruments(x_astra_admin_token: str | None = Header(default=None), accept_language: str | None = Header(default=None)) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    refresh_settings()
    require_admin_header(x_astra_admin_token)
    btc_id = get_edition().btc_symbol
    trackers = read_json("position_trackers.json", {})
    if not isinstance(trackers, dict):
        trackers = {}
    rows = []
    for item in load_instruments():
        with _holdings_locale(loc):
            report = _holdings_report(item["instId"], trackers)
        rows.append({
            **item,
            "protected": item["instId"] == btc_id,
            "has_tracker": report["has_tracker"],
            "tracker_keys": report["tracker_keys"],
            "held_live": report["held_live"],
            "held_venues": report["held_venues"],
            "holdings_unknown": report["holdings_unknown"],
            "removable": item["instId"] != btc_id and not report["held"] and not report["holdings_unknown"],
        })
    stale = [row for row in rows if row["holdings_unknown"] and not row["protected"]]
    return {
        "instruments": rows,
        "limits": {"minimum": MIN_POOL_SIZE, "maximum": MAX_POOL_SIZE, "btc_required": True},
        "holdings_snapshot": {
            "source": tr("risk.holdings_source", locale=loc),
            "max_age_seconds": HELD_SNAPSHOT_MAX_AGE_S,
            # 只统计"本可删除但因持仓未知而暂停"的标的（BTC 属保底标的，恒不可删，不计入）
            "unknown_count": len(stale),
        },
    }


@router.post("/api/v1/admin/instruments")
def add_admin_instrument(
    payload: InstrumentAddRequest,
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    refresh_settings()
    require_superadmin(x_astra_session)
    edition = get_edition()
    inst_id = payload.inst_id.upper()
    if not inst_id.endswith(edition.symbol_suffix):
        raise http_error(400, "risk.suffix_only", locale=loc, venue=edition.display_name, suffix=edition.symbol_suffix)
    if edition.venue == "okx":
        try:
            matches = okx.instruments("SWAP", inst_id)
        except Exception as exc:
            raise http_error(502, "risk.contract_verify_failed", locale=loc, venue="OKX", error=exc) from exc
        raw = matches[0] if matches else {}
        if raw.get("instId") != inst_id or raw.get("settleCcy") != "USDT" or raw.get("state") != "live":
            raise http_error(400, "risk.usdt_perp_only", locale=loc, venue="OKX")
        item = from_okx_instrument(raw)
    else:
        from astra_backend.exchanges.registry import get_adapter
        from scripts.instrument_pool import from_exchange_spec
        try:
            ad = get_adapter(edition.venue, settings.okx_environment)
            spec = ad.fetch_instrument_spec(inst_id, refresh=True)
        except Exception as exc:
            raise http_error(502, "risk.contract_verify_failed", locale=loc, venue=edition.display_name, error=exc) from exc
        if not spec or spec.inst_id != inst_id or spec.status != "trading":
            raise http_error(400, "risk.usdt_perp_only", locale=loc, venue=edition.display_name)
        item = from_exchange_spec(spec)

    # load→校验→改→save 整段持锁；
    # 去重与容量不变量放进锁内，避免"检查通过后另一个请求插进来"。
    def _append(pool: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if any(row["instId"] == inst_id for row in pool):
            raise http_error(409, "risk.already_in_pool", locale=loc, inst_id=inst_id)
        if len(pool) >= MAX_POOL_SIZE:
            raise http_error(409, "risk.pool_full", locale=loc, limit=MAX_POOL_SIZE)
        return [*pool, item]

    updated = mutate_instruments(_append)
    audit_record("instrument.add", "success", {"instId": inst_id})
    return {"added": item, "count": len(updated), "effective": "immediate", "message": tr("risk.added_to_pool", locale=loc, name=item["name"])}


@router.delete("/api/v1/admin/instruments/{inst_id}")
def delete_admin_instrument(
    inst_id: str,
    payload: InstrumentDeleteRequest | None = Body(default=None),
    confirmation: str | None = None,
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    refresh_settings()
    require_superadmin(x_astra_session)
    inst_id = inst_id.upper()
    conf = ((payload.confirmation if payload else None) or confirmation or "").strip().upper()
    if conf != f"REMOVE {inst_id}":
        audit_record("instrument.remove", "rejected_phrase", {"instId": inst_id, "provided": bool(conf)})
        raise http_error(400, "risk.confirm_remove", locale=loc, inst_id=inst_id)
    if inst_id == get_edition().btc_symbol:
        raise http_error(403, "risk.btc_sentinel_protected", locale=loc)
    current = load_instruments()
    if len(current) <= MIN_POOL_SIZE:
        raise http_error(409, "risk.pool_min", locale=loc, limit=MIN_POOL_SIZE)
    if not any(item["instId"] == inst_id for item in current):
        raise http_error(404, "risk.not_in_pool", locale=loc)
    trackers = read_json("position_trackers.json", {})
    if not isinstance(trackers, dict):
        trackers = {}
    with _holdings_locale(loc):
        report = _holdings_report(inst_id, trackers)
    if report["tracker_keys"]:
        audit_record("instrument.remove", "rejected_tracker", {"instId": inst_id, "tracker_keys": report["tracker_keys"]})
        raise http_error(409, "risk.remove_blocked_tracker", locale=loc, keys=", ".join(report["tracker_keys"]))
    if report["held_live"]:
        audit_record("instrument.remove", "rejected_live_holdings", {"instId": inst_id, "venues": report["held_venues"]})
        raise http_error(409, "risk.remove_blocked_live", locale=loc, venues=", ".join(report["held_venues"]))
    if report["holdings_unknown"]:
        # 未知 ≠ 无持仓：拒绝而不是放行（破坏性操作 fail-closed）
        audit_record("instrument.remove", "rejected_unknown_holdings", {"instId": inst_id, "reason": report["holdings_unknown"]})
        raise http_error(503, "risk.remove_blocked_unknown", locale=loc, reason=report["holdings_unknown"])
    # 删除也在锁内重读整池后再落盘——否则并发保存（例如另一页在改
    # 另一标的的参数）会被这份旧快照整份覆盖。
    updated = mutate_instruments(lambda pool: [item for item in pool if item["instId"] != inst_id])
    audit_record("instrument.remove", "success", {"instId": inst_id, "holdings_cleared": {"tracker_keys": [], "held_live": False}})
    return {"removed": inst_id, "count": len(updated), "effective": "immediate", "message": tr("risk.removed_from_pool", locale=loc, inst_id=inst_id)}


@router.post("/api/v1/admin/positions/close")
def manual_close_position(payload: ManualCloseRequest, accept_language: str | None = Header(default=None)) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    actor = require_superadmin(REQUEST_SESSION.get())
    refresh_settings()
    from scripts.okx_runtime import current_environment
    edition = get_edition()
    _close_env = current_environment()
    _close_venue = str(getattr(payload, "venue", "") or edition.venue).strip().lower()
    if _close_venue != edition.venue:
        raise http_error(400, "risk.unsupported_venue", locale=loc, venue=_close_venue)
    if not _close_env.configured:
        raise http_error(503, "risk.venue_key_missing", locale=loc, venue=edition.display_name, mode=_close_env.mode.upper())
    if not settings.manual_close_enabled:
        raise http_error(403, "risk.manual_close_disabled", locale=loc)
    from astra_backend.dependencies import get_auth_store
    from astra_backend.file_locks import NonBlockingFileLock
    lock_path = DATA_DIR / ".ai_factor_trader.lock"
    auth_store = get_auth_store()
    if actor.get("role") == "legacy" or not auth_store.verify_password(int(actor["id"]), payload.admin_password):
        raise http_error(403, "risk.admin_password_invalid", locale=loc)
    lock_guard = NonBlockingFileLock(lock_path)
    if not lock_guard.try_acquire():
        raise http_error(409, "risk.cycle_lock_busy", locale=loc)
    exec_lock_guard = NonBlockingFileLock(DATA_DIR / ".ai_trade_exec.lock")
    if not exec_lock_guard.try_acquire():
        lock_guard.release()
        raise http_error(409, "risk.cycle_lock_busy", locale=loc)
    try:
        result = fast_close_confirmed(payload.close_token, payload.confirmation)
        audit_record("position.close", "confirmed_closed", {"instId": result.get("instId"), "side": result.get("posSide"), "venue": _close_venue, "environment": result.get("environment"), "size": result.get("closed_size"), "actor": actor.get("username", "admin")})
        return result
    except OKXNotConfigured as exc:
        audit_record("position.close", "rejected_not_ready", {"venue": _close_venue, "error": str(exc)[:300], "actor": actor.get("username", "admin")})
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        audit_record("position.close", "rejected", {"venue": _close_venue, "error": str(exc)[:300], "actor": actor.get("username", "admin")})
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        audit_record("position.close", "verification_failed", {"venue": _close_venue, "error": str(exc)[:300], "actor": actor.get("username", "admin")})
        raise http_error(502, "risk.close_verify_failed", locale=loc, venue=_close_venue.upper(), error=exc) from exc
    finally:
        exec_lock_guard.release()
        lock_guard.release()
