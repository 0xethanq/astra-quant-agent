#!/usr/bin/env python3
"""
Crypto News & Black-Swan Circuit Breaker Harvester (Multi-source public RSS).
Features:
1. Harvest high-impact crypto news directly from public RSS feeds
   (CoinDesk + Cointelegraph) over urllib.request; every source fails soft.
2. Aggregate real-time multi-coin social & news sentiment (Bullish vs Bearish Ratio)
3. Detect Black-Swan / Extreme Macro Events and trigger Automatic Circuit Breaker (30-min opening freeze)
4. Push critical alerts to QQ Channel
"""

import os
import sys as _sys
from pathlib import Path as _P

# （实盘 bug 修复）：本脚本**作为子进程被调度器每 10 分钟拉起**
# （astra_backend/scheduler.py "news" 任务 / ai_factor_trader 周期 / sync 扇出）。
# 把纯逻辑外提到 `scripts/news/importance.py` 并在门面顶层
# `from scripts.news.importance import …`，但**没抄 factor_library 同款的
# sys.path bootstrap** —— 以 `python scripts/news_sentiment_harvester.py`
# 直跑时 sys.path[0] 是 `scripts/`（repo 根不在路径上）⇒
# `ModuleNotFoundError: No module named 'scripts'`，**快讯采集静默停摆**
# （news_sentiment.json mtime 停在 02:34，7 个周期零更新）。
# 测试从未抓到：in-process import 永远成功，**"被当作脚本直跑"无人测** ——
# 由 tests/core/test_script_entry_bootstrap.py 补门。
_ROOT = _P(__file__).resolve().parents[1]
if str(_ROOT) not in _sys.path:
    _sys.path.insert(0, str(_ROOT))

# 重要度分级与币种识别（纯判断逻辑）
# 已外提到 `scripts/news/importance.py`。门面**再导出** ——
# `tests/core/test_news_sentiment_harvester.py` 按门面名直接调用这两个函数。
from scripts.news.importance import (  # noqa: E402,F401
    _classify_importance,
    _extract_coins,
    is_crypto_or_macro_relevant,
)
from scripts.news.selection import (  # noqa: E402,F401
    is_crypto_news,
    is_macro_news,
    select_weighted_news,
    format_news_for_prompt,
)
import sys
import tempfile
from pathlib import Path

_THIS_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = _THIS_DIR.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

import json
import sqlite3
import time
import datetime
import hashlib
import html
import re
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

WORKSPACE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
#: ⚠️ `ASTRA_DATA_DIR` 是**测试沙箱专用环境变量**（由 tests/config_sandbox.isolate_config
#: 设置、由 `run_script` 拉起的子进程继承）：跑测试时把 data/ 写入重定向到沙箱，
#: **生产从不设置该变量 → 取值与原先逐位相同**。修复"测试经子进程写生产文件"
#: 的泄漏（§88/§91.6），不改任何业务行为。
DATA_DIR = os.environ.get("ASTRA_DATA_DIR") or os.path.join(WORKSPACE_DIR, "data")
NEWS_CACHE_FILE = os.path.join(DATA_DIR, "news_sentiment.json")
CIRCUIT_BREAKER_FILE = os.path.join(DATA_DIR, "circuit_breaker.json")


def _atomic_write_json(path, payload):
    """与 trader/sync_full_ledger 同路数（mkstemp+fsync+replace）。
    熔断/状态类文件绝不直 open("w")——读者撞半截 JSON 会误停开仓且不自愈。
    """
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(path) + "-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


from scripts.instrument_pool import load_instruments
TARGET_COINS = [item["name"] for item in load_instruments()]

