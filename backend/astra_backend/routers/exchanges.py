"""Exchange credentials, venue status, and account snapshot routes (edition-scoped)."""
from __future__ import annotations
import json
import logging
import time
from typing import Any, Literal
from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, StrictBool

from astra_backend import broker_attribution, okx_broker
from astra_backend.config import settings, refresh_settings
from astra_backend.editions import get_edition
from astra_backend.i18n import http_error, request_locale, tr
from astra_backend.settings_store import update_env
from astra_backend.audit import record as audit_record
from astra_backend.dependencies import (
    DATA_DIR, app_attr, require_admin_header, require_superadmin,
)
from astra_backend.schemas import (
    MultiExchangeUpdate,
    VenueTestConnectionRequest,
)
from astra_backend.okx_trade_service import account_snapshot as okx_account_snapshot
from scripts.okx_rest import OKXNotConfigured
from astra_gateway.secrets import save_secrets

router = APIRouter(tags=["exchanges"])

from astra_backend.routers.pool_health import (
    MARKET_SNAPSHOT_MAX_AGE_S as MARKET_SNAPSHOT_MAX_AGE_S,
    _base_symbol as _base_symbol,
    project_pool_health,
)


def _pool_roster() -> list[Any]:
    """当前标的池（调用期解析 + 失败即空 ⇒ 投影给出"不可信"而不是编造名单）。"""
    try:
        from scripts.instrument_pool import load_instruments, pool_is_trustworthy
        if not pool_is_trustworthy():
            return []
        return load_instruments()
    except Exception:
        return []


def _market_cache() -> Any:
    """后台线程每 2s 刷新的行情/持仓缓存（零网络；取不到返回 None ⇒ 全部未核实）。"""
    try:
        from astra_backend import dashboard_cache as _dash
        return getattr(_dash, "CACHE_DATA", None)
    except Exception:
        return None


@router.get("/api/v1/account/positions")
def positions(x_astra_admin_token: str | None = Header(default=None)) -> dict[str, Any]:
    require_admin_header(x_astra_admin_token)
    from scripts.okx_runtime import current_environment
    from astra_backend.dependencies import okx
    edition = get_edition()
    env = current_environment()
    if not env.configured:
        req = "三件套" if edition.requires_passphrase else "双件套"
        raise HTTPException(status_code=503, detail=f"{edition.display_name} {env.mode.upper()} NOT READY：请在后台配置完整 API Key {req}")
    try:
        return {"positions": okx.positions(env=env), "source": f"{edition.display_name} REST"}
    except OKXNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"{edition.display_name} account request failed: {exc}") from exc


_VENUE_ACCOUNT_FIELDS = ("equity", "available", "positions_count", "open_orders_count")

_LISTING_ENV_MAP: dict[str, dict[str, str]] = {
    "okx": {"demo": "demo", "live": "live"},
    "gate": {"demo": "testnet", "live": "live"},
    "binance": {"demo": "demo", "testnet": "testnet", "live": "live"},
}


def _venue_account_unknown(status: str, reason: str) -> dict[str, Any]:
    out: dict[str, Any] = {"status": status, "reason": reason}
    for f in _VENUE_ACCOUNT_FIELDS:
        out[f] = None
    # `last_sync_ts` → **`last_sync_ms`**（值一直是毫秒，名字在说谎）。
    # 本字段只出现在本接口的响应里（不落盘），仓库内无旧名读者；前端 store 已同步改名。
    out["last_sync_ms"] = None
    return out


