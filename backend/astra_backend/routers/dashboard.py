"""Public dashboard, real-time market data, and cache endpoints."""
from __future__ import annotations
from collections import OrderedDict
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any
from fastapi import APIRouter, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse

from astra_backend.config import env_str, load_notify_env, load_trading_env
from astra_backend.editions import get_edition
from astra_backend.time_utils import business_day, get_business_timezone
from astra_backend.version import APP_SITE, active_site_url
from astra_backend.dependencies import (
    ROOT, REPO_ROOT, DATA_DIR, VUE_DIST, okx, read_json, require_admin_header,
)
import astra_backend.dashboard_cache as dash_app
from astra_backend.seo import ROUTE_SPECS, inject_route_seo
from astra_backend.i18n import request_locale
from astra_backend.web_shell import serve_vue_spa, templates
from .plaza import router as plaza_router
from scripts.trader.entry_outcomes import with_entry_outcomes
_logger = logging.getLogger(__name__)

router = APIRouter(tags=["dashboard"])
router.include_router(plaza_router)

_CANDLES_CACHE_MAX = 256
_CANDLES_CACHE: OrderedDict[str, tuple[float, list[dict[str, Any]]]] = OrderedDict()
_CANDLES_CACHE_LOCK = threading.Lock()


@router.get("/api/all")
async def get_all_data(full: bool = Query(False, description="返回完整载荷（含全部历史明细/台账/日志）")):
    """默认瘦身载荷（体积约为完整版的 1/2），省略项见响应里的 `_meta.omitted`。

    需要旧版逐字节一致的行为时用 `?full=1`；历史明细走 `/api/v1/cache/brain-history`。
    """
    return await dash_app.get_all_data(full=full)


@router.get("/api/overview")
async def get_overview():
    return await dash_app.get_overview()


