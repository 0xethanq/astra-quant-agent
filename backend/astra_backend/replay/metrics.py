"""Replay metrics aggregation, playbook attribution, arm comparison, and limitations."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from statistics import median
from typing import Any

from astra_backend.replay.loader import BAR_MS, FOUR_HOURS_MS


def market_study(history: list, start_ms: int) -> dict:
    """Ex-post diagnostics only. Future returns never enter the simulation."""
    from scripts.backtest.llm_replay import _spearman_rank_ic
    from scripts.factors.okx_indicators import classify_4h_macro_regime

    if len(history) < 55 or any(len(row) < 5 or type(row[0]) is not int for row in history):
        return {}
    if any(b[0] - a[0] != FOUR_HOURS_MS for a, b in zip(history, history[1:])):
        return {}
    try:
        closes = [Decimal(str(row[4])) for row in history]
    except InvalidOperation:
        return {}
    if any(not price.is_finite() or price <= 0 for price in closes):
        return {}
    changes = [abs(b / a - 1) for a, b in zip(closes, closes[1:])]
    states = []
    samples = []
    for i in range(54, len(history)):
        if history[i][0] < start_ms:
            continue
        trend = classify_4h_macro_regime(closes[max(0, i - 99):i + 1])
        recent = sum(changes[i - 6:i]) / 6
        baseline = median(changes[i - 48:i - 6])
        volatility = "HIGH" if recent > baseline else "LOW"
        state = f"{trend or 'UNKNOWN'} · {volatility}"
        if not states or states[-1]["state"] != state:
            states.append({"at_ms": history[i][0] + FOUR_HOURS_MS, "state": state})
        if i + 6 < len(history):
            samples.append((closes[i] / closes[i - 6] - 1, [closes[i + h] / closes[i] - 1 for h in (1, 3, 6)]))
    signal = [x for x, _ in samples]
    scores = {}
    for j, hours in enumerate((4, 12, 24)):
        target = [y[j] for _, y in samples]
        if len(samples) >= 3 and len(set(signal)) > 1 and len(set(target)) > 1:
            scores[str(hours)] = round(_spearman_rank_ic(signal, target), 4)
    return {"samples": len(samples), "momentum_rank_ic": scores, "transitions": states[-12:]}


def rolling_validation(curve: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Compare trailing 28 days with the next non-overlapping week of a fixed 15m strategy."""
    bars = 7 * 24 * 4
    # The first entry is starting equity. Each subsequent entry closes one bar.
    if len(curve) <= 5 * bars:
        return []
    rows = []
    for split in range(4 * bars, len(curve) - bars, bars):
        start, end = split - 4 * bars, split + bars
        split_ms = curve[split + 1]["ts_ms"]
        # Starting equity shares the first bar's timestamp. Later windows
        # also need the bar immediately before the window for their baseline.
        if any(
            curve[i]["ts_ms"] - curve[i - 1]["ts_ms"] != BAR_MS
            for i in range(max(2, start + 1), end + 1)
        ):
            continue
        initial, boundary, final = (Decimal(str(curve[i]["equity"])) for i in (start, split, end))
        if not all(value.is_finite() for value in (initial, boundary, final)):
            continue
        if initial <= 0 or boundary <= 0:
            continue
        rows.append({
            "test_start": datetime.fromtimestamp(split_ms // 1000, tz=timezone.utc).date().isoformat(),
            "train_pct": format((boundary / initial - 1) * 100, ".4f"),
            "test_pct": format((final / boundary - 1) * 100, ".4f"),
        })
    return rows


def build_playbook_breakdown(full_trades: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Compute win rate, net PnL, and fee breakdown per playbook."""
    playbook_breakdown: dict[str, dict[str, Any]] = {}
    for tr in full_trades:
        if not isinstance(tr, dict):
            continue
        pb_name = str(tr.get("playbook") or "unspecified")
        row_pb = playbook_breakdown.setdefault(
            pb_name, {"playbook": pb_name, "trades": 0, "wins": 0, "net_pnl_usdt": 0.0, "fees_usdt": 0.0}
        )
        row_pb["trades"] += 1
        net = float(tr.get("net_pnl") if tr.get("net_pnl") is not None else (tr.get("pnl") or 0.0))
        if net > 0:
            row_pb["wins"] += 1
        row_pb["net_pnl_usdt"] = round(row_pb["net_pnl_usdt"] + net, 4)
        row_pb["fees_usdt"] = round(
            row_pb["fees_usdt"] + float(tr.get("fee") or 0.0) + float(tr.get("entry_fee") or 0.0), 4,
        )
    for row_pb in playbook_breakdown.values():
        row_pb["win_rate_pct"] = round(row_pb["wins"] / row_pb["trades"] * 100.0, 2) if row_pb["trades"] else 0.0
    return playbook_breakdown


def build_trade_breakdowns(
    full_trades: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Compute full-history symbol and exit-reason breakdowns before truncating report trades."""
    sym_buckets: dict[str, dict[str, Any]] = {}
    exit_buckets: dict[str, dict[str, Any]] = {}
    for tr in full_trades:
        if not isinstance(tr, dict):
            continue
        sym = str(tr.get("symbol") or tr.get("inst_id") or tr.get("instId") or tr.get("base") or "UNKNOWN")
        reason = str(tr.get("exit_reason") or tr.get("reason") or "UNKNOWN")
        pnl = float(tr.get("net_pnl") if tr.get("net_pnl") is not None else (tr.get("pnl") or 0.0))
        fee = float(tr.get("fee") or 0.0) + float(tr.get("entry_fee") or 0.0)
        sb = sym_buckets.setdefault(sym, {"trades": 0, "wins": 0, "net_pnl_usdt": 0.0, "fees_usdt": 0.0})
        sb["trades"] += 1
        if pnl > 0:
            sb["wins"] += 1
        sb["net_pnl_usdt"] += pnl
        sb["fees_usdt"] += fee

        eb = exit_buckets.setdefault(reason, {"trades": 0, "wins": 0, "net_pnl_usdt": 0.0})
        eb["trades"] += 1
        if pnl > 0:
            eb["wins"] += 1
        eb["net_pnl_usdt"] += pnl

    by_symbol = {
        sym: {
            "trades": b["trades"],
            "wins": b["wins"],
            "win_rate_pct": round((b["wins"] / b["trades"]) * 100.0, 2) if b["trades"] else 0.0,
            "net_pnl_usdt": round(b["net_pnl_usdt"], 4),
            "fees_usdt": round(b["fees_usdt"], 4),
        }
        for sym, b in sorted(sym_buckets.items(), key=lambda kv: abs(kv[1]["net_pnl_usdt"]), reverse=True)
    }
    by_exit_reason = {
        reason: {
            "trades": b["trades"],
            "wins": b["wins"],
            "win_rate_pct": round((b["wins"] / b["trades"]) * 100.0, 2) if b["trades"] else 0.0,
            "net_pnl_usdt": round(b["net_pnl_usdt"], 4),
        }
        for reason, b in sorted(exit_buckets.items(), key=lambda kv: kv[1]["trades"], reverse=True)
    }
    return by_symbol, by_exit_reason


def build_playbook_robustness(
    full_trades: list[dict[str, Any]],
    arm_rob: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    """Aggregate per-playbook trade counts, win rates, net PnL, and arm-level DSR/PBO."""
    dsr_blk = arm_rob.get("deflated_sharpe") if isinstance(arm_rob.get("deflated_sharpe"), dict) else {}
    dsr_val = float(dsr_blk["dsr"]) if dsr_blk.get("dsr") is not None else None
    pbo_val = float(arm_rob["pbo"]) if arm_rob.get("pbo") is not None else None
    pb_trades: dict[str, list[dict[str, Any]]] = {}
    for tr in full_trades:
        if not isinstance(tr, dict) or "net_pnl" not in tr:
            continue
        pb_key = str(tr.get("playbook") or "unspecified").strip()
        if pb_key:
            pb_trades.setdefault(pb_key, []).append(tr)
    by_pb_rob: dict[str, dict[str, Any]] = {}
    for pb_key, rows in pb_trades.items():
        wins = sum(1 for r in rows if float(r.get("net_pnl") or 0.0) > 0)
        net_sum = round(sum(float(r.get("net_pnl") or 0.0) for r in rows), 4)
        by_pb_rob[pb_key] = {
            "trades": len(rows),
            "win_rate_pct": round((wins / len(rows)) * 100.0, 2) if rows else 0.0,
            "net_pnl_usdt": net_sum,
            "dsr": dsr_val,
            "pbo": pbo_val,
        }
    return by_pb_rob


def payoff_ratio(trades: list[dict[str, Any]]) -> str | None:
    """Average net win divided by average absolute net loss, excluding breakeven exits."""
    wins = losses = 0
    gain = loss = Decimal(0)
    for trade in trades:
        net = Decimal(str(trade["net_pnl"]))
        if net > 0:
            gain += net
            wins += 1
        elif net < 0:
            loss -= net
            losses += 1
    if not wins or not losses:
        return None
    return format((gain * losses) / (loss * wins), ".4f")


def _trace_action_map(row: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for sym, act in (row.get("management_actions") or {}).items():
        if act and str(act).upper() != "HOLD":
            out[f"manage:{sym}"] = str(act)
    for sym, act in (row.get("actions") or {}).items():
        out[sym] = str(act)
    return out


def compute_arm_comparison(arm0: dict[str, Any], arm1: dict[str, Any]) -> dict[str, Any]:
    """Compare two replay arms (return, drawdown, fees, trade count, and full-history action divergences)."""
    m0 = arm0.get("metrics") or {}
    m1 = arm1.get("metrics") or {}
    raw_trace0 = arm0.get("_full_decision_trace") if isinstance(arm0.get("_full_decision_trace"), list) else (arm0.get("decision_trace") or [])
    raw_trace1 = arm1.get("_full_decision_trace") if isinstance(arm1.get("_full_decision_trace"), list) else (arm1.get("decision_trace") or [])
    trace0 = {row["as_of"]: row for row in raw_trace0 if isinstance(row, dict) and "as_of" in row}
    trace1 = {row["as_of"]: row for row in raw_trace1 if isinstance(row, dict) and "as_of" in row}
    common_as_of = sorted(set(trace0) & set(trace1))
    divergences = []
    for as_of in common_as_of:
        a0_map = _trace_action_map(trace0[as_of])
        a1_map = _trace_action_map(trace1[as_of])
        if a0_map != a1_map:
            divergences.append({
                "as_of": as_of,
                "arm0_actions": a0_map,
                "arm1_actions": a1_map,
                "arm0_equity": trace0[as_of].get("equity"),
                "arm1_equity": trace1[as_of].get("equity"),
            })
    return {
        "return_diff_pct": round(float(m1.get("total_return_pct") or 0.0) - float(m0.get("total_return_pct") or 0.0), 2),
        "max_dd_diff_pct": round(float(m1.get("max_drawdown_pct") or 0.0) - float(m0.get("max_drawdown_pct") or 0.0), 2),
        "fees_diff_usdt": round(float(m1.get("fees_usdt") or 0.0) - float(m0.get("fees_usdt") or 0.0), 4),
        "trade_count_diff": int(m1.get("total_trades") or 0) - int(m0.get("total_trades") or 0),
        "compared_windows": len(common_as_of),
        "divergence_count": len(divergences),
        "divergence_points": divergences[:100],
    }


def build_replay_limitations(
    *,
    has_marks: bool,
    has_sub_bars: bool,
    eff_cost_model: Any,
    news_events: str,
    arms: list[dict[str, Any]],
) -> list[str]:
    """Assemble explicit disclosure strings describing replay fidelity limits."""
    has_v2 = any(
        a.get("schema_version") in {"llm_portfolio_v2", "candidate_portfolio_v3", "quant_pure"}
        for a in arms
    )
    limitations = [
        "15m bar execution with simulated fees, funding and slippage",
        "Historical LLM context excludes full L2 order books",
    ]
    if not has_marks:
        limitations.append("Aligned mark-price candles unavailable; protective stops triggered on last-trade OHLC")
    if not has_sub_bars:
        limitations.append("1m sub-bars unavailable; same-bar SL/TP conflicts resolve conservatively to SL first")
    if eff_cost_model is None or eff_cost_model.source != "calibrated":
        limitations.append("Execution costs use conservative defaults (insufficient live fill samples for calibration)")
    if news_events == "off":
        limitations.append("Breaking-news evidence is disabled")
    else:
        limitations.append("News uses recorded availability timestamps and scheduled replay windows")
        if not any(a["decisions"].get("news_context_windows") for a in arms):
            limitations.append("No archived news events matched the requested decision windows")
    if not has_v2:
        limitations.insert(1, "Legacy arms use market entries only and static initial TP/SL")
    if any((a.get("inference_health") or {}).get("council_requested_but_single_model") for a in arms):
        limitations.append("Multi-seat council arbitration is not yet replayed; council arms used single-model approximation")
    if any((a.get("token_usage") or {}).get("budget_halted") for a in arms):
        limitations.append("One or more arms hit the LLM budget guardrail; remaining windows failed closed and are incomplete")
    elif any(int((a.get("decisions") or {}).get("model_failures") or 0) > 0 for a in arms):
        limitations.append("One or more model decision batches failed during replay; failed windows are tracked separately from AI vetoes")
    return limitations


def record_verdicts(candidates, reviews, source, as_of, stage, ai_counts, decisions):
    """Count only valid candidate answers and preserve their order origin."""
    from astra_backend.brain.veto import _review_keys, _review_rows

    trace = {}
    for iid, cid, key in _review_keys(_review_rows(candidates)):
        rev = reviews.get(key) or {}
        origin = rev.get("decision_source", source)
        tag = str(rev.get("verdict") or "").upper()
        if source in {"fail_closed_error", "budget_halted"}:
            origin = source
        if source != "placebo_random":
            ai_counts["required_answers"] += 1
            if origin in {"fail_closed_error", "budget_halted"}:
                ai_counts["fail_closed_candidates"] += 1
                decisions["llm_fail_closed_candidates"] += 1
            else:
                ai_counts["valid_answers"] += 1
                ai_counts[f"genuine_{tag.lower()}"] += 1
        trace[key] = {
            "decision_id": f"{as_of}:{stage}:{cid or iid}", "inst_id": iid,
            "verdict": tag, "source": origin, "reason": str(rev.get("summary_reason") or "")[:80],
        }
    return trace


def inference_counts(decisions, ai_counts, usage_tracker, windows: int) -> dict[str, Any]:
    """Separate answered candidates from transport success and incomplete batches."""
    batches = int(decisions.get("model_batches") or 0)
    failures = int(decisions.get("model_failures") or 0)
    succeeded = max(0, batches - failures)
    coverage_pct = round((succeeded / batches) * 100.0, 2) if batches > 0 else 100.0
    if ai_counts["required_answers"]:
        answer_pct = round(100 * ai_counts["valid_answers"] / ai_counts["required_answers"], 2)
        coverage_pct = min(coverage_pct, answer_pct)
    incomplete = min(succeeded, ai_counts["incomplete_batches"])
    return {
        "required_answers": ai_counts["required_answers"],
        "valid_answers": ai_counts["valid_answers"],
        "regular_windows": int(ai_counts.get("regular_windows") or windows),
        "eligible_windows": int(ai_counts.get("eligible_windows") or 0),
        "eligible_candidates_total": int(ai_counts.get("eligible_candidates_total") or 0),
        "attempted_batches": batches,
        "succeeded_batches": succeeded - incomplete,
        "failed_batches": failures + incomplete,
        "incomplete_batches": incomplete,
        "budget_halted": bool(usage_tracker.get("budget_halted")),
        "inference_coverage_pct": coverage_pct,
        "fail_closed_candidates": int(ai_counts.get("fail_closed_candidates") or 0),
        "genuine_approve": int(ai_counts.get("genuine_approve") or 0),
        "genuine_reduce": int(ai_counts.get("genuine_reduce") or 0),
        "genuine_veto": int(ai_counts.get("genuine_veto") or 0),
        "truncated_responses": int(usage_tracker.get("truncated_responses") or 0),
    }
