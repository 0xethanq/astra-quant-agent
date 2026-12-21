"""投委会席位历史战绩与胜率归因统计（无副作用纯数据处理）。

本模块职责：
1. 聚合交易台账 (trading_ledger.json) 与决策历史 (ai_brain_history.json)；
2. 依据 adopted_role / council_adopted 溯源各席位被采纳方案的带单战绩；
3. 输出各席位的采纳频次、平仓胜率、累计 PnL 与盈利因子，为动态调权与管理后台提供客观支撑。
"""
from __future__ import annotations

import json
import logging

_logger = logging.getLogger(__name__)
from pathlib import Path
from typing import Any, Dict, List, Optional

__all__ = [
    "compute_council_seat_performance",
    "compute_dynamic_seat_weights",
    "format_seat_scorecard",
]

#: 内置席位默认列表
BUILTIN_SEATS = ["trader_trend", "trader_momentum", "trader_quant", "cio"]


def _default_seat_stat(role_id: str) -> Dict[str, Any]:
    return {
        "role_id": role_id,
        "adopted_count": 0,
        "total_trades": 0,
        "win_trades": 0,
        "loss_trades": 0,
        "win_rate": 0.0,
        "total_pnl_usdt": 0.0,
        "gross_profit": 0.0,
        "gross_loss": 0.0,
        "profit_factor": 0.0,
    }