@router.get("/api/v1/cache/{resource}")
def cache(resource: str, x_astra_admin_token: str | None = Header(default=None), x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> JSONResponse:
    allowed = {
        "decisions": "ai_brain_decisions.json",
        "factors": "factor_library_snapshot.json",
        "ledger": "trading_ledger.json",
        "sentiment": "news_sentiment.json",
        "self-improvement": "self_improvement_report.json",
        # 完整历史由本端点按需返回（/api/all 默认仅保留近期摘要）
        "brain-history": "ai_brain_history.json",
    }
    filename = allowed.get(resource)
    if not filename:
        raise HTTPException(status_code=404, detail="unknown cache resource")
    if resource == "ledger":
        require_admin_header(x_astra_admin_token, x_astra_session)
    data = read_json(filename, [] if resource == "ledger" else {})
    if resource == "brain-history":
        data = with_entry_outcomes(data, DATA_DIR)
    return JSONResponse(data)


@router.get("/api/v1/news/events")
def news_events(
    limit: int = Query(default=12, ge=1, le=30),
    window: str = Query(default="24h"),
    topic: str | None = Query(default=None),
    asset: str | None = Query(default=None),
) -> dict[str, Any]:
    """Read-only endpoint returning structured NewsEventStore clusters and collector health."""
    import sqlite3
    from astra_backend.editions import active_venue
    from astra_gateway.secrets import load_secrets
    from scripts.news.events import CLUSTER_MS, FRESH_MS, NewsEventStore, now_ms

    win = "7d" if str(window).strip().lower() == "7d" else "24h"
    lookback_ms = CLUSTER_MS if win == "7d" else FRESH_MS
    clean_topic = str(topic or "").strip()
    clean_asset = str(asset or "").strip().upper()
    venue = active_venue()
    _n_env = load_notify_env()
    x_configured = bool(load_secrets().get("ASTRA_X_BEARER_TOKEN") or _n_env["x_bearer_token"])
    wakeup_enabled = _n_env["news_event_wakeup"] == "1"

    try:
        store = NewsEventStore()
        events = store.current(
            as_of_ms=now_ms(),
            assets={clean_asset} if clean_asset else None,
            venue=venue,
            lookback_ms=lookback_ms,
            limit=30 if clean_topic else limit,
        )
        if clean_topic:
            events = [row for row in events if row.get("topic") == clean_topic][:limit]
        sources = store.source_health()
        degraded = False
    except (OSError, ValueError, TypeError, sqlite3.Error):
        events = []
        sources = []
        degraded = True

    return {
        "events": events,
        "sources": sources,
        "window": win,
        "edition": venue,
        "wakeup_enabled": wakeup_enabled,
        "x_stream_configured": x_configured,
        "degraded": degraded,
    }


@router.get("/api/v1/public/ledger")
def public_ledger(all_time: bool = Query(default=False)) -> dict[str, Any]:
    """公开全量台账接口：供台账视图与外部统计读取完整生命周期历史记录（突破常规仪表盘 60 笔切片限制）。"""
    from astra_backend.dashboard_payload.ledger_view import (
        load_ledger_lifecycle_trades,
        period_reviews,
        load_signal_journal_by_inst,
        load_position_trackers,
        match_trade_snapshot,
        _SNAPSHOT_KEYS,
    )
    from astra_backend.dashboard_payload.reset_state import read_reset_initial_state
    from scripts.evolution.observability import classify_snapshot_observability, prune_snapshot

    data_dir = ROOT / "data"
    ledger_file = data_dir / "trading_ledger.json"

    from astra_backend.time_utils import parse_instant as _parse_instant

    def _resolve_configured_reset_time() -> str:
        rt = "1970-01-01 00:00:00"
        try:
            rt, _ = read_reset_initial_state(str(data_dir))
            rt_dt = _parse_instant(rt)
            floor_dt = _parse_instant("2026-01-01 00:00:00")
            # 防穿透：若未显式设定 reset_time（或为 1970 占位符），回退至自进化起算时间或环境基线
            rt_before_floor = (
                (rt_dt <= floor_dt) if (rt_dt is not None and floor_dt is not None)
                else (not rt or str(rt) <= "2026-01-01 00:00:00")
            )
            if not rt or rt_before_floor:
                from astra_backend.dashboard_payload.readers import read_json as _read_json_file
                acc_init = _read_json_file(str(data_dir / "account_initial_state.json"), {})
                evo_fallback = str(acc_init.get("evolution_start_time") or load_trading_env()["evolution_start_time"] or "")
                evo_dt = _parse_instant(evo_fallback)
                if evo_fallback and (
                    (evo_dt > floor_dt) if (evo_dt is not None and floor_dt is not None)
                    else (evo_fallback > "2026-01-01 00:00:00")
                ):
                    rt = evo_fallback
        except Exception:
            rt = "1970-01-01 00:00:00"
        return str(rt or "1970-01-01 00:00:00")

    era_reset_time = _resolve_configured_reset_time()
    reset_time = "1970-01-01 00:00:00" if all_time else era_reset_time

    valid_trades, _ = load_ledger_lifecycle_trades(
        str(ledger_file), str(ROOT), False, reset_time
    )

    # 透明披露全量历史与旧纪元汇总（不删不藏，供前台在“本期新策略”视图下同步展示历史归档摘要）
    from astra_backend.time_utils import beijing_text as _bj_text
    all_raw_trades: list[dict[str, Any]] = []
    if ledger_file.exists():
        try:
            loaded_raw = json.loads(ledger_file.read_text(encoding="utf-8"))
            if isinstance(loaded_raw, list):
                all_raw_trades = [r for r in loaded_raw if isinstance(r, dict)]
        except Exception:
            all_raw_trades = []

    def _summarize_closed(rows: list[dict[str, Any]]) -> dict[str, Any]:
        c_rows = [r for r in rows if str(r.get("status") or "").lower() == "closed"]
        wins_n = sum(1 for r in c_rows if float(r.get("net_pnl") or 0.0) > 0)
        losses_n = len(c_rows) - wins_n
        return {
            "closed_count": len(c_rows),
            "wins": wins_n,
            "losses": losses_n,
            "net_pnl": round(sum(float(r.get("net_pnl") or 0.0) for r in c_rows), 2),
            "fees": round(sum(abs(float(r.get("fee") or 0.0)) for r in c_rows), 2),
            "funding_fee": round(sum(float(r.get("funding_fee") or 0.0) for r in c_rows), 2),
        }

    all_time_summary = _summarize_closed(all_raw_trades)
    era_dt = _parse_instant(era_reset_time)
    floor_dt = _parse_instant("2026-01-01 00:00:00")
    era_active = bool(
        (era_dt > floor_dt) if (era_dt is not None and floor_dt is not None)
        else (era_reset_time > "2026-01-01 00:00:00")
    )
    era_cut = _bj_text(era_reset_time) if era_active else ""
    prior_rows = []
    if era_active:
        for r in all_raw_trades:
            if str(r.get("status") or "").lower() != "closed":
                continue
            ct_dt = _parse_instant(r.get("close_time"))
            ot_dt = _parse_instant(r.get("open_time"))
            tt_dt = _parse_instant(r.get("time"))
            if era_dt is not None and (ct_dt is not None or ot_dt is not None or tt_dt is not None):
                in_era = (
                    (ct_dt is not None and ct_dt >= era_dt)
                    or (ot_dt is not None and ot_dt >= era_dt)
                    or (tt_dt is not None and tt_dt >= era_dt)
                )
            else:
                ct = _bj_text(r.get("close_time"))
                ot = _bj_text(r.get("open_time"))
                tt = _bj_text(r.get("time"))
                in_era = bool((ct and ct >= era_cut) or (ot and ot >= era_cut) or (tt and tt >= era_cut))
            if not in_era:
                prior_rows.append(r)
    prior_era_summary = _summarize_closed(prior_rows)

    journal_by_inst = load_signal_journal_by_inst(str(data_dir))
    trackers = load_position_trackers(str(data_dir))

    enriched = []
    closed_count = 0
    holding_count = 0

    for t in valid_trades:
        if isinstance(t, dict):
            item = dict(t)
            snap = None
            for key in _SNAPSHOT_KEYS:
                if isinstance(item.get(key), dict) and item[key]:
                    snap = item[key]
                    break
            inst = item.get("inst") or item.get("name")
            open_time = item.get("open_time")
            raw_side = str(item.get("side") or item.get("direction") or "")
            status = str(item.get("status") or "").lower()
            if snap is None and status == "holding" and trackers and inst:
                from astra_backend.exchanges.base import canonical_base as _cb
                _base = _cb(str(inst)) or str(inst)
                _side_str = "long" if raw_side.strip() in ("多", "long") else "short"
                for _pk in (
                    f"{inst}_{_side_str}",
                    f"{_base}_{_side_str}",
                    f"{_base}-USDT-SWAP_{_side_str}",
                    f"{_base}_USDT_{_side_str}",
                    f"{_base}USDT_{_side_str}",
                ):
                    _tr = trackers.get(_pk)
                    if isinstance(_tr, dict) and _tr.get("signal_snapshot"):
                        snap = _tr["signal_snapshot"]
                        break
            if snap is None and journal_by_inst and inst and open_time:
                snap = match_trade_snapshot(journal_by_inst, inst, open_time, raw_side)

            item["snapshot_observability"] = classify_snapshot_observability(snap)
            if snap is not None:
                item["entry_snapshot"] = prune_snapshot(snap)

            if status == "closed":
                closed_count += 1
            elif status == "holding":
                holding_count += 1

            enriched.append(item)

    from astra_backend.dashboard_payload.readers import count_sqlite_trades
    from scripts.db_manager import DB_PATH

    db_count = count_sqlite_trades(DB_PATH)

    return {
        "trades": enriched,
        "reviews": period_reviews(enriched),
        "total": len(enriched),
        "closed_count": closed_count,
        "holding_count": holding_count,
        "db_total": db_count,
        "reset_time": reset_time,
        "era_reset_time": era_reset_time,
        "all_time_summary": all_time_summary,
        "prior_era_summary": prior_era_summary,
    }


@router.get("/api/v1/market/{inst_id}")
def market(inst_id: str) -> dict[str, Any]:
    edition = get_edition()
    if not edition.is_valid_symbol(inst_id):
        raise HTTPException(status_code=400, detail=f"only {edition.symbol_suffix} instrument ids are accepted")
    try:
        if edition.venue == "okx":
            ticker = okx.ticker(inst_id)
            return {"instId": inst_id, "ticker": ticker[0] if ticker else {}, "source": "OKX REST"}
        from scripts.market_data_service import fetch_ticker as _fetch_ticker
        ticker = _fetch_ticker(inst_id) or {}
        return {"instId": inst_id, "ticker": ticker, "source": f"{edition.display_name} REST"}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"{edition.display_name} market request failed: {exc}") from exc


