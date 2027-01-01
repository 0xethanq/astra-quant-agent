"""Account risk override persistence, syncing, and cycle-scoped risk context for strategy_workbench."""
from __future__ import annotations

from contextlib import contextmanager
import logging
import threading
from typing import Any, Mapping

from astra_backend.config import env_snapshot, pop_env, set_env
from astra_backend.file_locks import file_lock
from astra_backend.policy.io import _atomic_write_json

_logger = logging.getLogger(__name__)
_RISK_APPLY_LOCK = threading.RLock()

_VERSION_RISK_FIELD_MAP: tuple[tuple[str, str, type], ...] = (
    ("ASTRA_MIN_RISK_REWARD", "min_rr", float),
    ("ASTRA_MAX_RISK_REWARD", "max_rr", float),
    ("ASTRA_MAX_PORTFOLIO_OPEN_RISK_R", "max_portfolio_open_r", float),
    ("ASTRA_MAX_INITIAL_ENTRY_RISK_R", "max_initial_entry_r", float),
    ("ASTRA_MAX_MARGIN_EQUITY_RATIO", "margin_ratio", float),
    ("ASTRA_MIN_LEVERAGE", "min_leverage", float),
    ("ASTRA_MAX_LEVERAGE", "leverage", float),
    ("ASTRA_MAX_RISK_PER_TRADE_USDT", "risk_usdt", float),
    ("ASTRA_MAX_CORRELATED_RISK_R", "max_correlated_r", float),
)


# Risk keys where a LOWER numeric value is strictly MORE conservative
_UPPER_BOUND_RISK_KEYS: frozenset[str] = frozenset({
    "ASTRA_MAX_LEVERAGE",
    "ASTRA_MAX_SCALE_IN_COUNT",
    "ASTRA_MIN_LEVERAGE",
    "ASTRA_RISK_PER_TRADE_RATIO",
    "ASTRA_MAX_RISK_PER_TRADE_USDT",
    "ASTRA_MAX_MARGIN_EQUITY_RATIO",
    "ASTRA_SINGLE_ASSET_EQUITY_RATIO",
    "ASTRA_MAX_SINGLE_ASSET_MARGIN_USDT",
    "ASTRA_MAX_TOTAL_EXPOSURE_USDT",
    "ASTRA_DAILY_LOSS_EQUITY_RATIO",
    "ASTRA_MAX_DAILY_LOSS_USDT",
    "ASTRA_MAX_PORTFOLIO_OPEN_RISK_R",
    "ASTRA_MAX_CORRELATED_RISK_R",
    "ASTRA_MAX_INITIAL_ENTRY_RISK_R",
    "ASTRA_MAX_CONCURRENT_POSITIONS",
    "ASTRA_MAX_SAME_DIRECTION_POSITIONS",
    "ASTRA_PORTFOLIO_RISK_BUDGET_USDT",
})

# Risk keys where a HIGHER numeric value is strictly MORE conservative
_LOWER_BOUND_RISK_KEYS: frozenset[str] = frozenset({
    "ASTRA_MIN_RISK_REWARD",
    "ASTRA_MIN_ENTRY_CONFIDENCE",
    "ASTRA_MID_CONF_THRESHOLD",
    "ASTRA_HIGH_CONF_THRESHOLD",
    "ASTRA_COUNTER_4H_MIN_CONFIDENCE",
    "ASTRA_MACRO_COUNTER_MIN_CONFIDENCE",
    "ASTRA_STOP_COOLDOWN_MINUTES",
})


_ZERO_UNLIMITED = {
    "ASTRA_MAX_CONCURRENT_POSITIONS", "ASTRA_MAX_RISK_PER_TRADE_USDT",
    "ASTRA_MAX_SINGLE_ASSET_MARGIN_USDT", "ASTRA_MAX_TOTAL_EXPOSURE_USDT",
    "ASTRA_MAX_DAILY_LOSS_USDT", "ASTRA_PORTFOLIO_RISK_BUDGET_USDT",
}


def capped_value(key, value, limit):
    if key in _LOWER_BOUND_RISK_KEYS:
        return max(value, limit)
    if key in _ZERO_UNLIMITED and (not value or not limit):
        return value or limit
    return min(value, limit) if key in _UPPER_BOUND_RISK_KEYS else value


def tighten_confidence_tiers(values: dict) -> None:
    """A stricter entry floor must never promote an entry to a higher sizing tier."""
    if not values.get("ASTRA_CONFIDENCE_TIER_SIZING_ENABLED"):
        return
    previous = "ASTRA_MIN_ENTRY_CONFIDENCE"
    for key in ("ASTRA_MID_CONF_THRESHOLD", "ASTRA_HIGH_CONF_THRESHOLD"):
        if key in values and previous in values and values[key] <= values[previous]:
            values[key] = values[previous] + 1
        previous = key


