"""Server-rendered public page summaries, metadata and crawler policy headers."""
from __future__ import annotations

from dataclasses import dataclass
from html import escape
import json
import os
import re
from fastapi.responses import HTMLResponse, Response

from astra_backend.editions import active_repo_url, active_site_url, get_edition
from astra_backend.i18n import resolve_locale
from astra_backend.version import APP_NAME, APP_SITE

PUBLIC_ROBOTS = "index, follow, max-image-preview:large, max-snippet:-1, max-video-preview:-1"
NOINDEX_ROBOTS = "noindex, nofollow, noarchive"

_HTML_LANG_RE = re.compile(r'(<html\b[^>]*\blang=["\'])([^"\']*)(["\'])', re.I)
_TITLE_RE = re.compile(r"<title>.*?</title>", re.I | re.S)
_DESC_RE = re.compile(r'(<meta\s+name=["\']description["\']\s+content=["\'])[^"\']*(["\']\s*/?>)', re.I)
_KEYWORDS_RE = re.compile(r'(<meta\s+name=["\']keywords["\']\s+content=["\'])[^"\']*(["\']\s*/?>)', re.I)
_ROBOTS_RE = re.compile(r'(<meta\s+name=["\']robots["\']\s+content=["\'])[^"\']*(["\']\s*/?>)', re.I)
_CANON_RE = re.compile(r'(<link\s+rel=["\']canonical["\']\s+href=["\'])[^"\']*(["\']\s*/?>)', re.I)
_OG_TITLE_RE = re.compile(r'(<meta\s+property=["\']og:title["\']\s+content=["\'])[^"\']*(["\']\s*/?>)', re.I)
_OG_DESC_RE = re.compile(r'(<meta\s+property=["\']og:description["\']\s+content=["\'])[^"\']*(["\']\s*/?>)', re.I)
_OG_URL_RE = re.compile(r'(<meta\s+property=["\']og:url["\']\s+content=["\'])[^"\']*(["\']\s*/?>)', re.I)
_OG_IMG_RE = re.compile(r'(<meta\s+property=["\']og:image["\']\s+content=["\'])[^"\']*(["\']\s*/?>)', re.I)
_OG_LOCALE_RE = re.compile(r'(<meta\s+property=["\']og:locale["\']\s+content=["\'])[^"\']*(["\']\s*/?>)', re.I)
_TW_TITLE_RE = re.compile(r'(<meta\s+name=["\']twitter:title["\']\s+content=["\'])[^"\']*(["\']\s*/?>)', re.I)
_TW_DESC_RE = re.compile(r'(<meta\s+name=["\']twitter:description["\']\s+content=["\'])[^"\']*(["\']\s*/?>)', re.I)
_TW_URL_RE = re.compile(r'(<meta\s+name=["\']twitter:url["\']\s+content=["\'])[^"\']*(["\']\s*/?>)', re.I)
_TW_IMG_RE = re.compile(r'(<meta\s+name=["\']twitter:image["\']\s+content=["\'])[^"\']*(["\']\s*/?>)', re.I)
_JSONLD_RE = re.compile(r'(<script\s+type=["\']application/ld\+json["\']>\s*)(.*?)(\s*</script>)', re.I | re.S)
_APP_RE = re.compile(r'(<div\s+id=["\']app["\']>)(\s*)(</div>)', re.I)


@dataclass(frozen=True)
class RouteSeoSpec:
    path: str
    name: str
    title: str
    description: str
    image_path: str
    details: str = ""


