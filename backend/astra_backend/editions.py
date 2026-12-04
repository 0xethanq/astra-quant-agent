"""Edition profile registry for AstraQuant single-venue distributions.

Central source of truth for ``ASTRA_EDITION`` (``okx`` | ``gate`` | ``binance``).
Every runtime instance and exported edition repository targets exactly one
exchange so public pages, credentials, market data, execution, and referral
channels remain isolated with zero cross-venue branding leakage.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Mapping

ALLOWED_EDITIONS = ("okx", "gate", "binance")
DEFAULT_EDITION = "okx"
DEFAULT_BROKER_BENEFICIARY = "AstraQuant (0xethanq)"


@dataclass(frozen=True)
class EditionSpec:
    venue: str
    display_name: str
    short_label: str
    api_label: str
    symbol_template: str
    symbol_suffix: str
    btc_symbol: str
    requires_passphrase: bool
    supports_attached_tp_sl: bool
    env_modes: tuple[str, ...]
    env_var_name: str
    credential_fields: tuple[str, ...]
    default_site_url: str
    default_repo_url: str
    tradeskill_url: str
    referral_key: str
    docs_guide_url: str

    def format_symbol(self, base: str) -> str:
        clean = str(base or "").strip().upper()
        for sep in ("-", "_", "/"):
            if sep in clean:
                clean = clean.split(sep, 1)[0]
                break
        if clean.endswith("USDT") and len(clean) > 4:
            clean = clean[:-4]
        return self.symbol_template.format(base=clean)

    def is_valid_symbol(self, inst_id: str) -> bool:
        """Return True iff *inst_id* matches this edition's canonical symbol format."""
        raw = str(inst_id or "").strip()
        if not raw.endswith(self.symbol_suffix):
            return False
        base = raw[: -len(self.symbol_suffix)]
        return 1 <= len(base) <= 15 and all(ch.isdigit() or ("A" <= ch <= "Z") for ch in base)


EDITIONS: dict[str, EditionSpec] = {
    "okx": EditionSpec(
        venue="okx",
        display_name="OKX",
        short_label="OKX",
        api_label="OKX V5",
        symbol_template="{base}-USDT-SWAP",
        symbol_suffix="-USDT-SWAP",
        btc_symbol="BTC-USDT-SWAP",
        requires_passphrase=True,
        supports_attached_tp_sl=True,
        env_modes=("demo", "live"),
        env_var_name="ASTRA_OKX_ENV",
        credential_fields=("API_KEY", "SECRET_KEY", "PASSPHRASE"),
        default_site_url="https://okx.astraquant.top",
        default_repo_url="https://github.com/0xethanq/astra-quant-agent",
        tradeskill_url="https://tradeskill.si/exchanges/okx.html",
        referral_key="okx",
        docs_guide_url="https://tradeskill.si/guides/astraquant-v9-ai-assistant-and-control-plane-guide.html",
    ),
    "gate": EditionSpec(
        venue="gate",
        display_name="Gate",
        short_label="Gate",
        api_label="Gate V4",
        symbol_template="{base}_USDT",
        symbol_suffix="_USDT",
        btc_symbol="BTC_USDT",
        requires_passphrase=False,
        supports_attached_tp_sl=False,
        env_modes=("demo", "live"),
        env_var_name="ASTRA_GATE_ENV",
        credential_fields=("API_KEY", "SECRET_KEY"),
        default_site_url="https://gate.astraquant.top",
        default_repo_url="https://github.com/0xethanq/astra-quant-gate",
        tradeskill_url="https://tradeskill.si/exchanges/gate.html",
        referral_key="gate",
        docs_guide_url="https://tradeskill.si/guides/astraquant-247-gate-ai-trading-bot.html",
    ),
    "binance": EditionSpec(
        venue="binance",
        display_name="Binance",
        short_label="Binance",
        api_label="Binance USDⓈ-M",
        symbol_template="{base}USDT",
        symbol_suffix="USDT",
        btc_symbol="BTCUSDT",
        requires_passphrase=False,
        supports_attached_tp_sl=False,
        env_modes=("demo", "testnet", "live"),
        env_var_name="ASTRA_BINANCE_ENV",
        credential_fields=("API_KEY", "SECRET_KEY"),
        default_site_url="https://bn.astraquant.top",
        default_repo_url="https://github.com/0xethanq/astra-quant-binance",
        tradeskill_url="https://tradeskill.si/exchanges/binance.html",
        referral_key="binance",
        docs_guide_url="https://tradeskill.si/guides/astraquant-247-binance-ai-trading-bot.html",
    ),
}


def canonical_usdt_base(raw: Any) -> str:
    """Extract canonical base coin (e.g. 'BTC') from standard USDT swap/spot symbols."""
    text = str(raw or "").strip().upper()
    if not text:
        return ""
    if ":" in text:
        text = text.rsplit(":", 1)[-1].strip()
    if not text or text == "USDT":
        return ""
    for suffix in ("-USDT-SWAP", "_USDT", "-USDT", "/USDT"):
        if text.endswith(suffix):
            base = text[: -len(suffix)]
            return base if base.isalnum() else ""
    if text.endswith("USDT") and len(text) > 4:
        base = text[:-4]
        return base if base.isalnum() else ""
    if text.isalnum() and not text.endswith("USD"):
        return text
    return ""