def resolved_suite_version(version: dict, account: str) -> dict:
    if not version.get("suite"):
        return version
    effective = effective_risk_for_account(account, version)
    return {**version, "risk_snapshot": effective, "risk_overrides": effective}


def _wb():
    import astra_backend.strategy_workbench as wb
    return wb


def _coerce_risk_overrides(values: dict[str, Any]) -> dict[str, float | int]:
    from astra_backend import risk_config

    if not isinstance(values, dict):
        raise ValueError("risk_overrides must be a mapping")
    normalized = risk_config.normalize(values)
    schema_by_key = {p["key"]: p for p in risk_config.schema().get("params") or []}
    coerced: dict[str, float | int] = {}
    for key, raw_val in normalized.items():
        meta = schema_by_key.get(key, {})
        coerced[key] = int(float(raw_val)) if meta.get("type") == "int" else float(raw_val)
    return coerced


def get_account_risk_overrides(account: str) -> dict[str, float | int]:
    wb = _wb()
    state = wb._read(wb._path())
    raw = state["account_risk_overrides"].get(account) or {}
    return dict(raw) if isinstance(raw, dict) else {}


def set_account_risk_overrides(
    account: str,
    overrides: dict[str, Any],
    *,
    replace: bool = False,
) -> dict[str, float | int]:
    if not isinstance(overrides, dict):
        raise ValueError("overrides must be a mapping")
    wb = _wb()
    path = wb._path()
    with file_lock(path):
        state = wb._read(path)
        current = {} if replace else dict(state["account_risk_overrides"].get(account) or {})
        pending_updates: dict[str, Any] = {}
        for key, value in overrides.items():
            if value is None:
                current.pop(key, None)
            else:
                pending_updates[key] = value
        if pending_updates:
            current.update(_coerce_risk_overrides(pending_updates))
        if current:
            state["account_risk_overrides"][account] = current
        else:
            state["account_risk_overrides"].pop(account, None)
        _atomic_write_json(path, state)
    return dict(current)


def effective_risk_for_account(account: str, version: dict | None = None) -> dict[str, float | int]:
    from astra_backend import risk_config

    wb = _wb()
    baseline = dict(risk_config.current_values())
    ver = version if version is not None else wb.active_strategy(account)
    stored = (ver or {}).get("risk_overrides") or {}
    if ver and ver.get("suite"):
        proposed = {**(ver.get("risk_snapshot") or {}), **stored}
        limits = wb.get_account_risk_overrides(account)
        effective = {}
        for key, local in baseline.items():
            value = capped_value(key, proposed.get(key, local), local)
            if key in limits:
                value = (capped_value(key, value, limits[key])
                         if key in _UPPER_BOUND_RISK_KEYS or key in _LOWER_BOUND_RISK_KEYS else limits[key])
            effective[key] = value
        effective["ASTRA_MIN_LEVERAGE"] = min(effective["ASTRA_MIN_LEVERAGE"], effective["ASTRA_MAX_LEVERAGE"])
        if effective["ASTRA_MAX_CONCURRENT_POSITIONS"]:
            effective["ASTRA_MAX_SAME_DIRECTION_POSITIONS"] = min(
                effective["ASTRA_MAX_SAME_DIRECTION_POSITIONS"], effective["ASTRA_MAX_CONCURRENT_POSITIONS"])
        tighten_confidence_tiers(effective)
        return _coerce_risk_overrides(effective)
    for overrides in (stored, wb.get_account_risk_overrides(account)):
        if isinstance(overrides, dict):
            baseline.update({key: value for key, value in overrides.items() if key in baseline})
    return baseline