def compute_council_seat_performance(data_dir: Optional[Path | str] = None) -> Dict[str, Any]:
    """计算各投委会席位的实盘战绩与带单盈亏统计。

    零抛异常设计：任何文件损坏或缺失均自动兜底返回初始统计。
    """
    if data_dir is None:
        base_dir = Path("data")
    else:
        base_dir = Path(data_dir)

    seat_stats: Dict[str, Dict[str, Any]] = {
        sid: _default_seat_stat(sid) for sid in BUILTIN_SEATS
    }

    # 1. 从决策历史中统计 adopted_count 采纳频次
    history_file = base_dir / "ai_brain_history.json"
    if history_file.is_file():
        try:
            with open(history_file, "r", encoding="utf-8") as f:
                history_data = json.load(f)
            if isinstance(history_data, list):
                for cycle in history_data:
                    if not isinstance(cycle, dict):
                        continue
                    # 统计 top_opportunities 中的 council_adopted
                    top_ops = cycle.get("top_opportunities") or []
                    for op in top_ops:
                        if isinstance(op, dict):
                            adopted = str(op.get("council_adopted") or "").strip()
                            if adopted and adopted not in {"REJECT_ALL", "None", "none"}:
                                if adopted not in seat_stats:
                                    seat_stats[adopted] = _default_seat_stat(adopted)
                                seat_stats[adopted]["adopted_count"] += 1
        except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
            _logger.debug("Skipped ai_brain_history in council attribution: %s", exc)

    # 2. 从实盘交易台账中统计平仓订单的盈亏与胜率
    ledger_candidates = [
        base_dir / "trading_ledger.json",
        base_dir / "full_ledger.json",
    ]
    ledger_entries: List[Dict[str, Any]] = []
    for cand in ledger_candidates:
        if cand.is_file():
            try:
                with open(cand, "r", encoding="utf-8") as f:
                    content = json.load(f)
                if isinstance(content, list):
                    ledger_entries = content
                    break
                elif isinstance(content, dict) and "trades" in content and isinstance(content["trades"], list):
                    ledger_entries = content["trades"]
                    break
            except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
                _logger.debug("Skipped ledger candidate %s in attribution: %s", cand.name, exc)
                continue

    total_council_trades = 0
    total_council_pnl = 0.0

    for trade in ledger_entries:
        if not isinstance(trade, dict):
            continue

        # 检查是否有关联的投委会采纳席位
        c_meta = trade.get("council")
        adopted_role: Optional[str] = None
        if isinstance(c_meta, dict):
            adopted_role = c_meta.get("adopted_role")
        if not adopted_role:
            adopted_role = trade.get("adopted_role")

        if not adopted_role or str(adopted_role).strip() in {"", "None", "REJECT_ALL", "none"}:
            continue

        adopted_role = str(adopted_role).strip()
        if adopted_role not in seat_stats:
            seat_stats[adopted_role] = _default_seat_stat(adopted_role)

        # 提取净盈亏 (net_pnl 或 pnl)
        pnl = trade.get("net_pnl")
        if pnl is None:
            pnl = trade.get("pnl")
        if pnl is None:
            continue

        try:
            pnl_val = float(pnl)
        except (ValueError, TypeError) as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            continue

        stat = seat_stats[adopted_role]
        stat["total_trades"] += 1
        stat["total_pnl_usdt"] = round(stat["total_pnl_usdt"] + pnl_val, 2)
        total_council_trades += 1
        total_council_pnl = round(total_council_pnl + pnl_val, 2)

        regime = str(trade.get("market_regime") or "").strip().upper()
        if regime:
            reg_map = stat.setdefault("by_regime", {})
            rs = reg_map.setdefault(regime, {"trades": 0, "wins": 0, "pnl_usdt": 0.0})
            rs["trades"] += 1
            rs["pnl_usdt"] = round(rs["pnl_usdt"] + pnl_val, 2)
            if pnl_val > 0.0001:
                rs["wins"] += 1

        if pnl_val > 0.0001:
            stat["win_trades"] += 1
            stat["gross_profit"] = round(stat["gross_profit"] + pnl_val, 2)
        else:
            stat["loss_trades"] += 1
            stat["gross_loss"] = round(stat["gross_loss"] + abs(pnl_val), 2)

    # 2b. 反事实回溯：评估过往历史中未被采纳提案，与同周期之后真实闭单/下周期价格对比
    cf_eval: Dict[str, Dict[str, float]] = {}
    if history_file.is_file():
        try:
            with open(history_file, "r", encoding="utf-8") as fh:
                hist_cycles = json.load(fh)
            if isinstance(hist_cycles, list):
                # Production ai_brain_history.json is newest-first (descending ISO time); normalize to oldest-first.
                ordered_cycles = list(hist_cycles)
                if len(ordered_cycles) >= 2 and isinstance(ordered_cycles[0], dict) and isinstance(ordered_cycles[-1], dict):
                    t_first = str(ordered_cycles[0].get("time") or "").strip()
                    t_last = str(ordered_cycles[-1].get("time") or "").strip()
                    if t_first and t_last and t_first > t_last:
                        ordered_cycles.reverse()
                for c_idx in range(len(ordered_cycles) - 1):
                    cur_c = ordered_cycles[c_idx]
                    nxt_c = ordered_cycles[c_idx + 1]
                    if not isinstance(cur_c, dict) or not isinstance(nxt_c, dict):
                        continue
                    tr = (cur_c.get("council_transcript") or {})
                    advisors = tr.get("advisors") or {}
                    cons_sym = ((tr.get("consensus_metrics") or {}).get("by_symbol") or {})
                    nxt_prices = {}
                    for op in nxt_c.get("top_opportunities") or []:
                        if isinstance(op, dict) and op.get("instId") and op.get("price"):
                            try:
                                nxt_prices[str(op["instId"])] = float(op["price"])
                            except (TypeError, ValueError) as exc:
                                _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
                    for op in cur_c.get("top_opportunities") or []:
                        if not isinstance(op, dict):
                            continue
                        inst = str(op.get("instId") or "")
                        adopted = str(op.get("council_adopted") or "")
                        try:
                            cur_px = float(op.get("price") or 0.0)
                        except (TypeError, ValueError):
                            cur_px = 0.0
                        nxt_px = nxt_prices.get(inst, 0.0)
                        if cur_px <= 0 or nxt_px <= 0:
                            continue
                        ret_pct = (nxt_px - cur_px) / cur_px * 100.0
                        for sd in (cons_sym.get(inst) or {}).get("seat_details") or []:
                            rid = str(sd.get("role_id") or "")
                            act = str(sd.get("action") or "")
                            if not rid or rid == adopted or rid not in seat_stats or act not in ("BUY_LONG", "SELL_SHORT"):
                                continue
                            sign = 1.0 if act == "BUY_LONG" else -1.0
                            cf = cf_eval.setdefault(rid, {"samples": 0.0, "wins": 0.0, "ret_sum": 0.0})
                            cf["samples"] += 1.0
                            cf_ret = sign * ret_pct
                            cf["ret_sum"] += cf_ret
                            if cf_ret > 0.0:
                                cf["wins"] += 1.0
                    _ = advisors
        except (TypeError, ValueError, ZeroDivisionError) as exc:
            _logger.debug("Skipped counterfactual summary for trade: %s", exc)

    # 3. 计算胜率与 Profit Factor + 反事实摘要
    for sid, stat in seat_stats.items():
        tt = stat["total_trades"]
        if tt > 0:
            stat["win_rate"] = round((stat["win_trades"] / tt) * 100.0, 1)
            gl = stat["gross_loss"]
            if gl > 0:
                stat["profit_factor"] = round(stat["gross_profit"] / gl, 2)
            else:
                stat["profit_factor"] = round(stat["gross_profit"], 2) if stat["gross_profit"] > 0 else 0.0
        if sid in cf_eval and cf_eval[sid]["samples"] > 0:
            c = cf_eval[sid]
            stat["counterfactual"] = {
                "samples": int(c["samples"]),
                "hit_rate_pct": round(c["wins"] / c["samples"] * 100.0, 1),
                "avg_fwd_ret_pct": round(c["ret_sum"] / c["samples"], 3),
            }

    recommended_weights = compute_dynamic_seat_weights(seat_stats)

    return {
        "roles": seat_stats,
        "recommended_weights": recommended_weights,
        "total_council_trades": total_council_trades,
        "total_council_pnl_usdt": round(total_council_pnl, 2),
    }


