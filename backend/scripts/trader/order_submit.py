"""受保护限价单提交（唯一落单主路径，依赖由门面调用期同名注入）。"""
from __future__ import annotations

import hashlib
import inspect
import os
import time
import urllib.error
from typing import Any, Dict, Optional, Tuple

from astra_backend.execution.cooldowns import recent_reentry_stops
from astra_backend.math_utils import safe_float
from scripts.brain.entry_watches import watch_price_ok
from scripts.factors.range_repricing import RANGE_PLAYBOOK, range_bracket_reason, range_price_valid, range_setup_fresh
from scripts.trader.order_execution import order_execution_fields
from scripts.trader.scenario_exit import breakout_boundary_valid


def make_client_order_id(
    venue: str,
    *,
    cycle_id: str = "",
    inst_id: str = "",
    side: str = "",
    intent_id: str = "",
) -> str:
    """Build deterministic, venue-compliant client order ID for idempotent retries."""
    raw = f"{cycle_id}|{inst_id}|{side}|{intent_id}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    if str(venue or "").strip().lower() == "gate":
        return f"t-aq{digest}"
    return f"aq{digest}"


def _accepts_kwarg(fn: Any, kw: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return kw in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


def _is_ambiguous_transport_error(exc: Exception) -> bool:
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, urllib.error.HTTPError):
            return cur.code in {500, 502, 503, 504}
        if isinstance(cur, (TimeoutError, ConnectionError, urllib.error.URLError)):
            return True
        if getattr(cur, "status", 0) in {500, 502, 503, 504}:
            return True
        if str(getattr(cur, "code", "")).lower() in {"network", "-1006", "-1007"}:
            return True
        cur = cur.__cause__ or cur.__context__
    msg = str(exc or "").lower()
    if any(tok in msg for tok in ("scode", "invalid", "insufficient", "400 ", "510")):
        return False
    return any(
        tok in msg
        for tok in (
            "timeout", "timed out", "connection reset", "remote end closed",
            "remotedisconnected", "incompleteread", "ssleoferror",
            "brokenpipeerror", "broken pipe", "connectionabortederror",
            "-1006", "-1007", "http 500", "http 502", "http 503", "http 504",
            "http error 500", "http error 502", "http error 503", "http error 504",
            "502 bad gateway", "503 service", "504 gateway",
        )
    )


def _is_valid_recovered_order(row: Any) -> bool:
    if not isinstance(row, dict):
        return False
    oid = row.get("ordId") or row.get("orderId")
    if not isinstance(oid, (str, int)) or not str(oid).strip():
        return False
    st = str(row.get("state") or "").strip().lower()
    return st not in {"canceled", "cancelled", "rejected", "expired"}


def _shared_venue_entry_gate(*, venue: str, asset: str, action: str,
                             margin_unclamped: float, leverage: float,
                             confidence: float, current_environment) -> Tuple[bool, str]:
    """执行入场前场所敞口与持仓模式检查；校验依赖或核算异常时按 fail-closed 拒单。"""
    target = str(venue or "").strip().lower()
    try:
        from astra_backend.execution import check_total_exposure as _check_exposure
        from astra_backend.execution.venue_gate import venue_entry_gate
        from astra_backend.exchanges.registry import get_adapter
    except Exception as exc:                                    # pragma: no cover
        return False, f"入场闸门不可用（fail-closed 拒单）: {exc}"

    env_name = str(getattr(current_environment(), "mode", "") or "") or None
    try:
        ad = get_adapter(target, environment=env_name)
    except Exception as exc:
        return False, f"入场闸门适配器不可用（fail-closed 拒单）: {exc}"
    if ad is None:
        return False, f"入场闸门适配器不可用（fail-closed 拒单）: {target}"

    caps = getattr(ad, "capabilities", None)
    declared = tuple(getattr(caps, "position_modes", ()) or ())
    ready = tuple(getattr(caps, "entry_ready_position_modes", ()) or ())
    probe = getattr(ad, "detect_position_mode", None)
    # 只在**真的实现了只读探测**时才体检：没探测器的适配器上
    # "声明了就体检、探测不到就拒"会把该所新开仓全部停掉。
    mode_checked = bool(declared and callable(probe))

    _cache: dict = {}

    def _position_mode() -> str:
        if "m" not in _cache:
            _cache["m"] = str(probe() or "unknown").strip().lower()
        return _cache["m"]

    # 同向敞口：上限为 0 ⇒ 闸门自身短路，**不产生任何网络调用**（既有契约）。
    cap = 0.0
    try:
        try:
            from scripts.risk_constants import MAX_TOTAL_EXPOSURE_USDT as _CAP
        except ImportError:                     # scripts/ 在 sys.path 上（双拼写铁律）
            from risk_constants import MAX_TOTAL_EXPOSURE_USDT as _CAP
        cap = float(_CAP or 0.0)
    except Exception:
        cap = 0.0

    exposure_fail = None
    if cap > 0:

        def _positions_reader():
            # 敞口核算只需**本所**（OKX）持仓：登记场所集已经收敛为 `{"okx"}`，
            # 逐腿照旧打 `venue` 标签供 `check_total_exposure` 归因。
            if ad is None:
                raise RuntimeError("OKX 适配器不可用，无法读取持仓核算敞口")
            return [dict(p, venue=target) for p in (ad.positions() or [])]

        def _fail_factory(stage, detail, **extra):
            return {"stage": stage, "detail": detail,
                    "venue": str(extra.pop("venue", target) or target), **extra}

        try:
            exposure_fail = _check_exposure(
                venue=target, asset=asset, action=action, margin=margin_unclamped,
                leverage=leverage, total_exposure_cap=cap, all_positions=None,
                positions_reader=_positions_reader, fail_factory=_fail_factory)
        except Exception as exc:
            return False, f"跨所敞口不可核算（fail-closed 拒单）: {exc}"

    try:
        rejection = venue_entry_gate(
            venue=target, asset=asset,
            exposure_fail=exposure_fail,
            position_mode=_position_mode,
            declared_modes=declared, entry_ready_modes=ready,
            mode_checked=mode_checked)
    except Exception as exc:
        return False, f"入场闸门执行失败（fail-closed 拒单）: {exc}"
    if rejection is None:
        return True, ""
    return False, f"{rejection.get('stage')}: {rejection.get('detail')}"