def _sync_risk_consumers(rc_mod: Any) -> dict[tuple[Any, str], Any]:
    """Sync module-level imported constants on active trader modules with reloaded ``rc_mod``."""
    import sys

    attr_names = (
        "PORTFOLIO_RISK_BUDGET_USDT",
        "MAX_TOTAL_EXPOSURE_USDT",
        "MAX_CONCURRENT_POSITIONS_CAP",
        "MAX_SAME_DIRECTION_POSITIONS",
        "MAX_MARGIN_EQUITY_RATIO",
        "SINGLE_ASSET_EQUITY_RATIO",
        "MAX_SINGLE_ASSET_MARGIN",
        "MIN_LEVERAGE",
        "MAX_LEVERAGE",
        "RISK_PER_TRADE_EQUITY_RATIO",
        "MAX_RISK_PER_TRADE_USDT",
        "MIN_RISK_REWARD_RATIO",
        "MAX_RISK_REWARD_RATIO",
        "MIN_ENTRY_CONFIDENCE",
        "STOP_LOSS_ATR_MULT",
        "MAX_DAILY_LOSS_USDT",
        "DAILY_LOSS_EQUITY_RATIO",
        "TIME_STOP_HOURS",
        "TIME_STOP_ATR_BAND",
        "STOP_COOLDOWN_MINUTES",
        "MAX_SCALE_IN_COUNT",
        "MIN_SCALE_IN_PROFIT_RATIO",
        "MIN_SCALE_IN_CONFIDENCE",
        "SCALE_OUT_ENABLED",
        "SCALE_OUT_RATIO",
        "SCALE_OUT_TRIGGER_ATR",
        "MAX_TAKE_PROFIT_ATR",
        "MAX_PORTFOLIO_OPEN_RISK_R",
        "MAX_CORRELATED_RISK_R",
        "COUNTER_4H_RISK_SCALE",
        "COUNTER_4H_MIN_CONFIDENCE",
        "LIMIT_ORDER_TTL_MINUTES",
        "LIMIT_ORDER_DRIFT_ATR",
    )
    module_names = (
        "__main__",
        "scripts.ai_factor_trader",
        "ai_factor_trader",
        "scripts.ai_brain_trader",
        "ai_brain_trader",
        "scripts.trader.entry_execution",
        "trader.entry_execution",
        "scripts.trader.scale_out",
        "trader.scale_out",
        "scripts.trader.order_lifecycle",
        "trader.order_lifecycle",
        "scripts.trader.position_exit",
        "trader.position_exit",
        "scripts.order_risk",
        "order_risk",
        "astra_backend.execution.circuit_breaker",
    )
    saved: dict[tuple[Any, str], Any] = {}
    seen_mods: set[int] = set()
    for mod_name in module_names:
        mod = sys.modules.get(mod_name)
        if mod is None or id(mod) in seen_mods:
            continue
        if mod_name == "__main__":
            mod_file = str(getattr(mod, "__file__", "") or "")
            if "ai_factor_trader" not in mod_file and not hasattr(mod, "execute_portfolio"):
                continue
        seen_mods.add(id(mod))
        for attr in attr_names:
            if hasattr(mod, attr) and hasattr(rc_mod, attr):
                saved[(mod, attr)] = getattr(mod, attr)
                setattr(mod, attr, getattr(rc_mod, attr))
        if hasattr(mod, "MAX_CONCURRENT_POSITIONS") and hasattr(rc_mod, "effective_max_positions"):
            targets = getattr(mod, "TARGET_INSTRUMENTS", None)
            if isinstance(targets, (list, tuple, set)):
                eff_pos = rc_mod.effective_max_positions(len(targets))
                if isinstance(eff_pos, (tuple, list)):
                    max_total = int(eff_pos[0])
                    max_same = int(eff_pos[1]) if len(eff_pos) > 1 else None
                else:
                    max_total = int(eff_pos)
                    max_same = None
                saved[(mod, "MAX_CONCURRENT_POSITIONS")] = mod.MAX_CONCURRENT_POSITIONS
                setattr(mod, "MAX_CONCURRENT_POSITIONS", max_total)
                if max_same is not None and hasattr(mod, "MAX_SAME_DIRECTION_POSITIONS"):
                    saved[(mod, "MAX_SAME_DIRECTION_POSITIONS")] = mod.MAX_SAME_DIRECTION_POSITIONS
                    setattr(mod, "MAX_SAME_DIRECTION_POSITIONS", max_same)
    return saved


def build_portfolio_risk_dict(
    raw_values: Mapping[str, Any],
    *,
    universe_size: int = 1,
) -> dict[str, Any]:
    """Convert ``ASTRA_*`` risk settings into the canonical short-key dict consumed by V3/Stage-5."""
    from scripts.risk_constants import effective_max_positions

    out: dict[str, Any] = {}
    for env_key, risk_key, caster in _VERSION_RISK_FIELD_MAP:
        raw = raw_values.get(env_key)
        if raw is None or raw == "":
            continue
        try:
            out[risk_key] = caster(raw)
        except (TypeError, ValueError) as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            continue

    raw_ratio = raw_values.get("ASTRA_RISK_PER_TRADE_RATIO")
    if raw_ratio not in (None, ""):
        try:
            out["risk_ratio"] = float(raw_ratio)
        except (TypeError, ValueError) as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)

    raw_cap = raw_values.get("ASTRA_MAX_CONCURRENT_POSITIONS")
    raw_dir = raw_values.get("ASTRA_MAX_SAME_DIRECTION_POSITIONS")
    try:
        cap_val = int(raw_cap) if raw_cap not in (None, "") else 0
        dir_val = int(raw_dir) if raw_dir not in (None, "") else 4
        total, same = effective_max_positions(
            max(1, int(universe_size or 1)),
            cap=cap_val,
            same_direction_cap=dir_val,
        )
        out["max_positions"] = total
        out["max_direction"] = same
    except (TypeError, ValueError) as exc:
        _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
    return out