def compute_dynamic_seat_weights(
    seat_stats: Dict[str, Dict[str, Any]],
    *,
    min_weight: float = 0.15,
    max_weight: float = 0.55,
    prior_trades: float = 10.0,
) -> Dict[str, float]:
    """根据各顾问席位历史平仓胜率、盈利因子与样本衰减平滑更新动态权重（归一化且带边界）。"""
    advisors = {
        sid: st for sid, st in (seat_stats or {}).items()
        if sid != "cio" and isinstance(st, dict)
    }
    if not advisors:
        return {}
    raw_scores: Dict[str, float] = {}
    for sid, st in advisors.items():
        n = float(st.get("total_trades") or 0.0)
        wr = float(st.get("win_rate") or 50.0) / 100.0
        pf = min(3.0, max(0.3, float(st.get("profit_factor") or 1.0)))
        perf = max(0.35, min(2.0, (0.5 * wr + 0.5 * min(1.0, pf / 2.0)) * 1.4))
        shrunk = (prior_trades * 1.0 + n * perf) / (prior_trades + n)
        raw_scores[sid] = shrunk

    tot = sum(raw_scores.values()) or 1.0
    weights = {k: max(min_weight, min(max_weight, v / tot)) for k, v in raw_scores.items()}
    norm_tot = sum(weights.values()) or 1.0
    return {k: round(v / norm_tot, 4) for k, v in weights.items()}


def format_seat_scorecard(perf: Dict[str, Any]) -> str:
    """将各席位实盘与反事实历史战绩渲染成 CIO 参考表。"""
    roles = (perf or {}).get("roles") or {}
    rec_w = (perf or {}).get("recommended_weights") or {}
    lines = ["【席位历史战绩与动态推荐权重 Scorecard】"]
    any_data = False
    for sid, st in roles.items():
        if sid == "cio" or not isinstance(st, dict):
            continue
        tt = int(st.get("total_trades") or 0)
        cf = st.get("counterfactual")
        if tt == 0 and not cf:
            continue
        any_data = True
        w = rec_w.get(sid, "--")
        cf_s = f" | 反事实未采纳命中={cf['hit_rate_pct']}%({cf['samples']}次)" if isinstance(cf, dict) else ""
        lines.append(
            f"- {sid}: 实盘 {tt}笔, 胜率={st.get('win_rate', 0)}%, PF={st.get('profit_factor', 0)}, "
            f"净PnL={st.get('total_pnl_usdt', 0):+.1f}U | 建议权重={w}{cf_s}"
        )
    return "\n".join(lines) if any_data else ""
