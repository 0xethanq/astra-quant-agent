"""Public dashboard, real-time market data, and cache endpoints."""
from __future__ import annotations
from collections import OrderedDict
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Literal
from fastapi import APIRouter, Header, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse

from astra_backend.config import env_str
from astra_backend.editions import get_edition
from astra_backend.market_guard import bucket_candle_limit, enforce_public_market_guard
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
_CANDLES_CACHE_TTL = 10.0
_CANDLES_CACHE: OrderedDict[str, tuple[float, list[dict[str, Any]]]] = OrderedDict()
_CANDLES_CACHE_LOCK = threading.Lock()
_TICKER_CACHE_MAX = 128
_TICKER_CACHE_TTL = 5.0
_TICKER_CACHE: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
_TICKER_CACHE_LOCK = threading.Lock()
_MARKET_KEY_LOCKS_GUARD = threading.Lock()
_MARKET_KEY_LOCKS: OrderedDict[str, threading.Lock] = OrderedDict()


def _market_key_lock(key: str) -> threading.Lock:
    with _MARKET_KEY_LOCKS_GUARD:
        lock = _MARKET_KEY_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _MARKET_KEY_LOCKS[key] = lock
            if len(_MARKET_KEY_LOCKS) > 512:
                _MARKET_KEY_LOCKS.popitem(last=False)
        else:
            _MARKET_KEY_LOCKS.move_to_end(key)
        return lock


@router.get("/api/all")
async def get_all_data(
    full: bool = Query(False, description="返回完整载荷（含全部历史明细/台账/日志）"),
    if_none_match: str | None = Header(default=None, alias="If-None-Match"),
):
    """默认瘦身载荷（体积约为完整版的 1/2），省略项见响应里的 `_meta.omitted`。

    需要旧版逐字节一致的行为时用 `?full=1`；历史明细走 `/api/v1/cache/brain-history`。
    """
    if isinstance(if_none_match, str) and if_none_match.strip():
        return await dash_app.get_all_data(full=full, if_none_match=if_none_match)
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
    window: Literal["24h", "7d"] = "24h",
    topic: str = Query("", max_length=64),
    asset: str = Query("", max_length=32),
    event_id: str = Query("", pattern=r"^(news_[a-f0-9]{20})?$"),
    revision: int | None = Query(None, ge=1, le=9223372036854775807),
) -> dict[str, Any]:
    from astra_backend.dashboard_payload.news import public_news_events

    if revision is not None and not event_id:
        raise HTTPException(status_code=422, detail="revision requires event_id")
    return public_news_events(limit, window, topic.strip(), asset.strip().upper(), event_id, revision)


@router.get("/api/v1/public/ledger")
def public_ledger(
    request: Request, response: Response,
    all_time: bool = False, page: int | None = Query(None, ge=1),
    mode: Literal["current", "all", "live", "demo"] = "all",
    status: Literal["all", "closed", "holding"] = "all",
    side: Literal["all", "long", "short"] = "all",
    result: Literal["all", "win", "loss", "scratch"] = "all",
    inst: str = Query("all", max_length=128),
    revision: str = Query("", max_length=128),
) -> dict[str, Any]:
    from astra_backend.dashboard_payload.ledger_page import ledger_page

    response.headers["Cache-Control"] = "no-store"
    if request.query_params.keys() - {"all_time", "page", "mode", "status", "side", "result", "inst", "revision"}:
        raise HTTPException(422, detail="Unknown ledger filter")
    try:
        data = ledger_page(ROOT / "data", all_time=all_time, page=page, mode=mode,
                           status=status, side=side, result=result, inst=inst, revision=revision)
        # Preserve numeric JSON values for the original public API at the transport boundary.
        for field in ("summary", "all_time_summary", "prior_era_summary"):
            if field in data:
                data[field] = jsonable_encoder(data[field])
        return data
    except (OSError, ValueError, ArithmeticError, TypeError) as exc:
        _logger.warning("Ledger unavailable: %s", type(exc).__name__)
        raise HTTPException(503, detail={"code": "ledger_unavailable", "message": "Ledger unavailable",
                                         "request_id": getattr(request.state, "request_id", "")}) from exc


@router.get("/api/v1/market/{inst_id}")
def market(inst_id: str, request: Request = None) -> dict[str, Any]:
    edition = get_edition()
    if not edition.is_valid_symbol(inst_id):
        raise HTTPException(status_code=400, detail=f"only {edition.symbol_suffix} instrument ids are accepted")
    enforce_public_market_guard(request, inst_id, cache_data=getattr(dash_app, "CACHE_DATA", None))
    cache_key = f"{edition.venue}:{inst_id}"
    now_ts = time.time()
    with _TICKER_CACHE_LOCK:
        cached = _TICKER_CACHE.get(cache_key)
        if cached is not None:
            _TICKER_CACHE.move_to_end(cache_key)
    if cached and (now_ts - cached[0] < _TICKER_CACHE_TTL):
        return {"instId": inst_id, "ticker": cached[1], "source": "cache"}
    with _market_key_lock(f"ticker:{cache_key}"):
        now_ts = time.time()
        with _TICKER_CACHE_LOCK:
            cached = _TICKER_CACHE.get(cache_key)
            if cached is not None:
                _TICKER_CACHE.move_to_end(cache_key)
        if cached and (now_ts - cached[0] < _TICKER_CACHE_TTL):
            return {"instId": inst_id, "ticker": cached[1], "source": "cache"}
        try:
            if edition.venue == "okx":
                ticker_rows = okx.ticker(inst_id)
                ticker = ticker_rows[0] if ticker_rows else {}
                source = "OKX REST"
            else:
                from scripts.market_data_service import fetch_ticker as _fetch_ticker
                ticker = _fetch_ticker(inst_id) or {}
                source = f"{edition.display_name} REST"
            if ticker:
                with _TICKER_CACHE_LOCK:
                    _TICKER_CACHE[cache_key] = (now_ts, ticker)
                    _TICKER_CACHE.move_to_end(cache_key)
                    while len(_TICKER_CACHE) > _TICKER_CACHE_MAX:
                        _TICKER_CACHE.popitem(last=False)
            return {"instId": inst_id, "ticker": ticker, "source": source}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"{edition.display_name} market request failed: {exc}") from exc