# Institutional-Grade Extreme Black-Swan Regular Expressions
# Only trigger circuit breaker for existential, catastrophic, systemic market shocks
BLACK_SWAN_PATTERNS = [
    (r"(USDT|USDC|DAI|USDe|FDUSD).*(严重脱锚|脱锚幅度|depeg|loses?\s+peg|broken\s+peg|跌破\s*0\.9[0-8]|below\s+0\.9[0-8])", "头部稳定币恶性脱锚危机"),
    (r"(币安|Binance|主流交易所|major\s+exchange|crypto\s+exchange|OKX|Coinbase|Kraken|Bybit).*(暂停全部提现|停止提币|申请破产重组|破产倒闭|发生严重挤兑|halt\w*\s+withdrawals?|suspend\w*\s+withdrawals?|freeze\w*\s+withdrawals?|insolvenc\w*|bankrupt\w*|chapter\s+11|bank\s+run)", "主流中心化交易所崩盘挤兑"),
    (r"(以太坊主网|比特币网络|Solana网络|BNB Chain|Ethereum|Bitcoin|Solana).*(遭遇51%攻击|全网瘫痪停机|紧急硬分叉回滚|51%\s+attack|chain\s+halt\w*|network\s+outage|consensus\s+failure|emergency\s+rollback)", "顶级底层公链系统性故障/51%攻击"),
    (r"(全面取缔所有加密|宣布比特币非法|宣布数字货币交易非法|爆发核危机|宣战|SEC\s+emergency\s+freeze|exchange\s+halted|ban\s+all\s+crypto|declare\s+war|nuclear\s+strike|major\s+hack.*\$[0-9]{2,}[MB]|protocol\s+exploit.*\$[0-9]{2,}[MB])", "国家级极端不可抗力/重大安全黑天鹅"),
]

TZ_BJ = datetime.timezone(datetime.timedelta(hours=8))

GLOBAL_MACRO_RSS_FEEDS = [
    ("Federal Reserve", "https://www.federalreserve.gov/feeds/press_all.xml"),
    ("CNBC Finance", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=10000664"),
    ("Investing Macro", "https://www.investing.com/rss/news_95.rss"),
]


def _display_tz() -> datetime.tzinfo:
    try:
        from astra_backend.time_utils import get_business_timezone
        return get_business_timezone()
    except Exception:
        return datetime.timezone.utc


def _news_is_en() -> bool:
    return str(os.environ.get("ASTRA_LOCALE") or "").strip().lower().startswith("en")


def _regional_cn_enabled() -> bool:
    raw = os.environ.get("ASTRA_NEWS_REGIONAL_CN")
    if raw is not None and raw.strip() != "":
        return raw.strip().lower() not in {"0", "false", "no", "off"}
    if _news_is_en():
        return False
    return True


def _infer_source_group(item: dict, is_crypto: bool, coins: list) -> str:
    explicit = str(item.get("source_group") or "").strip().lower()
    if explicit in {"crypto", "macro_global", "macro_cn"}:
        return explicit
    platforms = [str(p) for p in (item.get("platforms") or [])]
    if any(any(k in p for k in ("金十", "华尔街见闻", "新浪")) for p in platforms):
        return "macro_cn"
    if any(any(k in p for k in ("Global Macro", "Federal Reserve", "CNBC", "Investing Macro", "Reuters", "Bloomberg")) for p in platforms):
        return "macro_global"
    if is_crypto or coins:
        return "crypto"
    return "macro_global"


def trigger_circuit_breaker(headline: str, keyword: str):
    tz_biz = _display_tz()
    now_biz = datetime.datetime.now(tz_biz)
    now_ts = int(time.time())
    is_en = _news_is_en()

    cb_data = {
        "active": True,
        "triggered_at": now_biz.isoformat(timespec="seconds"),
        "expires_at_ts": now_ts + 1800,  # 30 minutes freeze
        "headline": headline,
        "keyword": keyword,
        "action": ("Pause new entries for 30 min; keep open-position SL/TP defense active" if is_en
                   else "暂停新开仓 30 分钟，启动存量持仓保本防御"),
    }

    # 原子替换——本文件是全系统熔断写者，读者（trader/后端）
    # 撞半截 JSON 即每轮误停开仓。
    _atomic_write_json(CIRCUIT_BREAKER_FILE, cb_data)

    try:
        from qq_notifier import notify_circuit_breaker
        reason = f"Black-swan trigger hit [{keyword}]" if is_en else f"命中突发高危词汇【{keyword}】"
        notify_circuit_breaker(headline, reason)
    except Exception:
        pass
    print(f"🚨 Black-swan circuit breaker active: {headline}" if is_en else f"🚨 黑天鹅熔断已激活: {headline}")

def is_circuit_breaker_active():
    """读熔断状态文件 -> (active, info)，损坏/不可读时返回 unknown=True 以提示提示词层，不掩盖异常。"""
    if os.path.exists(CIRCUIT_BREAKER_FILE):
        try:
            with open(CIRCUIT_BREAKER_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("active") and time.time() < data.get("expires_at_ts", 0):
                return True, data
        except Exception as exc:      # noqa: BLE001 - 读不到必须变成"不可判"，不是"平安"
            msg = (f"Circuit-breaker state unreadable/corrupt: {exc!r}" if _news_is_en()
                   else f"熔断状态文件读不出来/损坏: {exc!r}")
            return False, {"active": False, "unknown": True, "reason": msg}
    return False, {}

def fetch_crypto_rss_news(limit=30) -> list:
    """多源主流加密货币一手快讯抓取（Cointelegraph + CoinDesk + TheBlock）。
    专门解决泛财经流中缺失 Web3/虚拟币一手资讯的痛点；每源独立 fail-soft 容灾。"""
    tz_biz = _display_tz()
    items = []

    # 1. 国际主流加密媒体 RSS 流
    feeds = [
        ("Cointelegraph", "https://cointelegraph.com/rss"),
        ("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/"),
        ("TheBlock", "https://www.theblock.co/rss.xml"),
    ]
    for name, url in feeds:
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
            )
            with urllib.request.urlopen(req, timeout=4.5) as resp:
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
                    except Exception:
                        pass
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
                    "importance": _classify_importance(title, summary),
                    "coins": _extract_coins(title, summary, TARGET_COINS),
                })
        except Exception as e:
            print(f"[news_harvester] warn {name} 快讯抓取异常: {e}")

    return items[:limit]