@router.get("/api/v1/market/{inst_id}/candles")
def market_candles(inst_id: str, bar: str = "1H", limit: int = 150, response: Response = None) -> dict[str, Any]:
    if response:
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    edition = get_edition()
    if not edition.is_valid_symbol(inst_id):
        raise HTTPException(status_code=400, detail=f"only {edition.symbol_suffix} instrument ids are accepted")
    try:
        from scripts.market_data_service import normalize_bar as _nb
        bar = _nb(bar)
    except Exception as exc:
        logging.getLogger(__name__).debug("normalize_bar fallback for %r: %s", bar, exc)
    valid_bars = {"1m", "3m", "5m", "15m", "30m", "1H", "2H", "4H", "6H", "12H", "1D"}
    if bar not in valid_bars:
        bar = "1H"
    limit = max(10, min(limit, 300))
    cache_key = f"{inst_id}:{bar}:{limit}" if edition.venue == "okx" else f"{edition.venue}:{inst_id}:{bar}:{limit}"
    now_ts = time.time()
    with _CANDLES_CACHE_LOCK:
        cached = _CANDLES_CACHE.get(cache_key)
        if cached is not None:
            _CANDLES_CACHE.move_to_end(cache_key)
    if cached and (now_ts - cached[0] < 1.0):
        return {"instId": inst_id, "bar": bar, "candles": cached[1], "source": "cache"}
    try:
        from scripts.market_data_service import fetch_candles as _fetch_candles
        fetch_bar = "1Dutc" if (bar == "1D" and edition.venue == "okx") else bar
        raw = _fetch_candles(inst_id, bar=fetch_bar, limit=limit, timeout=5.0)
        candles = []
        for item in reversed(raw or []):
            try:
                candles.append({
                    "ts": int(item[0]),
                    "open": float(item[1]),
                    "high": float(item[2]),
                    "low": float(item[3]),
                    "close": float(item[4]),
                    "vol": float(item[5]),
                })
            except (ValueError, IndexError) as exc:
                _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
                continue
        if candles:
            with _CANDLES_CACHE_LOCK:
                _CANDLES_CACHE[cache_key] = (now_ts, candles)
                _CANDLES_CACHE.move_to_end(cache_key)
                while len(_CANDLES_CACHE) > _CANDLES_CACHE_MAX:
                    _CANDLES_CACHE.popitem(last=False)
            return {"instId": inst_id, "bar": bar, "candles": candles, "source": f"{edition.display_name} REST"}
        raise RuntimeError("upstream returned no candles (all fallback levels exhausted)")
    except Exception as exc:
        # 行情取数失败时优先使用 <=5 分钟陈旧缓存，否则返回空数据与错误信息
        if cached and (now_ts - cached[0] <= 300.0):
            return {"instId": inst_id, "bar": bar, "candles": cached[1], "source": "stale_cache",
                    "cache_age_seconds": round(now_ts - cached[0], 1), "warn": str(exc)}
        return {"instId": inst_id, "bar": bar, "candles": [], "source": "error", "detail": str(exc)}


