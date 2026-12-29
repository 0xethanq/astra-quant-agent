"""Anti-contamination blind anonymizer, cutoff exposure classifier, and repeat-stability metrics."""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timezone
from decimal import Decimal
import json
import math
import random
import re
from typing import Any, Mapping, Sequence

from astra_backend.exchanges.base import canonical_base

_PRICE_FIELDS_MARKET = frozenset({
    "price", "close_4h", "ema21_4h", "ema55_4h", "donchian_high_60_4h", "donchian_low_60_4h",
})
_PRICE_FIELDS_CANDIDATE = frozenset({
    "entry_price", "invalidation_price", "target_price",
})
_PRICE_FIELDS_EVIDENCE = frozenset({
    "vwap_20", "close_15m", "previous_close", "atr_15m", "ema21_4h", "ema55_4h",
    "shock_open", "shock_close", "prior_high", "prior_low", "close_1h",
    "range_low", "range_high", "midpoint", "atr_4h", "atr_1h",
})
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_KNOWN_MODEL_CUTOFFS: tuple[tuple[str, date], ...] = (
    ("gpt-4o", date(2023, 10, 1)),
    ("claude-3-5", date(2024, 4, 1)),
    ("claude-3.5", date(2024, 4, 1)),
    ("claude-3-7", date(2024, 10, 1)),
    ("claude-3.7", date(2024, 10, 1)),
    ("deepseek-v3", date(2024, 7, 1)),
    ("deepseek-r1", date(2024, 7, 1)),
    ("deepseek-chat", date(2024, 7, 1)),
    ("gemini-2.0", date(2024, 8, 1)),
    ("gemini-2.5", date(2025, 1, 1)),
)


def _q2(val: Decimal) -> str:
    return format(val.quantize(Decimal("0.01")), "f")


def _q4(val: Decimal) -> str:
    return format(val.quantize(Decimal("0.0001")), "f")


def _scale_price(val: Any, scale: float) -> Any:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
        return round(float(val) * scale, 6)
    return val


def _relative_clock(ts_ms: int, start_ms: int) -> str:
    delta_h = (ts_ms - start_ms) / 3_600_000.0
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    return f"T+{delta_h:.2f}h (UTC {dt.hour:02d}:{dt.minute:02d}, {_WEEKDAYS[dt.weekday()]})"


