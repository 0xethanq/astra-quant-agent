"""Playbook lifecycle registry, Bayesian scorecard, and empirical promotion gates (v1.0.1)."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import math

_logger = logging.getLogger(__name__)
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

from astra_backend.file_locks import file_lock
from astra_backend.policy.io import _atomic_write_json
from astra_backend.trading_settings import config_path

ROOT = Path(__file__).resolve().parents[1]

VALID_PLAYBOOK_STATES = ("ACTIVE", "CANARY", "SHADOW_ONLY", "DEMOTED", "DISABLED")

PLAYBOOK_CATALOG: Dict[str, Dict[str, Any]] = {
    "S4_DONCHIAN_BREAKOUT": {
        "playbook": "S4_DONCHIAN_BREAKOUT",
        "label": "4H Donchian Breakout (S4)",
        "timeframe": "4h",
        "default_state": "ACTIVE",
        "empirical_tier": "proven_core",
        "default_weight": 1.0,
        "min_promotion_trades": 20,
        "description": "60-bar 4H Donchian breakout + 14D TSMOM with 3.0x ATR4H stop and 3.5x trail.",
    },
    "S5_TREND_PULLBACK": {
        "playbook": "S5_TREND_PULLBACK",
        "label": "4H Trend Pullback (S5)",
        "timeframe": "4h",
        "default_state": "ACTIVE",
        "empirical_tier": "proven_core",
        "default_weight": 1.0,
        "min_promotion_trades": 20,
        "description": "14D TSMOM + 4H EMA21/55 alignment + 3D counter-pullback + RSI reset.",
    },
    "CUSTOM_4H_RULES": {
        "playbook": "CUSTOM_4H_RULES",
        "label": "Custom 4H Rule Pool",
        "timeframe": "4h",
        "default_state": "ACTIVE",
        "empirical_tier": "operator_rules",
        "default_weight": 1.0,
        "min_promotion_trades": 20,
        "description": "Versioned 4H deterministic rule expressions evaluated over closed bars.",
    },
    "shock_confirm_fade": {
        "playbook": "shock_confirm_fade",
        "label": "1H Post-Shock Reclaim Fade",
        "timeframe": "1h",
        "default_state": "SHADOW_ONLY",
        "empirical_tier": "experimental",
        "default_weight": 0.5,
        "min_promotion_trades": 25,
        "description": "1H impulse (>=1.8x ATR) reclaimed back into prior 24h value zone.",
    },
    "shock_continuation": {
        "playbook": "shock_continuation",
        "label": "1H Post-Shock Continuation",
        "timeframe": "1h",
        "default_state": "SHADOW_ONLY",
        "empirical_tier": "experimental",
        "default_weight": 0.5,
        "min_promotion_trades": 25,
        "description": "1H impulse (>=1.8x ATR) accepted outside prior 24h range.",
    },
    "trend_reclaim_15m": {
        "playbook": "trend_reclaim_15m",
        "label": "15m Trend VWAP Reclaim",
        "timeframe": "15m",
        "default_state": "SHADOW_ONLY",
        "empirical_tier": "experimental",
        "default_weight": 1.0,
        "min_promotion_trades": 30,
        "description": "4H EMA alignment and a closed 15m volume-confirmed VWAP reclaim.",
    },
    "wide_range_repricing": {
        "playbook": "wide_range_repricing",
        "label": "15m Wide-Range Repricing",
        "timeframe": "15m",
        "default_state": "SHADOW_ONLY",
        "empirical_tier": "shadow_guarded",
        "default_weight": 0.5,
        "min_promotion_trades": 30,
        "description": "6h failed box break repricing toward range midpoint (guarded by research.md).",
    },
}

_STATE_RISK_MULT = {
    "ACTIVE": 1.0,
    "CANARY": 0.5,
    "SHADOW_ONLY": 0.0,
    "DEMOTED": 0.0,
    "DISABLED": 0.0,
}

_VERSION_OVERRIDE_TO_STATE = {
    "active": "ACTIVE",
    "canary": "CANARY",
    "shadow_only": "SHADOW_ONLY",
    "demoted": "DEMOTED",
    "disabled": "DISABLED",
}


def registry_path(root: Optional[Path] = None) -> Path:
    return config_path(root or ROOT, use_data_dir=(root is None)).with_name("playbook_registry.json")


def _read_registry(path: Path) -> Dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raw = {}
    except Exception:
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    raw.setdefault("overrides", {})
    raw.setdefault("history", [])
    return raw


def load_playbook_registry(*, root: Optional[Path] = None) -> Dict[str, Any]:
    """Return merged playbook registry state (defaults + persisted overrides)."""
    path = registry_path(root)
    stored = _read_registry(path)
    overrides = stored.get("overrides") if isinstance(stored.get("overrides"), dict) else {}
    entries: Dict[str, Dict[str, Any]] = {}
    for pb, meta in PLAYBOOK_CATALOG.items():
        ovr = overrides.get(pb) if isinstance(overrides.get(pb), dict) else {}
        state = str(ovr.get("state") or meta["default_state"]).upper()
        if state not in VALID_PLAYBOOK_STATES:
            state = meta["default_state"]
        entries[pb] = {
            **meta,
            "state": state,
            "weight": float(ovr.get("weight") if ovr.get("weight") is not None else meta["default_weight"]),
            "updated_at": ovr.get("updated_at"),
            "updated_by": ovr.get("updated_by"),
            "note": ovr.get("note") or "",
        }
    return {
        "playbooks": entries,
        "history": list((stored.get("history") or [])[-50:]),
    }


def save_playbook_override(
    playbook: str,
    *,
    state: Optional[str] = None,
    weight: Optional[float] = None,
    note: str = "",
    actor: str = "operator",
    root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Persist an explicit lifecycle state or weight override for a playbook."""
    if playbook not in PLAYBOOK_CATALOG:
        raise ValueError(f"Unknown playbook: {playbook}")
    path = registry_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(path):
        raw = _read_registry(path)
        ovr = dict(raw["overrides"].get(playbook) or {})
        prev_state = ovr.get("state") or PLAYBOOK_CATALOG[playbook]["default_state"]
        if state is not None:
            norm_state = str(state).strip().upper()
            if norm_state not in VALID_PLAYBOOK_STATES:
                raise ValueError(f"Invalid playbook state: {state}")
            ovr["state"] = norm_state
        if weight is not None:
            w = float(weight)
            if not math.isfinite(w) or w < 0.0 or w > 1.5:
                raise ValueError("weight must be in [0.0, 1.5]")
            ovr["weight"] = round(w, 4)
        ovr["note"] = str(note or "")[:300]
        ovr["updated_by"] = str(actor or "operator")[:64]
        ovr["updated_at"] = datetime.now(timezone.utc).isoformat()
        raw["overrides"][playbook] = ovr
        raw["history"].append({
            "playbook": playbook,
            "from_state": prev_state,
            "to_state": ovr.get("state", prev_state),
            "weight": ovr.get("weight"),
            "actor": ovr["updated_by"],
            "note": ovr["note"],
            "at": ovr["updated_at"],
        })
        raw["history"] = raw["history"][-100:]
        _atomic_write_json(path, raw)
    return load_playbook_registry(root=root)["playbooks"][playbook]