@router.get("/api/v1/equity_history")
def equity_history(days: int = 14) -> dict[str, Any]:
    """权益迷你曲线（公开，与 /api/all 同级暴露）：
    初始资金 + 按北京时区自然日累计的已实现净盈亏（含手续费口径以台账 net_pnl 为准）。
    仅用于前端 sparkline 形状，精确数值以账户接口为准。"""
    import datetime as _dt
    try:
        days = max(5, min(60, int(days)))
    except Exception:
        days = 14
    tz_biz = get_business_timezone()
    out: dict[str, Any] = {"days": [], "initial_capital": None, "source": "trading_ledger"}
    try:
        try:
            from scripts.okx_runtime import current_environment
            _env_mode = str(current_environment().mode).strip().lower()
        except Exception:
            _env_mode = ""
        out["environment"] = _env_mode or None
        init_cap = None
        try:
            p_init = ROOT / "data" / "account_initial_state.json"
            if p_init.exists():
                init_cap = float(json.loads(p_init.read_text("utf-8")).get("initial_capital") or 0) or None
        except Exception:
            init_cap = None
        p_led = ROOT / "data" / "trading_ledger.json"
        daily: dict[str, float] = {}
        excluded_env = 0
        legacy_unlabeled = 0
        if p_led.exists():
            data = json.loads(p_led.read_text("utf-8"))
            rows = data if isinstance(data, list) else data.get("trades", []) or data.get("records", [])
            for r in rows:
                if not isinstance(r, dict):
                    continue
                # 仅计入显式结清状态的平仓单，避免误统计未结清或非标状态记录
                if str(r.get("status", "")).strip().lower() not in ("closed", "已平仓", "completed"):
                    continue
                # 环境隔离：不同环境（demo/live）的数据不混入当前曲线，缺环境标记的旧行仅作计数暴露
                row_env = str(r.get("environment") or "").strip().lower()
                if _env_mode:
                    if row_env and row_env != _env_mode:
                        excluded_env += 1
                        continue
                    if not row_env:
                        legacy_unlabeled += 1
                ct = str(r.get("close_time") or "")
                if len(ct) < 10:
                    continue
                day = business_day(ct)
                if not day:
                    continue
                try:
                    daily[day] = daily.get(day, 0.0) + float(r.get("net_pnl") or r.get("pnl") or 0.0)
                except (TypeError, ValueError) as exc:
                    _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
        out["excluded_rows"] = {"other_environment": excluded_env, "unlabeled_environment": legacy_unlabeled}
        base = init_cap if init_cap is not None else 0.0
        out["initial_capital"] = init_cap
        today = _dt.datetime.now(tz_biz).date()
        start = today - _dt.timedelta(days=days - 1)
        if daily:
            earliest = min(daily.keys())
            try:
                ed = _dt.date.fromisoformat(earliest)
                if ed < start:
                    base = base + sum(v for k, v in daily.items() if k < start.isoformat())
            except ValueError as exc:
                _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
        cum = base
        series = []
        d = start
        while d <= today:
            cum += daily.get(d.isoformat(), 0.0)
            series.append({"date": d.isoformat(), "equity": round(cum, 2)})
            d += _dt.timedelta(days=1)
        out["days"] = series
    except Exception as exc:
        out["error"] = str(exc)
    return out