def localize_prompt_example_symbols(text: str, edition: EditionSpec | None = None) -> str:
    """Replace default OKX schema example symbols with the active edition's native format."""
    if not text:
        return text
    ed = edition or get_edition()
    if ed.venue == "okx":
        return text
    btc_src = "-".join(("BTC", "USDT", "SWAP"))
    eth_src = "-".join(("ETH", "USDT", "SWAP"))
    return (
        text.replace(btc_src, ed.format_symbol("BTC"))
        .replace(eth_src, ed.format_symbol("ETH"))
    )


def get_edition(values: Mapping[str, str] | None = None) -> EditionSpec:
    """Resolve the active edition spec from ``ASTRA_EDITION`` (fail-closed)."""
    raw = (values.get("ASTRA_EDITION") if values is not None else os.getenv("ASTRA_EDITION"))
    key = str(raw or DEFAULT_EDITION).strip().lower()
    if key not in EDITIONS:
        raise ValueError(
            f"Unsupported ASTRA_EDITION={key!r}; expected one of {ALLOWED_EDITIONS}"
        )
    return EDITIONS[key]


def active_venue(default: str = DEFAULT_EDITION) -> str:
    """Best-effort active edition venue name (for fail-soft trader helpers)."""
    try:
        return get_edition().venue
    except Exception:
        return default


def active_site_url(values: Mapping[str, str] | None = None) -> str:
    edition = get_edition(values)
    override = (values.get("ASTRA_SITE_URL") if values is not None else os.getenv("ASTRA_SITE_URL")) or ""
    cleaned = str(override).strip().rstrip("/")
    return cleaned or edition.default_site_url


def active_repo_url(values: Mapping[str, str] | None = None) -> str:
    edition = get_edition(values)
    override = (values.get("ASTRA_REPO_URL") if values is not None else os.getenv("ASTRA_REPO_URL")) or ""
    cleaned = str(override).strip().rstrip("/")
    return cleaned or edition.default_repo_url


def strict_promo_mode(values: Mapping[str, str] | None = None) -> bool:
    raw = (values.get("ASTRA_STRICT_PROMO_MODE") if values is not None else os.getenv("ASTRA_STRICT_PROMO_MODE"))
    return str(raw or "0").strip().lower() in ("1", "true", "yes", "on")


def showcase_siblings_enabled(values: Mapping[str, str] | None = None) -> bool:
    """Return True when UI sibling-edition links (OKX/Gate/Binance showcase) are active.

    Standalone gate/binance exports leave this disabled by default so self-hosters
    retain pure single-venue branding unless ASTRA_SHOWCASE_SIBLINGS=1 is set.
    """
    if strict_promo_mode(values):
        return False
    raw = (
        values.get("ASTRA_SHOWCASE_SIBLINGS")
        if values is not None
        else os.getenv("ASTRA_SHOWCASE_SIBLINGS")
    )
    cleaned = str(raw or "").strip().lower()
    if cleaned in ("1", "true", "yes", "on"):
        return True
    if cleaned in ("0", "false", "no", "off"):
        return False
    return get_edition(values).venue == "okx"


def sibling_editions_payload(values: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    if not showcase_siblings_enabled(values):
        return []
    current = get_edition(values)
    items: list[dict[str, Any]] = []
    for venue_key in ("okx", "gate", "binance"):
        spec = EDITIONS.get(venue_key)
        if spec is None:
            continue
        is_current = spec.venue == current.venue
        items.append(
            {
                "venue": spec.venue,
                "display_name": spec.display_name,
                "short_label": spec.short_label,
                "api_label": spec.api_label,
                "site_url": active_site_url(values) if is_current else spec.default_site_url,
                "repo_url": active_repo_url(values) if is_current else spec.default_repo_url,
                "tradeskill_url": spec.tradeskill_url,
                "current": is_current,
            }
        )
    return items


def exchange_http_proxy(values: Mapping[str, str] | None = None) -> str:
    raw = (values.get("ASTRA_EXCHANGE_HTTP_PROXY") if values is not None else os.getenv("ASTRA_EXCHANGE_HTTP_PROXY"))
    return str(raw or "").strip()


def edition_public_payload(values: Mapping[str, str] | None = None) -> dict[str, Any]:
    edition = get_edition(values)
    strict = strict_promo_mode(values)
    return {
        "edition": edition.venue,
        "venue": edition.venue,
        "display_name": edition.display_name,
        "short_label": edition.short_label,
        "api_label": edition.api_label,
        "symbol_template": edition.symbol_template,
        "symbol_suffix": edition.symbol_suffix,
        "btc_symbol": edition.btc_symbol,
        "requires_passphrase": edition.requires_passphrase,
        "supports_attached_tp_sl": edition.supports_attached_tp_sl,
        "env_modes": list(edition.env_modes),
        "site_url": active_site_url(values),
        "repo_url": active_repo_url(values),
        "tradeskill_url": edition.tradeskill_url,
        "docs_guide_url": edition.docs_guide_url,
        "rebates_url": "" if strict else f"https://tradeskill.si/rebates.html?venue={edition.referral_key}",
        "strict_promo_mode": strict,
        "sibling_editions": sibling_editions_payload(values),
    }