def fetch_okx_announcements(limit=15) -> list:
    """OKX 官方公告流抓取（/api/v5/support/announcements）。
    第一时间捕获上币、下架、风控调整与系统维护公告，零第三方 RSS 依赖。"""
    tz_biz = _display_tz()
    is_en = _news_is_en()
    items = []
    try:
        url = "https://www.okx.com/api/v5/support/announcements"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8" if is_en else "zh-CN,zh;q=0.9,en;q=0.8",
            }
        )
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        for group in data.get("data", []):
            for it in (group.get("details", []) or []):
                title = str(it.get("title") or "").strip()
                if not title:
                    continue
                url = str(it.get("url") or "")
                ann_type = str(it.get("annType") or ("Notice" if is_en else "公告"))
                p_time = int(it.get("pTime") or it.get("businessPTime") or (time.time() * 1000))
                time_str = datetime.datetime.fromtimestamp(p_time / 1000.0, tz=tz_biz).isoformat(timespec="seconds")
                summary = f"OKX Official [{ann_type}]: {title}" if is_en else f"OKX官方通告【{ann_type}】: {title}"
                items.append({
                    # 使用基于标题的确定性 SHA256 前 8 位生成跨进程一致的去重 ID
                    "id": f"okx-{p_time}-{hashlib.sha256(title.encode('utf-8')).hexdigest()[:8]}",
                    "title": title,
                    "summary": summary,
                    "time": time_str,
                    "cTime": str(p_time),
                    "url": url,
                    "platforms": ["OKX官方"],
                    "importance": _classify_importance(title, summary),
                })
    except Exception as e:
        print(f"[news_harvester] warn OKX 官方公告抓取异常: {e}")
    return items[:limit]


def _parse_feed_datetime(raw: str | None, tz_target: datetime.tzinfo) -> tuple[int, str] | None:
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