@router.get("/robots.txt", include_in_schema=False)
async def robots_txt():
    edition = get_edition()
    site_origin = active_site_url() or APP_SITE
    custom_site = bool(env_str("ASTRA_SITE_URL"))
    f = VUE_DIST / "robots.txt"
    if edition.venue == "okx" and not custom_site and f.is_file():
        return FileResponse(str(f), media_type="text/plain", headers={"Cache-Control": "public, max-age=86400, s-maxage=604800"})
    pf = REPO_ROOT / "frontend" / "public" / "robots.txt"
    if edition.venue == "okx" and not custom_site and pf.is_file():
        return FileResponse(str(pf), media_type="text/plain", headers={"Cache-Control": "public, max-age=86400, s-maxage=604800"})
    return PlainTextResponse(
        "User-agent: *\nAllow: /admin/login$\nDisallow: /admin/\nDisallow: /api/\n"
        f"Sitemap: {site_origin}/sitemap.xml\n"
    )


@router.get("/sitemap.xml", include_in_schema=False)
async def sitemap_xml():
    edition = get_edition()
    site_origin = active_site_url() or APP_SITE
    custom_site = bool(env_str("ASTRA_SITE_URL"))
    f = VUE_DIST / "sitemap.xml"
    if edition.venue == "okx" and not custom_site and f.is_file():
        return FileResponse(str(f), media_type="application/xml", headers={"Cache-Control": "public, max-age=86400, s-maxage=604800"})
    pf = REPO_ROOT / "frontend" / "public" / "sitemap.xml"
    if edition.venue == "okx" and not custom_site and pf.is_file():
        return FileResponse(str(pf), media_type="application/xml", headers={"Cache-Control": "public, max-age=86400, s-maxage=604800"})
    urls = "".join(f"<url><loc>{site_origin}{path}</loc></url>" for path in ROUTE_SPECS)
    return Response(
        content='<?xml version="1.0" encoding="UTF-8"?>'
        f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>',
        media_type="application/xml",
    )