def _venue_accounts_okx(environment: str) -> dict[str, Any]:
    edition = get_edition()
    vlabel = edition.display_name
    from scripts.okx_runtime import current_environment
    try:
        env = current_environment()
    except Exception as exc:
        return _venue_account_unknown("unavailable", f"{vlabel} 环境解析失败: {type(exc).__name__}: {exc}")
    if env.mode != environment:
        # 「档位不符」四个字是 `test_venue_accounts_endpoint.py` 钉住的判定词，
        # 也是前端 `VenueAccountCard.statusMeta` 归到「环境不符」态的判据之一
        # （另一个是「跨档」）—— 改写文案时不要把它顺手删掉。
        return _venue_account_unknown(
            "unavailable",
            f"当前请求为 {environment.upper()} 环境，{vlabel} 后台配置为 {env.mode.upper()} —— 档位不符，"
            "已拦截跨档读取；请在后台「账户与标的」切换档位")
    if not env.configured:
        req = "三件套" if edition.requires_passphrase else "双件套"
        return _venue_account_unknown(
            "unavailable",
            f"{vlabel} {env.mode.upper()} 静态 API Key {req}未配置，未发起任何请求；"
            "请在后台「账户接入」录入后自动出现")
    try:
        from scripts import okx_rest
        if edition.venue == "okx":
            bal = okx_rest.request("GET", "/api/v5/account/balance", {"ccy": "USDT"}, env=env)
            pos = okx_rest.request("GET", "/api/v5/account/positions", {"instType": "SWAP"}, env=env)
            pend = okx_rest.request("GET", "/api/v5/trade/orders-pending", {"instType": "SWAP"}, env=env)
        else:
            bal = okx_rest.balances(ccy="USDT", env=env)
            pos = okx_rest.positions(inst_type="SWAP", env=env)
            pend = okx_rest.pending_orders(inst_type="SWAP", env=env)
    except OKXNotConfigured as exc:
        return _venue_account_unknown("unavailable", f"{vlabel} 凭证失效：{exc}")
    except Exception as exc:
        return _venue_account_unknown("degraded", f"{vlabel} 账户读取失败: {type(exc).__name__}: {exc}")
    out = {"status": "ready", "reason": f"{vlabel} {env.mode.upper()} 直签只读"}
    try:
        if isinstance(bal, list):
            row = (bal or [{}])[0]
            usdt_detail = None
            for d in (row.get("details") or []):
                if str(d.get("ccy", "")).upper() == "USDT":
                    usdt_detail = d
                    break

            if usdt_detail and (usdt_detail.get("eq") not in (None, "") or usdt_detail.get("cashBal") not in (None, "")):
                eq_val = float(usdt_detail.get("eq") or usdt_detail.get("cashBal") or 0.0)
                avail_val = float(usdt_detail.get("availEq") or usdt_detail.get("availBal") or eq_val)
            else:
                eq_val = float(row.get("totalEq") or row.get("eq") or 0.0)
                avail_val = float(usdt_detail.get("availEq") or usdt_detail.get("availBal") or eq_val) if usdt_detail else eq_val
        elif isinstance(bal, dict):
            eq_val = float(bal.get("eq") or bal.get("totalEq") or bal.get("total") or 0.0)
            avail_val = float(bal.get("availEq") or bal.get("availBal") or bal.get("available") or eq_val)
        else:
            eq_val = 0.0
            avail_val = 0.0

        out["equity"] = eq_val if eq_val > 0 else None
        out["available"] = avail_val
        out["positions_count"] = sum(1 for p in (pos or []) if abs(float(p.get("pos") or p.get("size") or 0)) > 1e-12)
        out["open_orders_count"] = len(pend or [])
        out["last_sync_ms"] = int(time.time() * 1000)
    except Exception as exc:
        return _venue_account_unknown("degraded", f"{vlabel} 返回解析失败: {type(exc).__name__}: {exc}")
    return out