ROUTE_SPECS_EN: dict[str, RouteSeoSpec] = {
    "/": RouteSeoSpec(
        path="/",
        name="OKX Perpetuals AI Quantitative Trading Terminal",
        title="AstraQuant | OKX Perpetuals AI Quantitative Trading Terminal",
        description="AstraQuant is a self-hosted OKX perpetual futures AI quantitative trading terminal. Inspect live markets, positions, and multi-agent decisions while managing shared demo/live risk parameters.",
        image_path="/images/dashboard_preview.png",
        details="The dashboard tracks market candlesticks, position PnL, and active orders. AI Decisions logs per-cycle model verdicts, while the Trading Ledger aggregates closed trades and fees.",
    ),
    "/factors": RouteSeoSpec(
        path="/factors",
        name="AI Decisions",
        title="AI Decisions | AstraQuant",
        description="AstraQuant multi-agent AI Investment Council panel: trend, momentum, and quant models plus a 28+ microstructure factor matrix.",
        image_path="/images/v920_decisions.png",
    ),
    "/news": RouteSeoSpec(
        path="/news",
        name="Market News",
        title="Market News | AstraQuant",
        description="AstraQuant 24/7 crypto newsflow and macro catalysts: BTC/ETH breaking events, global macro RSS feeds, and exchange sentiment positioning.",
        image_path="/images/v920_news.png",
    ),
    "/lab": RouteSeoSpec(
        path="/lab",
        name="Strategy Lab",
        title="Strategy Lab | AstraQuant",
        description="AstraQuant quantitative strategy review lab: multi-horizon replay, slippage and fee attribution, win-rate analytics, and self-improvement proposals.",
        image_path="/images/v920_review.png",
    ),
    "/history": RouteSeoSpec(
        path="/history",
        name="Trading Ledger",
        title="Trading Ledger | AstraQuant",
        description="AstraQuant historical trade ledger: trade-by-trade fills, funding and fee breakdowns, daily equity curves, and per-symbol PnL attribution.",
        image_path="/images/v920_ledger.png",
    ),
    "/docs": RouteSeoSpec(
        path="/docs",
        name="AstraQuant Deployment & User Documentation",
        title="AstraQuant Deployment & User Documentation | OKX Quant Trading",
        description="Learn how to deploy AstraQuant, connect OKX demo or live accounts, configure risk guardrails, and preview, approve, or roll back strategy updates via the AI Assistant.",
        image_path="/images/v920_cot_drawer.png",
        details="Covers Docker deployment, OKX V5 onboarding, smart order routing, and scale-out TP1/TP2 execution across shared demo and live risk settings.",
    ),
}

ROUTE_SPECS_ZH: dict[str, RouteSeoSpec] = {
    "/": RouteSeoSpec(
        path="/",
        name="OKX 永续合约 AI 量化交易终端",
        title="AstraQuant | OKX 永续合约 AI 量化交易终端",
        description="AstraQuant 是自托管的 OKX 永续合约 AI 量化交易终端。查看行情、持仓和模型决策，在后台管理模拟盘与实盘共用的风控参数。",
        image_path="/images/dashboard_preview.png",
        details="交易看板展示行情 K 线、持仓盈亏和委托状态。AI 决策页按周期记录模型信号，交易台账汇总已平仓交易与费用。",
    ),
    "/factors": RouteSeoSpec(
        path="/factors",
        name="AI 决策",
        title="AI 决策 | AstraQuant",
        description="AstraQuant 多智能体 AI 投委会决策面板：alpha-hunter、quant-analyst 与 risk-officer 协同裁决与 28+ 量化因子雷达。",
        image_path="/images/v920_decisions.png",
    ),
    "/news": RouteSeoSpec(
        path="/news",
        name="市场快讯",
        title="市场快讯 | AstraQuant",
        description="AstraQuant 7x24 加密市场快讯与宏观日历：BTC/ETH 突发催化、ETF 资金流与 AI 情绪影响评级实时聚合。",
        image_path="/images/v920_news.png",
    ),
    "/lab": RouteSeoSpec(
        path="/lab",
        name="策略复盘",
        title="策略复盘 | AstraQuant",
        description="AstraQuant 量化策略复盘实验室：多周期回放、滑点与手续费归因分析、胜率统计与 AI 参数自演化提案。",
        image_path="/images/v920_review.png",
    ),
    "/history": RouteSeoSpec(
        path="/history",
        name="交易台账",
        title="交易台账 | AstraQuant",
        description="AstraQuant 历史交易台账：逐笔成交明细、资金费率与手续费拆解、日度净值曲线与分币种绩效归因。",
        image_path="/images/v920_ledger.png",
    ),
    "/docs": RouteSeoSpec(
        path="/docs",
        name="AstraQuant 部署与使用文档",
        title="AstraQuant 部署与使用文档 | OKX 量化交易",
        description="了解如何部署 AstraQuant、连接 OKX 模拟盘或实盘、配置风控参数，并通过后台 AI 助手预览、审批和回滚策略变更。",
        image_path="/images/v920_cot_drawer.png",
        details="文档涵盖 Docker 部署、OKX V5 账户接入、智能委托和分批止盈。策略中心集中管理 48 项风控参数，模拟盘与实盘共用已保存的设置。Agent 提案可先预览生效值，再由超级管理员确认应用。",
    ),
}