@router.get("/10cbcaba18b30619ae4325b76fd85fb2.txt", include_in_schema=False)
async def indexnow_key_txt():
    name = "10cbcaba18b30619ae4325b76fd85fb2.txt"
    f = VUE_DIST / name
    if f.is_file():
        return FileResponse(str(f), media_type="text/plain", headers={"Cache-Control": "public, max-age=86400, s-maxage=604800"})
    pf = REPO_ROOT / "frontend" / "public" / name
    if pf.is_file():
        return FileResponse(str(pf), media_type="text/plain", headers={"Cache-Control": "public, max-age=86400, s-maxage=604800"})
    return Response(status_code=404)


@router.get("/llms.txt", include_in_schema=False)
async def llms_txt():
    edition = get_edition()
    site_origin = active_site_url() or APP_SITE
    custom_site = bool(env_str("ASTRA_SITE_URL"))
    name = "llms.txt"
    f = VUE_DIST / name
    if edition.venue == "okx" and not custom_site and f.is_file():
        return FileResponse(str(f), media_type="text/plain; charset=utf-8", headers={"Cache-Control": "public, max-age=300, s-maxage=3600"})
    pf = REPO_ROOT / "frontend" / "public" / name
    if edition.venue == "okx" and not custom_site and pf.is_file():
        return FileResponse(str(pf), media_type="text/plain; charset=utf-8", headers={"Cache-Control": "public, max-age=300, s-maxage=3600"})
    fallback = (
        f"# AstraQuant ({edition.display_name})\n\n"
        f"> AI Multi-Agent Quantitative Cryptocurrency Trading System for {edition.display_name} ({site_origin}/).\n\n"
        f"- Home: {site_origin}/\n"
        f"- Sitemap: {site_origin}/sitemap.xml\n"
        f"- Robots: {site_origin}/robots.txt\n"
    )
    return PlainTextResponse(fallback, headers={"Cache-Control": "public, max-age=300, s-maxage=3600"})


@router.get("/docs/images/{img_name}", include_in_schema=False)
def docs_images(img_name: str, request: Request = None):
    clean_name = Path(img_name).name
    img_path = ROOT / "docs" / "images" / clean_name
    if img_path.exists() and img_path.is_file():
        media_type = "image/png" if clean_name.endswith(".png") else "image/jpeg" if clean_name.endswith((".jpg", ".jpeg")) else "image/svg+xml" if clean_name.endswith(".svg") else "application/octet-stream"
        return FileResponse(str(img_path), media_type=media_type, headers={"Cache-Control": "public, max-age=604800, s-maxage=86400"})
    raise HTTPException(
        status_code=404,
        detail="Image not found" if request_locale(request).startswith("en") else "图片不存在",
        headers={"X-Astra-Error-Code": "dashboard.image_not_found"},
    )


@router.api_route("/decisions", methods=["GET", "HEAD"], include_in_schema=False)
@router.api_route("/news", methods=["GET", "HEAD"], include_in_schema=False)
@router.api_route("/review", methods=["GET", "HEAD"], include_in_schema=False)
@router.api_route("/ledger", methods=["GET", "HEAD"], include_in_schema=False)
@router.api_route("/docs", methods=["GET", "HEAD"], include_in_schema=False)
def serve_vue_spa_subroutes(request: Request = None) -> Response:
    route_path = request.url.path if request is not None else "/decisions"
    accept_lang = request.headers.get("accept-language") if request is not None else None
    lang_param = request.query_params.get("lang") if request is not None else None
    vue_index = VUE_DIST / "index.html"
    if vue_index.is_file():
        return inject_route_seo(serve_vue_spa(str(vue_index), is_public=True), route_path, is_public=True, locale=lang_param, accept_language=accept_lang)
    fallback_index = REPO_ROOT / "frontend" / "index.html"
    return inject_route_seo(serve_vue_spa(str(fallback_index), is_public=True), route_path, is_public=True, locale=lang_param, accept_language=accept_lang)


