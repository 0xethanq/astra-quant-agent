"""按 (venue, environment) 校验公共合约目录存在性与上市状态（目录不可用时 fail-open，确认已下架则 fail-closed）。"""
from __future__ import annotations

import json
import time
import warnings
from dataclasses import dataclass
from typing import Dict, Optional, Tuple
from urllib.request import ProxyHandler, Request, build_opener, urlopen

from astra_backend.editions import exchange_http_proxy, get_edition
from . import env_profiles
from .base import ExchangeCapabilityError
from .identity import is_sandbox_environment

TTL_SECONDS = 600.0
_TIMEOUT_SECONDS = 8.0

_UA = "ASTRA-Quant-Desk/7.8-listing-gate"

#: 进程内合约目录缓存：key=(venue, environment) → (fetched_at_monotonic, {contract: state})
_CACHE: Dict[Tuple[str, str], Tuple[float, Dict[str, Dict[str, str]]]] = {}


@dataclass(frozen=True)
class ListingCheck:
    ok: bool
    reason: Optional[str]
    checked_at: str            # UTC ISO8601
    source: str                # 'cache' | 'fresh'


@dataclass(frozen=True)
class ListingSnapshot:
    """场所级目录快照（前端「合约目录对账」徽章数据面）。"""
    ok: bool                   # False 仅表目录不可用（fail-open 语义：不阻塞）
    reason: Optional[str]
    checked_at: str            # UTC ISO8601（目录不可用时 = 本次判定时刻）
    source: str                # 'cache' | 'fresh' | 'unavailable'
    listed_count: Optional[int]  # 未知 = None（铁律：绝不填 0 冒充）


def _norm(contract_native: str) -> str:
    return str(contract_native or "").strip().upper()


def _fetch_directory(venue: str, environment: str) -> Dict[str, Dict[str, str]]:
    """拉取该 (venue, environment) 的公共合约目录。

    返回 {合约名(大写): {"state": ...}}。
    网络失败/超时/解析失败抛异常（调用方 fail-open）。
    """
    active_venue = get_edition().venue
    if venue != active_venue:
        raise ExchangeCapabilityError(f"listing gate 未支持的 venue={venue!r}")
    prof = env_profiles.get_profile(venue, environment)
    base_url = env_profiles.resolve_base_url(venue, environment)

    headers = {"User-Agent": _UA, "Accept": "application/json"}
    if venue == "gate":
        path = "/api/v4/futures/usdt/contracts"
    elif venue == "binance":
        path = "/fapi/v1/exchangeInfo"
    elif venue == "okx":
        path = "/api/v5/public/instruments?instType=SWAP"
        if prof.simulated_trading:
            headers["x-simulated-trading"] = "1"
    else:
        raise ExchangeCapabilityError(f"listing gate 未支持的 venue={venue!r}")

    req = Request(base_url + path, headers=headers, method="GET")
    proxy = exchange_http_proxy()
    opener = build_opener(ProxyHandler({"http": proxy, "https": proxy})) if proxy else None
    ctx = opener.open(req, timeout=_TIMEOUT_SECONDS) if opener else urlopen(req, timeout=_TIMEOUT_SECONDS)
    with ctx as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    directory: Dict[str, Dict[str, str]] = {}
    if venue == "gate":
        rows = payload if isinstance(payload, list) else []
        for inst in rows:
            if isinstance(inst, dict) and inst.get("name"):
                state = "delisting" if inst.get("in_delisting") is True else "live"
                directory[_norm(inst.get("name", ""))] = {"state": state}
        return directory

    if venue == "binance":
        rows = payload.get("symbols", []) if isinstance(payload, dict) else []
        for inst in rows:
            if not isinstance(inst, dict) or not inst.get("symbol"):
                continue
            if str(inst.get("contractType") or "").upper() != "PERPETUAL":
                continue
            if str(inst.get("quoteAsset") or "").upper() != "USDT":
                continue
            state = "live" if str(inst.get("status") or "").upper() == "TRADING" else str(inst.get("status") or "").lower()
            directory[_norm(inst.get("symbol", ""))] = {"state": state}
        return directory

    for inst in payload.get("data", []):
        directory[_norm(inst.get("instId", ""))] = {"state": str(inst.get("state", ""))}
    return directory


