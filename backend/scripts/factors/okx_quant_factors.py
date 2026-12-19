"""OKX 核心量化因子引擎（7 梯队：T0 ~ T4）。

提供衍生品持仓与费率（T0）、主动订单流 CVD/Taker（T0.5）、盘口 OBI 与深度比（T1）、
期权微观结构（T1.5）、交割基差与借贷利率（T2）、VWAP/VPVR 筹码分布（T3）及
MACD/RSI 动量特征（T4）的采集与纯函数计算。

约定：
- 取数失败一律返回 `--` / `None` / `available=False`，不以中性值冒充真实信号；
- 传入 K 线为 newest-first 顺序，计算函数内部转为时间正序；
- 本模块仅被 `scripts/factor_library.py` 调用，不反向导入调用方以维持单向依赖。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Sequence, Tuple

from astra_backend.config import env_snapshot, env_str
from astra_backend.math_utils import safe_float as _sf
from scripts.factors.okx_indicators import (  # noqa: F401
    CVD_DIVERGENCE_LOOKBACK,
    DIVERGENCE_LOOKBACK,
    EXTREME_BAND_SIGMA,
    FUNDING_CROWDED_PCT,
    FUNDING_EXTREME_PCT,
    MACD_FAST,
    MACD_SIGNAL,
    MACD_SLOW,
    OBI_STRONG_ASK_PCT,
    OBI_STRONG_BID_PCT,
    OI_FLAT_THRESHOLD_PCT,
    VALUE_AREA_SIGMA,
    VPVR_BUCKETS,
    VWAP_WINDOW_15M,
    annualized_basis_pct,
    classify_4h_macro_regime,
    classify_derivatives_quadrant,
    classify_elite_divergence,
    classify_funding_crowding,
    classify_macd_momentum_state,
    classify_rsi_zone,
    compute_cvd_factors,
    compute_depth_factors,
    compute_macd_factors,
    compute_rsi_factors,
    compute_vwap_volume_profile,
    derive_series,
    detect_divergence,
    macd_series,
    mark_momentum_missing,
    mark_volume_profile_missing,
    summarize_liquidations,
)
from scripts.factors.quant_math import (
    _calc_ema_last,  # noqa: F401
    _summarize_closed_bars,  # noqa: F401
    assign_cross_sectional_rs_rank,
    compute_btc_beta_and_residual,
    compute_max_pain,  # noqa: F401
    compute_options_factors,
    compute_rv_compression,
    compute_spot_perp_basis_bps,
    compute_structural_anchors,  # noqa: F401
    summarize_liquidation_clusters,
)
import logging
_logger = logging.getLogger(__name__)

__all__ = [
    "MACD_FAST", "MACD_SLOW", "MACD_SIGNAL",
    "VWAP_WINDOW_15M", "VPVR_BUCKETS", "VALUE_AREA_SIGMA", "EXTREME_BAND_SIGMA",
    "FUNDING_CROWDED_PCT", "FUNDING_EXTREME_PCT", "OI_FLAT_THRESHOLD_PCT",
    "OBI_STRONG_BID_PCT", "OBI_STRONG_ASK_PCT",
    "derive_series", "macd_series", "compute_macd_factors", "classify_rsi_zone",
    "detect_divergence", "compute_rsi_factors", "compute_vwap_volume_profile",
    "compute_cvd_factors", "classify_derivatives_quadrant", "compute_depth_factors",
    "annualized_basis_pct", "compute_options_factors", "classify_funding_crowding",
    "fetch_derivatives_snapshot", "fetch_option_snapshot", "fetch_loan_rate_snapshot",
    "fetch_quarterly_basis_inputs", "apply_derivatives_tier", "apply_orderflow_tier",
    "apply_microstructure_tier", "apply_volume_profile_tier", "apply_momentum_tier",
    "compute_btc_beta_and_residual", "compute_rv_compression",
    "compute_spot_perp_basis_bps", "assign_cross_sectional_rs_rank",
    "classify_4h_macro_regime",
]

_OKX_HOSTS = ("https://www.okx.com", "https://aws.okx.com")
_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

#: 中性缺失占位（与 defaults.py 的 `--` 语义一致：缺失就该大声缺）
_NA = "--"


# ---------------------------------------------------------------------------
# 池级接口的 TTL 缓存
# ---------------------------------------------------------------------------
#
# 为什么需要：`factor_library.py` 用线程池并发跑 8 个标的，而
# `loan-quota`（全局）、`opt-summary`（按 instFamily）、
# `instruments?instType=FUTURES`（按 ccy）都是**池级**数据 ——
# 每个标的各打一次会白烧 8 倍配额（OKX 公共行情按 IP 限频 40req/2s）。
# TTL 缓存让"同一轮"只打一次，且**不影响**"失败必须留痕"的语义。

_CACHE: Dict[str, Tuple[float, Any]] = {}
_CACHE_LOCK = threading.Lock()
_DISK_CACHE_DISABLED = False
_DISK_CACHE_SIG: Tuple[int, int] = (0, 0)
_DISK_CACHE_MAX_TTL = 3600.0


def _disk_cache_enabled() -> bool:
    """跨进程磁盘 TTL 缓存开关。

    生产子进程（`factor_library.py` / `ai_brain_trader.py` 每 60s 新起进程）默认开启，
    让跨分钟、跨进程共享慢变量 TTL，避免每次重启进程空缓存重打全套 Rubik 接口；
    单元测试环境默认关闭（`_reset_cache_for_tests` / `ASTRA_DATA_DIR` / `pytest` /
    `unittest`），除非显式设置 `ASTRA_OKX_DISK_CACHE=1`。
    """
    snap = env_snapshot()
    env_val = snap.get("ASTRA_OKX_DISK_CACHE")
    if env_val is not None:
        return env_val.strip().lower() not in ("0", "false", "no", "off", "")
    if _DISK_CACHE_DISABLED:
        return False
    if snap.get("ASTRA_DATA_DIR"):
        return False
    if "pytest" in sys.modules or "unittest" in sys.modules:
        return False
    return True


def _disk_cache_path() -> str:
    return (
        env_str("ASTRA_OKX_DISK_CACHE_FILE")
        or os.path.join(tempfile.gettempdir(), "astra_okx_public_ttl_cache.json")
    )


def _load_disk_cache_locked() -> None:
    """必须在 `_CACHE_LOCK` 内调用：仅当磁盘文件更新时合并未过期条目。"""
    global _DISK_CACHE_SIG
    if not _disk_cache_enabled():
        return
    path = _disk_cache_path()
    try:
        st = os.stat(path)
    except OSError:
        return
    sig = (int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))), int(st.st_size))
    if sig == _DISK_CACHE_SIG:
        return
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return
    if not isinstance(raw, dict):
        return
    now = time.time()
    for key, entry in raw.items():
        if not isinstance(entry, (list, tuple)) or len(entry) != 2:
            continue
        try:
            ts = float(entry[0])
        except (TypeError, ValueError) as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            continue
        if now - ts > _DISK_CACHE_MAX_TTL or ts > now + 60.0:
            continue
        k_str = str(key)
        cur = _CACHE.get(k_str)
        if cur is None or ts > float(cur[0]):
            _CACHE[k_str] = (ts, entry[1])
    _DISK_CACHE_SIG = sig


def _save_disk_cache_locked() -> None:
    """必须在 `_CACHE_LOCK` 内调用：原子写回持久 TTL 缓存，不触碰 `backend/data/`。"""
    global _DISK_CACHE_SIG
    if not _disk_cache_enabled():
        return
    path = _disk_cache_path()
    now = time.time()
    payload: Dict[str, List[Any]] = {}
    for k, (ts, val) in list(_CACHE.items()):
        if now - ts <= _DISK_CACHE_MAX_TTL:
            payload[k] = [ts, val]
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, path)
        st = os.stat(path)
        _DISK_CACHE_SIG = (int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))), int(st.st_size))
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)


def _cache_get(key: str, ttl: float) -> Any:
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and now - float(hit[0]) <= ttl:
            return hit[1]
        if _disk_cache_enabled():
            _load_disk_cache_locked()
            hit = _CACHE.get(key)
            if hit and now - float(hit[0]) <= ttl:
                return hit[1]
    return None


_CACHE_BATCH_DEPTH = 0
_DISK_CACHE_DIRTY = False


def begin_cache_batch() -> None:
    """进入批量写缓存模式：延后到 `flush_disk_cache()` 时一次性原子写盘。"""
    global _CACHE_BATCH_DEPTH
    with _CACHE_LOCK:
        _CACHE_BATCH_DEPTH += 1


def flush_disk_cache() -> None:
    """退出批量缓存模式并在有脏数据时单次写盘。"""
    global _CACHE_BATCH_DEPTH, _DISK_CACHE_DIRTY
    with _CACHE_LOCK:
        _CACHE_BATCH_DEPTH = max(0, _CACHE_BATCH_DEPTH - 1)
        if _CACHE_BATCH_DEPTH == 0 and _DISK_CACHE_DIRTY and _disk_cache_enabled():
            _save_disk_cache_locked()
            _DISK_CACHE_DIRTY = False


def _cache_put(key: str, value: Any) -> None:
    global _DISK_CACHE_DIRTY
    with _CACHE_LOCK:
        _CACHE[key] = (time.time(), value)
        if _disk_cache_enabled():
            if _CACHE_BATCH_DEPTH > 0:
                _DISK_CACHE_DIRTY = True
            else:
                _save_disk_cache_locked()
                _DISK_CACHE_DIRTY = False


def _reset_cache_for_tests() -> None:
    """测试专用（生产不调用）：清空 TTL 缓存 **并关闭 Rubik 限频等待与磁盘缓存**。

    为什么连限频一起关：打桩的测试里每个 Rubik 路由都会"成功返回"，
    于是记账生效、后续调用真的各睡 0.42s —— 实测把
    `tests/ops/test_factor_library.py` 从 3s 拖到 33s（CPU 只用了 3s）。
    生产间隔由 `_RUBIK_MIN_INTERVAL` 常量决定，测试要验节流行为时
    自己 `mock.patch.object(qf, "_RUBIK_MIN_INTERVAL", 真实值)` 即可。
    """
    global _RUBIK_MIN_INTERVAL, _DISK_CACHE_DISABLED, _DISK_CACHE_SIG
    with _CACHE_LOCK:
        _CACHE.clear()
        _DISK_CACHE_DISABLED = True
        _DISK_CACHE_SIG = (0, 0)
    with _RUBIK_LOCK:
        _RUBIK_LAST_AT[0] = 0.0
        _RUBIK_NEXT_SLOT[0] = 0.0
        _RUBIK_MIN_INTERVAL = 0.0


#: OKX Rubik 系列限频为 **5 次 / 2 秒**（按 IP），而本引擎每标的要打 5 个 Rubik
#: 接口（全网多空比 + 精英账户比 + 精英持仓比 + Taker 5m + Taker 1H），
#: 6 标的池 = 30 次/轮 —— 实测突发会把其中一两次打成 429 并**静默退化成 0**
#: （实盘快照里 `cvd_1h_usd` 长期为 0、`taker_buy_sell_ratio` 恒为 1.0 就是这个原因）。
#: 按请求**发起时刻**以 0.42s 节流（≈ 4.76 次/2s），且网络 RTT 在锁外并发执行，
#: 避免 `0.42s + 0.35s HTTP RTT` 串行叠加导致 11 标的超 55s 超时。
_RUBIK_MIN_INTERVAL = 0.42
_RUBIK_LOCK = threading.Lock()
_RUBIK_CALL_LOCK = threading.Lock()
_RUBIK_LAST_AT = [0.0]
_RUBIK_NEXT_SLOT = [0.0]


class _NoopLock:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


_NOOP_LOCK = _NoopLock()


def _throttle_rubik(path: str) -> None:
    """Rubik 路径的进程内节流（非 Rubik 路径零开销）。

    ⚠️ 只按请求发起槽位排队等待，不在锁内阻塞 HTTP 网络 IO：
    1. 正确的限频口径是"**发往交易所的请求速率**"（≤ 5 req / 2s），HTTP 响应耗时
       不应占用下一个请求槽位的等待时间；
    2. 真实到站记账仍在 `_mark_rubik_called()`，本地失败（DNS/被拒）不记进
       `_RUBIK_LAST_AT`。
    """
    if "/rubik/" not in path:
        return
    interval = _RUBIK_MIN_INTERVAL
    if interval <= 0:
        return
    with _RUBIK_LOCK:
        now = time.time()
        if _RUBIK_NEXT_SLOT[0] == 0.0 and _RUBIK_LAST_AT[0] > 0.0:
            earliest = max(now, _RUBIK_LAST_AT[0] + interval)
        else:
            earliest = max(now, _RUBIK_NEXT_SLOT[0])
        wait = earliest - now
        _RUBIK_NEXT_SLOT[0] = earliest + interval
    if wait > 0:
        time.sleep(wait)


def _mark_rubik_called(path: str) -> None:
    """记录一次"确实到达服务器"的 Rubik 调用（本地失败不记，见上）。"""
    if "/rubik/" not in path:
        return
    with _RUBIK_LOCK:
        _RUBIK_LAST_AT[0] = time.time()


def _public_get(path: str, params: Optional[Dict[str, Any]] = None,
                timeout: float = 4.0, *, cache_key: Optional[str] = None,
                ttl: float = 0.0) -> Optional[List[Any]]:
    """www → aws 双域直连取 OKX 公开数据；全失败返回 `None`（调用方显式降级）。

    `cache_key` + `ttl`（可选）给**慢变量**用：带 TTL 的接口在一轮里不会重复外呼，
    直接减少 Rubik 限频压力（见 `_RUBIK_MIN_INTERVAL` 的注释）。
    只缓存**成功**结果 —— 失败不缓存，下一轮会重试（不许把一次抖动固化 5 分钟）。
    """
    if cache_key:
        hit = _cache_get(cache_key, ttl)
        if hit is not None:
            return hit
    query = ""
    if params:
        query = "?" + "&".join(f"{k}={v}" for k, v in params.items())
    for host in _OKX_HOSTS:
        url = f"{host}{path}{query}"
        # 429（按 IP 限频）**指数退避重试**：直接吞掉会静默退化成"因子为 0/中性"
        # （实盘已观测到 1H taker 长期取空）。三次尝试后仍失败才走下一个主机。
        # `_call_lock` 仅序列化发车槽位分配，HTTP RTT 在锁外执行以避免叠加超时。
        _is_rubik = "/rubik/" in path
        for attempt, backoff in enumerate((0.0, 0.6, 1.5, 3.0)):
            if backoff:
                time.sleep(backoff)
            # `_throttle_rubik` 内部只在 `_RUBIK_LOCK` 下原子分配发车时间戳并释放锁，再在锁外 sleep，
            # 不再用外层互斥锁阻塞并发线程互相等待 sleep。
            _throttle_rubik(path)
            try:
                req = urllib.request.Request(url, headers=_HEADERS)
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                _mark_rubik_called(path)      # 服务器确实收到了这次请求
                if str(payload.get("code")) == "0":
                    data = payload.get("data")
                    if isinstance(data, list) and data and cache_key:
                        _cache_put(cache_key, data)
                    return data if isinstance(data, list) else None
                break
            except urllib.error.HTTPError as exc:
                _mark_rubik_called(path)      # 有状态码 ⇒ 也到了服务器（如 429）
                if exc.code == 429 and attempt < 3:
                    if _is_rubik:
                        with _RUBIK_LOCK:
                            _RUBIK_NEXT_SLOT[0] = max(_RUBIK_NEXT_SLOT[0], time.time() + 0.6)
                    continue
                break
            except Exception:
                break                       # 本地失败 ⇒ 不记账、不占用限频额度
    return None


# Pure indicator & microstructure math moved to `scripts/factors/okx_indicators.py` and re-exported above.

# ---------------------------------------------------------------------------
# 取数层（带 TTL 缓存与显式降级）
# ---------------------------------------------------------------------------

def fetch_derivatives_snapshot(ccy: str, inst_id: str, ul_y: str, *,
                               timeout: float = 4.0) -> Dict[str, Any]:
    """T0 衍生品取数：费率、OI 总量与官方 1H OI 序列、散户/精英多空比、清算脉冲。

    每一项失败都只把对应键留 `None`（调用方据此保持占位符），不影响其他项。
    """
    snap: Dict[str, Any] = {
        "funding_rate_pct": None, "next_funding_rate_pct": None,
        "oi_usd": None, "oi_series_usd": None, "long_short_ratio": None,
        "elite_account_ratio": None, "elite_position_ratio": None,
        "liquidation_details": None,
    }
    base = str(ccy or "").upper().strip()
    if not base:
        return snap

    rows = _public_get("/api/v5/public/funding-rate", {"instId": inst_id}, timeout)
    if rows and isinstance(rows[0], dict):
        snap["funding_rate_pct"] = round(_sf(rows[0].get("fundingRate")) * 100, 4)
        nxt = _sf(rows[0].get("nextFundingRate"), default=-1.0)
        snap["next_funding_rate_pct"] = round(nxt * 100, 4) if nxt > -1.0 else None

    rows = _public_get("/api/v5/public/open-interest",
                       {"instType": "SWAP", "instId": inst_id}, timeout)
    if rows and isinstance(rows[0], dict):
        snap["oi_usd"] = _sf(rows[0].get("oiUsd"))

    # ΔOI：用官方 `open-interest-history` 的 oiUsd 列（索引 3），不是自己攒快照
    rows = _public_get("/api/v5/rubik/stat/contracts/open-interest-history",
                       {"instId": inst_id, "period": "1H"}, timeout,
                       cache_key=f"oi-hist-1h:{inst_id}", ttl=300.0)
    if rows:
        snap["oi_series_usd"] = [_sf(r[3]) for r in rows[:6]
                                 if isinstance(r, (list, tuple)) and len(r) > 3]

    # 持筹类多空比是**慢变量**（5m 粒度、决策周期 15min），故各自带 300s TTL。
    # 这不只是省流量：Rubik 限频 5 次/2 秒，本引擎每标的要打 5 个 Rubik 接口，
    # 6 标的池一轮 30 次 —— 加 TTL 后降到 12 次/轮，节流等待从 ~13s 降到 ~5s，
    # 单轮 wall time 从 ~20s 回到 ~12s（实测 max 56s，逼近 60s 调度周期）。
    rows = _public_get("/api/v5/rubik/stat/contracts/long-short-account-ratio",
                       {"ccy": base, "period": "5m"}, timeout,
                       cache_key=f"lsratio:{base}", ttl=300.0)
    if rows and isinstance(rows[0], (list, tuple)) and len(rows[0]) > 1:
        snap["long_short_ratio"] = _sf(rows[0][1])

    # 精英账户多空比 / 精英持仓多空头寸比（OKX 官方 top-trader 两个端点）
    rows = _public_get(
        "/api/v5/rubik/stat/contracts/long-short-account-ratio-contract-top-trader",
        {"instId": inst_id, "period": "5m"}, timeout,
        cache_key=f"elite-acct:{inst_id}", ttl=300.0)
    if rows and isinstance(rows[0], (list, tuple)) and len(rows[0]) > 1:
        snap["elite_account_ratio"] = _sf(rows[0][1])

    rows = _public_get(
        "/api/v5/rubik/stat/contracts/long-short-position-ratio-contract-top-trader",
        {"instId": inst_id, "period": "5m"}, timeout,
        cache_key=f"elite-pos:{inst_id}", ttl=300.0)
    if rows and isinstance(rows[0], (list, tuple)) and len(rows[0]) > 1:
        snap["elite_position_ratio"] = _sf(rows[0][1])

    rows = _public_get("/api/v5/public/liquidation-orders",
                       {"instType": "SWAP", "uly": ul_y, "state": "filled", "limit": 100},
                       timeout)
    if rows and isinstance(rows[0], dict):
        details = rows[0].get("details")
        if isinstance(details, list):
            snap["liquidation_details"] = details
    return snap


def fetch_taker_volume(ccy: str, period: str, *, timeout: float = 4.0
                       ) -> Optional[List[Any]]:
    """T0.5 主动成交量序列（Rubik taker-volume，newest-first）。

    ⚠️ 必须带 TTL：本函数每轮对**每个标的**都要 5m + 1H 两次外呼；
    1H 周期作为慢变量采用 180s TTL，5m 采用 45s TTL，既保证每分钟增量刷新
    又与 smart_money 共享缓存结果，彻底消除同分钟重复请求与 429。
    """
    base = str(ccy or "").upper().strip()
    if not base:
        return None
    cache_key = f"taker:{base}:{period}"
    ttl = 180.0 if str(period).upper() == "1H" else 45.0
    cached = _cache_get(cache_key, ttl)
    if cached is not None:
        return cached
    rows = _public_get("/api/v5/rubik/stat/taker-volume",
                       {"ccy": base, "instType": "CONTRACTS", "period": period}, timeout)
    if rows:
        _cache_put(cache_key, rows)
    return rows


def fetch_quarterly_basis_inputs(ccy: str, *, timeout: float = 4.0) -> Dict[str, Any]:
    """T2 季度基差输入：最近到期线性季度合约价 + 指数价 + 到期时间（TTL 1h）。"""
    base = str(ccy or "").upper().strip()
    if not base:
        return {}
    cache_key = f"basis:{base}"
    cached = _cache_get(cache_key, 3600.0)
    if cached is not None:
        return cached

    result: Dict[str, Any] = {}
    rows = _public_get("/api/v5/public/instruments",
                       {"instType": "FUTURES", "uly": f"{base}-USD"}, timeout)
    if rows:
        linear = [r for r in rows
                  if isinstance(r, dict) and str(r.get("ctType")) == "linear"
                  and str(r.get("settleCcy")) == "USD"]
        linear.sort(key=lambda r: _sf(r.get("expTime")))
        if linear:
            contract = linear[0]
            tick = _public_get("/api/v5/market/ticker",
                               {"instId": contract.get("instId")}, timeout)
            idx = _public_get("/api/v5/market/index-tickers",
                              {"instId": f"{base}-USD"}, timeout)
            if tick and isinstance(tick[0], dict) and idx and isinstance(idx[0], dict):
                result = {
                    "inst_id": contract.get("instId"),
                    "futures_px": _sf(tick[0].get("last")),
                    "index_px": _sf(idx[0].get("idxPx")),
                    "exp_time_ms": _sf(contract.get("expTime")),
                }
    if result:
        _cache_put(cache_key, result)
    return result


def fetch_option_snapshot(inst_family: str, ccy: str = "", *,
                          timeout: float = 5.0) -> Dict[str, Any]:
    """T1.5 期权取数：期权链汇总（IV/Delta/fwdPx）+ 官方 Put/Call OI 比（TTL 300s）。"""
    family = str(inst_family or "").upper().strip()
    if not family:
        return {}
    cache_key = f"opt:{family}"
    cached = _cache_get(cache_key, 300.0)
    if cached is not None:
        return cached

    out: Dict[str, Any] = {}
    summary = _public_get("/api/v5/public/opt-summary", {"instFamily": family}, timeout)
    if summary:
        out["opt_summary"] = summary
        out["forward_px"] = _sf(summary[0].get("fwdPx")) if isinstance(summary[0], dict) else 0.0
    base = str(ccy or family.split("-")[0]).upper().strip()
    pcr = _public_get("/api/v5/rubik/stat/option/open-interest-volume-ratio",
                      {"ccy": base, "period": "8H"}, timeout)
    if pcr and isinstance(pcr[0], (list, tuple)) and len(pcr[0]) > 1:
        out["put_call_oi_ratio"] = _sf(pcr[0][1])
    # 每档期权的**持仓量**（自算 Max Pain 的原料）。非 Rubik 端点，无限频压力。
    oi_rows = _public_get("/api/v5/public/open-interest",
                          {"instType": "OPTION", "instFamily": family}, timeout)
    if oi_rows:
        out["opt_oi_rows"] = oi_rows
    if out:
        _cache_put(cache_key, out)
    return out


def fetch_loan_rate_snapshot(*, timeout: float = 4.0) -> Dict[str, Any]:
    """T2 杠杆借贷利率（全局池级，TTL 30min）。"""
    cached = _cache_get("loan", 1800.0)
    if cached is not None:
        return cached
    out: Dict[str, Any] = {}
    rows = _public_get("/api/v5/public/interest-rate-loan-quota", None, timeout)
    if rows and isinstance(rows[0], dict):
        basic = rows[0].get("basic")
        if isinstance(basic, list):
            for row in basic:
                if isinstance(row, dict) and str(row.get("ccy")) in ("USDT", "USD"):
                    out["loan_rate_usdt"] = _sf(row.get("rate"))
                    break
    if out:
        _cache_put("loan", out)
    return out


# ---------------------------------------------------------------------------
# 装配入口：把各梯队写进 factors 字典（门面逐段调用）
# ---------------------------------------------------------------------------

def apply_momentum_tier(factors: Dict[str, Any], *, closes_1h: Sequence[float],
                        closes_15m: Sequence[float], trend: str,
                        price: float = 0.0) -> None:
    """T4：MACD 与 RSI 因子写入 `trend_momentum`（含归一化 MACD 口径）。"""
    factors["trend_momentum"].update(compute_macd_factors(closes_1h, price))
    factors["trend_momentum"].update(compute_rsi_factors(closes_1h, closes_15m, trend))


def apply_volume_profile_tier(factors: Dict[str, Any], *,
                              raw_candles_15m: Sequence[Sequence[Any]],
                              price: float) -> None:
    """T3：24H VWAP 统计分布与 VPVR POC 写入 `volume_profile`。"""
    vp = compute_vwap_volume_profile(raw_candles_15m, price)
    factors["volume_profile"].update(vp)
    if _sf(vp.get("vwap_24h")) > 0:
        factors["trend_momentum"]["vwap_bias_pct"] = round(
            (price - vp["vwap_24h"]) / vp["vwap_24h"] * 100.0, 2)


def apply_orderflow_tier(factors: Dict[str, Any], *, taker_5m: Optional[List[Any]],
                         taker_1h: Optional[List[Any]],
                         closes_1h: Sequence[float]) -> None:
    """T0.5：CVD / Taker 比 / 量价背离写入 `volume_money_flow`。"""
    factors["volume_money_flow"].update(
        compute_cvd_factors(taker_5m, taker_1h, closes_1h))


def apply_microstructure_tier(factors: Dict[str, Any], *,
                              depth: Optional[Dict[str, Any]], price: float) -> None:
    """T1：OBI / 深度比 / 点差写入 `microstructure`。"""
    factors["microstructure"].update(compute_depth_factors(depth, price))


def apply_derivatives_tier(factors: Dict[str, Any], *, snapshot: Dict[str, Any],
                          ct_val: float, price_chg_1h_pct: float,
                          price: float = 0.0,
                          options_block: Optional[Dict[str, Any]] = None,
                          basis_block: Optional[Dict[str, Any]] = None,
                          loan_block: Optional[Dict[str, Any]] = None) -> None:
    """将 T0 衍生品、T1.5 期权与 T2 期限结构因子写入 `smart_money_derivatives` 等分支，未取到字段保持显式缺失。"""
    sm = factors["smart_money_derivatives"]
    for _k in ("funding_rate_pct", "next_funding_rate_pct", "oi_chg_1h_pct",
               "elite_account_ratio", "elite_position_ratio",
               "liquidation_long_usd", "liquidation_short_usd", "liquidation_net_usd",
               "basis_annualized_pct", "loan_rate_usdt"):
        sm[_k] = None
    # 字符串型字段沿用既有缺失标记 "--"（与类型一致，消费端不会拿到意外的 None 形态）
    sm["oi_usd"] = "--"
    sm["long_short_ratio"] = "--"
    for _k in ("funding_crowding", "oi_price_quadrant", "elite_divergence",
               "liquidation_bias"):
        sm[_k] = "INSUFFICIENT_DATA"

    fr = snapshot.get("funding_rate_pct")
    if fr is not None:
        sm["funding_rate_pct"] = fr
        sm["funding_crowding"] = classify_funding_crowding(fr)
    nfr = snapshot.get("next_funding_rate_pct")
    if nfr is not None:
        sm["next_funding_rate_pct"] = nfr

    oi_usd = snapshot.get("oi_usd")
    if oi_usd:
        sm["oi_usd"] = (f"{round(oi_usd / 1e8, 2)}亿 U" if oi_usd >= 1e8
                        else f"{round(oi_usd / 1e4, 1)}万 U")
    series = snapshot.get("oi_series_usd") or []
    oi_chg = 0.0
    if len(series) >= 2 and series[1] > 0:
        oi_chg = round((series[0] - series[1]) / series[1] * 100.0, 4)
        sm["oi_chg_1h_pct"] = oi_chg
        sm["oi_price_quadrant"] = classify_derivatives_quadrant(price_chg_1h_pct, oi_chg)

    lsr = snapshot.get("long_short_ratio")
    if lsr:
        sm["long_short_ratio"] = str(round(lsr, 4))
    elite_acct = snapshot.get("elite_account_ratio")
    elite_pos = snapshot.get("elite_position_ratio")
    if elite_acct:
        sm["elite_account_ratio"] = round(elite_acct, 4)
    if elite_pos:
        sm["elite_position_ratio"] = round(elite_pos, 4)
    sm["elite_divergence"] = classify_elite_divergence(lsr, elite_acct)

    long_liq, short_liq, bias = summarize_liquidations(
        snapshot.get("liquidation_details"), ct_val, oi_usd=oi_usd, now_ms=time.time() * 1000.0)
    if long_liq or short_liq:
        sm["liquidation_long_usd"] = long_liq
        sm["liquidation_short_usd"] = short_liq
        sm["liquidation_net_usd"] = round(short_liq - long_liq, 2)
        sm["liquidation_bias"] = bias
    # 自建"强平价位堆积图"（真实强平成交分桶；窗口实测量级 ~7h，输出里带分钟数）
    ref_px = _sf(price) or _sf(factors.get("microstructure", {}).get("bid_px"))
    sm.update(summarize_liquidation_clusters(
        snapshot.get("liquidation_details"), ct_val, ref_px))

    if basis_block:
        basis = annualized_basis_pct(basis_block.get("futures_px", 0.0),
                                     basis_block.get("index_px", 0.0),
                                     basis_block.get("exp_time_ms", 0),
                                     time.time() * 1000.0)
        if basis:
            sm["basis_annualized_pct"] = basis
    if loan_block and loan_block.get("loan_rate_usdt"):
        sm["loan_rate_usdt"] = round(_sf(loan_block["loan_rate_usdt"]) * 100, 4)

    if options_block is not None:
        factors["options_structure"].update(
            compute_options_factors(options_block.get("opt_summary"),
                                    options_block.get("forward_px", 0.0),
                                    options_block.get("put_call_oi_ratio"),
                                    options_block.get("opt_oi_rows")))


# 纯交叉/结构锚点计算由 scripts.factors.quant_math 提供并在模块顶部再导出。