@router.get("/admin", include_in_schema=False)
@router.get("/admin/{subpath:path}", include_in_schema=False)
def admin_page(subpath: str = "", request: Request = None) -> Response:
    accept_lang = request.headers.get("accept-language") if request is not None else None
    lang_param = request.query_params.get("lang") if request is not None else None
    # 真实静态文件优先（含路径逃逸校验），目录或未匹配路径回退至 Vue SPA 外壳
    if subpath:
        try:
            admin_root = (VUE_DIST / "admin").resolve()
            cand = (admin_root / subpath).resolve()
            if cand.is_file() and cand.is_relative_to(admin_root):
                return inject_route_seo(
                    FileResponse(str(cand), headers={"Cache-Control": "no-cache"}),
                    f"/admin/{subpath}",
                    is_public=False,
                    locale=lang_param,
                    accept_language=accept_lang,
                )
        except (OSError, ValueError) as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
    vue_index = VUE_DIST / "index.html"
    admin_path = f"/admin/{subpath}".rstrip("/") or "/admin"
    if vue_index.is_file():
        return inject_route_seo(serve_vue_spa(str(vue_index), is_public=False), admin_path, is_public=False, locale=lang_param, accept_language=accept_lang)
    fallback_index = REPO_ROOT / "frontend" / "index.html"
    return inject_route_seo(serve_vue_spa(str(fallback_index), is_public=False), admin_path, is_public=False, locale=lang_param, accept_language=accept_lang)


# Web 外壳路由（在主应用中最后挂载，优先级低于前序 API 路由）

@router.get("/boot.js", include_in_schema=False)
async def boot_js():
    f = os.path.join(str(VUE_DIST), "boot.js")
    if os.path.isfile(f):
        return FileResponse(f, media_type="application/javascript", headers={"Cache-Control": "public, max-age=3600, s-maxage=86400"})
    pf = os.path.join(str(REPO_ROOT), "frontend", "public", "boot.js")
    if os.path.isfile(pf):
        return FileResponse(pf, media_type="application/javascript", headers={"Cache-Control": "public, max-age=3600, s-maxage=86400"})
    return Response(status_code=404)


@router.get("/favicon.svg", include_in_schema=False)
async def favicon_svg():
    f = os.path.join(str(VUE_DIST), "favicon.svg")
    if os.path.isfile(f):
        return FileResponse(f, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=86400, s-maxage=2592000, immutable"})
    pf = os.path.join(str(REPO_ROOT), "frontend", "public", "favicon.svg")
    if os.path.isfile(pf):
        return FileResponse(pf, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=86400, s-maxage=2592000, immutable"})
    return Response(status_code=404)


@router.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def index(request: Request):
    accept_lang = request.headers.get("accept-language") if request is not None else None
    lang_param = request.query_params.get("lang") if request is not None else None
    vue_index_file = os.path.join(str(VUE_DIST), "index.html")
    if os.path.isfile(vue_index_file):
        return inject_route_seo(serve_vue_spa(vue_index_file, is_public=True), "/", is_public=True, locale=lang_param, accept_language=accept_lang)
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        headers={"Cache-Control": "public, max-age=0, s-maxage=60, stale-while-revalidate=300"},
    )


def _permanent_redirect(target: str, request: Request) -> Response:
    from starlette.responses import RedirectResponse

    query = request.url.query
    return RedirectResponse(url=f"{target}?{query}" if query else target, status_code=308)


@router.api_route("/trading", methods=["GET", "HEAD"], include_in_schema=False)
async def trading_redirect(request: Request):
    return _permanent_redirect("/", request)


@router.api_route("/factors", methods=["GET", "HEAD"], include_in_schema=False)
async def factors_redirect(request: Request):
    return _permanent_redirect("/decisions", request)


@router.api_route("/lab", methods=["GET", "HEAD"], include_in_schema=False)
async def lab_redirect(request: Request):
    return _permanent_redirect("/review", request)


@router.api_route("/history", methods=["GET", "HEAD"], include_in_schema=False)
async def history_redirect(request: Request):
    return _permanent_redirect("/ledger", request)


@router.api_route("/doc", methods=["GET", "HEAD"], include_in_schema=False)
async def docs_spa_root(request: Request):
    return _permanent_redirect("/docs", request)


@router.get("/login", include_in_schema=False)
async def login_redirect(request: Request):
    from starlette.responses import RedirectResponse
    return RedirectResponse(url="/admin/login")