def resolve_version_risk_dict(
    base_risk: Mapping[str, Any],
    version: Mapping[str, Any] | None,
    *,
    universe_size: int = 1,
    apply_replay_limits: bool = True,
) -> tuple[dict[str, Any], float | None]:
    """Return a version-scoped copy of ``base_risk`` and optional ``risk_ratio`` override without mutating env."""
    from scripts.risk_constants import effective_max_positions

    out = dict(base_risk)
    overrides = (version or {}).get("risk_overrides")
    if version and version.get("suite"):
        overrides = {**(version.get("risk_snapshot") or {}), **(overrides or {})}
        if overrides.get("ASTRA_LIMIT_ORDER_TTL_MINUTES"):
            out["suite_ttl_minutes"] = overrides["ASTRA_LIMIT_ORDER_TTL_MINUTES"]
    if not isinstance(overrides, Mapping) or not overrides:
        return out, None

    for env_key, risk_key, caster in _VERSION_RISK_FIELD_MAP:
        raw = overrides.get(env_key)
        if raw is None or raw == "":
            continue
        try:
            out[risk_key] = caster(raw)
        except (TypeError, ValueError) as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            continue

    raw_cap = overrides.get("ASTRA_MAX_CONCURRENT_POSITIONS")
    raw_dir = overrides.get("ASTRA_MAX_SAME_DIRECTION_POSITIONS")
    if raw_cap is not None or raw_dir is not None:
        try:
            cap_val = int(raw_cap) if raw_cap not in (None, "") else int(out.get("max_positions") or 0)
            dir_val = int(raw_dir) if raw_dir not in (None, "") else int(out.get("max_direction") or 2)
            total, same = effective_max_positions(
                max(1, int(universe_size or 1)),
                cap=cap_val,
                same_direction_cap=dir_val,
            )
            out["max_positions"] = total
            out["max_direction"] = same
        except (TypeError, ValueError) as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)

    ratio_override: float | None = None
    raw_ratio = overrides.get("ASTRA_RISK_PER_TRADE_RATIO")
    if raw_ratio not in (None, ""):
        try:
            ratio_override = float(raw_ratio)
        except (TypeError, ValueError):
            ratio_override = None
    if apply_replay_limits and version and version.get("suite"):
        # Explicit replay/cycle ceilings may tighten a frozen version, never loosen them.
        for key, short, _ in _VERSION_RISK_FIELD_MAP:
            if short in base_risk and base_risk[short] is not None:
                out[short] = capped_value(key, out[short], base_risk[short])
        for key in ("max_positions", "max_direction"):
            if base_risk.get(key) and out.get(key):
                out[key] = min(out[key], base_risk[key])
        if ratio_override is not None and base_risk.get("risk_ratio"):
            ratio_override = min(ratio_override, base_risk["risk_ratio"])
    return out, ratio_override


@contextmanager
def applied_strategy_risk(account: str, version: dict | None = None):
    """Apply version-level and account-level risk overrides for the duration of a cycle."""
    from astra_backend import risk_config, trading_settings
    import scripts.risk_constants as rc

    wb = _wb()
    ver = version if version is not None else wb.active_strategy(account)
    overrides: dict[str, Any] = {}
    sources = ((effective_risk_for_account(account, ver),) if ver and ver.get("suite")
               else ((ver or {}).get("risk_overrides"), wb.get_account_risk_overrides(account)))
    for src in sources:
        if isinstance(src, dict):
            for key, val in src.items():
                if key in rc.DEFAULTS and val is not None:
                    overrides[key] = val
    if not overrides:
        yield {}
        return

    with _RISK_APPLY_LOCK:
        sentinel = object()
        snap = env_snapshot()
        prev_env: dict[str, Any] = {}
        saved_attrs: dict[tuple[Any, str], Any] = {}
        pinned = set(overrides.keys())
        try:
            for key, val in overrides.items():
                prev_env[key] = snap.get(key, sentinel)
                set_env(key, str(val))
            trading_settings._PINNED_OVERRIDE_KEYS.update(pinned)
            risk_config.reload_risk_constants()
            saved_attrs = _sync_risk_consumers(rc)
            yield dict(overrides)
        finally:
            trading_settings._PINNED_OVERRIDE_KEYS.difference_update(pinned)
            for key, prev_val in prev_env.items():
                if prev_val is sentinel:
                    pop_env(key)
                else:
                    set_env(key, str(prev_val))
            try:
                risk_config.reload_risk_constants()
            except Exception as exc:
                _logger.warning("Failed to reload risk_constants on exit from strategy risk context: %s", exc)
            for (mod, attr), old_val in saved_attrs.items():
                try:
                    setattr(mod, attr, old_val)
                except Exception as exc:
                    _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