def effective_playbook_policy(
    version: Optional[Mapping[str, Any]] = None,
    *,
    root: Optional[Path] = None,
    dynamic_weights: Optional[Mapping[str, float]] = None,
    allow_dynamic_scorecards: bool = True,
) -> Dict[str, Dict[str, Any]]:
    """Resolve effective per-playbook execution mode and risk multiplier for runtime/replay."""
    reg = load_playbook_registry(root=root)["playbooks"]
    ver = version or {}
    suite = ver.get("suite") or {}
    ver_overrides = ver.get("playbook_overrides") if isinstance(ver.get("playbook_overrides"), Mapping) else {}
    allow_exp = bool(ver.get("allow_experimental_playbooks"))
    inc_range = bool(ver.get("include_range_repricing"))
    dyn_enabled = bool(ver.get("dynamic_weight_enabled"))
    dyn_map: Dict[str, float] = {}
    if isinstance(dynamic_weights, Mapping):
        for k, v in dynamic_weights.items():
            try:
                dyn_map[str(k)] = max(0.5, min(1.5, float(v)))
            except (TypeError, ValueError) as exc:
                _logger.debug("Ignored invalid dynamic weight for %s: %s", k, exc)
    elif dyn_enabled and allow_dynamic_scorecards:
        try:
            cards = compute_playbook_scorecards(root=root).get("playbooks") or []
            for c in cards:
                if isinstance(c, dict) and c.get("playbook") and int(c.get("total_samples") or 0) >= 10:
                    dyn_map[str(c["playbook"])] = max(0.5, min(1.5, float(c.get("bayesian_weight") or 1.0)))
        except Exception as exc:
            _logger.debug("Dynamic playbook scorecard lookup skipped: %s", exc)

    _state_rank = {"DISABLED": 0, "DEMOTED": 1, "SHADOW_ONLY": 2, "CANARY": 3, "ACTIVE": 4}
    policy: Dict[str, Dict[str, Any]] = {}
    for pb, info in reg.items():
        global_state = str(info["state"]).upper()
        state = global_state
        weight = float((suite.get("weights") or {}).get(pb, info["weight"]))
        frozen = (suite.get("states") or {}).get(pb)
        if frozen and _state_rank[frozen.upper()] < _state_rank[state]:
            state = frozen.upper()
        if dyn_enabled and pb in dyn_map:
            weight = round(max(0 if suite else 0.5, min(1.5, weight * dyn_map[pb])), 4)
        if pb in ("shock_confirm_fade", "shock_continuation") and allow_exp and state == "SHADOW_ONLY":
            state = "CANARY"
        if pb == "wide_range_repricing" and inc_range and state == "SHADOW_ONLY":
            state = "CANARY"
        raw_vo = ver_overrides.get(pb)
        # This playbook is opt-in per version. A global suspension always takes priority.
        if pb == "trend_reclaim_15m" and (raw_vo is None or global_state in {"DISABLED", "DEMOTED"}):
            state = "DISABLED"
        elif isinstance(raw_vo, str):
            mapped = _VERSION_OVERRIDE_TO_STATE.get(raw_vo.strip().lower())
            blocked_elev = (
                global_state in {"DISABLED", "DEMOTED"}
                or (pb != "trend_reclaim_15m" and global_state == "SHADOW_ONLY")
            )
            if mapped and not (blocked_elev and _state_rank.get(mapped, 0) > _state_rank.get(state, 0)):
                state = mapped
        elif isinstance(raw_vo, Mapping):
            mapped = _VERSION_OVERRIDE_TO_STATE.get(str(raw_vo.get("state") or "").strip().lower())
            blocked_elev = (
                global_state in {"DISABLED", "DEMOTED"}
                or (pb != "trend_reclaim_15m" and global_state == "SHADOW_ONLY")
            )
            if mapped and not (blocked_elev and _state_rank.get(mapped, 0) > _state_rank.get(state, 0)):
                state = mapped
            if raw_vo.get("weight") is not None:
                try:
                    weight = max(0.0, min(1.5, float(raw_vo["weight"])))
                except (TypeError, ValueError) as exc:
                    _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
        if suite and _state_rank[state] > _state_rank[global_state] and global_state in {"CANARY", "DISABLED", "DEMOTED"}:
            state = global_state
        if suite and (not weight or not info["weight"]):
            state = "DISABLED"
        base_mult = _STATE_RISK_MULT.get(state, 0.0)
        eff_mult = round(base_mult * max(0.0, weight), 4) if base_mult > 0 else 0.0
        policy[pb] = {
            "playbook": pb,
            "state": state,
            "shadow_only": state == "SHADOW_ONLY",
            "disabled": state in {"DEMOTED", "DISABLED"},
            "risk_multiplier": eff_mult,
            **({"suite": suite} if suite else {}),
            "dynamic_weight_applied": bool(dyn_enabled and pb in dyn_map),
            "timeframe": info["timeframe"],
            "label": info["label"],
        }
    return policy


