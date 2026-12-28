"""Multi-source crypto/macro news feed & Rubik sentiment fetchers extracted from ``news_sentiment_harvester.py``."""
from __future__ import annotations

import datetime
import hashlib
import html
import json
import math
import re
import time
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from typing import Any, Callable

TZ_BJ = datetime.timezone(datetime.timedelta(hours=8))

GLOBAL_MACRO_RSS_FEEDS = [
    ("Federal Reserve", "https://www.federalreserve.gov/feeds/press_all.xml"),
    ("CNBC Finance", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=10000664"),
    ("Investing Macro", "https://www.investing.com/rss/news_95.rss"),
]


def parse_feed_datetime(raw: str | None, tz_target: datetime.tzinfo) -> tuple[int, str] | None:
    """Parse RSS RFC-822 or ISO-8601 timestamp strings into epoch-ms and local ISO string."""
    if not raw or not raw.strip():
        return None
    text = raw.strip()
    try:
        dt = parsedate_to_datetime(text)
    except Exception:
        try:
            dt = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
        except Exception:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    ts_ms = int(dt.timestamp() * 1000)
    return ts_ms, dt.astimezone(tz_target).isoformat(timespec="seconds")


def fetch_crypto_rss_news_impl(
    *,
    limit: int = 30,
    urllib_request: Any,
    display_tz_fn: Callable[[], datetime.tzinfo],
    classify_importance_fn: Callable[[str, str], str],
    extract_coins_fn: Callable[[str, str, list[str]], list[str]],
    target_coins: list[str],
    logger: Any,
    out_log: Any,
) -> list[dict[str, Any]]:
    """Fetch Cointelegraph, CoinDesk, and TheBlock RSS crypto headlines."""
    tz_biz = display_tz_fn()
    items: list[dict[str, Any]] = []
    feeds = [
        ("Cointelegraph", "https://cointelegraph.com/rss"),
        ("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/"),
        ("TheBlock", "https://www.theblock.co/rss.xml"),
    ]
    for name, url in feeds:
        try:
            req = urllib_request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
            )
            with urllib_request.urlopen(req, timeout=4.5) as resp:
                xml_data = resp.read().decode("utf-8", errors="replace")
            root = ET.fromstring(xml_data)
            for it in root.findall(".//item")[:15]:
                title = (it.findtext("title") or "").strip()
                if not title:
                    continue
                link = (it.findtext("link") or "").strip()
                desc = (it.findtext("description") or "").strip()
                summary = re.sub(r"<[^>]+>", "", desc).strip()[:240]
                pub = it.findtext("pubDate")
                ts_ms = int(time.time() * 1000)
                time_str = datetime.datetime.now(tz_biz).isoformat(timespec="seconds")
                if pub:
                    try:
                        dt = parsedate_to_datetime(pub)
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=datetime.timezone.utc)
                        ts_ms = int(dt.timestamp() * 1000)
                        time_str = dt.astimezone(tz_biz).isoformat(timespec="seconds")
                    except (TypeError, ValueError) as pub_exc:
                        logger.debug("Ignored RSS pubDate %r: %s", pub, pub_exc)
                item_id = f"{name.lower()}-{ts_ms}-{hashlib.sha256(title.encode('utf-8')).hexdigest()[:8]}"
                items.append({
                    "id": item_id,
                    "title": title,
                    "summary": summary or title,
                    "time": time_str,
                    "cTime": str(ts_ms),
                    "url": link,
                    "platforms": [name],
                    "source_group": "crypto",
                    "importance": classify_importance_fn(title, summary),
                    "coins": extract_coins_fn(title, summary, target_coins),
                })
        except Exception as e:
            out_log.warning("[news_harvester] warn %s 快讯抓取异常: %s", name, e)
    return items[:limit]


