"""Risk config, instrument pool, trading session & order mode proposal builders."""
from __future__ import annotations

import logging

_logger = logging.getLogger(__name__)
import uuid
from typing import Any, Dict, List

from astra_backend import dependencies as deps


def _item_id() -> str:
    return f"item_{uuid.uuid4().hex[:10]}"


def _propose_risk_update(args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend import risk_config
    from scripts.trader.confidence_sizing import confidence_tier_plan, describe_tier

    suite_id = str(args.get("suite_id") or "").strip()
    values = args.get("values") if isinstance(args.get("values"), dict) else {}
    reason = str(args.get("reason") or "").strip()

    merged: Dict[str, Any] = {}
    if suite_id:
        merged.update(risk_config.suite_values(suite_id))
    merged.update(values)
    if not merged:
        raise ValueError("未提供任何需要修改的风控参数或预设套件")

    normalized_str = risk_config.normalize(merged)
    before = risk_config.current_values()
    schema_by_key = {p["key"]: p for p in risk_config.schema().get("params") or []}

    diffs: List[Dict[str, Any]] = []
    parsed_updates: Dict[str, float | int] = {}
    for key, raw_str in normalized_str.items():
        p_meta = schema_by_key.get(key, {})
        val: float | int = int(float(raw_str)) if p_meta.get("type") == "int" else float(raw_str)
        prev = before.get(key)
        if prev is None or abs(float(prev) - float(val)) > 1e-9:
            parsed_updates[key] = val
            scale = float(p_meta.get("display_scale") or 1)
            unit = str(p_meta.get("unit") or "")
            diffs.append({
                "field": key,
                "label": str(p_meta.get("label") or key),
                "before": f"{round(float(prev) * scale, 4):g}{unit}" if prev is not None else "—",
                "after": f"{round(float(val) * scale, 4):g}{unit}",
            })

    suite_mode = risk_config.suite_order_mode(suite_id)
    if suite_mode:
        from astra_backend.config import settings

        if suite_mode == settings.order_mode:
            suite_mode = None
        else:
            diffs.append({"field": "ASTRA_ORDER_MODE", "label": "委托订单模式",
                          "before": settings.order_mode, "after": suite_mode})
    if not diffs:
        raise ValueError("目标风控参数与当前生效值完全一致，无需产生变更")

    high_risk = risk_config.high_risk_changes(parsed_updates)
    phrase = ""
    phrase_reason = ""
    warnings: List[str] = []
    candidate = {**before, **parsed_updates}
    old_plan, new_plan = confidence_tier_plan(before), confidence_tier_plan(candidate)
    if old_plan != new_plan:
        for prefix, plan in (("当前", old_plan), ("拟生效", new_plan)):
            warnings.append(f"{prefix}分档 · " + ("；".join(map(describe_tier, plan)) if plan else "关闭"))
    if {"ASTRA_MACRO_COUNTER_MIN_CONFIDENCE", "ASTRA_COUNTER_4H_MIN_CONFIDENCE",
        "ASTRA_MIN_ENTRY_CONFIDENCE", "ASTRA_MACRO_COUNTER_FILTER"} & parsed_updates.keys():
        effective = risk_config.macro_counter_min_confidence(candidate)
        if candidate["ASTRA_MACRO_COUNTER_FILTER"]:
            warnings.append(f"模拟盘和实盘共用。顺标的逆大盘首开生效门槛为 {effective:g}%。")
        else:
            warnings.append("模拟盘和实盘共用。大盘逆势过滤关闭。")
    if high_risk:
        phrase = risk_config.HIGH_RISK_PHRASE
        phrase_reason = "；".join(
            f"{i['label']} = {i['value'] * 100 if 'RATIO' in i['key'] else i['value']:g}"
            f"（极端阈值 {i['threshold'] * 100 if 'RATIO' in i['key'] else i['threshold']:g}）"
            for i in high_risk
        )
        warnings.append(f"命中极端风控区间，应用时需逐字确认：{phrase}")

    # 自动预验证：纯内存执行前后风控一致性冲突差分（绝不落盘）
    precheck: Dict[str, Any] = {
        "kind": "risk_audit",
        "status": "warn" if high_risk else "pass",
        "before_issues": 0,
        "after_issues": 0,
        "new_issues": [],
        "resolved_issues": [],
        "high_risk_count": len(high_risk),
    }
    try:
        from astra_backend.config import settings as _cfg_settings

        eff_order_mode = suite_mode or getattr(_cfg_settings, "order_mode", "limit")
        audit_before = risk_config.audit_risk_consistency(before, order_mode=getattr(_cfg_settings, "order_mode", "limit"))
        audit_after = risk_config.audit_risk_consistency(candidate, order_mode=eff_order_mode)
        b_issues = [x for x in (audit_before.get("issues") or []) if isinstance(x, dict)]
        a_issues = [x for x in (audit_after.get("issues") or []) if isinstance(x, dict)]
        b_codes = {str(x.get("code") or x.get("title") or "") for x in b_issues}
        a_codes = {str(x.get("code") or x.get("title") or "") for x in a_issues}
        new_issues = [
            {
                "code": str(x.get("code") or ""),
                "severity": str(x.get("severity") or "warning"),
                "title": str(x.get("title") or x.get("code") or ""),
                "detail": str(x.get("detail") or ""),
            }
            for x in a_issues
            if str(x.get("code") or x.get("title") or "") not in b_codes
        ]
        resolved_issues = [
            str(x.get("title") or x.get("code") or "")
            for x in b_issues
            if str(x.get("code") or x.get("title") or "") not in a_codes
        ]
        has_new_crit = any(i["severity"] in ("critical", "error") for i in new_issues)
        precheck.update({
            "before_issues": len(b_issues),
            "after_issues": len(a_issues),
            "new_issues": new_issues,
            "resolved_issues": resolved_issues,
            "status": "block_advised" if has_new_crit else ("warn" if (new_issues or high_risk) else "pass"),
        })
        for ni in new_issues:
            warnings.append(f"预检发现新增风控冲突 [{ni['severity']}]：{ni['title']}")
    except Exception as exc:
        _logger.debug("Risk proposal conflict precheck skipped: %s", exc)

    title = f"应用风控套件「{suite_id}」" if suite_id and not values else f"调整 {len(diffs)} 项风控参数"
    return {
        "id": _item_id(),
        "domain": "risk",
        "action": "update",
        "title": title,
        "reason": reason,
        "payload": {"suite_id": suite_id or None, "values": parsed_updates,
                    **({"order_mode": suite_mode} if suite_mode else {})},
        "diff_type": "kv",
        "diff": diffs,
        "warnings": warnings,
        "precheck": precheck,
        "high_risk": bool(high_risk),
        "required_phrase": phrase,
        "required_phrase_reason": phrase_reason,
    }


def _propose_risk_reset(args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend import risk_config
    from scripts.risk_constants import DEFAULTS

    reason = str(args.get("reason") or "").strip()
    before = risk_config.current_values()
    schema_by_key = {p["key"]: p for p in risk_config.schema().get("params") or []}
    diffs = []
    for k, default_v in DEFAULTS.items():
        if abs(float(before.get(k, default_v)) - float(default_v)) > 1e-9:
            p_meta = schema_by_key.get(k, {})
            scale = float(p_meta.get("display_scale") or 1)
            unit = str(p_meta.get("unit") or "")
            diffs.append({
                "field": k,
                "label": str(p_meta.get("label") or k),
                "before": f"{round(float(before[k]) * scale, 4):g}{unit}",
                "after": f"{round(float(default_v) * scale, 4):g}{unit}",
            })
    if not diffs:
        raise ValueError("当前所有风控参数已是出厂基线默认值，无需重置")
    return {
        "id": _item_id(),
        "domain": "risk",
        "action": "reset",
        "title": f"重置 {len(diffs)} 项自定义风控为出厂基线",
        "reason": reason,
        "payload": {},
        "diff_type": "kv",
        "diff": diffs,
        "warnings": ["该操作将清除所有自定义风控覆盖值并回退代码基线"],
        "high_risk": True,
        "required_phrase": "RESET RISK",
        "required_phrase_reason": "清除全部自定义风控参数覆盖值",
    }



def pool_candidate(inst_id: str) -> Dict[str, Any]:
    """Resolve the current site's native contract before proposing or applying an addition."""
    from astra_backend.editions import get_edition
    from astra_backend.exchanges.registry import get_adapter
    from scripts.instrument_pool import from_exchange_spec, from_okx_instrument

    ed = get_edition()
    if not ed.is_valid_symbol(inst_id):
        raise ValueError("合约标识与当前交易所不匹配")
    try:
        if ed.venue == "okx":
            matches = deps.okx.instruments("SWAP", inst_id)
            raw = matches[0] if matches else {}
            if raw.get("instId") == inst_id and raw.get("settleCcy") == "USDT" and raw.get("state") == "live":
                return from_okx_instrument(raw)
        else:
            adapter = get_adapter(ed.venue, deps.settings.okx_environment)
            spec = adapter.fetch_instrument_spec(inst_id, refresh=True)
            if spec and spec.venue == ed.venue and spec.inst_id == inst_id and spec.status == "trading":
                return from_exchange_spec(spec)
    except Exception as exc:
        raise ValueError("交易所合约校验失败") from exc
    raise ValueError(f"{inst_id} 不是当前交易所在线可交易的 USDT 永续合约")


def _propose_instrument_change(args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend.editions import get_edition
    from astra_backend.routers.risk import _holdings_report
    from scripts.instrument_pool import load_instruments

    action = str(args.get("action") or "").strip().lower()
    inst_id = str(args.get("inst_id") or "").strip().upper()
    reason = str(args.get("reason") or "").strip()
    ed = get_edition()
    if not ed.is_valid_symbol(inst_id):
        raise ValueError(f"仅支持标准 {ed.display_name} USDT 永续合约标识（如 {ed.format_symbol('SOL')}）")

    pool = load_instruments()
    if action == "add":
        if any(row.get("instId") == inst_id for row in pool):
            raise ValueError(f"{inst_id} 已在交易标的池中")
        if len(pool) >= deps.MAX_POOL_SIZE:
            raise ValueError(f"交易池已达上限 {deps.MAX_POOL_SIZE} 个币种")
        item = pool_candidate(inst_id)
        return {
            "id": _item_id(),
            "domain": "instrument",
            "action": "add",
            "title": f"新增交易标的：{inst_id}",
            "reason": reason,
            "payload": {"inst_id": inst_id, "item": item},
            "diff_type": "kv",
            "diff": [
                {"field": "instId", "label": "新增标的", "before": "未收录", "after": f"{inst_id} ({item.get('tier')}, max {item.get('max_leverage')}x)"},
            ],
            "warnings": [],
            "high_risk": False,
            "required_phrase": "",
            "required_phrase_reason": "",
        }

    if action == "remove":
        btc_sym = ed.btc_symbol
        if inst_id in {btc_sym, "BTC-USDT-SWAP"}:
            raise ValueError(f"{btc_sym} 是全局黑天鹅基准，禁止删除")
        if len(pool) <= deps.MIN_POOL_SIZE:
            raise ValueError(f"交易池至少保留 {deps.MIN_POOL_SIZE} 个币种")
        if not any(row.get("instId") == inst_id for row in pool):
            raise ValueError(f"{inst_id} 不在当前交易池中")
        trackers = deps.read_json("position_trackers.json", {})
        if not isinstance(trackers, dict):
            trackers = {}
        report = _holdings_report(inst_id, trackers)
        if report["tracker_keys"] or report["held_live"] or report["holdings_unknown"]:
            raise ValueError(
                f"Fail-Closed 拒绝移除 {inst_id}："
                f"{report['holdings_unknown'] or '存在持仓或追踪记录，删除后将失去风控接管'}"
            )
        from scripts import okx_rest

        try:
            pending = okx_rest.pending_orders(inst_id=inst_id)
        except Exception as exc:
            raise ValueError("无法核实挂单状态，禁止移除") from exc
        if not isinstance(pending, list) or pending:
            raise ValueError("存在挂单或无法核实挂单状态，禁止移除")
        return {
            "id": _item_id(),
            "domain": "instrument",
            "action": "remove",
            "title": f"从交易池移除：{inst_id}",
            "reason": reason,
            "payload": {"inst_id": inst_id},
            "diff_type": "kv",
            "diff": [{"field": "instId", "label": "移除标的", "before": f"{inst_id}（池内）", "after": "移出交易池"}],
            "warnings": ["移除后交易引擎将停止扫描与开仓该标的"],
            "high_risk": True,
            "required_phrase": f"REMOVE {inst_id}",
            "required_phrase_reason": f"确认从交易池移除 {inst_id}",
        }

    raise ValueError(f"不支持的标的池操作：{action}（仅支持 add / remove）")


def _propose_trading_session_update(args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend.trading_session_store import load_trading_session
    from scripts.trader.session import normalize_session

    cur, _ = normalize_session(load_trading_session())
    raw_next = {
        "enabled": bool(args.get("enabled")) if args.get("enabled") is not None else cur.get("enabled", False),
        "mode_outside": args.get("mode_outside") or cur.get("mode_outside", "manage_only"),
        "timezone": cur.get("timezone", "Asia/Shanghai"),
        "windows": args.get("windows") if args.get("windows") is not None else cur.get("windows", []),
    }
    nxt, errors = normalize_session(raw_next)
    if errors:
        raise ValueError("；".join(errors))
    if nxt == cur:
        raise ValueError("交易时段配置与当前一致，无变更")
    return {
        "id": _item_id(),
        "domain": "trading_session",
        "action": "update",
        "title": "调整允许开仓的交易时段窗口",
        "reason": str(args.get("reason") or "").strip(),
        "payload": nxt,
        "diff_type": "kv",
        "diff": [
            {"field": "enabled", "label": "时段闸门开关", "before": str(cur["enabled"]), "after": str(nxt["enabled"])},
            {"field": "mode_outside", "label": "窗口外模式", "before": str(cur["mode_outside"]), "after": str(nxt["mode_outside"])},
            {"field": "windows", "label": "允许时段列表", "before": str(cur["windows"]), "after": str(nxt["windows"])},
        ],
        "warnings": [],
        "high_risk": False,
        "required_phrase": "",
        "required_phrase_reason": "",
    }



def _propose_order_mode_update(args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend.config import resolve_order_mode

    target = str(args.get("order_mode") or "").strip().lower()
    if target not in {"limit", "market", "smart"}:
        raise ValueError(f"不支持的委托订单模式：{target}（允许 limit / market / smart）")
    current = resolve_order_mode()
    if current == target:
        raise ValueError(f"当前委托订单模式已为 {current}，无需重复修改")
    labels = {
        "limit": "限价单 (limit)",
        "market": "市价单 (market)",
        "smart": "智能自适应 (smart)",
    }
    return {
        "id": _item_id(),
        "domain": "order_mode",
        "action": "update",
        "title": f"切换委托订单模式为 {labels[target]}",
        "reason": str(args.get("reason") or "").strip(),
        "payload": {"order_mode": target},
        "diff_type": "kv",
        "diff": [
            {"field": "ASTRA_ORDER_MODE", "label": "委托订单模式", "before": labels.get(current, current), "after": labels[target]},
        ],
        "warnings": ["smart 模式根据偏离程度自动选择市价或限价委托"] if target == "smart" else [],
        "high_risk": False,
        "required_phrase": "",
        "required_phrase_reason": "",
    }