def _bayesian_win_rate(wins: int, total: int, *, alpha0: float = 2.0, beta0: float = 2.0) -> float:
    return (alpha0 + max(0, wins)) / (alpha0 + beta0 + max(0, total))


def _load_shadow_trades(account: Optional[str] = None, *, root: Optional[Path] = None) -> List[Dict[str, Any]]:
    base_dir = config_path(root or ROOT, use_data_dir=(root is None)).parent / "shadow_runs"
    if not base_dir.is_dir():
        return []
    out: List[Dict[str, Any]] = []
    candidates = sorted(base_dir.glob("*.json")) + sorted(base_dir.glob("*/arms/*.json"))
    for p in candidates:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:
            _logger.debug("Skipped unreadable shadow run %s: %s", p.name, exc)
            continue
        if not isinstance(data, dict):
            continue
        if account and data.get("account_key") != account:
            continue
        trades = (data.get("adapter_state") or {}).get("trades") or []
        for t in trades:
            if isinstance(t, dict) and "net_pnl" in t:
                out.append(t)
    return out


def _load_latest_replay_robustness(
    *, account: Optional[str], root: Optional[Path] = None
) -> tuple[Dict[str, tuple[Optional[float], Optional[float]]], Optional[float], Optional[float]]:
    """Return ``(by_playbook_dsr_pbo, fallback_global_dsr, fallback_global_pbo)`` from completed replays."""
    if account is None:
        from astra_backend.strategy_workbench import account_key
        account = account_key()
    replays_dir = config_path(root or ROOT, use_data_dir=(root is None)).parent / "strategy_replays"
    if not replays_dir.is_dir():
        return {}, None, None
    best_ts = -1.0
    best_dsr: Optional[float] = None
    best_pbo: Optional[float] = None
    by_pb: Dict[str, tuple[float, Optional[float], Optional[float]]] = {}
    for p in replays_dir.glob("*.json"):
        try:
            mtime = p.stat().st_mtime
            job = json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:
            _logger.debug("Skipped unreadable replay job %s: %s", p.name, exc)
            continue
        if not account or not isinstance(job, dict) or job.get("account_scope") != account or job.get("status") != "completed":
            continue
        arms = (job.get("report") or {}).get("arms") or []
        if not arms:
            continue
        for arm in arms:
            if not isinstance(arm, dict):
                continue
            pb_rob_map = arm.get("by_playbook_robustness")
            if isinstance(pb_rob_map, dict):
                for pb_key, r_info in pb_rob_map.items():
                    if not isinstance(r_info, dict):
                        continue
                    prev = by_pb.get(pb_key)
                    if prev is None or mtime > prev[0]:
                        by_pb[pb_key] = (
                            mtime,
                            float(r_info["dsr"]) if r_info.get("dsr") is not None else None,
                            float(r_info["pbo"]) if r_info.get("pbo") is not None else None,
                        )
        rob = (arms[0] or {}).get("robustness") or {}
        if rob and mtime > best_ts:
            best_ts = mtime
            best_dsr = float(rob["dsr"]) if rob.get("dsr") is not None else None
            best_pbo = float(rob["pbo"]) if rob.get("pbo") is not None else None
    scoped = {k: (v[1], v[2]) for k, v in by_pb.items()}
    return scoped, best_dsr, best_pbo