class AnonymizationContext:
    """Deterministic per-replay blind transformer (relative clock, asset aliases, 100.0 price rebasing)."""

    def __init__(
        self,
        symbols: Sequence[str],
        *,
        start_ms: int,
        initial_prices: Mapping[str, float],
        seed: int = 20261230,
    ) -> None:
        self.start_ms = int(start_ms)
        ordered = list(dict.fromkeys(str(s) for s in symbols if s))
        rng = random.Random(int(seed))
        shuffled_slots = list(range(len(ordered)))
        rng.shuffle(shuffled_slots)
        self.inst_to_alias: dict[str, str] = {}
        self.alias_to_inst: dict[str, str] = {}
        self.base_to_alias: dict[str, str] = {}
        self.price_scale: dict[str, float] = {}
        for inst, slot in zip(ordered, shuffled_slots):
            alias = f"ASSET_{chr(ord('A') + slot)}" if slot < 26 else f"ASSET_{slot + 1}"
            self.inst_to_alias[inst] = alias
            self.alias_to_inst[alias] = inst
            base = canonical_base(inst)
            if base:
                self.base_to_alias[base] = alias
            p0 = float(initial_prices.get(inst) or 0.0)
            self.price_scale[inst] = (100.0 / p0) if (p0 > 0 and math.isfinite(p0)) else 1.0
        self._review_key_to_alias: dict[str, str] = {}
        self._alias_to_review_key: dict[str, str] = {}

    def _sanitize_text(self, text: Any) -> str:
        raw = str(text or "")
        for inst, alias in self.inst_to_alias.items():
            raw = raw.replace(inst, alias)
        for base, alias in sorted(self.base_to_alias.items(), key=lambda kv: len(kv[0]), reverse=True):
            raw = re.sub(rf"\b{re.escape(base)}\b", alias, raw, flags=re.IGNORECASE)
        # Strip explicit YYYY-MM-DD calendar dates if present in free text
        raw = re.sub(r"\b20\d{2}[-/]\d{2}[-/]\d{2}\b", "[DATE]", raw)
        return raw

    def anonymize_v3_user_prompt(self, raw_user_json: str, *, as_of_ms: int) -> str:
        """Transform a V3 veto user prompt JSON into an anti-contamination blind payload."""
        obj = json.loads(raw_user_json)
        self._review_key_to_alias.clear()
        self._alias_to_review_key.clear()

        masked_market: dict[str, Any] = {}
        for inst, ctx in (obj.get("market") or {}).items():
            alias = self.inst_to_alias.get(inst, inst)
            scale = self.price_scale.get(inst, 1.0)
            m_out: dict[str, Any] = {}
            for k, v in (ctx or {}).items():
                if k in _PRICE_FIELDS_MARKET:
                    m_out[k] = _scale_price(v, scale)
                elif k in {"oiUsd", "takerNetUsd"}:
                    # Drop nominal USD notional that reveals market-cap identity (BTC vs SOL)
                    continue
                else:
                    m_out[k] = v
            masked_market[alias] = m_out

        masked_cands: list[dict[str, Any]] = []
        for idx, cand in enumerate(obj.get("candidates") or []):
            inst = str(cand.get("instId") or "")
            orig_key = str(cand.get("review_key") or inst)
            alias = self.inst_to_alias.get(inst, inst)
            scale = self.price_scale.get(inst, 1.0)
            masked_key = alias if orig_key == inst else f"{alias}_CAND_{idx + 1}"
            self._review_key_to_alias[orig_key] = masked_key
            self._alias_to_review_key[masked_key] = orig_key
            c_out: dict[str, Any] = {}
            for k, v in cand.items():
                if k == "review_key":
                    c_out[k] = masked_key
                elif k == "instId":
                    c_out[k] = alias
                elif k in _PRICE_FIELDS_CANDIDATE:
                    c_out[k] = _scale_price(v, scale)
                elif k == "evidence" and isinstance(v, dict):
                    ev_out: dict[str, Any] = {}
                    for ek, ev in v.items():
                        if ek == "closed_at_ms":
                            continue
                        if ek in _PRICE_FIELDS_EVIDENCE:
                            ev_out[ek] = _scale_price(ev, scale)
                        elif ek in {"summary_reason", "factor_evidence"}:
                            ev_out[ek] = self._sanitize_text(ev)
                        else:
                            ev_out[ek] = ev
                    c_out[k] = ev_out
                else:
                    c_out[k] = v
            masked_cands.append(c_out)

        masked_positions: list[dict[str, Any]] = []
        for pos in obj.get("positions") or []:
            inst = str(pos.get("inst_id") or "")
            alias = self.inst_to_alias.get(inst, inst)
            p_out = dict(pos)
            p_out["inst_id"] = alias
            if "reason" in p_out:
                p_out["reason"] = self._sanitize_text(p_out["reason"])
            masked_positions.append(p_out)

        masked_active = {
            self.inst_to_alias.get(inst, inst): side
            for inst, side in (obj.get("active_sides") or {}).items()
        }
        out_payload = {
            "as_of": _relative_clock(as_of_ms, self.start_ms),
            "lead_asset_14d_pct": obj.get("btc_14d_pct"),
            "active_sides": masked_active,
            "market": masked_market,
            "candidates": masked_cands,
            "positions": masked_positions,
            "blind_mode": "masked_price_normalized_v1",
        }
        return json.dumps(out_payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)

    def de_anonymize_v3_response(self, raw_resp: Any) -> dict[str, Any]:
        """Map anonymized ASSET_* review keys and position keys back to real instrument/review keys."""
        if not isinstance(raw_resp, dict):
            return {}
        out = dict(raw_resp)
        for field in ("veto_reviews", "decisions"):
            mapping = out.get(field)
            if isinstance(mapping, dict):
                restored: dict[str, Any] = {}
                for k, v in mapping.items():
                    k_str = str(k).strip()
                    orig = self._alias_to_review_key.get(k_str) or self.alias_to_inst.get(k_str) or k_str
                    restored[orig] = v
                out[field] = restored
        pos_map = out.get("position_reviews")
        if isinstance(pos_map, dict):
            restored_pos: dict[str, Any] = {}
            for k, v in pos_map.items():
                k_str = str(k).strip()
                orig = self.alias_to_inst.get(k_str) or k_str
                restored_pos[orig] = v
            out["position_reviews"] = restored_pos
        return out

    def _mask_v2_obj(self, obj: Any, *, scale: float = 1.0) -> Any:
        if isinstance(obj, list):
            return [self._mask_v2_obj(item, scale=scale) for item in obj]
        if not isinstance(obj, dict):
            return self._sanitize_text(obj) if isinstance(obj, str) else obj
        inst_hint = str(obj.get("instId") or obj.get("inst_id") or obj.get("symbol") or "")
        local_scale = self.price_scale.get(inst_hint, scale)
        out: dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if k in {"oiUsd", "takerNetUsd", "as_of_ms", "ts_ms", "opened_ts_ms"}:
                continue
            if k in {"instId", "inst_id", "symbol"} and isinstance(v, str):
                out[k] = self.inst_to_alias.get(v, v)
            elif k in {"name", "base"} and isinstance(v, str):
                out[k] = self.base_to_alias.get(v.upper(), self.inst_to_alias.get(v, v))
            elif (
                k in _PRICE_FIELDS_MARKET
                or k in _PRICE_FIELDS_CANDIDATE
                or k in _PRICE_FIELDS_EVIDENCE
                or kl.endswith("_price")
                or kl.endswith("_px")
                or kl in {"open", "high", "low", "close", "mark", "atr", "ema12", "ema21", "ema55", "vwap"}
            ):
                out[k] = _scale_price(v, local_scale)
            elif isinstance(v, (dict, list)):
                out[k] = self._mask_v2_obj(v, scale=local_scale)
            elif isinstance(v, str):
                out[k] = self._sanitize_text(v)
            else:
                out[k] = v
        return out

    def anonymize_v2_payload(self, payload: Mapping[str, Any], *, as_of_ms: int) -> tuple[str, list[str]]:
        """Transform a V2 canonical_snapshot + risk_budget payload into a blind JSON string and alias inst_ids."""
        masked = self._mask_v2_obj(dict(payload))
        if isinstance(masked.get("canonical_snapshot"), dict):
            masked["canonical_snapshot"]["as_of"] = _relative_clock(as_of_ms, self.start_ms)
            masked["canonical_snapshot"]["blind_mode"] = "masked_price_normalized_v1"
        masked["as_of"] = _relative_clock(as_of_ms, self.start_ms)
        masked_insts = list(self.alias_to_inst.keys())
        return json.dumps(masked, ensure_ascii=False, separators=(",", ":"), allow_nan=False), masked_insts

    def de_anonymize_v2_response(self, raw_resp: Any) -> dict[str, Any]:
        """Restore real instrument IDs and inverse-scaled prices in a V2 portfolio plan response."""
        if not isinstance(raw_resp, dict):
            return {}
        out = dict(raw_resp)
        decisions = out.get("decisions")
        if isinstance(decisions, dict):
            restored: dict[str, Any] = {}
            for k, v in decisions.items():
                orig_inst = self.alias_to_inst.get(str(k).strip(), str(k).strip())
                inv = 1.0 / (self.price_scale.get(orig_inst) or 1.0)
                if isinstance(v, dict):
                    row = dict(v)
                    for pk in ("entry_price", "limit_price", "stop_loss_price", "take_profit_price", "tp1_px", "sl_px", "tp_px"):
                        if isinstance(row.get(pk), (int, float)) and not isinstance(row.get(pk), bool) and row[pk] > 0:
                            row[pk] = round(float(row[pk]) * inv, 8)
                    restored[orig_inst] = row
                else:
                    restored[orig_inst] = v
            out["decisions"] = restored
        pos_mgmt = out.get("position_management")
        if isinstance(pos_mgmt, list):
            restored_pm: list[Any] = []
            for item in pos_mgmt:
                if not isinstance(item, dict):
                    restored_pm.append(item)
                    continue
                row = dict(item)
                for key in ("symbol", "instId", "inst_id"):
                    if isinstance(row.get(key), str) and row[key] in self.alias_to_inst:
                        row[key] = self.alias_to_inst[row[key]]
                orig_inst = str(row.get("symbol") or row.get("instId") or row.get("inst_id") or "")
                inv = 1.0 / (self.price_scale.get(orig_inst) or 1.0)
                for pk in ("new_stop_loss", "new_take_profit", "stop_loss_price", "take_profit_price"):
                    if isinstance(row.get(pk), (int, float)) and not isinstance(row.get(pk), bool) and row[pk] > 0:
                        row[pk] = round(float(row[pk]) * inv, 8)
                restored_pm.append(row)
            out["position_management"] = restored_pm
        return out