@router.get("/api/v1/market/{inst_id}/candles")
def market_candles(inst_id: str, bar: str = "1H", limit: int = 150, request: Request = None, response: Response = None) -> dict[str, Any]:
    if response:
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    edition = get_edition()
    if not edition.is_valid_symbol(inst_id):
        raise HTTPException(status_code=400, detail=f"only {edition.symbol_suffix} instrument ids are accepted")
    enforce_public_market_guard(request, inst_id, cache_data=getattr(dash_app, "CACHE_DATA", None))
    try:
        from scripts.market_data_service import normalize_bar as _nb
        bar = _nb(bar)
    except Exception as exc:
        logging.getLogger(__name__).debug("normalize_bar fallback for %r: %s", bar, exc)
    valid_bars = {"1m", "3m", "5m", "15m", "30m", "1H", "2H", "4H", "6H", "12H", "1D"}
    if bar not in valid_bars:
        bar = "1H"
    limit = max(10, min(limit, 300))
    fetch_limit = bucket_candle_limit(limit)
    cache_key = f"{inst_id}:{bar}:{fetch_limit}" if edition.venue == "okx" else f"{edition.venue}:{inst_id}:{bar}:{fetch_limit}"
    now_ts = time.time()
    with _CANDLES_CACHE_LOCK:
        cached = _CANDLES_CACHE.get(cache_key)
        if cached is not None:
            _CANDLES_CACHE.move_to_end(cache_key)
    if cached and (now_ts - cached[0] < _CANDLES_CACHE_TTL):
        return {"instId": inst_id, "bar": bar, "candles": cached[1][-limit:], "source": "cache"}
    with _market_key_lock(f"candles:{cache_key}"):
        now_ts = time.time()
        with _CANDLES_CACHE_LOCK:
            cached = _CANDLES_CACHE.get(cache_key)
            if cached is not None:
                _CANDLES_CACHE.move_to_end(cache_key)
        if cached and (now_ts - cached[0] < _CANDLES_CACHE_TTL):
            return {"instId": inst_id, "bar": bar, "candles": cached[1][-limit:], "source": "cache"}
        try:
            from scripts.market_data_service import fetch_candles as _fetch_candles
            fetch_bar = "1Dutc" if (bar == "1D" and edition.venue == "okx") else bar
            raw = _fetch_candles(inst_id, bar=fetch_bar, limit=fetch_limit, timeout=5.0)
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
                return {"instId": inst_id, "bar": bar, "candles": candles[-limit:], "source": f"{edition.display_name} REST"}
            raise RuntimeError("upstream returned no candles (all fallback levels exhausted)")
        except Exception as exc:
            # 行情取数失败时优先使用 <=5 分钟陈旧缓存，否则返回空数据与错误信息
            if cached and (now_ts - cached[0] <= 300.0):
                return {"instId": inst_id, "bar": bar, "candles": cached[1][-limit:], "source": "stale_cache",
                        "cache_age_seconds": round(now_ts - cached[0], 1), "warn": str(exc)}
            return {"instId": inst_id, "bar": bar, "candles": [], "source": "error", "detail": str(exc)}


@router.get("/api/v1/equity_history")
def equity_history(days: int = 14) -> dict[str, Any]:
    """权益迷你曲线（公开，与 /api/all 同级暴露）：
    初始资金 + 按业务时区自然日累计的已实现净盈亏（含手续费口径以台账 net_pnl 为准）。
    仅用于前端 sparkline 形状，精确数值以账户接口为准。"""
    import datetime as _dt
    from decimal import Decimal, ROUND_HALF_UP
    from astra_backend.execution.ledger_amounts import CENT, account_mode, amount, net_pnl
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
                init_cap = amount(json.loads(p_init.read_text("utf-8")).get("initial_capital") or 0) or None
        except Exception:
            init_cap = None
        p_led = ROOT / "data" / "trading_ledger.json"
        daily: dict[str, Decimal] = {}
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
                row_env = account_mode(r)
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
                    daily[day] = daily.get(day, Decimal(0)) + net_pnl(r)
                except (TypeError, ValueError) as exc:
                    out["invalid_amounts"] = out.get("invalid_amounts", 0) + 1
                    _logger.warning("Invalid ledger amount: %s", type(exc).__name__)
        out["excluded_rows"] = {"other_environment": excluded_env, "unlabeled_environment": legacy_unlabeled}
        base = init_cap or Decimal(0)
        out["initial_capital"] = jsonable_encoder(init_cap)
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
            cum += daily.get(d.isoformat(), Decimal(0))
            series.append({"date": d.isoformat(), "equity": jsonable_encoder(cum.quantize(CENT, rounding=ROUND_HALF_UP))})
            d += _dt.timedelta(days=1)
        out["days"] = series
    except Exception as exc:
        _logger.warning("Equity history unavailable: %s", type(exc).__name__)
        out["error"] = "ledger_unavailable"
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