ROUTE_SPECS: dict[str, RouteSeoSpec] = ROUTE_SPECS_EN


def _resolve_seo_locale(
    html: str,
    locale: str | None = None,
    accept_language: str | None = None,
) -> str:
    if locale and locale.strip():
        return resolve_locale(explicit=locale)
    if accept_language and accept_language.strip():
        return resolve_locale(accept_language=accept_language)
    if os.environ.get("ASTRA_LOCALE"):
        return resolve_locale()
    lang_match = _HTML_LANG_RE.search(html)
    if lang_match and lang_match.group(2).strip().lower().startswith("zh"):
        return "zh-CN"
    return resolve_locale()


def active_route_specs(locale: str = "en-US") -> dict[str, RouteSeoSpec]:
    edition = get_edition()
    base = ROUTE_SPECS_ZH if locale.startswith("zh") else ROUTE_SPECS_EN
    if edition.venue == "okx":
        return base
    venue = edition.display_name
    api_label = edition.api_label
    if locale.startswith("zh"):
        return {
            "/": RouteSeoSpec(
                path="/",
                name=f"{venue} 永续合约 AI 量化交易终端",
                title=f"AstraQuant | {venue} 永续合约 AI 量化交易终端",
                description=f"AstraQuant 是自托管的 {venue} 永续合约 AI 量化交易终端。查看行情、持仓和模型决策，在后台管理模拟盘与实盘共用的风控参数。",
                image_path="/images/dashboard_preview.png",
                details="交易看板展示行情 K 线、持仓盈亏和委托状态。AI 决策页按周期记录模型信号，交易台账汇总已平仓交易与费用。",
            ),
            "/factors": base["/factors"],
            "/news": base["/news"],
            "/lab": base["/lab"],
            "/history": base["/history"],
            "/docs": RouteSeoSpec(
                path="/docs",
                name="AstraQuant 部署与使用文档",
                title=f"AstraQuant 部署与使用文档 | {venue} 量化交易",
                description=f"了解如何部署 AstraQuant、连接 {venue} 模拟盘或实盘、配置风控参数，并通过后台 AI 助手预览、审批和回滚策略变更。",
                image_path="/images/v920_cot_drawer.png",
                details=f"文档涵盖 Docker 部署、{api_label} 账户接入、智能委托和分批止盈。策略中心集中管理物理风控参数，模拟盘与实盘共用已保存的设置。Agent 提案可先预览生效值，再由超级管理员确认应用。",
            ),
        }
    return {
        "/": RouteSeoSpec(
            path="/",
            name=f"{venue} Perpetuals AI Quantitative Trading Terminal",
            title=f"AstraQuant | {venue} Perpetuals AI Quantitative Trading Terminal",
            description=f"AstraQuant is a self-hosted {venue} perpetual futures AI quantitative trading terminal. Inspect live markets, positions, and multi-agent decisions while managing shared demo/live risk parameters.",
            image_path="/images/dashboard_preview.png",
            details=base["/"].details,
        ),
        "/factors": base["/factors"],
        "/news": base["/news"],
        "/lab": base["/lab"],
        "/history": base["/history"],
        "/docs": RouteSeoSpec(
            path="/docs",
            name="AstraQuant Deployment & User Documentation",
            title=f"AstraQuant Deployment & User Documentation | {venue} Quant Trading",
            description=f"Learn how to deploy AstraQuant, connect {venue} demo or live accounts, configure risk guardrails, and preview, approve, or roll back strategy updates via the AI Assistant.",
            image_path="/images/v920_cot_drawer.png",
            details=f"Covers Docker deployment, {api_label} onboarding, smart order routing, and scale-out TP1/TP2 execution across shared demo and live risk settings.",
        ),
    }


def normalize_public_path(route_path: str) -> str:
    """Normalize public SPA paths so aliases resolve to canonical routes."""
    cleaned = "/" + (route_path or "").strip().split("?", 1)[0].split("#", 1)[0].strip("/")
    return {"/doc": "/docs", "/trading": "/"}.get(cleaned, cleaned)