def infer_model_cutoff_date(model_name: str, explicit_cutoff: date | None = None) -> tuple[date | None, str]:
    """Resolve model knowledge cutoff date from explicit override or known-model table."""
    if explicit_cutoff is not None:
        return explicit_cutoff, "explicit"
    m = (model_name or "").strip().lower()
    for prefix, cutoff in _KNOWN_MODEL_CUTOFFS:
        if prefix in m:
            return cutoff, "catalog_default"
    return None, "unknown"


def classify_cutoff_exposure(
    start: date,
    end: date,
    *,
    model_name: str = "",
    explicit_cutoff: date | None = None,
) -> dict[str, Any]:
    """Split replay date window into pre-cutoff (contamination risk) vs post-cutoff (clean OOS)."""
    cutoff, source = infer_model_cutoff_date(model_name, explicit_cutoff)
    total_days = max(1, (end - start).days)
    if cutoff is None:
        return {
            "cutoff_date": None,
            "cutoff_source": source,
            "status": "cutoff_unknown",
            "total_days": total_days,
            "in_cutoff_days": None,
            "post_cutoff_days": None,
            "in_cutoff_pct": None,
        }
    if end <= cutoff:
        in_days, post_days, status = total_days, 0, "in_cutoff_contamination_risk"
    elif start >= cutoff:
        in_days, post_days, status = 0, total_days, "post_cutoff_clean"
    else:
        in_days = (cutoff - start).days
        post_days = total_days - in_days
        status = "mixed_cutoff"
    return {
        "cutoff_date": cutoff.isoformat(),
        "cutoff_source": source,
        "status": status,
        "total_days": total_days,
        "in_cutoff_days": in_days,
        "post_cutoff_days": post_days,
        "in_cutoff_pct": round((in_days / total_days) * 100.0, 2),
    }


