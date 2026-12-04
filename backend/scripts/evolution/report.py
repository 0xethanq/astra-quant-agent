"""自进化报告载荷装配。

将自进化复盘结果、心法健康度与证据链审计汇总为前后端约定的结构化报告字典，
其中 `insights` 与 `diagnosis_insights` 为历史并存别名字段。
"""


def _pct(numerator, denominator) -> float:
    """百分比（分母 0 ⇒ 0.0；分子大于分母时**封顶 100**）。

    封顶不是多余的：`snapshot_audit` 来自旁车/历史载荷，一旦计数自相矛盾
    （分子 > 分母），前端会显示"覆盖率 250%"这种自毁可信度的数字。
    宁可封顶到一个诚实的 100%，也不让页面出现不可能的读数。
    """
    try:
        denominator = int(denominator or 0)
        if denominator <= 0:
            return 0.0
        ratio = int(numerator or 0) / denominator * 100.0
        return round(min(ratio, 100.0), 1)
    except (TypeError, ValueError):
        return 0.0


def derive_evidence_coverage(snapshot_audit) -> tuple:
    """从 `snapshot_audit` 派生 `(entry_coverage_pct, exit_coverage_pct, gap_reasons)`。"""
    audit = snapshot_audit if isinstance(snapshot_audit, dict) else {}
    total = int(audit.get("total") or 0)
    present = int(audit.get("entry_snapshot_present") or 0)
    observable = int(audit.get("math_observable") or 0)
    exit_mechanism = int(audit.get("exit_mechanism") or 0)
    exit_inferred = int(audit.get("exit_inferred") or 0)
    exit_unlabeled = int(audit.get("exit_unlabeled") or 0)

    gaps = []
    if total <= 0:
        gaps.append("暂无平仓样本：证据链健康度不可评估")
    else:
        if observable == 0:
            if present:
                gaps.append(f"梯队因子可观测 0/{total}：快照虽非空但只有价格类观测，"
                            "18 个梯队因子一个都读不到（旧格式快照）")
            else:
                gaps.append(f"梯队因子可观测 0/{total}：平仓行完全没有开仓现场快照，"
                            "逐标的/逐因子归因只能靠价格")
        elif observable < total:
            gaps.append(f"梯队因子可观测 {observable}/{total}：仍有行缺现场，追赶期数据不齐")
        if exit_unlabeled:
            gaps.append(f"离场原因未标记 {exit_unlabeled}/{total}：属证据链改造前的历史行，"
                        "只能读 `exit_reason` 散文")
        if exit_inferred:
            gaps.append(f"离场原因属**推断** {exit_inferred}/{total}"
                        "（交易所侧 clOrdId/金额启发式）：不可当作机制事实引用")
        if exit_mechanism == 0 and (exit_inferred or exit_unlabeled):
            gaps.append("尚无一行离场原因来自**机制确认**：离场质量分析（回吐/效率）暂不可信")

    return _pct(observable, total), _pct(exit_mechanism, total), gaps


def build_evolution_report(*,
        actions_taken,
        change_status,
        insights,
        ledger_revision,
        llm_review,
        long_term_memory,
        preserve_existing_memory,
        profit_factor,
        retired_lessons,
        snapshot_audit,
        timestamp_str,
        total_trades,
        win_rate):
    report_payload = {
        "timestamp": timestamp_str,
        "ledger_revision": ledger_revision,
        "total_trades": total_trades,
        "win_rate": win_rate,
        "profit_factor": profit_factor,
        "mode": "ASTRA Native Heuristic Memory (启发式长期记忆)",
        "change_status": change_status,
        "retired_lessons": retired_lessons,
        "retired_count": len(retired_lessons),
        "memory_preserved": preserve_existing_memory,
        "insights": insights,
        "diagnosis_insights": insights,
        "memory_overwrites_reason": llm_review.get("memory_overwrites_reason", ""),
        "actions_taken": actions_taken,
        "core_lessons": long_term_memory,
        "snapshot_audit": snapshot_audit,
        "llm_error": str(llm_review.get("__llm_error__") or ""),
    }
    # 由 snapshot_audit 派生开仓/离场侧证据链健康度指标
    _entry_cov, _exit_cov, _gaps = derive_evidence_coverage(snapshot_audit)
    report_payload["evidence_coverage_pct"] = _entry_cov
    report_payload["exit_cause_coverage_pct"] = _exit_cov
    report_payload["evidence_gap_reasons"] = _gaps
    return report_payload