def _replace_meta(html: str, pattern: re.Pattern[str], value: str) -> str:
    escaped = escape(value, quote=True)
    return pattern.sub(lambda m: f"{m.group(1)}{escaped}{m.group(2)}", html, count=1)


def _rewrite_jsonld(
    html: str,
    spec: RouteSeoSpec,
    origin: str,
    canonical: str,
    og_image: str,
    locale: str = "en-US",
) -> str:
    match = _JSONLD_RE.search(html)
    if not match:
        return html
    try:
        payload = json.loads(match.group(2))
    except Exception:
        return html
    if not isinstance(payload, dict) or not isinstance(payload.get("@graph"), list):
        return html
    edition = get_edition()
    specs = active_route_specs(locale)
    is_zh = locale.startswith("zh")
    graph = [
        node for node in payload["@graph"]
        if not (isinstance(node, dict) and node.get("@type") in ("WebPage", "BreadcrumbList"))
    ]
    if edition.venue != "okx":
        repo_url = active_repo_url()
        for node in graph:
            if not isinstance(node, dict):
                continue
            if node.get("@type") == "WebSite":
                node["@id"] = f"{origin}/#website"
                node["url"] = f"{origin}/"
                node["inLanguage"] = locale
                node["description"] = (
                    f"{edition.display_name} 永续合约交易看板、AI 决策与 AstraQuant 部署文档"
                    if is_zh else
                    f"{edition.display_name} perpetual futures dashboard, AI decisions, and AstraQuant deployment documentation"
                )
            elif node.get("@type") == "SoftwareApplication":
                node["@id"] = f"{origin}/#software"
                node["url"] = f"{origin}/"
                if "description" in node:
                    node["description"] = specs["/"].description
                node["screenshot"] = f"{origin}/images/dashboard_preview.png"
                node["codeRepository"] = repo_url
                node["license"] = f"{repo_url}/blob/main/LICENSE"
                node["sameAs"] = [repo_url]
    elif origin != APP_SITE.rstrip("/"):
        for node in graph:
            if not isinstance(node, dict):
                continue
            if node.get("@type") == "WebSite":
                node["@id"] = f"{origin}/#website"
                node["url"] = f"{origin}/"
                node["inLanguage"] = locale
    graph.append({
        "@type": "WebPage",
        "@id": f"{canonical}#webpage",
        "url": canonical,
        "name": spec.title,
        "description": spec.description,
        "inLanguage": locale,
        "isPartOf": {"@id": f"{origin}/#website"},
        "primaryImageOfPage": {"@type": "ImageObject", "url": og_image},
    })
    if spec.path != "/":
        graph.append({
            "@type": "BreadcrumbList",
            "@id": f"{canonical}#breadcrumb",
            "itemListElement": [
                {"@type": "ListItem", "position": 1, "name": APP_NAME, "item": f"{origin}/"},
                {"@type": "ListItem", "position": 2, "name": spec.name, "item": canonical},
            ],
        })
    payload["@graph"] = graph
    rendered = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("</", r"<\/")
    return f"{html[:match.start()]}{match.group(1)}{rendered}{match.group(3)}{html[match.end():]}"


def _render_public_intro(spec: RouteSeoSpec, locale: str = "en-US") -> str:
    specs = active_route_specs(locale)
    edition = get_edition()
    is_zh = locale.startswith("zh")
    links = [
        (path, page.name if path != "/" else ("交易看板" if is_zh else "Dashboard"))
        for path, page in specs.items() if path != spec.path
    ]
    if spec.path == "/docs":
        links.extend([
            (active_repo_url(), "GitHub 源码与部署说明" if is_zh else "GitHub Source & Deployment Docs"),
            (edition.docs_guide_url, "TradeSkill 图解教程" if is_zh else "TradeSkill Illustrated Guide"),
        ])
    items = "".join(f'<li><a href="{escape(url)}">{escape(label)}</a></li>' for url, label in links)
    details = f"<p>{escape(spec.details)}</p>" if spec.details else ""
    nav_label = "相关页面" if is_zh else "Related pages"
    return (
        '<main style="max-width:48rem;margin:auto;padding:2rem;font-family:system-ui">'
        f"<h1>{escape(spec.name)}</h1><p>{escape(spec.description)}</p>{details}"
        f'<nav aria-label="{nav_label}"><ul>{items}</ul></nav></main>'
    )