def _extract_verdict_map(arm: Mapping[str, Any]) -> dict[tuple[int, str], str]:
    trace = arm.get("_full_decision_trace") if isinstance(arm.get("_full_decision_trace"), list) else (arm.get("decision_trace") or [])
    out: dict[tuple[int, str], str] = {}
    for row in trace:
        if not isinstance(row, Mapping) or "as_of" not in row:
            continue
        as_of = int(row["as_of"])
        for key, rev in (row.get("veto_reviews") or {}).items():
            if not isinstance(rev, Mapping):
                continue
            if rev.get("source") in {"fail_closed_error", "budget_halted"}:
                continue
            verdict = str(rev.get("verdict") or "").upper()
            if verdict in {"APPROVE", "REDUCE", "VETO"}:
                out[(as_of, str(key))] = verdict
    return out


def compute_blind_audit(raw_arm: Mapping[str, Any], blind_arm: Mapping[str, Any]) -> dict[str, Any]:
    """Compare raw vs blind-anonymized arms to quantify pretraining contamination."""
    raw_v = _extract_verdict_map(raw_arm)
    blind_v = _extract_verdict_map(blind_arm)
    common = sorted(set(raw_v) & set(blind_v))
    flips = [k for k in common if raw_v[k] != blind_v[k]]
    flip_rate = round((len(flips) / len(common)) * 100.0, 2) if common else None

    raw_ret = Decimal(str((raw_arm.get("metrics") or {}).get("total_return_pct") or 0))
    blind_ret = Decimal(str((blind_arm.get("metrics") or {}).get("total_return_pct") or 0))
    delta_ret = raw_ret - blind_ret
    warning = bool(flip_rate is not None and (flip_rate >= 15.0 or abs(delta_ret) >= Decimal("2.0")))
    return {
        "compared_reviews": len(common),
        "verdict_flip_count": len(flips),
        "verdict_flip_rate_pct": flip_rate,
        "raw_return_pct": _q2(raw_ret),
        "blind_return_pct": _q2(blind_ret),
        "return_contamination_delta_pct": _q2(delta_ret),
        "contamination_warning": warning,
    }