def fetch_okx_announcements_impl(
    *,
    limit: int = 15,
    urllib_request: Any,
    display_tz_fn: Callable[[], datetime.tzinfo],
    is_en_fn: Callable[[], bool],
    classify_importance_fn: Callable[[str, str], str],
    out_log: Any,
) -> list[dict[str, Any]]:
    """Fetch OKX official support announcements."""
    tz_biz = display_tz_fn()
    is_en = is_en_fn()
    items: list[dict[str, Any]] = []
    try:
        url = "https://www.okx.com/api/v5/support/announcements"
        req = urllib_request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8" if is_en else "zh-CN,zh;q=0.9,en;q=0.8",
            },
        )
        with urllib_request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        for group in data.get("data", []):
            for it in (group.get("details", []) or []):
                title = str(it.get("title") or "").strip()
                if not title:
                    continue
                ann_url = str(it.get("url") or "")
                ann_type = str(it.get("annType") or ("Notice" if is_en else "公告"))
                p_time = int(it.get("pTime") or it.get("businessPTime") or (time.time() * 1000))
                time_str = datetime.datetime.fromtimestamp(p_time / 1000.0, tz=tz_biz).isoformat(timespec="seconds")
                summary = f"OKX Official [{ann_type}]: {title}" if is_en else f"OKX官方通告【{ann_type}】: {title}"
                items.append({
                    "id": f"okx-{p_time}-{hashlib.sha256(title.encode('utf-8')).hexdigest()[:8]}",
                    "title": title,
                    "summary": summary,
                    "time": time_str,
                    "cTime": str(p_time),
                    "url": ann_url,
                    "platforms": ["OKX官方"],
                    "importance": classify_importance_fn(title, summary),
                })
    except Exception as e:
        out_log.warning("[news_harvester] warn OKX 官方公告抓取异常: %s", e)
    return items[:limit]


def fetch_global_macro_rss_news_impl(
    *,
    limit: int = 20,
    urllib_request: Any,
    display_tz_fn: Callable[[], datetime.tzinfo],
    classify_importance_fn: Callable[[str, str], str],
    extract_coins_fn: Callable[[str, str, list[str]], list[str]],
    is_relevant_fn: Callable[[str, str], bool],
    target_coins: list[str],
    out_log: Any,
) -> list[dict[str, Any]]:
    """Fetch Federal Reserve, CNBC Finance, and Investing Macro RSS/Atom feeds."""
    tz_biz = display_tz_fn()
    items: list[dict[str, Any]] = []
    for name, url in GLOBAL_MACRO_RSS_FEEDS:
        try:
            req = urllib_request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
            )
            with urllib_request.urlopen(req, timeout=4.5) as resp:
                xml_data = resp.read().decode("utf-8", errors="replace")
            root = ET.fromstring(xml_data)
            entries = root.findall(".//item")[:12]
            if not entries:
                entries = [el for el in root.iter() if el.tag.endswith("}entry") or el.tag == "entry"][:12]
            for it in entries:
                title = (
                    (it.findtext("title") or "")
                    or next((c.text or "" for c in it if c.tag.endswith("}title")), "")
                ).strip()
                if not title:
                    continue
                link_el = next((c for c in it if c.tag == "link" or c.tag.endswith("}link")), None)
                link = (link_el.text or link_el.attrib.get("href") or "").strip() if link_el is not None else ""
                desc = (
                    (it.findtext("description") or "")
                    or next((c.text or "" for c in it if c.tag.endswith("}summary") or c.tag.endswith("}content")), "")
                ).strip()
                summary = html.unescape(re.sub(r"<[^>]+>", "", desc)).strip()[:240]
                imp = classify_importance_fn(title, summary)
                if name != "Federal Reserve" and not is_relevant_fn(title, summary) and imp == "low":
                    continue
                pub = (
                    it.findtext("pubDate")
                    or next((c.text for c in it if c.tag.endswith("}updated") or c.tag.endswith("}published")), None)
                )
                parsed_dt = parse_feed_datetime(pub, tz_biz)
                if parsed_dt:
                    ts_ms, time_str = parsed_dt
                else:
                    ts_ms = int(time.time() * 1000)
                    time_str = datetime.datetime.now(tz_biz).isoformat(timespec="seconds")
                slug = re.sub(r"[^a-z0-9]+", "", name.lower())
                item_id = f"{slug}-{ts_ms}-{hashlib.sha256(title.encode('utf-8')).hexdigest()[:8]}"
                items.append({
                    "id": item_id,
                    "title": title,
                    "summary": summary or title,
                    "time": time_str,
                    "cTime": str(ts_ms),
                    "url": link,
                    "platforms": [name, "Global Macro"],
                    "source_group": "macro_global",
                    "importance": imp,
                    "coins": extract_coins_fn(title, summary, target_coins),
                })
        except Exception as e:
            out_log.warning("[news_harvester] warn %s macro rss error: %s", name, e)

    items.sort(key=lambda x: int(x.get("cTime", 0) or 0), reverse=True)
    return items[:limit]