def inject_route_seo(
    response: Response,
    route_path: str,
    *,
    is_public: bool = True,
    site_url: str = "",
    locale: str | None = None,
    accept_language: str | None = None,
) -> Response:
    """Inject route-specific HTML metadata and crawler directives cleanly."""
    if not is_public:
        response.headers["X-Robots-Tag"] = NOINDEX_ROBOTS

    if not isinstance(response, HTMLResponse):
        return response

    body_bytes = getattr(response, "body", b"")
    if not body_bytes:
        return response
    html = body_bytes.decode("utf-8", errors="ignore")
    if "<head" not in html.lower() or "<title" not in html.lower():
        return response

    resolved_locale = _resolve_seo_locale(html, locale=locale, accept_language=accept_language)
    is_zh = resolved_locale.startswith("zh")
    edition = get_edition()
    default_origin = active_site_url() or APP_SITE
    origin = (site_url or default_origin).rstrip("/")

    updated = _HTML_LANG_RE.sub(
        lambda m: f'{m.group(1)}{"zh-CN" if is_zh else "en"}{m.group(3)}',
        html,
        count=1,
    )
    updated = _replace_meta(updated, _OG_LOCALE_RE, "zh_CN" if is_zh else "en_US")

    if not is_public:
        admin_label = "控制台" if is_zh else "Admin Console"
        updated = _TITLE_RE.sub(f"<title>{admin_label} | {escape(APP_NAME)}</title>", updated, count=1)
        updated = _replace_meta(updated, _ROBOTS_RE, NOINDEX_ROBOTS)
        updated = _CANON_RE.sub("", updated, count=1)
        return _clone_html_response(response, updated)

    spec = active_route_specs(resolved_locale).get(normalize_public_path(route_path))
    if spec is None:
        return response

    updated = _replace_meta(updated, _ROBOTS_RE, PUBLIC_ROBOTS)
    canonical = f"{origin}{spec.path}"
    og_image = f"{origin}{spec.image_path}"
    updated = _TITLE_RE.sub(f"<title>{escape(spec.title)}</title>", updated, count=1)
    updated = _replace_meta(updated, _DESC_RE, spec.description)
    if edition.venue != "okx":
        kw_match = _KEYWORDS_RE.search(updated)
        if kw_match:
            raw_kw = kw_match.group(0)
            content_m = re.search(r'content=["\']([^"\']*)["\']', raw_kw, re.I)
            if content_m:
                kw_val = content_m.group(1).replace("OKX V5", edition.api_label).replace("OKX", edition.display_name)
                updated = _replace_meta(updated, _KEYWORDS_RE, kw_val)
    updated = _replace_meta(updated, _CANON_RE, canonical)
    updated = _replace_meta(updated, _OG_TITLE_RE, spec.title)
    updated = _replace_meta(updated, _OG_DESC_RE, spec.description)
    updated = _replace_meta(updated, _OG_URL_RE, canonical)
    updated = _replace_meta(updated, _OG_IMG_RE, og_image)
    updated = _replace_meta(updated, _TW_TITLE_RE, spec.title)
    updated = _replace_meta(updated, _TW_DESC_RE, spec.description)
    updated = _replace_meta(updated, _TW_URL_RE, canonical)
    updated = _replace_meta(updated, _TW_IMG_RE, og_image)
    updated = _rewrite_jsonld(updated, spec, origin, canonical, og_image, locale=resolved_locale)
    # The browser can paint the shell before Vue mounts. Keep the fallback out
    # of the rendered page when scripting is enabled.
    updated = _APP_RE.sub(
        lambda match: f"{match[0]}<noscript>{_render_public_intro(spec, locale=resolved_locale)}</noscript>",
        updated,
        count=1,
    )
    return _clone_html_response(response, updated)


def _clone_html_response(source: HTMLResponse, html: str) -> HTMLResponse:
    headers = {
        k: v for k, v in source.headers.items()
        if k.lower() not in ("content-length", "content-type")
    }
    return HTMLResponse(content=html, status_code=source.status_code, headers=headers)