def _quantile_dec(sorted_vals: Sequence[Decimal], q: float) -> Decimal:
    if not sorted_vals:
        return Decimal("0")
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = max(0.0, min(1.0, float(q))) * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    frac = Decimal(str(pos - lo))
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac


def compute_repeat_stability(trial_arms: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Quantify LLM non-determinism across K >= 2 independent replay trials."""
    k = len(trial_arms)
    if k < 2:
        return {
            "trials": k,
            "compared_reviews": 0,
            "exact_agreement_pct": None,
            "veto_flip_rate_pct": None,
            "fleiss_kappa": None,
            "sufficient_trials": False,
        }

    maps = [_extract_verdict_map(arm) for arm in trial_arms]
    common_keys = sorted(set.intersection(*(set(m.keys()) for m in maps))) if maps else []
    exact_matches = 0
    veto_flips = 0
    categories = ("APPROVE", "REDUCE", "VETO")
    cat_totals: Counter[str] = Counter()
    p_i_sum = 0.0

    for key in common_keys:
        verdicts = [m[key] for m in maps]
        uniq = set(verdicts)
        if len(uniq) == 1:
            exact_matches += 1
        if "VETO" in uniq and (uniq - {"VETO"}):
            veto_flips += 1
        counts = Counter(verdicts)
        for cat in categories:
            cat_totals[cat] += counts[cat]
        p_i_sum += (sum(c * (c - 1) for c in counts.values())) / (k * (k - 1))

    n_items = len(common_keys)
    exact_pct = round((exact_matches / n_items) * 100.0, 2) if n_items else None
    veto_flip_pct = round((veto_flips / n_items) * 100.0, 2) if n_items else None

    kappa: float | None = None
    if n_items > 0:
        p_bar = p_i_sum / n_items
        total_ratings = n_items * k
        p_e = sum((cat_totals[cat] / total_ratings) ** 2 for cat in categories)
        if (1.0 - p_e) > 1e-12:
            kappa = round((p_bar - p_e) / (1.0 - p_e), 4)
        else:
            kappa = 1.0 if exact_matches == n_items else 0.0

    rets = sorted(Decimal(str((a.get("metrics") or {}).get("total_return_pct") or 0)) for a in trial_arms)
    dds = sorted(Decimal(str((a.get("metrics") or {}).get("max_drawdown_pct") or 0)) for a in trial_arms)
    ret_q25, ret_med, ret_q75 = _quantile_dec(rets, 0.25), _quantile_dec(rets, 0.50), _quantile_dec(rets, 0.75)
    dd_med = _quantile_dec(dds, 0.50)

    return {
        "trials": k,
        "compared_reviews": n_items,
        "exact_agreement_pct": exact_pct,
        "veto_flip_rate_pct": veto_flip_pct,
        "fleiss_kappa": kappa,
        "return_pct_distribution": {
            "min": _q2(rets[0]),
            "median": _q2(ret_med),
            "iqr": _q2(ret_q75 - ret_q25),
            "max": _q2(rets[-1]),
        },
        "max_drawdown_pct_distribution": {
            "min": _q2(dds[0]),
            "median": _q2(dd_med),
            "max": _q2(dds[-1]),
        },
        "sufficient_trials": True,
    }