def fetch_jin10_macro_news_impl(
    *,
    limit: int = 25,
    urllib_request: Any,
    global_macro_fn: Callable[..., list[dict[str, Any]]],
    regional_cn_enabled_fn: Callable[[], bool],
    display_tz_fn: Callable[[], datetime.tzinfo],
    classify_importance_fn: Callable[[str, str], str],
    is_relevant_fn: Callable[[str, str], bool],
    logger: Any,
    out_log: Any,
) -> list[dict[str, Any]]:
    """Fetch global macro feeds plus optional Wallstreetcn/Sina/Jin10 Chinese feeds."""
    tz_biz = display_tz_fn()
    items = global_macro_fn(limit=limit)
    if not regional_cn_enabled_fn():
        items.sort(key=lambda x: int(x.get("cTime", 0) or 0), reverse=True)
        return items[:limit]

    try:
        url = "https://api-one-wscn.awtmt.com/apiv1/content/lives?channel=global-channel&limit=25"
        req = urllib_request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
        with urllib_request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        for it in data.get("data", {}).get("items", []):
            text = (it.get("content_text") or "").strip()
            title = (it.get("title") or "").strip()
            if not title:
                title = re.split(r"[。！!？?\n]", text)[0].strip()[:70] if text else "宏观快讯"
            ts_sec = int(it.get("display_time") or 0)
            if ts_sec <= 0:
                continue
            ts_ms = ts_sec * 1000
            dt_str = datetime.datetime.fromtimestamp(ts_sec, tz=tz_biz).isoformat(timespec="seconds")
            item_id = it.get("id") or ts_ms
            items.append({
                "id": f"wscn-{item_id}",
                "title": title,
                "summary": text[:200] if text else title,
                "time": dt_str,
                "cTime": str(ts_ms),
                "url": it.get("uri") or "https://wallstreetcn.com/live/global",
                "platforms": ["华尔街见闻", "全球宏观快讯"],
                "source_group": "macro_cn",
                "importance": classify_importance_fn(title, text),
            })
    except Exception as e:
        out_log.warning("[news_harvester] warn 华尔街见闻抓取异常: %s", e)

    try:
        url = "https://zhibo.sina.com.cn/api/zhibo/feed?page=1&page_size=25&zhibo_id=152"
        req = urllib_request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib_request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        feed_list = data.get("result", {}).get("data", {}).get("feed", {}).get("list", [])
        for it in feed_list:
            text = (it.get("rich_text") or it.get("plain_text") or "").strip()
            if not text:
                continue
            title_match = re.split(r"[。！!？?\n]", text)[0].strip()
            title = title_match[:70] if title_match else text[:70]
            if not is_relevant_fn(title, text) and classify_importance_fn(title, text) == "low":
                continue
            create_time = it.get("create_time")
            if not create_time:
                continue
            try:
                from astra_backend.time_utils import parse_instant
                dt_obj = parse_instant(create_time, naive_tz=TZ_BJ)
                if dt_obj is None:
                    raise ValueError("unparsable sina timestamp")
                ts_ms = int(dt_obj.timestamp() * 1000)
                time_str = dt_obj.astimezone(tz_biz).isoformat(timespec="seconds")
            except Exception:
                try:
                    dt_obj = datetime.datetime.strptime(create_time, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ_BJ)
                    ts_ms = int(dt_obj.timestamp() * 1000)
                    time_str = dt_obj.astimezone(tz_biz).isoformat(timespec="seconds")
                except (TypeError, ValueError) as parse_exc:
                    logger.debug("Skipped unparsable Sina feed timestamp %r: %s", create_time, parse_exc)
                    continue
            items.append({
                "id": f"macro-{it.get('id') or ts_ms}",
                "title": title,
                "summary": text[:200],
                "time": time_str,
                "cTime": str(ts_ms),
                "url": "https://finance.sina.com.cn/7x24/",
                "platforms": ["全球宏观快讯"],
                "source_group": "macro_cn",
                "importance": classify_importance_fn(title, text),
            })
    except Exception as e:
        out_log.warning("[news_harvester] warn 新浪7x24宏观快讯抓取异常: %s", e)

    try:
        url = "https://cdn.jin10.com/json/index/hits_rank.json"
        req = urllib_request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
        with urllib_request.urlopen(req, timeout=5) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        news_list = (
            raw.get("all", {}).get("daily", {}).get("news", [])
            + raw.get("all", {}).get("weekly", {}).get("news", [])
        )
        updated_at = raw.get("all", {}).get("daily", {}).get("updated_at")
        jin10_time_str = "今日要闻"
        if updated_at:
            try:
                from astra_backend.time_utils import parse_instant
                base_dt = parse_instant(updated_at, naive_tz=TZ_BJ)
                if base_dt is None:
                    base_dt = datetime.datetime.strptime(updated_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ_BJ)
                base_ts = int(base_dt.timestamp() * 1000)
                jin10_time_str = base_dt.astimezone(tz_biz).isoformat(timespec="seconds")
            except Exception:
                base_ts = 0
                jin10_time_str = str(updated_at)
        else:
            base_ts = 0

        for idx, it in enumerate(news_list[:8]):
            title = str(it.get("title") or "").strip()
            if not title:
                continue
            item_id = it.get("id") or idx
            item_ts = max(0, base_ts - idx * 1000) if base_ts > 0 else 0
            items.append({
                "id": f"jin10-{item_id}",
                "title": title,
                "summary": f"金十数据热点要闻: {title}",
                "time": jin10_time_str,
                "cTime": str(item_ts),
                "url": "https://www.jin10.com",
                "platforms": ["金十数据"],
                "source_group": "macro_cn",
                "importance": classify_importance_fn(title, ""),
            })
    except Exception as e:
        out_log.warning("[news_harvester] warn 金十数据抓取异常: %s", e)

    items.sort(key=lambda x: int(x.get("cTime", 0) or 0), reverse=True)
    return items[:limit]


