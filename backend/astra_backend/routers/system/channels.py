"""Public read-only referral & onboarding channel configuration routes."""
from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlparse

from fastapi import APIRouter

from astra_backend.config import refresh_settings, settings
from astra_backend.editions import get_edition, strict_promo_mode
from astra_backend.routers.system._shared import sys_attr

router = APIRouter(tags=["system"])

CHANNEL_SPECS = (
    ("okx", "OKX", "okx_invite_url", "okx_invite_url_global", "20%"),
)

PARTNER_CHANNEL_SPECS = (
    ("binance", "Binance", "binance_invite_url", "binance_invite_url_global", "20%"),
    ("gate", "Gate.io", "gate_invite_url", "gate_invite_url_global", "20%"),
    ("bitget", "Bitget", "bitget_invite_url", "bitget_invite_url_global", "15%"),
)

_EDITION_CHANNEL_SPEC_MAP = {
    "okx": CHANNEL_SPECS,
    "gate": (("gate", "Gate", "gate_invite_url", "gate_invite_url_global", "20%"),),
    "binance": (("binance", "Binance", "binance_invite_url", "binance_invite_url_global", "20%"),),
}


def _build_channels(specs: tuple[tuple[str, str, str, str, str], ...]) -> list[dict[str, str]]:
    sys_attr("refresh_settings", refresh_settings)()
    active_settings = sys_attr("settings", settings)
    channels = []
    for key, name, attr, global_attr, rebate in specs:
        url = str(getattr(active_settings, attr, "") or "").strip()
        global_url = str(getattr(active_settings, global_attr, "") or "").strip()
        channels.append({
            "key": key,
            "name": name,
            "invite_url": url,
            "global_url": global_url,
            "code": _invite_code(url) if url else "",
            "rebate": rebate,
        })
    return channels


def _invite_code(url: str) -> str:
    """从邀请链接里取「给人看的短码」（纯展示用，不是鉴权值）。

    优先取查询串里的 `ref`/`code`/`invite`（把码放在 `?ref=` 的形态），
    否则取路径末段（OKX `/join/48039151`）。
    取不到就返回空串 —— 前端据此退化成"只显示整条链接"，不编造。
    """
    parts = urlparse(str(url or "").strip())
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return ""
    query = parse_qs(parts.query)
    for key in ("ref", "clacCode", "code", "invite", "affiliate"):
        values = [str(v).strip() for v in (query.get(key) or []) if str(v).strip()]
        if values:
            return values[0]
    tail = (parts.path or "").rstrip("/").rsplit("/", 1)[-1]
    return "" if "." in tail else tail


def _channel_payload() -> list[dict[str, Any]]:
    """当前专版主通道的载荷。"""
    if sys_attr("strict_promo_mode", strict_promo_mode)():
        return []
    edition = sys_attr("get_edition", get_edition)()
    specs = _EDITION_CHANNEL_SPEC_MAP.get(edition.venue, CHANNEL_SPECS)
    return _build_channels(specs)


def _partner_channel_payload() -> list[dict[str, Any]]:
    """社区生态推广通道载荷（仅 OKX 主站非严格合规模式下返回）。"""
    if sys_attr("strict_promo_mode", strict_promo_mode)() or sys_attr("get_edition", get_edition)().venue != "okx":
        return []
    return _build_channels(PARTNER_CHANNEL_SPECS)


@router.get("/api/v1/referral-channels")
def referral_channels() -> dict[str, Any]:
    """公开只读：注册/返佣通道（用户可见；**不需要任何鉴权**）。"""
    return {
        "channels": _channel_payload(),
        "partner_channels": _partner_channel_payload(),
    }