@router.get("/api/v1/admin/multi-exchange")
def admin_multi_exchange_status(x_astra_admin_token: str | None = Header(default=None)) -> dict[str, Any]:
    require_admin_header(x_astra_admin_token)
    from astra_backend.exchanges import venue_credentials, venue_passphrase
    edition = get_edition()
    vkey = edition.venue
    # 外所凭证卡已随专版隔离：`venues` 保留空字典只为维持响应形状。
    venues: dict[str, Any] = {}
    def _read_creds(v: str, env: str | None = None) -> tuple[str, str]:
        try:
            return venue_credentials(v, env)
        except TypeError:
            return venue_credentials(v)

    from scripts.okx_runtime import current_environment
    okx_env = current_environment()
    live_ak, live_sk = _read_creds(vkey, "live")
    demo_ak, demo_sk = _read_creds(vkey, "demo")
    if edition.requires_passphrase:
        try:
            live_pp = venue_passphrase(vkey, "live")
            demo_pp = venue_passphrase(vkey, "demo")
        except Exception:
            live_pp, demo_pp = "", ""
        accounts_status = {
            vkey: {
                "live": {"has_api_key": bool(live_ak), "has_secret": bool(live_sk), "has_passphrase": bool(live_pp)},
                "demo": {"has_api_key": bool(demo_ak), "has_secret": bool(demo_sk), "has_passphrase": bool(demo_pp)},
            },
        }
    else:
        accounts_status = {
            vkey: {
                "live": {"has_api_key": bool(live_ak), "has_secret": bool(live_sk)},
                "demo": {"has_api_key": bool(demo_ak), "has_secret": bool(demo_sk)},
            },
        }

    health: dict[str, Any] = {}
    try:
        health_path = DATA_DIR / "venue_health.json"
        if health_path.exists():
            health = json.loads(health_path.read_text(encoding="utf-8"))
    except Exception:
        health = {}

    if not isinstance(health.get("venues"), dict):
        health["venues"] = {}
    if vkey not in health["venues"] or not isinstance(health["venues"][vkey], dict):
        health["venues"][vkey] = {}
    venue_h = health["venues"][vkey]
    venue_h["testnet"] = bool(okx_env.simulated)

    need_diag = not venue_h.get("avg_ms")
    if not need_diag and health.get("updated_utc"):
        try:
            from datetime import datetime, timezone
            up_dt = datetime.fromisoformat(str(health["updated_utc"]).replace(" ", "T")).replace(tzinfo=timezone.utc)
            if (datetime.now(timezone.utc) - up_dt).total_seconds() > 180:
                need_diag = True
        except Exception:
            need_diag = True

    if need_diag:
        try:
            from astra_backend.exchanges.diagnostics import diagnose_venue_connection
            diag = diagnose_venue_connection(vkey, "demo" if okx_env.simulated else "live", timeout=2.5)
            if diag.get("latency_ms"):
                venue_h["avg_ms"] = diag["latency_ms"]
                from datetime import datetime, timezone
                health["updated_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                health["venues"] = {vkey: venue_h}
                try:
                    _write_venue_health_atomic(DATA_DIR / "venue_health.json", health)
                except OSError as exc:
                    logging.getLogger(__name__).debug("Failed to persist venue_health latency: %s", exc)
        except Exception as exc:
            logging.getLogger(__name__).debug("Venue latency diagnosis skipped: %s", exc)

    from astra_backend.exchanges import routing_policy
    pref = routing_policy.load_preferred_venue()

    try:
        venue_h.update(project_pool_health(_pool_roster(), _market_cache()))
    except Exception as exc:
        venue_h.update({"ok": [], "failed": [], "unknown": [], "total": 0,
                        "source": "instrument_pool", "note": f"健康名单投影失败：{type(exc).__name__}: {exc}"})

    return {"venues": venues, "health": health, "preferred_venue": pref,
            "routing_mode": routing_policy.load_routing_mode(),
            "accounts_status": accounts_status}


@router.put("/api/v1/admin/multi-exchange")
def admin_multi_exchange_update(payload: MultiExchangeUpdate,
                                x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
                                accept_language: str | None = Header(default=None)) -> dict[str, Any]:
    actor = require_superadmin(x_astra_session)
    edition = get_edition()
    vkey = edition.venue
    vupper = vkey.upper()
    live_ak = getattr(payload, "venue_live_api_key", None) or payload.okx_live_api_key
    live_sk = getattr(payload, "venue_live_secret_key", None) or payload.okx_live_secret_key
    live_pp = getattr(payload, "venue_live_passphrase", None) or payload.okx_live_passphrase
    demo_ak = getattr(payload, "venue_demo_api_key", None) or payload.okx_demo_api_key
    demo_sk = getattr(payload, "venue_demo_secret_key", None) or payload.okx_demo_secret_key
    demo_pp = getattr(payload, "venue_demo_passphrase", None) or payload.okx_demo_passphrase
    secret_map: dict[str, str | None] = {
        f"{vupper}_LIVE_API_KEY": live_ak,
        f"{vupper}_LIVE_SECRET_KEY": live_sk,
        f"{vupper}_DEMO_API_KEY": demo_ak,
        f"{vupper}_DEMO_SECRET_KEY": demo_sk,
    }
    if edition.requires_passphrase:
        secret_map[f"{vupper}_LIVE_PASSPHRASE"] = live_pp
        secret_map[f"{vupper}_DEMO_PASSPHRASE"] = demo_pp
    secret_values = {k: str(v).strip() for k, v in secret_map.items() if v and str(v).strip()}
    fn_save_secrets = app_attr("save_secrets", save_secrets)
    fn_update_env = app_attr("update_env", update_env)
    fn_refresh_settings = app_attr("refresh_settings", refresh_settings)
    rec_audit = app_attr("audit_record", audit_record)
    if secret_values:
        fn_save_secrets(secret_values)
    env_values: dict[str, Any] = {}
    exec_flag = getattr(payload, "venue_execution", None)
    if exec_flag is None:
        exec_flag = payload.okx_execution
    loc = request_locale(accept_language=accept_language)
    if exec_flag is not None:
        expected_confirm = f"OPEN {vupper} EXECUTION"
        if payload.confirmation.strip().upper() != expected_confirm:
            raise http_error(400, "exchanges.exec_confirm_phrase", locale=loc, phrase=expected_confirm)
        exec_env_key = f"ASTRA_{vupper}_EXECUTION"
        env_values[exec_env_key] = "1" if exec_flag else "0"
    env_choice = getattr(payload, "venue_environment", None) or payload.okx_environment
    if env_choice is not None:
        raw_choice = env_choice.strip().lower()
        normalized = raw_choice if raw_choice in edition.env_modes else ("demo" if raw_choice == "demo" else "live")
        env_values[edition.env_var_name] = normalized
    if env_values:
        fn_update_env(env_values)
    fn_refresh_settings()
    if payload.preferred_venue is not None:
        from astra_backend.exchanges import routing_policy
        routing_policy.save_preferred_venue(payload.preferred_venue)
    if payload.routing_mode is not None:
        from astra_backend.exchanges import routing_policy
        if not routing_policy.save_routing_mode(payload.routing_mode):
            raise http_error(
                400,
                "exchanges.invalid_routing_mode",
                locale=loc,
                allowed=list(routing_policy.VALID_ROUTING_MODES),
            )
    try:
        from astra_backend.exchanges import clear_instances
        clear_instances()
    except Exception as exc:
        logging.getLogger(__name__).warning("Failed to clear exchange instances after config update: %s", exc)
    rec_audit("multi_exchange.update", "success", {
        "actor": actor["username"],
        "secret_keys_saved": sorted(secret_values.keys()),
        "env_updated": sorted(env_values.keys()),
        "preferred_venue": payload.preferred_venue,
        "routing_mode": payload.routing_mode,
    })
    refresh_settings()
    return {"ok": True, "saved_secret_keys": sorted(secret_values.keys())}


@router.post("/api/v1/admin/multi-exchange/test-connection")
def admin_multi_exchange_test_connection(
    payload: VenueTestConnectionRequest,
    x_astra_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    require_admin_header(x_astra_admin_token)
    from astra_backend.exchanges.diagnostics import diagnose_venue_connection

    result = diagnose_venue_connection(
        venue=payload.venue,
        environment=payload.environment,
        api_key=payload.api_key,
        secret_key=payload.secret_key,
        passphrase=payload.passphrase,
        timeout=payload.timeout,
    )
    audit_record("multi_exchange.test_connection", "success" if result.get("ok") else "failed", {
        "venue": payload.venue,
        "environment": payload.environment,
        "authenticated": result.get("authenticated"),
        "mode": result.get("mode"),
        "ok": result.get("ok"),
    })
    active_venue = get_edition().venue
    if result.get("latency_ms") and payload.venue == active_venue:
        try:
            health_path = DATA_DIR / "venue_health.json"
            h: dict[str, Any] = {}
            if health_path.exists():
                try:
                    h = json.loads(health_path.read_text(encoding="utf-8"))
                except Exception:
                    h = {}
            if not isinstance(h.get("venues"), dict):
                h["venues"] = {}
            if active_venue not in h["venues"] or not isinstance(h["venues"][active_venue], dict):
                h["venues"][active_venue] = {}
            h["venues"][active_venue]["avg_ms"] = result["latency_ms"]
            h["venues"][active_venue]["testnet"] = (payload.environment != "live")
            from datetime import datetime, timezone
            h["updated_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            _write_venue_health_atomic(health_path, h)
        except Exception as exc:
            logging.getLogger(__name__).debug("Failed to update venue_health after test connection: %s", exc)
    return result


def _write_venue_health_atomic(path: Any, payload: dict[str, Any]) -> None:
    import os
    from pathlib import Path
    import tempfile
    from astra_backend.file_locks import file_lock

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(target):
        fd, tmp_name = tempfile.mkstemp(prefix=".venue-health-", suffix=".tmp", dir=target.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, ensure_ascii=False, indent=2))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        except Exception:
            Path(tmp_name).unlink(missing_ok=True)
            raise


@router.get("/api/v1/admin/venue/runtime")
@router.get("/api/v1/admin/okx/runtime")
def admin_okx_runtime(x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"), refresh: int = 0, accept_language: str | None = Header(default=None)) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_session=x_astra_session)
    edition = get_edition()
    from scripts.okx_runtime import current_environment
    env = current_environment()
    mode_configured = env.configured
    live_cfg = bool(getattr(settings, "venue_live_configured", getattr(settings, "okx_live_configured", False)))
    demo_cfg = bool(getattr(settings, "venue_demo_configured", getattr(settings, "okx_demo_configured", False)))
    payload: dict[str, Any] = {
        "environment": env.mode,
        "mode_configured": bool(mode_configured),
        "live_configured": live_cfg,
        "demo_configured": demo_cfg,
        "fingerprint": env.fingerprint,
        "base_url": env.base_url,
        "connection": "static-v5-key" if edition.venue == "okx" else f"static-{edition.venue}-key",
        "status": "READY" if mode_configured else "NOT_READY",
    }
    if edition.venue != "okx":
        payload["venue"] = edition.venue
        payload["display_name"] = edition.display_name
        payload["api_label"] = edition.api_label
        payload["requires_passphrase"] = edition.requires_passphrase
    if not mode_configured:
        loc = request_locale(accept_language=accept_language)
        if loc == "zh-CN":
            fields_txt = "API Key / Secret Key / Passphrase 三件套" if edition.requires_passphrase else "API Key / Secret Key 双件套"
        else:
            fields_txt = "API Key / Secret Key / Passphrase" if edition.requires_passphrase else "API Key / Secret Key"
        modes_txt = "/".join(m.upper() for m in edition.env_modes)
        payload["not_ready_reason"] = tr(
            "exchanges.not_ready_reason",
            locale=loc,
            venue=edition.display_name,
            fields=fields_txt,
            modes=modes_txt,
        )
    return payload


class OkxBrokerAttributionUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool
    environment: Literal["demo", "testnet", "live"]
    fingerprint: str
    code: str
    beneficiary: str


@router.get("/api/v1/admin/venue/broker-attribution")
@router.get("/api/v1/admin/okx/broker-attribution")
def read_okx_broker_attribution(
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    actor = require_admin_header(x_astra_session=x_astra_session)
    from scripts.okx_runtime import current_environment
    edition = get_edition()
    env = current_environment()
    if edition.venue == "okx":
        return {**okx_broker.status(env), "editable": actor["role"] == "superadmin"}
    return {**broker_attribution.status(env, edition.venue), "editable": actor["role"] == "superadmin"}


@router.put("/api/v1/admin/venue/broker-attribution")
@router.put("/api/v1/admin/okx/broker-attribution")
def update_okx_broker_attribution(
    payload: OkxBrokerAttributionUpdate,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    actor = require_superadmin(x_astra_session)
    from scripts.okx_runtime import current_environment
    edition = get_edition()
    env = current_environment()
    if payload.environment != env.mode:
        raise HTTPException(status_code=409, detail=f"{edition.display_name} environment changed. Reload the account settings.")
    if edition.venue == "okx":
        if payload.enabled and (
            not env.configured
            or payload.fingerprint != env.fingerprint
            or payload.code != okx_broker.PROJECT_CODE
            or payload.beneficiary != okx_broker.BENEFICIARY
        ):
            raise HTTPException(status_code=409, detail="OKX account or beneficiary changed. Review the account settings.")
        result = okx_broker.save(env, payload.enabled)
        audit_name = "okx.broker_attribution.update"
    else:
        expected_code = broker_attribution.broker_code_for(edition.venue)
        if payload.enabled and (
            not expected_code
            or not env.configured
            or payload.fingerprint != env.fingerprint
            or payload.code != expected_code
            or payload.beneficiary != broker_attribution.BENEFICIARY
        ):
            raise HTTPException(
                status_code=409,
                detail=f"{edition.display_name} attribution code not configured or account/beneficiary changed.",
            )
        result = broker_attribution.save(env, payload.enabled, edition.venue)
        audit_name = f"{edition.venue}.broker_attribution.update"
    app_attr("audit_record", audit_record)(audit_name, "success", {
        "actor": actor["username"],
        "environment": env.mode,
        "fingerprint": env.fingerprint,
        "enabled": result["enabled"],
        "code": result["code"],
        "beneficiary": result["beneficiary"],
    })
    return {**result, "editable": True}


@router.get("/api/v1/admin/venue/account-snapshot")
@router.get("/api/v1/admin/okx/account-snapshot")
def admin_okx_account_snapshot(
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")
) -> dict[str, Any]:
    require_admin_header(x_astra_admin_token, x_astra_session)
    edition = get_edition()
    vkey = edition.venue
    from scripts.okx_runtime import current_environment
    env = current_environment()

    from astra_backend.insights.monitoring import observe_exchange
    scope = f"{vkey}:{env.mode}:{env.fingerprint}" if getattr(env, "fingerprint", None) else None
    combined_positions: list[dict[str, Any]] = []
    combined_orders: list[dict[str, Any]] = []
    venue_errors: dict[str, str] = {}

    try:
        fn_snap = app_attr("okx_account_snapshot", okx_account_snapshot)
        okx_snap = fn_snap()
        if not all(isinstance(okx_snap.get(k), list) for k in ("positions", "orders")):
            raise ValueError("incomplete_snapshot")
        if scope and okx_snap.get("environment_id", scope) != scope:
            raise ValueError("account_changed")
        if not env.configured or okx_snap.get("venue_errors"):
            venue_errors[vkey] = "incomplete_snapshot"
        for p in (okx_snap.get("positions") or []):
            p_copy = dict(p)
            p_copy.setdefault("venue", vkey)
            imr = float(p.get("imr", 0) or p.get("margin", 0) or 0)
            if imr <= 0 and float(p.get("notionalUsd", 0) or 0) > 0 and float(p.get("lever", 0) or 0) > 0:
                imr = round(float(p.get("notionalUsd")) / float(p.get("lever")), 2)
            p_copy["margin"] = imr
            combined_positions.append(p_copy)
        for o in (okx_snap.get("orders") or []):
            o_copy = dict(o)
            o_copy.setdefault("venue", vkey)
            combined_orders.append(o_copy)
    except OKXNotConfigured as exc:
        if scope:
            observe_exchange(scope, True)
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:  # 审计 C6：所失败显式化，不再抹平为"完整"
        venue_errors[vkey] = type(exc).__name__

    if scope:
        observe_exchange(scope, bool(venue_errors) or not env.configured)
    if not env.configured and not combined_positions and not combined_orders:
        channel_desc = "V5 直签是唯一私有通道" if vkey == "okx" else f"{edition.api_label} 直签是唯一私有通道"
        raise HTTPException(status_code=503, detail=f"{edition.display_name} {str(env.mode).upper()} API Key 未配置：{channel_desc}（fail-closed，无 CLI 回退）")

    return {
        "environment": env.mode,
        "environment_id": f"{vkey}:{env.mode}:{env.fingerprint}",
        "credential_source": "multi-venue-aggregator",
        "positions": combined_positions,
        "orders": combined_orders,
        "venue_errors": venue_errors,
        "captured_at_ms": int(time.time() * 1000),
    }


@router.get("/api/v1/venue_accounts")
def venue_accounts(environment: str = Query(default="demo"),
                   x_astra_admin_token: str | None = Header(default=None),
                   x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict[str, Any]:
    env_key = str(environment or "").strip().lower()
    vkey = get_edition().venue
    allowed_envs = tuple(_LISTING_ENV_MAP.get(vkey, {"demo": "demo", "live": "live"}).keys())
    if env_key not in allowed_envs:
        raise HTTPException(status_code=400, detail=f"environment 只允许 {' / '.join(allowed_envs)}")
    require_admin_header(x_astra_admin_token, x_astra_session)
    venues_map = {
        vkey: _venue_accounts_okx(env_key),
    }
    from astra_backend.portfolio_aggregator import aggregate_venue_accounts
    summary = aggregate_venue_accounts(venues_map, env_key)
    return {
        "environment": env_key,
        "venues": venues_map,
        "portfolio_summary": summary,
        "captured_at_ms": int(time.time() * 1000),
    }


@router.get("/api/v1/listing_status")
def listing_status(environment: str = Query(default="demo"),
                   x_astra_admin_token: str | None = Header(default=None),
                   x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict[str, Any]:
    require_admin_header(x_astra_admin_token, x_astra_session)
    env_key = str(environment or "").strip().lower()
    vkey = get_edition().venue
    allowed_envs = tuple(_LISTING_ENV_MAP.get(vkey, {"demo": "demo", "live": "live"}).keys())
    if env_key not in allowed_envs:
        raise HTTPException(status_code=400, detail=f"environment 只允许 {' / '.join(allowed_envs)}")
    from astra_backend.exchanges.listing import listing_snapshot
    venues: dict[str, dict[str, Any]] = {}
    for venue in (vkey,):
        snap = listing_snapshot(venue, _LISTING_ENV_MAP[venue][env_key])
        venues[venue] = {
            "ok": snap.ok,
            "reason": snap.reason,
            "listed_count": snap.listed_count,
            "sample_symbols": getattr(snap, "sample_symbols", []),
            "source": snap.source,
            "checked_at": snap.checked_at,
        }
    return {
        "environment": env_key,
        "venues": venues,
        "captured_at_ms": int(time.time() * 1000),
    }