def fetch_okx_rubik_sentiment_impl(ccy: str, *, urllib_request: Any) -> dict[str, Any] | None:
    """Fetch OKX Rubik long/short account ratio sentiment snapshot for ``ccy``."""
    c = ccy.upper()
    url = f"https://www.okx.com/api/v5/rubik/stat/contracts/long-short-account-ratio?ccy={c}"
    for attempt in range(2):
        try:
            req = urllib_request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib_request.urlopen(req, timeout=4) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            rows = data.get("data") or []
            if rows and len(rows[0]) >= 2:
                ratio = float(rows[0][1])
                if not math.isfinite(ratio) or ratio < 0:
                    raise ValueError("Invalid account ratio")
                bull_pct = round((ratio / (ratio + 1.0)) * 100, 1)
                bear_pct = round((1.0 / (ratio + 1.0)) * 100, 1)
                label = "bullish" if ratio >= 1.25 else ("bearish" if ratio <= 0.82 else "neutral")
                score = round((ratio - 1.0) / max(1.0, ratio), 2)
                return {
                    "ccy": c,
                    "label": label,
                    "bullish_ratio": f"{bull_pct:.1f}%",
                    "bearish_ratio": f"{bear_pct:.1f}%",
                    "bullish_pct": f"{bull_pct:.1f}%",
                    "bearish_pct": f"{bear_pct:.1f}%",
                    "ratio_sample_ms": int(rows[0][0]),
                    "long_short_ratio": f"{ratio:.2f}",
                    "bull_cnt": int(bull_pct),
                    "bear_cnt": int(bear_pct),
                    "neutral_cnt": 0,
                    "sentiment_factor_score": score,
                }
        except Exception:
            if attempt == 0:
                time.sleep(0.6)
    return None