from astra_backend.editions import EDITIONS as _EDITIONS, active_venue as _active_venue


def submit_protected_limit_order(inst_id: str, side: str, pos_side: str, size: float, price: float, tp_px: float, sl_px: float, venue_ctx: Optional[Dict[str, Any]] = None,
    *,
    confirm_signal_reservation,
    record_open_intent,
    release_signal_reservation,
    route_and_reserve_signal,
    MAX_LEVERAGE,
    MIN_LEVERAGE,
    canonical_base,
    current_environment,
    fetch_ticker,
    okx_rest,
    quantize_size,
    venue_registry,
    confirm_filled_protection=None,
    stop_cooldown_file=None) -> Tuple[bool, str]:
    """Submit a protected limit order; acceptance is not treated as a fill.

    venue_ctx carries the routing/budget reservation context when called from AI signal
    entry paths; non-AI generic callers without venue_ctx still pass through the contract
    listing gate.
    """
    env = current_environment()
    range_plan = venue_ctx.get("demo_range_plan") if isinstance(venue_ctx, dict) else None
    initial_tp_plan = venue_ctx.get("initial_tp_plan") if isinstance(venue_ctx, dict) else None
    ctx = venue_ctx if isinstance(venue_ctx, dict) else {}
    is_v2_range = ctx.get("playbook") == RANGE_PLAYBOOK and ctx.get("schema_version") == "llm_portfolio_v2"
    range_setup = (ctx.get("entry_plan") or {}).get("range_setup_15m") if is_v2_range else None
    if is_v2_range and not range_setup:
        return False, "range_missing_closed_rejection"
    if range_plan and (not env.simulated or env.mode != "demo"):
        return False, "震荡区间边缘策略仅允许在模拟盘执行"
    _reservation = None
    target_venue = _active_venue()
    if isinstance(venue_ctx, dict):
        # 垃圾数值一律视同"没给"（不许抛）—— `venue_ctx` 可能来自缓存/回填，
        # 一个 "abc" 不该让整轮下单炸掉；缺失即由下游按 0 处理（不可判定）。
        def _ctx_num(_key):
            try:
                return float(venue_ctx.get(_key) or 0.0)
            except (TypeError, ValueError):
                return 0.0

        # 决策面前置闸：选所路由与预算原子预留（按保证金/名义额口径）
        _routing = route_and_reserve_signal(
            inst_id, side, price,
            notional_usdt=_ctx_num("notional_usdt"),
            margin_usdt=_ctx_num("margin_usdt"),
            intent_id=str(venue_ctx.get("intent_id") or ""),
            leverage=_ctx_num("leverage"))
        if not _routing["ok"]:
            return False, str(_routing.get("error") or "路由拒绝")
        _reservation = _routing.get("reservation")
        # 单专版单所系统：落单场所即当前专版。
        target_venue = str(_routing.get("venue") or _active_venue()).lower()
        venue_ctx.setdefault("target_venue", target_venue)
        venue_ctx.setdefault("venue", target_venue)
    else:
        print(f"[US-003 决策面] warn {inst_id} 提交未携带 venue_ctx——"
              f"未经选所路由/预算预留，仅限非 AI 信号通用路径")

    # 合约存在性对账（listing gate）：目录缺失时 fail-open 放行，确认已下架或未上市则 fail-closed 拒单。
    # inst_id 通过 native_symbol_pure 映射为原生合约码（纯元数据，零网络请求）。
    try:
        from astra_backend.exchanges.listing import ensure_contract_listed
        native_contract = venue_registry.native_symbol_pure(
            canonical_base(inst_id), target_venue)
        _list_env = str(getattr(env, "mode", "") or ("demo" if env.simulated else "live")).lower()
        _check = ensure_contract_listed(target_venue, _list_env, native_contract)
        if not _check.ok:
            print(f"[listing gate] 拒绝下单 {inst_id}→{native_contract} ({target_venue}): {_check.reason}")
            release_signal_reservation(_reservation, "合约对账拒绝")
            return False, f"合约对账拒绝: {_check.reason}"
    except Exception as _le:
        print(f"[listing gate] warn 对账不可用，跳过（不阻塞）: {_le}")
    # Check if we are running in simulated/demo mode and price diverged significantly from demo orderbook
    effective_px = price
    effective_tp = tp_px
    effective_sl = sl_px

    # 现价单次读取，demo rescale 与幻觉锚共用——两次读可互相
    # 错位，且旧代码只有 simulated+okx 才取价，live/外所永远拿不到锚（裸奔真身）。
    _tick_last_raw = None
    _anchor_last = 0.0
    _exec_spread_pct = 0.0
    _exec_bid = 0.0
    _exec_ask = 0.0
    try:
        _tick_obj = fetch_ticker(inst_id) or {}
        _tick_last_raw = _tick_obj.get("last")
        if _tick_last_raw:
            _anchor_last = float(_tick_last_raw)
    except Exception as _ae:
        print(f"[价格锚定] warn 现价获取失败，本单跳过锚定/rescale: {_ae}")

    # 执行盘口现价偏离与点差校验：优先采信实际落单盘口报价，偏离主网超阈值或点差过大时拒单
    from scripts.risk_constants import trading_parameter

    _exec_tick_used = False
    if _anchor_last > 0 and callable(getattr(okx_rest, "ticker", None)):
        try:
            _exec_tick = okx_rest.ticker(inst_id, env=env)
            if isinstance(_exec_tick, dict):
                _exec_last_raw = _exec_tick.get("last")
                if _exec_last_raw:
                    _exec_last = float(_exec_last_raw)
                    _exec_bid = float(_exec_tick.get("bidPx") or 0.0)
                    _exec_ask = float(_exec_tick.get("askPx") or 0.0)
                    if _exec_last > 0:
                        _exec_tick_used = True
                        if _exec_bid > 0 and _exec_ask >= _exec_bid:
                            _exec_spread_pct = (_exec_ask - _exec_bid) / _exec_last
                        # 以主网行情为基准，两个执行环境使用同一套阈值。
                        if _anchor_last > 0:
                            _max_drift = trading_parameter("ASTRA_MAX_VENUE_PRICE_DRIFT_PCT")
                            _max_spread = trading_parameter("ASTRA_MAX_VENUE_SPREAD_PCT")
                            _venue_label = "模拟盘" if env.simulated is True else "实盘"
                            _drift = abs(_exec_last - _anchor_last) / _anchor_last
                            if _max_drift > 0 and _drift > _max_drift:
                                _rej = f"{_venue_label}现价({_exec_last:g})与主网基准({_anchor_last:g})偏离{_drift*100:.2f}% > {_max_drift*100:.2f}%，拒绝在失真盘口下单"
                                print(f"[Demo/Venue Drift] 拒单 {inst_id}: {_rej}")
                                release_signal_reservation(_reservation, f"{_venue_label}行情偏离拒绝")
                                return False, f"{_venue_label}行情偏离拒绝: {_rej}"
                            if _max_spread > 0 and _exec_spread_pct > _max_spread:
                                _rej = f"{_venue_label}盘口点差({_exec_spread_pct*100:.2f}%) > {_max_spread*100:.2f}%，流动性过差拒绝下单"
                                print(f"[Demo/Venue Drift] 拒单 {inst_id}: {_rej}")
                                release_signal_reservation(_reservation, "盘口点差过大拒绝")
                                return False, f"盘口点差过大拒绝: {_rej}"
                        _anchor_last = _exec_last
                        _tick_last_raw = _exec_last_raw
        except Exception as _et_exc:
            print(f"[价格锚定] warn 执行盘口 ticker 获取失败，退回主网锚定: {_et_exc}")

    # 执行盘口不利资金费率硬闸门
    if callable(getattr(okx_rest, "funding_rate", None)):
        _max_adverse_fr = float(trading_parameter("ASTRA_MAX_ADVERSE_FUNDING_PCT") or 0.0)
        if _max_adverse_fr > 0:
            try:
                _fr_row = okx_rest.funding_rate(inst_id, env=env)
                if isinstance(_fr_row, dict) and _fr_row.get("fundingRate") not in (None, ""):
                    _exec_fr = float(_fr_row["fundingRate"])
                    _fr_adverse = (pos_side == "long" and _exec_fr > _max_adverse_fr) or (
                        pos_side == "short" and _exec_fr < -_max_adverse_fr
                    )
                    if _fr_adverse:
                        _venue_label = "模拟盘" if env.simulated is True else "实盘"
                        _dir_label = "做多" if pos_side == "long" else "做空"
                        _rej = (
                            f"{_venue_label}当期资金费率({_exec_fr*100:+.4f}%/8h)严重不利于{_dir_label}"
                            f"(阈值 ±{_max_adverse_fr*100:.3f}%)，拒绝开仓以防资金费失血"
                        )
                        print(f"[Funding Guard] 拒单 {inst_id}: {_rej}")
                        release_signal_reservation(_reservation, "资金费率不利拒绝")
                        return False, f"{_venue_label}资金费率不利拒绝: {_rej}"
            except Exception as _fr_exc:
                print(f"[Funding Guard] warn 执行盘口资金费率获取失败（不阻断）: {_fr_exc}")

    if range_plan:
        if not _exec_tick_used:
            release_signal_reservation(_reservation, "震荡入场缺少模拟盘口")
            return False, "震荡限价单缺少模拟盘报价"
        if (side == "buy" and not (0 < _exec_bid <= _exec_ask and _anchor_last > range_plan["anchor"] and price < _exec_ask)
                or side == "sell" and not (0 < _exec_bid <= _exec_ask and _anchor_last < range_plan["anchor"] and price > _exec_bid)):
            release_signal_reservation(_reservation, "震荡入场价格边界失效")
            return False, "震荡限价单已穿过失效位置或可能立即吃单"
    if is_v2_range:
        if not _exec_tick_used or not 0 < _exec_bid <= _exec_ask:
            release_signal_reservation(_reservation, "震荡入场缺少执行盘口")
            return False, "range_execution_quote_unavailable"
        if not range_setup_fresh(range_setup, int(time.time() * 1000)):
            release_signal_reservation(_reservation, "震荡确认已过期")
            return False, "range_confirmation_expired"
    if (initial_tp_plan is not None and env.simulated and _anchor_last > 0 and price > 0
            and abs(_anchor_last - price) / price > 0.05):
        release_signal_reservation(_reservation, "模拟盘与结构位行情偏差过大")
        return False, "模拟盘与结构位行情偏差超过 5%，初始止盈不可用"
    if env.simulated and not _exec_tick_used:
        try:
            demo_last = _anchor_last
            if demo_last:
                if demo_last > 0 and price > 0:
                    divergence = abs(price - demo_last) / demo_last
                    # If live market price diverged from demo sandbox by more than 5% (e.g. ASTER / illiquid demo pair)
                    if divergence > 0.05:
                        scale = demo_last / price
                        prec = len(str(_tick_last_raw).split(".")[1]) if "." in str(_tick_last_raw) else 4
                        effective_px = round(price * scale, prec)
                        effective_tp = round(tp_px * scale, prec)
                        effective_sl = round(sl_px * scale, prec)
                        # Re-verify boundary constraints for demo sandbox
                        if pos_side == "long":
                            if effective_sl >= effective_px:
                                effective_sl = round(effective_px * 0.98, prec)
                            if effective_tp <= effective_px:
                                effective_tp = round(effective_px * 1.04, prec)
                        else:
                            if effective_sl <= effective_px:
                                effective_sl = round(effective_px * 1.02, prec)
                            if effective_tp >= effective_px:
                                effective_tp = round(effective_px * 0.96, prec)
        except Exception as _rsc_exc:
            # 这里原来是**静默 `pass`** —— 沙盒报价重算一旦出 bug，
            # 交易照旧发出而**没有任何痕迹**（"算不出来 ≠ 没这回事"）。行为不变
            # （仍按原价/已算出的值提交、仍不阻断），但必须出声。
            print(f"[demo rescale] warn {inst_id} 沙盒报价重算失败，按当前值提交: {_rsc_exc}")

    # 委托订单模式（限价 / 市价 / 智能自适应）。**在此处读**而不是发单前才读：市价单必须先在
    # 这里按现价重锚保护价，才能进下面的几何复验与穿价闸。
    exec_style = str(venue_ctx.get("execution_style") or "").strip().lower() if isinstance(venue_ctx, dict) else ""
    if is_v2_range:
        exec_style = "post_only_maker"
    if range_plan:
        raw_order_mode = "limit"
    elif exec_style in ("post_only_maker", "pullback_limit"):
        raw_order_mode = "limit"
    elif exec_style == "market_ioc" and ctx.get("confidence_tier"):
        # A tier can permit an IOC; configured order mode and the near-price guard still apply.
        raw_order_mode = "limit" if os.getenv("ASTRA_ORDER_MODE", "limit").strip().lower() == "limit" else "smart"
    elif exec_style == "market_ioc":
        raw_order_mode = "market"
    else:
        raw_order_mode = str(os.getenv("ASTRA_ORDER_MODE", "limit")).strip().lower()
    from scripts.trader.brackets import resolve_effective_order_mode
    _smart_conf = float(venue_ctx.get("confidence", 0.0) or 0.0) if isinstance(venue_ctx, dict) else 0.0
    order_mode = resolve_effective_order_mode(
        raw_order_mode,
        planned_px=effective_px,
        market_px=_anchor_last,
        is_long=(pos_side == "long"),
        confidence=_smart_conf,
        spread_pct=_exec_spread_pct,
    )

    # 市价单：真实成交价 = 下单一刻的现价，而 `effective_px/tp/sl` 是按**限价挂单
    # 计划**算的。若计划是回踩挂单位（做多、计划价明显低于现价），市价单会在现价
    # 成交而止盈价留在计划价上方不远处 ⇒ 止盈价低于真实成交价，做多的「止盈」
    # 变成亏损价并当场触发（开-秒平放血）。故先整体等比缩放到现价（保 R:R）。
    # 现价读不到 ⇒ **拒单**（fail-closed）：退回计划价继续下单正是要消除的形态。
    if order_mode == "market":
        from scripts.trader.brackets import reanchor_brackets_to_market
        _mk_prec = len(str(_tick_last_raw).split(".")[1]) if "." in str(_tick_last_raw) else 4
        _plan_tp, _plan_sl = effective_tp, effective_sl
        _anchored = reanchor_brackets_to_market(
            entry=effective_px, tp=effective_tp, sl=effective_sl,
            market=_anchor_last, is_long=(pos_side == "long"), prec=_mk_prec)
        if _anchored is None:
            _mk_rej = (f"市价单需按现价锚定保护价，但现价不可用"
                       f"（现价={_anchor_last:g}、计划价={effective_px:g}）")
            print(f"[市价锚定] 拒单 {inst_id}: {_mk_rej}")
            release_signal_reservation(_reservation, "市价锚定缺现价")
            return False, f"市价锚定拒绝: {_mk_rej}"
        effective_px, effective_tp, effective_sl = _anchored
        # 记录市价锚定前后保护价变更日志（上游通知正文沿用计划价）
        print(f"[市价锚定] {inst_id} 现价={_anchor_last:g} "
              f"计划TP={_plan_tp:g}/SL={_plan_sl:g} → 实提TP={effective_tp:g}/SL={effective_sl:g}")

    # The 4H plan selects its own absolute target after price re-anchoring.
    if initial_tp_plan is None and not is_v2_range:
        # 将实际提交的三价回写到 venue_ctx，供上游通知复用
        # 止盈宽度平滑收窄（按实际锚定后的 effective_tp 裁剪）
        try:
            from scripts.trader.brackets import clamp_take_profit_width
            _tp_prec = len(str(effective_px).split(".")[1]) if "." in str(effective_px) else 2
            _tp_atr = 0.0
            if isinstance(venue_ctx, dict):
                try:
                    _tp_atr = float(venue_ctx.get("atr") or 0.0)
                except (TypeError, ValueError):
                    _tp_atr = 0.0
            _ai_conf = float(venue_ctx.get("confidence", 0.0) or 0.0) if isinstance(venue_ctx, dict) else 0.0
            try:
                from scripts.risk_constants import COUNTER_4H_MIN_CONFIDENCE
                _high_conf_gate = float(COUNTER_4H_MIN_CONFIDENCE)
            except Exception:
                _high_conf_gate = 80.0
            _effective_min_rr = 1.2 if _ai_conf >= _high_conf_gate else None
            exit_policy = ((venue_ctx or {}).get("entry_plan") or {}).get("strategy_exit_policy")
            effective_tp = clamp_take_profit_width(
                is_long=(pos_side == "long"),
                limit_px=effective_px, sl_px=effective_sl, tp_px=effective_tp,
                atr=_tp_atr, prec=_tp_prec, min_rr=_effective_min_rr,
                **({"chandelier_4h": exit_policy == "chandelier"} if exit_policy else {}))
        except Exception as exc:      # 收窄失败不阻断下单
            print(f"[止盈宽度] warn {inst_id} 收窄失败，按原 TP 发送: {exc}")

    from scripts.trader.brackets import align_protection_price, instrument_price_tick

    try:
        tick = (venue_ctx or {}).get("tick_size")
        _venue_spec = _EDITIONS.get(target_venue)
        if not tick and _venue_spec is not None and not _venue_spec.supports_attached_tp_sl:
            tick = instrument_price_tick(inst_id)
        if initial_tp_plan is None:
            tp_round_up = pos_side == ("short" if is_v2_range else "long")
            effective_tp = align_protection_price(effective_tp, tick, is_long=tp_round_up)
        effective_sl = align_protection_price(effective_sl, tick, is_long=pos_side == "long")
    except (ArithmeticError, ValueError, TypeError) as exc:
        release_signal_reservation(_reservation, "保护价格步长异常")
        return False, f"保护价格步长异常: {exc}"

    # `order_mode` 已在本函数前半段读过（市价重锚需要它）；在 `smart` 模式下升级为
    # 非穿越 post_only（2 bps Maker）+ 急迫单滑点围栏 IOC 限价（防薄盘口扫穿）。
    from scripts.trader.brackets import compute_ioc_collar_price, resolve_smart_order_type
    _smart_ord_prec = len(str(_tick_last_raw).split(".")[1]) if "." in str(_tick_last_raw) else 4
    effective_raw_for_smart = "smart" if (not range_plan and exec_style == "market_ioc") else raw_order_mode
    ord_type = resolve_smart_order_type(
        effective_raw_for_smart,
        order_mode,
        is_long=(pos_side == "long"),
        planned_px=effective_px,
        bid_px=_exec_bid,
        ask_px=_exec_ask,
        range_plan=range_plan,
    )
    if not range_plan and exec_style == "post_only_maker":
        ord_type = "post_only"
    if ctx.get("confidence_tier") and order_mode == "market" and ord_type != "ioc":
        release_signal_reservation(_reservation, "智能委托缺少 IOC 围栏报价")
        return False, "tier_ioc_quote_unavailable"
    if ord_type == "ioc":
        _atr_val = float(venue_ctx.get("atr") or 0.0) if isinstance(venue_ctx, dict) else 0.0
        _atr_pct = (_atr_val / _anchor_last) if (_atr_val > 0 and _anchor_last > 0) else 0.0
        _collar_px = compute_ioc_collar_price(
            is_long=(pos_side == "long"),
            bid_px=_exec_bid,
            ask_px=_exec_ask,
            market_px=_anchor_last,
            atr_pct=_atr_pct,
            prec=_smart_ord_prec,
        )
        if _collar_px and _collar_px > 0:
            entry_px = _collar_px
        else:
            ord_type = "market"
            entry_px = None
    else:
        entry_px = None if ord_type == "market" else effective_px

    guard = venue_ctx.get("entry_guard") if isinstance(venue_ctx, dict) else None
    if guard is not None:
        from scripts.factors.dual_engine import trend_guard_quote_ok

        executable_px = (_exec_ask if pos_side == "long" else _exec_bid) or _anchor_last
        order_px = entry_px if entry_px is not None else executable_px
        if not all(trend_guard_quote_ok(px, guard) for px in (_anchor_last, order_px)):
            release_signal_reservation(_reservation, "行情保护：下单报价超出确认区间")
            return False, "行情保护：下单报价超出确认区间"

    if initial_tp_plan is not None:
        from scripts.factors.initial_take_profit import select_initial_take_profit

        is_long = pos_side == "long"
        reference_px = entry_px if entry_px is not None else effective_px
        if ord_type == "market":
            if is_long and _exec_ask > reference_px:
                reference_px = _exec_ask
            if not is_long and 0 < _exec_bid < reference_px:
                reference_px = _exec_bid
        target, reason = select_initial_take_profit(
            entry=reference_px, stop=effective_sl, is_long=is_long, tick_size=tick,
            plan={**initial_tp_plan,
                  "min_net_rr": float(trading_parameter("ASTRA_MIN_RISK_REWARD")),
                  "max_gross_rr": float(trading_parameter("ASTRA_MAX_RISK_REWARD"))},
        )
        if target is None:
            release_signal_reservation(_reservation, "初始止盈复验拒绝")
            return False, f"初始止盈复验拒绝: {reason}"
        effective_tp = target["price"]
        venue_ctx.setdefault("entry_plan", {})["initial_tp"] = target
        print(f"[初始止盈] {inst_id} {target['source']} TP={effective_tp:g} 净盈亏比={target['net_rr']:g}R")

    if range_plan:
        from scripts.backtest.shadow_entries import _payoff

        risk, reward = _payoff(effective_px, effective_sl, effective_tp, 1 if pos_side == "long" else -1)
        if risk <= 0 or reward < risk * range_plan["min_rr"]:
            release_signal_reservation(_reservation, "震荡入场扣费后盈亏比不达标")
            return False, "震荡限价单最终保护价的扣费后盈亏比不达标"

    if isinstance(venue_ctx, dict):
        venue_ctx["submitted_px"] = effective_px
        venue_ctx["submitted_tp"] = effective_tp
        venue_ctx["submitted_sl"] = effective_sl

    # Final Non-Bypassable Verification: verify actual effective price, tp and sl
    from scripts.order_risk import validate_quote_geometry_and_rr
    action_type = "BUY_LONG" if pos_side == "long" else "SELL_SHORT"
    if ctx.get("confidence_tier") or is_v2_range:
        from scripts.brain.portfolio_v2 import compute_net_rr_and_edge_multiple, estimate_round_trip_cost_pct

        final_style = "pullback_limit" if ord_type == "post_only" else "market_ioc"
        cost = estimate_round_trip_cost_pct(final_style, spread_bps=_exec_spread_pct * 10_000)
        net_rr, edge = compute_net_rr_and_edge_multiple(action_type, effective_px, effective_sl, effective_tp, cost)
        if ctx.get("confidence_tier") and (net_rr < 1.2 or edge < 4.0):
            release_signal_reservation(_reservation, "净盈亏比或成本倍数不足")
            return False, "tier_net_edge_below_min"

    if is_v2_range:
        reason = range_bracket_reason(range_setup, action_type, effective_px, effective_sl, effective_tp)
        crosses_book = effective_px >= _exec_ask if side == "buy" else effective_px <= _exec_bid
        if not reason and (crosses_book or not range_price_valid(range_setup, _anchor_last, target=effective_tp)):
            reason = "range_entry_no_longer_valid"
        if not reason and (net_rr < 1.2 or edge < 4.0):
            reason = "range_net_edge_below_min"
        if reason:
            release_signal_reservation(_reservation, reason)
            return False, reason
    _ai_conf = float(venue_ctx.get("confidence", 0.0) or 0.0) if isinstance(venue_ctx, dict) else 0.0
    try:
        from scripts.risk_constants import COUNTER_4H_MIN_CONFIDENCE
        _high_conf_gate = float(COUNTER_4H_MIN_CONFIDENCE)
    except Exception:
        _high_conf_gate = 80.0
    is_valid, reason, _ = validate_quote_geometry_and_rr(
        action_type, effective_px, effective_tp, effective_sl,
        confidence=_ai_conf, min_rr_floor=(1.2 if _ai_conf >= _high_conf_gate else 0.0))
    if not is_valid:
        print(f"[Order Rejected] 最终有效开仓报价未通过核心安全复验: {reason} (px={effective_px}, tp={effective_tp}, sl={effective_sl})")
        release_signal_reservation(_reservation, "核心安全复验拒绝")
        return False, f"最终订单核心安全复验拒绝: {reason}"

    # 价格锚定校验：拒绝穿价限价单及显著偏离当前现价的异常报价
    if _anchor_last > 0 and effective_px > 0:
        _cross_pct = trading_parameter("ASTRA_MAX_PRICE_CROSS_PCT")
        _far_pct = trading_parameter("ASTRA_MAX_PRICE_FAR_PCT")
        if action_type == "BUY_LONG" and effective_px > _anchor_last * (1.0 + _cross_pct):
            _rej = f"入场价穿价幻觉：BUY 限价 {effective_px:g} 高于现价 {_anchor_last:g} 超阈值({max(0.0,(effective_px/_anchor_last-1)*100):.2f}%>{_cross_pct*100:.1f}%)，将即时成交于意外价且 SL 锚点失真"
            print(f"[价格锚定] 拒单 {inst_id}: {_rej}")
            release_signal_reservation(_reservation, "价格锚定拒绝")
            return False, f"价格锚定拒绝: {_rej}"
        if action_type == "SELL_SHORT" and effective_px < _anchor_last * (1.0 - _cross_pct):
            _rej = f"入场价穿价幻觉：SELL 限价 {effective_px:g} 低于现价 {_anchor_last:g} 超阈值({max(0.0,(1-effective_px/_anchor_last)*100):.2f}%>{_cross_pct*100:.1f}%)，将即时成交于意外价且 SL 锚点失真"
            print(f"[价格锚定] 拒单 {inst_id}: {_rej}")
            release_signal_reservation(_reservation, "价格锚定拒绝")
            return False, f"价格锚定拒绝: {_rej}"
        if abs(effective_px - _anchor_last) / _anchor_last > _far_pct:
            _rej = f"入场价与现价距离 {abs(effective_px/_anchor_last-1)*100:.1f}% 超荒谬阈值 {_far_pct*100:.0f}%，判定为幻觉报价拒单"
            print(f"[价格锚定] 拒单 {inst_id}: {_rej}")
            release_signal_reservation(_reservation, "价格锚定拒绝")
            return False, f"价格锚定拒绝: {_rej}"

    # 入场闸门：同向敞口与持仓模式校验（实现见 astra_backend/execution/venue_gate.py）
    _gate_ok, _gate_why = _shared_venue_entry_gate(
        venue=target_venue,
        asset=canonical_base(inst_id),
        action=action_type,
        # 敞口闸门用**夹取前**的保证金
        margin_unclamped=(_ctx_num("margin_usdt") if isinstance(venue_ctx, dict) else 0.0),
        leverage=(_ctx_num("leverage") if isinstance(venue_ctx, dict) else 0.0),
        confidence=(_ctx_num("confidence") if isinstance(venue_ctx, dict) else 0.0),
        current_environment=current_environment)
    if not _gate_ok:
        print(f"[入场闸门] 拒单 {inst_id} ({target_venue.upper()}): {_gate_why}")
        if _reservation is not None:
            release_signal_reservation(_reservation, "入场闸门拒绝")
        return False, f"入场闸门拒绝: {_gate_why}"

    # 发单前按裁决杠杆同步账户持久档位（best-effort，失败仅告警不阻断发单）
    _want_lever = 0.0
    if isinstance(venue_ctx, dict):
        try:
            _want_lever = float(venue_ctx.get("leverage") or 0.0)
        except (TypeError, ValueError):
            _want_lever = 0.0
    if _want_lever > 0:
        _want_lever = max(1.0, min(_want_lever, float(MAX_LEVERAGE or 20.0)))
        try:
            leverage_rows = okx_rest.set_leverage(inst_id, int(_want_lever), mgn_mode="cross",
                                                   pos_side=(pos_side or None))
            if ctx.get("confidence_tier"):
                confirmed = any(
                    safe_float(row.get("lever") or row.get("cross_leverage_limit") or row.get("leverage"))
                    == int(_want_lever)
                    for row in (leverage_rows or []) if isinstance(row, dict)
                )
                if not confirmed:
                    raise ValueError("交易所未确认请求的杠杆档位")
        except Exception as lev_exc:
            if ctx.get("confidence_tier"):
                release_signal_reservation(_reservation, "杠杆档位未确认")
                return False, f"tier_leverage_not_confirmed: {lev_exc}"
            print(f"[杠杆落地] warn {inst_id} 设档至 {int(_want_lever)}x 失败，"
                  f"按账户现档发单（不影响 TP/SL 覆盖）: {lev_exc}")

    # 在交易所边界由已夹取的保证金/杠杆换算实际下单张数（缺失 venue_ctx 时沿用调用方传入张数）
    _okx_size_from_margin = None
    if isinstance(venue_ctx, dict):
        # 垃圾数值一律视同"没给"（与上方路由段同规则）：不抛，退回调用方给的张数。
        def _okx_num(_key):
            try:
                return float(venue_ctx.get(_key) or 0.0)
            except (TypeError, ValueError):
                return 0.0

        _okx_m = _okx_num("margin_usdt")
        _okx_ct = _okx_num("ct_val")
        _okx_min = _okx_num("min_sz")
        _okx_lev = _okx_num("leverage")
        if _okx_m > 0 and _okx_ct > 0 and _okx_lev > 0 and effective_px > 0:
            _okx_want = (_okx_m * _okx_lev) / (_okx_ct * effective_px)
            _okx_size_from_margin = quantize_size(_okx_want, _okx_min or 1.0)
            if _okx_size_from_margin <= 0:
                _min_notional = (_okx_min or 1.0) * _okx_ct * effective_px
                release_signal_reservation(_reservation, "保证金换算张数低于最小下单量")
                return False, (f"{inst_id} 按保证金 {_okx_m:.2f}U × {_okx_lev:g}x 换算出的张数"
                               f"低于交易所最小下单量（最小下单名义 {_min_notional:.2f}U）"
                               f"—— 请提高单笔保证金或改用其他标的")
            size = _okx_size_from_margin

    scenario_exit = None
    entry_plan = ctx.get("entry_plan") or {}
    if is_v2_range:
        scenario_exit = {
            "playbook": RANGE_PLAYBOOK,
            "invalidation_price": range_setup["low" if pos_side == "long" else "high"],
        }
    elif ctx.get("playbook") == "squeeze_breakout" and entry_plan.get("strategy_version"):
        boundary = safe_float(entry_plan.get("breakout_level"))
        is_long = pos_side == "long"
        if not breakout_boundary_valid(boundary, entry_px or _anchor_last, effective_sl, is_long=is_long):
            release_signal_reservation(_reservation, "breakout_boundary_missing_or_invalid")
            return False, "breakout_boundary_missing_or_invalid"
        if not _exec_tick_used or not breakout_boundary_valid(boundary, _anchor_last, effective_sl, is_long=is_long):
            release_signal_reservation(_reservation, "breakout_execution_quote_inside_range_or_missing")
            return False, "breakout_execution_quote_inside_range_or_missing"
        scenario_exit = {"playbook": "squeeze_breakout", "invalidation_price": boundary}
    watch = ctx.get("entry_watch_guard")
    now_ms = int(time.time() * 1000)
    if stop_cooldown_file and ctx.get("schema_version") == "llm_portfolio_v2":
        stops, corrupt = recent_reentry_stops(
            stop_cooldown_file, environment=env.mode, account=getattr(env, "identity", ""), now_ms=now_ms,
        )
        stop = stops.get(f"{inst_id}_{pos_side}")
        if corrupt or (stop and not (
            watch and stop["stopped_ms"] < watch.get("created_ms", 0) < watch.get("confirmed_ms", 0) <= now_ms
        )):
            release_signal_reservation(_reservation, "entry_watch_reentry_needs_fresh_close")
            return False, "entry_watch_reentry_needs_fresh_close"
    if watch is not None:
        action = "BUY_LONG" if pos_side == "long" else "SELL_SHORT"
        if (
            watch["action"] != action
            or now_ms >= watch["valid_until_ms"]
            or ord_type != "post_only"
            or not _exec_tick_used
            or not 0 < _exec_bid <= _exec_ask
            or not watch_price_ok(watch, _anchor_last)
            or not watch_price_ok(watch, entry_px)
        ):
            release_signal_reservation(_reservation, "entry_watch_quote_or_deadline")
            return False, "entry_watch_quote_or_deadline"

    cl_ord_id: Optional[str] = None
    trace_store = None
    if isinstance(venue_ctx, dict):
        venue_ctx["observed_order_type"] = ord_type
        cl_ord_id = str(
            venue_ctx.get("client_order_id")
            or make_client_order_id(
                target_venue,
                cycle_id=str(venue_ctx.get("cycle_id") or ""),
                inst_id=inst_id,
                side=side,
                intent_id=str(venue_ctx.get("decision_intent_id") or venue_ctx.get("intent_id") or ""),
            )
        )
        venue_ctx.update(client_order_id=cl_ord_id)
        try:
            from astra_backend.trace_store import get_trace_store

            trace_store = get_trace_store()
            trace_store.upsert_order_intent(
                client_order_id=cl_ord_id,
                intent_id=str(venue_ctx.get("decision_intent_id") or venue_ctx.get("intent_id") or cl_ord_id),
                cycle_id=str(venue_ctx.get("cycle_id") or ""),
                account_key=str(getattr(env, "identity", "") or "default"),
                venue=target_venue,
                environment=str(getattr(env, "mode", "") or "unknown"),
                strategy_version_id=str(((venue_ctx.get("entry_plan") or {}).get("strategy_version")) or "") or None,
                inst_id=inst_id,
                side=side,
                pos_side=pos_side,
                order_type=ord_type,
                planned_px=float(effective_px or 0.0) or None,
                requested_sz=float(size or 0.0) or None,
                state="submitting",
                protection_state="pending_fill",
            )
        except Exception:
            trace_store = None

    place_kwargs: Dict[str, Any] = {
        "pos_side": pos_side,
        "td_mode": "cross",
        "ord_type": ord_type,
        "px": entry_px,
        "attach_tp": effective_tp,
        "attach_sl": effective_sl,
    }
    if cl_ord_id and _accepts_kwarg(okx_rest.place_order, "cl_ord_id"):
        place_kwargs["cl_ord_id"] = cl_ord_id

    try:
        rows = okx_rest.place_order(inst_id, side, f"{size:g}", **place_kwargs)
    except Exception as exc:
        if cl_ord_id and _is_ambiguous_transport_error(exc):
            if trace_store is not None:
                try:
                    trace_store.apply_order_execution(
                        cl_ord_id, state="ambiguous", protection_state="unverified"
                    )
                except Exception:
                    pass
            recovered = None
            od_fn = getattr(okx_rest, "order_details", None)
            if callable(od_fn) and _accepts_kwarg(od_fn, "cl_ord_id"):
                try:
                    cand = od_fn(inst_id, "", cl_ord_id=cl_ord_id)
                    if _is_valid_recovered_order(cand):
                        recovered = cand
                except Exception:
                    recovered = None
            if recovered is not None:
                rows = [recovered]
            else:
                if isinstance(venue_ctx, dict):
                    venue_ctx.update(ambiguous_cl_ord_id=cl_ord_id)
                return False, f"下单响应超时已转 ambiguous 待对账回查 ({cl_ord_id}): {exc}"
        else:
            if trace_store is not None and cl_ord_id:
                try:
                    trace_store.apply_order_execution(
                        cl_ord_id, state="rejected", protection_state="none"
                    )
                except Exception:
                    pass
            release_signal_reservation(_reservation, "下单异常")
            return False, str(exc)
    order_id = None
    for row in rows:
        order_id = row.get("ordId") or row.get("orderId")
        if order_id:
            break
    if not order_id:
        release_signal_reservation(_reservation, "交易所未返回可核验订单号")
        return False, "exchange accepted response without a verifiable order id"
    # Keep the accepted order identity even when its separate protection request fails.
    ctx = venue_ctx if isinstance(venue_ctx, dict) else {}
    if scenario_exit:
        ctx["entry_plan"] = {**entry_plan, "scenario_exit": scenario_exit}
    plan = {**(ctx.get("entry_plan") or {}), "order_id": str(order_id),
            **({"client_order_id": cl_ord_id} if cl_ord_id else {}),
            "account": getattr(env, "identity", ""), "stop_loss": effective_sl, "take_profit": effective_tp}
    if _want_lever > 0:
        plan.setdefault("leverage", _want_lever)
    if isinstance(ctx.get("signal_snapshot"), dict):
        plan.setdefault("signal_snapshot", ctx["signal_snapshot"])
    if watch is not None:
        plan["entry_watch_guard"] = watch
    if ctx.get("entry_plan"):
        ctx["entry_plan"] = plan
    if plan["account"] or (
        _accepts_kwarg(record_open_intent, "entry_plan")
        and (plan.get("signal_snapshot") or plan.get("leverage"))
    ):
        record_open_intent(inst_id, side, entry_plan=plan)
    else:
        record_open_intent(inst_id, side)
    confirm_signal_reservation(_reservation)
    status = row.get("protectionStatus") or ("exchange_attached" if target_venue == "okx" else "")
    execution = order_execution_fields(row, fallback_state="accepted")
    filled = execution.get("filled_sz", 0.0)
    if status:
        detail = str(row.get("protectionError") or "")
        if confirm_filled_protection and target_venue == "okx" and ord_type in {"market", "ioc"}:
            try:
                result = okx_rest.order_details(inst_id, str(order_id))
                if isinstance(result, dict):
                    verified = order_execution_fields(result)
                    verified_qty = verified.get("filled_sz", filled)
                    if verified and verified_qty >= filled:
                        if verified_qty > filled:
                            execution.pop("fill_px", None)
                            execution.pop("fee_usdt", None)
                        execution.update(verified)
                        filled = execution.get("filled_sz", 0.0)
                if not result or (not filled and result.get("state") != "canceled"):
                    status, detail = "unverified", "已收到开仓单号，成交仍待回查"
            except Exception as exc:
                status, detail = "unverified", f"成交数量未确认: {exc}"
        if confirm_filled_protection and filled > 0:
            try:
                status, detail = confirm_filled_protection(
                    inst_id, pos_side, filled, effective_tp, effective_sl, status, detail)
            except Exception as exc:
                status, detail = "unverified", f"保护核验异常: {exc}"
        ctx.update(protection_status=status, protection_detail=detail)
    if trace_store is not None and cl_ord_id:
        try:
            trace_store.apply_order_execution(
                cl_ord_id, venue_order_id=str(order_id), protection_state=str(status or "pending_fill"),
                **execution,
            )
        except Exception:
            pass
    return True, str(order_id)