def compute_playbook_scorecards(
    *,
    account_key: Optional[str] = None,
    venue: Optional[str] = None,
    environment: Optional[str] = None,
    root: Optional[Path] = None,
    trace_store: Any = None,
    live_positions: Optional[Iterable[Dict[str, Any]]] = None,
    shadow_trades: Optional[Iterable[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Build Bayesian empirical scorecards and promotion/demotion gates per playbook."""
    from scripts.factors.opportunity_bundle import evaluate_oos_and_cross_venue_costs

    reg = load_playbook_registry(root=root)
    playbooks = reg["playbooks"]

    live_rows: List[Dict[str, Any]] = []
    if live_positions is not None:
        live_rows = [dict(r) for r in live_positions if isinstance(r, dict)]
    else:
        try:
            if trace_store is None:
                from astra_backend.trace_store import get_trace_store

                trace_store = get_trace_store()
            with trace_store._connect() as conn:
                where = ["state = 'closed'"]
                params: List[Any] = []
                if account_key:
                    where.append("account_key = ?")
                    params.append(account_key)
                if venue:
                    where.append("venue = ?")
                    params.append(venue)
                if environment:
                    where.append("environment = ?")
                    params.append(environment)
                sql = (
                    "SELECT inst_id, entry_setup_type, open_px, close_px, net_pnl, gross_pnl "
                    f"FROM position_lifecycle WHERE {' AND '.join(where)} ORDER BY close_ts_ms DESC LIMIT 1000"
                )
                for r in conn.execute(sql, params).fetchall():
                    live_rows.append(dict(r))
        except Exception:
            live_rows = []

    shadow_rows = (
        [dict(r) for r in shadow_trades if isinstance(r, dict)]
        if shadow_trades is not None
        else _load_shadow_trades(account=account_key, root=root)
    )

    live_by_pb: Dict[str, List[Dict[str, Any]]] = {}
    for row in live_rows:
        pb = str(row.get("entry_setup_type") or row.get("playbook") or "legacy")
        live_by_pb.setdefault(pb, []).append(row)

    shadow_by_pb: Dict[str, List[Dict[str, Any]]] = {}
    oos_inputs: List[Dict[str, Any]] = []
    for row in shadow_rows:
        pb = str(row.get("playbook") or row.get("entry_setup_type") or "unknown")
        shadow_by_pb.setdefault(pb, []).append(row)
        notional = max(1e-9, abs(float(row.get("entry_price") or 0.0) * float(row.get("contracts") or 0.0) * float(row.get("ct_val") or 1.0)))
        gross_pnl = float(row.get("gross_pnl") if row.get("gross_pnl") is not None else row.get("net_pnl") or 0.0)
        gross_bps = (gross_pnl / notional) * 10_000.0 if notional > 1e-6 else 0.0
        oos_inputs.append({"playbook": pb, "window": "shadow", "gross_bps": gross_bps})

    for row in live_rows:
        pb = str(row.get("entry_setup_type") or row.get("playbook") or "legacy")
        open_px = float(row.get("open_px") or 0.0)
        close_px = float(row.get("close_px") or 0.0)
        if open_px > 0 and close_px > 0:
            raw_gross = row.get("gross_pnl")
            sign_pnl = float(raw_gross) if raw_gross is not None else float(row.get("net_pnl") or 0.0)
            gross_bps = abs(close_px - open_px) / open_px * 10_000.0 * (1.0 if sign_pnl >= 0 else -1.0)
            oos_inputs.append({"playbook": pb, "window": "live", "gross_bps": gross_bps})

    oos_report = evaluate_oos_and_cross_venue_costs(oos_inputs) if oos_inputs else {}
    scoped_rob, global_dsr, global_pbo = _load_latest_replay_robustness(account=account_key, root=root)

    cards: List[Dict[str, Any]] = []
    for pb, meta in playbooks.items():
        pb_dsr, pb_pbo = scoped_rob.get(pb, (global_dsr, global_pbo))
        l_rows = live_by_pb.get(pb, [])
        s_rows = shadow_by_pb.get(pb, [])
        l_wins = sum(1 for r in l_rows if float(r.get("net_pnl") or 0.0) > 0)
        s_wins = sum(1 for r in s_rows if float(r.get("net_pnl") or 0.0) > 0)
        l_pnl = round(sum(float(r.get("net_pnl") or 0.0) for r in l_rows), 2)
        s_pnl = round(sum(float(r.get("net_pnl") or 0.0) for r in s_rows), 2)
        total_samples = len(l_rows) + len(s_rows)
        total_wins = l_wins + s_wins
        bayes_wr = round(_bayesian_win_rate(total_wins, total_samples), 4)
        # Adaptive weight stays 1.0 until sufficient evidence; scales smoothly in [0.5, 1.25].
        if total_samples < 10:
            bayes_weight = round(float(meta["weight"]), 4)
        else:
            delta = (bayes_wr - 0.5) * 1.5
            bayes_weight = round(max(0.5, min(1.25, 1.0 + delta)), 4)

        oos = oos_report.get(pb) or {}
        venue_net = oos.get("venue_mean_net_bps") or {}
        min_trades = int(meta["min_promotion_trades"])
        blockers: List[str] = []
        if total_samples < min_trades:
            blockers.append(f"样本不足 ({total_samples}/{min_trades})")
        if not venue_net or any(float(v) <= 0.0 for v in venue_net.values()):
            blockers.append("未通过跨三所扣成本净期望正收益校验")
        if pb_dsr is not None and pb_dsr < 0.5:
            blockers.append(f"最新回放 DSR 过低 ({pb_dsr:.2f} < 0.50)")
        if pb_pbo is not None and pb_pbo > 0.45:
            blockers.append(f"最新回放过拟合概率偏高 (PBO={pb_pbo:.2f} > 0.45)")

        promote_eligible = info_state_promote = (
            meta["state"] in {"SHADOW_ONLY", "CANARY"} and len(blockers) == 0
        )
        demote_recommended = (
            meta["state"] in {"ACTIVE", "CANARY"}
            and len(l_rows) >= 10
            and l_pnl < 0
            and bayes_wr < 0.35
        )
        cards.append({
            "playbook": pb,
            "label": meta["label"],
            "timeframe": meta["timeframe"],
            "state": meta["state"],
            "empirical_tier": meta["empirical_tier"],
            "description": meta["description"],
            "configured_weight": round(float(meta["weight"]), 4),
            "bayesian_weight": bayes_weight,
            "bayesian_win_rate": bayes_wr,
            "live_trades": len(l_rows),
            "live_wins": l_wins,
            "live_net_pnl_usdt": l_pnl,
            "shadow_trades": len(s_rows),
            "shadow_wins": s_wins,
            "shadow_net_pnl_usdt": s_pnl,
            "total_samples": total_samples,
            "min_promotion_trades": min_trades,
            "mean_gross_bps": oos.get("mean_gross_bps"),
            "venue_mean_net_bps": venue_net,
            "promote_eligible": bool(info_state_promote and promote_eligible),
            "demote_recommended": demote_recommended,
            "promotion_blockers": blockers,
            "latest_replay_dsr": pb_dsr,
            "latest_replay_pbo": pb_pbo,
            "updated_at": meta.get("updated_at"),
            "note": meta.get("note", ""),
        })

    return {
        "playbooks": cards,
        "history": reg["history"],
        "summary": {
            "total_playbooks": len(cards),
            "active_count": sum(1 for c in cards if c["state"] == "ACTIVE"),
            "canary_count": sum(1 for c in cards if c["state"] == "CANARY"),
            "shadow_only_count": sum(1 for c in cards if c["state"] == "SHADOW_ONLY"),
            "demoted_count": sum(1 for c in cards if c["state"] == "DEMOTED"),
            "promote_ready": [c["playbook"] for c in cards if c["promote_eligible"]],
            "demote_alerts": [c["playbook"] for c in cards if c["demote_recommended"]],
        },
    }


def evaluate_playbook_promotion_gate(
    playbook: str,
    target_state: str,
    *,
    account_key: Optional[str] = None,
    root: Optional[Path] = None,
    trace_store: Any = None,
    live_positions: Optional[Iterable[Dict[str, Any]]] = None,
    shadow_trades: Optional[Iterable[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Verify empirical gate criteria before promoting a playbook to CANARY or ACTIVE."""
    if playbook not in PLAYBOOK_CATALOG:
        raise ValueError(f"Unknown playbook: {playbook}")
    norm_target = str(target_state or "").strip().upper()
    if norm_target not in VALID_PLAYBOOK_STATES:
        raise ValueError(f"Invalid target playbook state: {target_state}")

    report = compute_playbook_scorecards(
        account_key=account_key,
        root=root,
        trace_store=trace_store,
        live_positions=live_positions,
        shadow_trades=shadow_trades,
    )
    card = next(c for c in report["playbooks"] if c["playbook"] == playbook)
    if norm_target in {"SHADOW_ONLY", "DEMOTED", "DISABLED"}:
        return {"allowed": True, "playbook": playbook, "target_state": norm_target, "blockers": [], "card": card}

    if norm_target == "ACTIVE" and card["empirical_tier"] in {"experimental", "shadow_guarded"} and card["state"] == "SHADOW_ONLY":
        blockers = list(card["promotion_blockers"])
        blockers.append("实验/高风险策略须先经过 CANARY 灰度阶段，禁止从 SHADOW_ONLY 直接全量上线")
        return {"allowed": False, "playbook": playbook, "target_state": norm_target, "blockers": blockers, "card": card}

    if card["empirical_tier"] in {"experimental", "shadow_guarded"} and not card["promote_eligible"]:
        return {
            "allowed": False,
            "playbook": playbook,
            "target_state": norm_target,
            "blockers": list(card["promotion_blockers"]),
            "card": card,
        }
    return {"allowed": True, "playbook": playbook, "target_state": norm_target, "blockers": [], "card": card}