def fetch_global_macro_rss_news(limit=20) -> list:
    """International English macro RSS feeds (Federal Reserve + CNBC + Investing Macro)."""
    tz_biz = _display_tz()
    items = []
    for name, url in GLOBAL_MACRO_RSS_FEEDS:
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
            )
            with urllib.request.urlopen(req, timeout=4.5) as resp:
                xml_data = resp.read().decode("utf-8", errors="replace")
            root = ET.fromstring(xml_data)
            # Support RSS <item> and Atom <entry> uniformly.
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
                link = ""
                if link_el is not None:
                    link = (link_el.text or link_el.attrib.get("href") or "").strip()
                desc = (
                    (it.findtext("description") or "")
                    or next((c.text or "" for c in it if c.tag.endswith("}summary") or c.tag.endswith("}content")), "")
                ).strip()
                summary = html.unescape(re.sub(r"<[^>]+>", "", desc)).strip()[:240]
                imp = _classify_importance(title, summary)
                if name != "Federal Reserve" and not is_crypto_or_macro_relevant(title, summary) and imp == "low":
                    continue
                pub = (
                    it.findtext("pubDate")
                    or next((c.text for c in it if c.tag.endswith("}updated") or c.tag.endswith("}published")), None)
                )
                parsed_dt = _parse_feed_datetime(pub, tz_biz)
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
                    "coins": _extract_coins(title, summary, TARGET_COINS),
                })
        except Exception as e:
            print(f"[news_harvester] warn {name} macro rss error: {e}")

    items.sort(key=lambda x: int(x.get("cTime", 0) or 0), reverse=True)
    return items[:limit]


def fetch_jin10_macro_news(limit=25) -> list:
    """Global macro + optional regional Chinese 7x24 macro feeds (Wallstreetcn + Sina + Jin10).

    Note: Upstream Wallstreetcn / Sina / Jin10 emit naive +08:00 wall-clock strings, so they are
    parsed explicitly with TZ_BJ (+08:00) before conversion or timestamp ordering.
    """
    tz_biz = _display_tz()
    items = fetch_global_macro_rss_news(limit=limit)
    if not _regional_cn_enabled():
        items.sort(key=lambda x: int(x.get("cTime", 0) or 0), reverse=True)
        return items[:limit]

    # 1. 华尔街见闻 7x24 全球财经实时快讯（带真实秒级时间戳）
    try:
        url = "https://api-one-wscn.awtmt.com/apiv1/content/lives?channel=global-channel&limit=25"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
        with urllib.request.urlopen(req, timeout=5) as resp:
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
                "importance": _classify_importance(title, text),
            })
    except Exception as e:
        print(f"[news_harvester] warn 华尔街见闻抓取异常: {e}")

    # 2. 新浪财经 7x24 实时宏观快讯滚动（带真实发布时间）
    try:
        url = "https://zhibo.sina.com.cn/api/zhibo/feed?page=1&page_size=25&zhibo_id=152"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        feed_list = data.get("result", {}).get("data", {}).get("feed", {}).get("list", [])
        for it in feed_list:
            text = (it.get("rich_text") or it.get("plain_text") or "").strip()
            if not text:
                continue
            title_match = re.split(r"[。！!？?\n]", text)[0].strip()
            title = title_match[:70] if title_match else text[:70]
            if not is_crypto_or_macro_relevant(title, text) and _classify_importance(title, text) == "low":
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
                except Exception:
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
                "importance": _classify_importance(title, text),
            })
    except Exception as e:
        print(f"[news_harvester] warn 新浪7x24宏观快讯抓取异常: {e}")

    # 3. 金十数据热点要闻（基于榜单真实更新时间，绝不伪造当前时间戳）
    try:
        url = "https://cdn.jin10.com/json/index/hits_rank.json"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        news_list = (raw.get("all", {}).get("daily", {}).get("news", [])
                     + raw.get("all", {}).get("weekly", {}).get("news", []))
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
            # 依榜单真实更新时间递减秒级排位，绝不使用当前运行时间戳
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
                "importance": _classify_importance(title, ""),
            })
    except Exception as e:
        print(f"[news_harvester] warn 金十数据抓取异常: {e}")

    # 按真实时间戳严格降序排列
    items.sort(key=lambda x: int(x.get("cTime", 0) or 0), reverse=True)
    return items[:limit]


