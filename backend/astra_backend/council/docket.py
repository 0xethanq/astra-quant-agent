"""Compile trading proposals, critiques, consensus and seat scorecards."""
from __future__ import annotations

import logging

_logger = logging.getLogger(__name__)


def compile_docket(
    *,
    trader_keys,
    trader_proposals,
    roles,
    consensus_mode,
    trader_critiques,
    trader_debates,
):
    # Compile the Structured Investment Committee Docket
    transcript_blocks = []
    for k in trader_keys:
        res = trader_proposals.get(k, {})
        weight_str = f" [绩效权重: {res.get('weight', 1.0)}]" if res.get("weight") is not None else ""
        p_id = res.get("proposal_id", f"{k}_prop")
        transcript_blocks.append(
            f"=== 【{res.get('role_name', k)}】实操审查与作战提案 [提案标识: {p_id}]（模型：{res.get('model_used', 'default')}"
            f"{'（⚠ 席位绑定模型未登记，本席由主脑代答）' if res.get('model_fallback') else ''}{weight_str}）===\n"
            f"{res.get('content', '（该交易员本轮未提交有效提案）')}\n"
        )
    compiled_proposals = "\n".join(transcript_blocks) if transcript_blocks else "（无其他交易员提交方案，首席投资官独立决策）"

    # 计算量化共识度矩阵
    try:
        from astra_backend.council.consensus import calculate_council_consensus, format_consensus_docket
        consensus_data = calculate_council_consensus(trader_proposals, roles)
        consensus_docket = format_consensus_docket(consensus_data)
    except Exception as exc:
        consensus_data = {"by_symbol": {}, "error": str(exc)}
        consensus_docket = f"【量化共识度矩阵计算异常】: {exc}"

    if consensus_mode == "cross_examination" and trader_critiques:
        critique_blocks = []
        for k in trader_keys:
            c_res = trader_critiques.get(k, {})
            critique_blocks.append(
                f"=== 【{c_res.get('role_name', k)}】针对同行方案的交叉漏洞质询 ===\n"
                f"{c_res.get('content', '（该交易员未提交质询）')}\n"
            )
        compiled_critiques = "\n".join(critique_blocks)
        docket_content = (
            f"【第一轮：各交易员独立作战提案卷宗】\n{compiled_proposals}\n\n"
            f"====================================================\n"
            f"【第二轮：同行方案交叉漏洞质询与攻防辩论】\n{compiled_critiques}\n\n"
            f"{consensus_docket}"
        )
    elif consensus_mode == "debate" and trader_debates:
        debate_blocks = []
        for k in trader_keys:
            d_res = trader_debates.get(k, {})
            debate_blocks.append(
                f"=== 【{d_res.get('role_name', k)}】针对争议标的的对抗攻防辩论 ===\n"
                f"{d_res.get('content', '（该交易员未提交对抗辩论）')}\n"
            )
        compiled_debates = "\n".join(debate_blocks)
        docket_content = (
            f"【第一轮：各交易员独立作战提案卷宗】\n{compiled_proposals}\n\n"
            f"====================================================\n"
            f"【第二轮：核心争议标的靶向红蓝对抗辩论】\n{compiled_debates}\n\n"
            f"{consensus_docket}"
        )
    else:
        docket_content = (
            f"【交易员实战作战提案卷宗】\n{compiled_proposals}\n\n"
            f"{consensus_docket}"
        )

    try:
        from astra_backend.config import resolve_data_dir
        from astra_backend.council.attribution import compute_council_seat_performance, format_seat_scorecard
        _data_root = resolve_data_dir()
        _scorecard = format_seat_scorecard(compute_council_seat_performance(_data_root))
        if _scorecard:
            docket_content = f"{docket_content}\n\n{_scorecard}"
    except Exception as exc:
        _logger.debug("Council seat scorecard unavailable: %s", exc)
    return docket_content, consensus_data