def _get_directory(venue: str, environment: str,
                   fetch_fn=None) -> Tuple[Dict[str, Dict[str, str]], str]:
    """带 TTL 缓存的目录获取；source ∈ {'cache','fresh'}。"""
    key = (str(venue).lower(), str(environment).lower())
    now = time.monotonic()
    hit = _CACHE.get(key)
    if hit is not None and (now - hit[0]) < TTL_SECONDS:
        return hit[1], "cache"
    fetch = fetch_fn or _fetch_directory
    directory = fetch(venue, environment)
    _CACHE[key] = (now, directory)
    return directory, "fresh"


def ensure_contract_listed(venue: str, environment: str,
                           contract_native: str) -> ListingCheck:
    """环境维合约存在性对账（下单前调用；fail-open，不抛网络异常）。

    - 不存在 → ok=False（「合约已下架」/「沙盒未上市」按环境措辞）；
    - OKX state!=live → ok=False + 具体 reason；
    - 目录拉取失败/超时 → fail-open：ok=True + warn +
      reason='行情目录不可用，跳过对账'。
    """
    vkey = str(venue or "").strip().lower()
    ekey = str(environment or "").strip().lower()
    checked_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    native = _norm(contract_native)

    try:
        directory, source = _get_directory(vkey, ekey)
    except Exception as exc:  # fail-open：对账是增强不是风控闸门
        warnings.warn(f"[listing-gate] {vkey}/{ekey} 行情目录拉取失败，跳过对账: {exc}")
        return ListingCheck(ok=True, reason="行情目录不可用，跳过对账",
                            checked_at=checked_at, source="cache")

    info = directory.get(native)
    if info is None:
        if is_sandbox_environment(ekey):
            reason = f"沙盒未上市：{vkey} {ekey} 目录中无 {native}"
        else:
            reason = f"合约已下架：{vkey} {ekey} 目录中无 {native}"
        return ListingCheck(ok=False, reason=reason, checked_at=checked_at, source=source)

    state = info.get("state", "")
    if state != "live":
        label = "OKX" if vkey == "okx" else vkey.upper()
        return ListingCheck(ok=False, reason=f"合约已下架：{label} state={state}",
                            checked_at=checked_at, source=source)

    return ListingCheck(ok=True, reason=None, checked_at=checked_at, source=source)


def listing_snapshot(venue: str, environment: str) -> ListingSnapshot:
    """场所级目录快照（只读面，前端展示用；复用 TTL 缓存，零新增出网压力）。

    - 目录可用 → ok=True + listed_count（source='cache'/'fresh'）；
    - 目录拉取失败 → **fail-open 同语义**：ok=True（表示不阻塞交易）但
      listed_count=None + source='unavailable' + 中文 reason；
    - venue/环境档未知 → ok=False（结构性错误，须显式暴露不能装没事）。
    """
    vkey = str(venue or "").strip().lower()
    ekey = str(environment or "").strip().lower()
    checked_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        env_profiles.get_profile(vkey, ekey)
    except ExchangeCapabilityError:
        return ListingSnapshot(ok=False, reason=f"未知环境档 {vkey}/{ekey}",
                               checked_at=checked_at, source="unavailable",
                               listed_count=None)
    try:
        directory, source = _get_directory(vkey, ekey)
    except Exception as exc:  # fail-open：对账是增强不是风控闸门
        warnings.warn(f"[listing-gate] {vkey}/{ekey} 行情目录拉取失败，跳过对账: {exc}")
        return ListingSnapshot(ok=True, reason="行情目录不可用，跳过对账",
                               checked_at=checked_at, source="unavailable",
                               listed_count=None)
    return ListingSnapshot(ok=True, reason=None, checked_at=checked_at,
                           source=source, listed_count=len(directory))