#: OKX 官方公告（上币/下架/维护/风控调整类通告）是否进入前台「舆情情报」快讯流。
#:
# 16 用户反馈：「舆情页的 OKX 公告没什么鸟用」——这类通告是交易所运营流水账
#: （升级维护、活动、指数成分调整…），对 1H~4H 波段研判零信息量，却固定占掉 15/35 条
#: 版面，还会把金十宏观要闻挤出首屏与 LLM 提示词的前 6 条快讯摘要。
#: 故**默认不进展示流**（`latest_news` / 前端快讯卡片 / 来源筛选）。
#:
#: ⚠️ 公告**仍然**参与下面的黑天鹅正则体检（「交易所暂停全部提现」「破产挤兑」这类
#: 通告是真实系统性风险信号），安全网不动 —— 本开关只影响「展示」，不影响「风控」。
DISPLAY_OKX_ANNOUNCEMENTS = False


def fetch_okx_rubik_sentiment(ccy: str) -> dict:
    """从 OKX Rubik 官方数据端点拉取多空账户比与合约持仓情绪。

    ⚠️ 本函数**不产出** `mentions`：Rubik 端点是「账户多空比」，与「新闻提及篇数」
    是两件事。旧版在这里硬编码 `"mentions": 100`，导致前台每个币种都显示
    「100 篇」的凭空数字。真实提及数由
    `fetch_and_analyze_news_sentiment()` 从本轮实际入流的快讯逐条统计后写入。
    """
    c = ccy.upper()
    url = f"https://www.okx.com/api/v5/rubik/stat/contracts/long-short-account-ratio?ccy={c}"
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=4) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            rows = data.get("data") or []
            if rows and len(rows[0]) >= 2:
                ratio = float(rows[0][1] or 1.0)
                bull_pct = round((ratio / (ratio + 1.0)) * 100, 1)
                bear_pct = round((1.0 / (ratio + 1.0)) * 100, 1)
                if ratio >= 1.25:
                    label = "bullish"
                elif ratio <= 0.82:
                    label = "bearish"
                else:
                    label = "neutral"
                score = round((ratio - 1.0) / max(1.0, ratio), 2)
                return {
                    "ccy": c,
                    "label": label,
                    "bullish_ratio": f"{bull_pct:.1f}%",
                    "bearish_ratio": f"{bear_pct:.1f}%",
                    "bullish_pct": f"{bull_pct:.1f}%",
                    "bearish_pct": f"{bear_pct:.1f}%",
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

def fetch_and_analyze_news_sentiment():
    tz_biz = _display_tz()
    now_biz = datetime.datetime.now(tz_biz)
    now_str = now_biz.isoformat(timespec="seconds")
    is_en = _news_is_en()
    regional_cn = _regional_cn_enabled()

    # 1. News sources：OKX 版本直连 OKX 官方公告流，全部版本抓取国际主流加密快讯 + 宏观要闻。
    #    ⚠️ 公告只进「黑天鹅体检」，不进展示流（见 DISPLAY_OKX_ANNOUNCEMENTS 注释）。
    try:
        from astra_backend.editions import active_venue as _active_venue
        venue_id = _active_venue()
    except Exception:
        venue_id = "okx"
    okx_news = fetch_okx_announcements(limit=20) if venue_id == "okx" else []
    crypto_news = fetch_crypto_rss_news(limit=30)
    jin10_news = fetch_jin10_macro_news(limit=25)
    raw_news = okx_news + crypto_news + jin10_news

    seen_ids = set()
    deduped_news = []
    for item in raw_news:
        nid = str(item.get("id", ""))
        if nid and nid not in seen_ids:
            seen_ids.add(nid)
            deduped_news.append(item)

    try:
        from scripts.news.event_sources import ingest_news_items
        from scripts.news.events import NewsEventStore

        event_store = NewsEventStore()
        if venue_id == "okx" and okx_news:
            ingest_news_items(okx_news, store=event_store, official=True)
        feed_items = crypto_news + jin10_news
        ingest_news_items(feed_items, store=event_store)
        event_store.mark_source(
            "news_feeds",
            "available" if feed_items else "empty",
            received=bool(feed_items),
        )
    except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
        print(f"[NewsEvents] feed ingestion failed: {type(exc).__name__}")

    # 展示流：按 DISPLAY_OKX_ANNOUNCEMENTS 决定是否收录交易所运营通告；纯按时间倒序自然流淌。
    display_news = deduped_news if DISPLAY_OKX_ANNOUNCEMENTS else [
        n for n in deduped_news if "OKX官方" not in n.get("platforms", [])
    ]
    display_news = sorted(display_news, key=lambda x: int(x.get("cTime", 0) or 0), reverse=True)

    # 黑天鹅体检：对**全部**原始快讯执行（含不进展示流的官方公告）——只判风控，不做展示。
    triggered_threat = None
    for item in deduped_news:
        c_time = int(item.get("cTime", 0) or 0) / 1000.0
        if time.time() - c_time >= 900:
            continue
        full_text = f"{item.get('title', '')} {item.get('summary', '')}"
        for pattern, threat_name in BLACK_SWAN_PATTERNS:
            if re.search(pattern, full_text, re.IGNORECASE):
                triggered_threat = (item.get("title", ""), threat_name)
                break
        if triggered_threat:
            break

    parsed_news = []
    for item in display_news:
        c_time_ms = int(item.get("cTime", 0) or 0)
        c_time = c_time_ms / 1000.0
        dt_str = datetime.datetime.fromtimestamp(c_time, tz=tz_biz).isoformat(timespec="seconds") if c_time > 0 else "--"
        dt_iso = datetime.datetime.fromtimestamp(c_time, tz=datetime.timezone.utc).isoformat(timespec="seconds") if c_time > 0 else ""
        title = item.get("title", "")
        summary = item.get("summary", "")

        is_crypto, extracted_coins = is_crypto_news(item)
        coins = item.get("ccyList") or item.get("coins") or extracted_coins or _extract_coins(title, summary, TARGET_COINS)
        importance = item.get("importance") or _classify_importance(title, summary)
        if is_crypto or coins:
            category = "crypto"
        elif is_macro_news(item)[0]:
            category = "macro"
        else:
            category = "general"

        parsed_news.append({
            "id": item.get("id"),
            "time": dt_str,
            "timestamp": dt_iso,
            "cTime": str(c_time_ms) if c_time_ms > 0 else "",
            "title": title,
            "summary": summary,
            "coins": coins,
            "platforms": item.get("platformList") or item.get("platforms", []),
            "source_group": _infer_source_group(item, is_crypto, coins),
            "importance": importance,
            "category": category,
            "url": item.get("sourceUrl") or item.get("url", "")
        })

    if triggered_threat:
        trigger_circuit_breaker(triggered_threat[0], triggered_threat[1])
    else:
        # If no genuine black-swan is active, ensure circuit breaker is cleared if expired
        if os.path.exists(CIRCUIT_BREAKER_FILE):
            try:
                with open(CIRCUIT_BREAKER_FILE, "r", encoding="utf-8") as f:
                    cb_data = json.load(f)
                if cb_data.get("active") and time.time() >= cb_data.get("expires_at_ts", 0):
                    cb_data["active"] = False
                    _atomic_write_json(CIRCUIT_BREAKER_FILE, cb_data)
            except Exception as _ce:
                # 仅在确认无真实黑天鹅威胁时，对已损坏的熔断文件执行原子重写以恢复可用状态
                print(f"[熔断自愈] circuit_breaker.json 不可解析({_ce!r})，本轮无威胁 → 重写为 inactive")
                try:
                    _atomic_write_json(CIRCUIT_BREAKER_FILE, {
                        "active": False,
                        "self_healed_at": int(time.time()),
                        "note": "损坏自愈重写：见 astra 审计批3（news_sentiment_harvester）",
                    })
                except Exception as _we:
                    print(f"[熔断自愈] warn 重写失败: {_we}")

    # 2. Multi-Coin Sentiment：直连 OKX Rubik 官方多空账户比，真实反映全网多空力量
    active_instruments = load_instruments()
    target_coins = [item["name"] for item in active_instruments]
    coin_sentiments = {}

    # Load existing valid sentiments as fallback to prevent 0-mentions overwrite if API rate limits or drops temporarily
    existing_sentiments = {}
    if os.path.exists(NEWS_CACHE_FILE):
        try:
            with open(NEWS_CACHE_FILE, "r", encoding="utf-8") as f:
                old_cache = json.load(f)
                existing_sentiments = old_cache.get("coins_sentiment", {})
        except Exception:
            pass

    for ccy in target_coins:
        rubik_data = fetch_okx_rubik_sentiment(ccy)
        if rubik_data:
            coin_sentiments[ccy] = rubik_data
        elif ccy in existing_sentiments:
            coin_sentiments[ccy] = existing_sentiments[ccy]
        else:
            coin_sentiments[ccy] = {
                "ccy": ccy,
                "label": "neutral",
                "bullish_ratio": "50.0%",
                "bearish_ratio": "50.0%",
                "bullish_pct": "50.0%",
                "bearish_pct": "50.0%",
                "long_short_ratio": "1.00",
                "bull_cnt": 50,
                "bear_cnt": 50,
                "neutral_cnt": 0,
                "sentiment_factor_score": 0.0,
            }
        time.sleep(0.3)

    # 3. Overall Macro Sentiment Synthesis + numeric `overall_score` (0..100) for sentinel
    cb_active, cb_info = is_circuit_breaker_active()
    if cb_active:
        sentiment_code = "circuit_breaker"
        macro_env = "🚨 Circuit Breaker Active" if is_en else "🚨 避险熔断中"
        overall_score = 5.0
    elif cb_info.get("unknown"):
        # 不可判定 ≠ 安全（也不等于"平安"）：如实写"不可判"，绝不落进下面的"偏多震荡"
        sentiment_code = "unknown"
        macro_env = ("Circuit-breaker state unknown (corrupt/unreadable)" if is_en
                     else "熔断状态不可判（熔断文件损坏/读不到）")
        overall_score = 35.0
    else:
        bull_count = sum(1 for c, s in coin_sentiments.items() if s["sentiment_factor_score"] > 0.15)
        bear_count = sum(1 for c, s in coin_sentiments.items() if s["sentiment_factor_score"] < -0.15)
        if bull_count > bear_count:
            sentiment_code = "bullish"
            macro_env = "Bullish Lean" if is_en else "偏多震荡"
        elif bear_count > bull_count:
            sentiment_code = "bearish"
            macro_env = "Bearish Pressure" if is_en else "偏空承压"
        else:
            sentiment_code = "neutral"
            macro_env = "Neutral / Balanced" if is_en else "中性平衡"
        avg_rubik = (sum(float(s.get("sentiment_factor_score", 0.0) or 0.0) for s in coin_sentiments.values()) / max(1, len(coin_sentiments)))
        # 结合近期高危突发新闻压低宏观温度，不再把账户多空比直接等价于舆情
        high_neg_hits = sum(
            1 for n in parsed_news[:20]
            if n.get("importance") == "high"
            and re.search(r"(暴跌|爆仓|hack|exploit|outage|ban|sanction|lawsuit|crisis|crash|plunge)", f"{n.get('title', '')} {n.get('summary', '')}", re.IGNORECASE)
        )
        overall_score = round(max(10.0, min(90.0, 50.0 + avg_rubik * 20.0 - high_neg_hits * 8.0)), 1)

    if is_en:
        source_reason = (
            ("Cointelegraph/CoinDesk Crypto + Global Macro RSS + OKX Rubik L/S Ratio"
             + (" + Jin10/WSCN Regional Macro" if regional_cn else ""))
            if parsed_news else
            "Macro & crypto news feeds unavailable; showing unavailable instead of neutral"
        )
    else:
        source_reason = (
            "Cointelegraph/CoinDesk 加密快讯 + 金十数据宏观要闻 + OKX Rubik 账户多空比"
            if parsed_news else
            "金十数据/宏观快讯拉取失败，显示缺失而非中性"
        )

    payload = {
        "timestamp": now_str,
        "updated_at": now_str,
        # 数据源可用性只认**可展示**的快讯源；只剩官方运营公告不算「有舆情」。
        "source_available": bool(parsed_news),
        "source_reason": source_reason,
        "macro_sentiment": macro_env,
        "sentiment_code": sentiment_code,
        "regional_cn_enabled": regional_cn,
        "overall_score": overall_score,
        "circuit_breaker": (cb_info if (cb_active or cb_info.get("unknown"))
                            else {"active": False}),
        "coins_sentiment": coin_sentiments,
        "latest_news": parsed_news[:50],
        # Freshness of the *content* (newest item time), not of this run.
        "news_fresh_at": ((parsed_news[0].get("timestamp") or parsed_news[0]["time"])
                          if parsed_news else None),
    }

    # Fail-closed: an upstream hiccup must not wipe a good cache into an empty page.
    if not payload["latest_news"] or not payload["coins_sentiment"]:
        try:
            if os.path.exists(NEWS_CACHE_FILE):
                with open(NEWS_CACHE_FILE, "r", encoding="utf-8") as f:
                    previous = json.load(f)
                if previous.get("latest_news") or previous.get("coins_sentiment"):
                    if not payload["latest_news"] and previous.get("latest_news"):
                        payload["latest_news"] = previous["latest_news"]
                        payload["news_fresh_at"] = previous.get("news_fresh_at") or (
                            previous["latest_news"][0].get("timestamp") or previous["latest_news"][0].get("time")
                            if previous["latest_news"] else None
                        )
                    if not payload["coins_sentiment"] and previous.get("coins_sentiment"):
                        payload["coins_sentiment"] = {k: v for k, v in previous["coins_sentiment"].items() if k in target_coins}
                        bull_count = sum(1 for s in payload["coins_sentiment"].values() if float(s.get("sentiment_factor_score", 0)) > 0.25)
                        bear_count = sum(1 for s in payload["coins_sentiment"].values() if float(s.get("sentiment_factor_score", 0)) < -0.1)
                        if not cb_active and not cb_info.get("unknown"):
                            if bull_count > bear_count:
                                payload["sentiment_code"] = "bullish"
                                payload["macro_sentiment"] = "Bullish Lean" if is_en else "偏多震荡"
                            elif bear_count > bull_count:
                                payload["sentiment_code"] = "bearish"
                                payload["macro_sentiment"] = "Bearish Pressure" if is_en else "偏空承压"
                            else:
                                payload["sentiment_code"] = "neutral"
                                payload["macro_sentiment"] = "Neutral / Balanced" if is_en else "中性平衡"
                    payload["stale_sections"] = True
        except Exception:
            pass

    # 4. 币种真实「相关快讯」计数
    #
    #    这些数字必须**从本轮实际入流的快讯逐条统计**得出：某币在标题/摘要里被识别到
    #    （title/summary 命中或 `coins` 已带），计数 +1；一条都没有就是 0。
    #    旧版把 `mentions` 硬编码成 100，前台九个币种全部显示「100 篇」，是凭空数字。
    #    铁律：宁可显示 0（并如实说明），也不编造一个看起来饱满的样本量。
    #    放在所有 fail-closed 回落**之后**执行，确保缓存回落的旧 `mentions` 也被覆盖。
    mention_counts = {str(c).upper(): 0 for c in target_coins}
    for _item in payload.get("latest_news") or []:
        for _c in (_item.get("coins") or []):
            _key = str(_c).upper()
            if _key in mention_counts:
                mention_counts[_key] += 1
    for _ccy, _sent in (payload.get("coins_sentiment") or {}).items():
        if isinstance(_sent, dict):
            _sent["mentions"] = int(mention_counts.get(str(_ccy).upper(), 0))

    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp_file = NEWS_CACHE_FILE + f".tmp.{os.getpid()}"
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_file, NEWS_CACHE_FILE)
    except Exception as exc:
        print(f"Failed to write news cache: {exc}")

    return payload

if __name__ == "__main__":
    res = fetch_and_analyze_news_sentiment()
    flag = " ⚠️STALE(upstream empty, serving last cache)" if res.get("stale_sections") else ""
    print(f"✅ OKX News & Sentiment Engine complete. Macro: {res['macro_sentiment']}, News Count: {len(res['latest_news'])}{flag} 最新快讯: {res.get('news_fresh_at') or '--'}")
    # 数据源缺失（CLI 已移除、无公开 V5 等价）：按既有失败路径语义非零退出，
    # 调度/上层据 exit code 与 source_available 显式感知缺失（缓存回退仍生效）。
    if not res.get("source_available"):
        raise SystemExit(3)
