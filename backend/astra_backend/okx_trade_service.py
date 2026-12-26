"""Direct signed OKX V5 control-plane client (static API Key only, fail-closed)."""
from __future__ import annotations
import secrets
import threading
import time
import logging
from typing import Any
from scripts import okx_rest
from scripts.okx_runtime import OKXEnvironment, current_environment
from scripts.okx_rest import OKXNotConfigured, cancel_algo_orders, pending_algo_orders

logger = logging.getLogger(__name__)

_INTENTS: dict[str, dict[str, Any]] = {}
_INTENT_LOCK = threading.Lock()
INTENT_TTL_SECONDS = 90


def _request(method: str, path: str, params: dict[str, Any] | None = None, env: OKXEnvironment | None = None, timeout: int = 20) -> list[dict[str, Any]]:
    """Compatibility facade; the shared client owns signing and private HTTP."""
    selected = env or current_environment()
    return okx_rest.request(method, path, params, env=selected, timeout=timeout)


def _create_intent(env: OKXEnvironment, position: dict[str, Any]) -> tuple[str, str]:
    from decimal import Decimal
    token = secrets.token_urlsafe(32); size = abs(float(position.get("pos", 0) or 0)); side = str(position.get("posSide") or "net").lower()
    size_str = format(Decimal(str(size)).normalize(), "f")
    if "." in size_str:
        size_str = size_str.rstrip("0").rstrip(".") or "0"
    confirmation = f"CLOSE {env.mode.upper()} {position.get('instId')} {side.upper()} {size_str}".upper()
    record = {"environment_id":env.identity,"instId":str(position.get("instId")),"posSide":side,"posId":str(position.get("posId") or ""),"expected_size":size,"confirmation":confirmation,"expires_at":time.time()+INTENT_TTL_SECONDS}
    with _INTENT_LOCK:
        now=time.time(); stale=[key for key,value in _INTENTS.items() if value["expires_at"]<now]
        for key in stale: _INTENTS.pop(key,None)
        _INTENTS[token]=record
    return token, confirmation


def _fetch_positions(env: OKXEnvironment, inst_id: str | None = None) -> list[dict[str, Any]]:
    if getattr(env, "venue", "okx") == "okx":
        params: dict[str, Any] = {"instType": "SWAP"}
        if inst_id:
            params["instId"] = inst_id
        return _request("GET", "/api/v5/account/positions", params, env)
    return okx_rest.positions(inst_id=inst_id, env=env)


def _fetch_pending_orders(env: OKXEnvironment, inst_id: str | None = None) -> list[dict[str, Any]]:
    if getattr(env, "venue", "okx") == "okx":
        params: dict[str, Any] = {"instType": "SWAP"}
        if inst_id:
            params["instId"] = inst_id
        return _request("GET", "/api/v5/trade/orders-pending", params, env)
    return okx_rest.pending_orders(inst_id=inst_id, env=env)


def _cancel_regular_order(env: OKXEnvironment, inst_id: str, order_id: str) -> Any:
    if getattr(env, "venue", "okx") == "okx":
        return _request("POST", "/api/v5/trade/cancel-order", {"instId": inst_id, "ordId": order_id}, env)
    return okx_rest.cancel_order(inst_id, order_id, env=env)


def account_snapshot() -> dict[str, Any]:
    env = current_environment()
    if not env.configured:
        venue_label = str(getattr(env, "venue", "okx") or "okx").upper()
        raise OKXNotConfigured(f"{venue_label} {env.mode.upper()} 静态 API Key 未配置，请在后台「账户接入」配置 API Key（系统 NOT READY，禁止交易）")
    positions = [p for p in _fetch_positions(env) if abs(float(p.get("pos",0) or 0))>1e-12]
    orders = _fetch_pending_orders(env)
    public_positions=[]
    for position in positions:
        token, confirmation = _create_intent(env, position)
        public_positions.append({**position,"close_token":token,"close_confirmation":confirmation,"close_token_expires_in":INTENT_TTL_SECONDS})
    return {"environment":env.mode,"environment_id":env.identity,"credential_source":"static-v5-key","positions":public_positions,"orders":orders,"captured_at_ms":int(time.time()*1000)}


def _peek_intent(token: str) -> dict[str, Any] | None:
    with _INTENT_LOCK:
        intent = _INTENTS.get(str(token))
        return dict(intent) if intent else None


def _consume_intent(token: str) -> dict[str, Any]:
    with _INTENT_LOCK: intent=_INTENTS.pop(str(token),None)
    if not intent: raise ValueError("平仓令牌无效或已使用，请刷新当前持仓")
    if intent["expires_at"]<time.time(): raise ValueError("平仓令牌已过期，请刷新当前持仓")
    return intent


def _position_match(positions: list[dict[str, Any]], intent: dict[str, Any]) -> dict[str, Any] | None:
    # 缺失 posSide 时统一按 "net" 匹配，避免净持仓模式下无法命中仓位
    candidates=[p for p in positions if p.get("instId")==intent["instId"] and str(p.get("posSide","net")).lower()==intent["posSide"]]
    if intent["posId"]: candidates=[p for p in candidates if str(p.get("posId", ""))==intent["posId"]]
    return candidates[0] if candidates else None


def fast_close_confirmed(close_token: str, confirmation: str) -> dict[str, Any]:
    env=current_environment()
    if not env.configured:
        venue_label = str(getattr(env, "venue", "okx") or "okx").upper()
        raise OKXNotConfigured(f"{venue_label} {env.mode.upper()} 静态 API Key 未配置，请在后台配置 API Key 后重试（禁止应急平仓）")
    pending=_peek_intent(close_token)
    if not pending: raise ValueError("平仓令牌无效或已使用，请刷新当前持仓")
    if pending["expires_at"]<time.time():
        _consume_intent(close_token)
    if env.identity!=pending["environment_id"]: raise ValueError("交易环境或凭证已变化，请刷新当前持仓")
    if confirmation.strip().upper()!=str(pending["confirmation"]).upper(): raise ValueError(f"确认短语必须精确为：{pending['confirmation']}")
    intent=_consume_intent(close_token)
    target=_position_match(_fetch_positions(env, intent["instId"]),intent)
    if not target: raise ValueError("目标仓位已不存在，请刷新")
    actual=abs(float(target.get("pos",0) or 0)); tolerance=max(1e-12,actual*1e-6)
    if abs(actual-intent["expected_size"])>tolerance: raise ValueError(f"仓位数量已从 {intent['expected_size']} 变化为 {actual}，请刷新")
    target_side=intent["posSide"] if intent["posSide"] in {"long","short"} else ("long" if float(target.get("pos",0) or 0)>0 else "short")
    canceled=[]; cancel_failures=[]
    # Cancel active regular orders
    for order in _fetch_pending_orders(env, intent["instId"]):
        order_side=str(order.get("posSide") or "net").lower()
        if order_side not in {target_side,"net"}: continue
        order_id=str(order.get("ordId") or "")
        if order_id:
            try:
                _cancel_regular_order(env, intent["instId"], order_id)
                canceled.append(order_id)
            except Exception as exc:
                cancel_failures.append(f"{order_id}: {exc}")

    if cancel_failures:
        raise RuntimeError("平仓前存在无法撤销的同仓位委托：" + "; ".join(cancel_failures))
    close_side = intent["posSide"] if intent["posSide"] in {"long", "short"} else "net"
    # Route emergency closures through the same signed venue client as strategy orders.
    # Protective algo SL/TP orders are swept ONLY after flat confirmation so failed/partial closes never leave naked exposure.
    close_result=okx_rest.close_position(
        intent["instId"], close_side,
        td_mode=str(target.get("mgnMode") or "cross"),
        auto_cxl=True, cl_ord_id=f"astraclose{int(time.time() * 1000) % 10000000000}", env=env)
    remaining=actual
    for _ in range(10):
        time.sleep(.7); current=_position_match(_fetch_positions(env, intent["instId"]),intent)
        remaining=abs(float(current.get("pos",0) or 0)) if current else 0.0
        if remaining<=tolerance: break
    if remaining>tolerance: raise RuntimeError(f"平仓请求已受理但仓位未确认归零，剩余 {remaining}；请刷新，禁止重复点击")
    try:
        for ao in pending_algo_orders(intent["instId"], env=env):
            ao_side = str(ao.get("posSide") or "net").lower()
            if ao_side in {target_side, "net"}:
                algo_id = str(ao.get("algoId") or "")
                if algo_id:
                    try:
                        cancel_algo_orders([algo_id], inst_id=intent["instId"], env=env)
                        canceled.append(f"algo:{algo_id}")
                    except Exception as exc:
                        logger.warning("Cancel algo order %s failed after flat confirmation: %s", algo_id, exc)
    except Exception as exc:
        logger.warning("Scanning algo orders failed after close: %s", exc)
    return {"status":"confirmed_closed","environment":env.mode,"instId":intent["instId"],"posSide":intent["posSide"],"closed_size":actual,"canceled_entry_orders":canceled,"close_result":close_result}


# attachAlgoOrds 附带算法单保护核验（普通订单完全成交后才会生成附带算法单，须回读 pending algo 逐腿核验）
PROTECTION_STATES = ("PROTECTION_PENDING", "PROTECTED", "UNPROTECTED")


def _dec_eq(a: Any, b: Any) -> bool:
    """十进制字符串等值（不做 float 比较，防精度漂移）。"""
    from decimal import Decimal, InvalidOperation
    if a in (None, "") or b in (None, ""):
        return False
    try:
        return Decimal(str(a)) == Decimal(str(b))
    except (InvalidOperation, ValueError):
        return str(a) == str(b)


def _dec_num(v: Any):
    """十进制解析 → Decimal；None = 不可量化（缺失/非法），供短缺判定的保守兜底。"""
    from decimal import Decimal, InvalidOperation
    if v in (None, ""):
        return None
    try:
        return Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None


def _dec_text(d) -> str:
    """Decimal → 人话数量（4.000→'4'；不做 float 往返）。"""
    s = str(d.normalize())
    return s if "E" not in s.upper() else str(int(d))


def verify_attached_protection(*, inst_id: str, expected_legs: list[dict[str, Any]],
                               attach_rows: list[dict[str, Any]] | None = None,
                               pending_rows: list[dict[str, Any]],
                               main_order_state: str | None = None) -> dict[str, Any]:
    """主单附带保护腿回读核验（expected_legs / attach_rows / pending_rows -> 状态与逐腿明细）。

    回读行数量累加小于期望时判为结构性短缺（UNPROTECTED）；回执出现 failCode 时判为未创建；
    非单行精确匹配或中间态保持 PROTECTION_PENDING。HTTP 200 本身不视为受保护。
    """
    if str(main_order_state or "").lower() in ("canceled", "cancelled"):
        # 主单直接终态 canceled（含 post_only/mmp 拒单直达）时永不成交，附带算法单不会提交
        return {"status": "UNPROTECTED", "legs": [{"kind": leg.get("kind"), "state": "not_submitted",
                "reason": "主单已终态 canceled，attachAlgoOrds 永不提交"} for leg in expected_legs],
                "detail": "主单直接终态（canceled），附带保护从未提交——按未保护处理，不等待 live"}
    legs_out: list[dict[str, Any]] = []
    any_failed = any_pending = all_ok = False
    any_shortfall = False
    for leg in expected_legs:
        kind = str(leg.get("kind") or "")
        # ① 受理回执 failCode/failReason 非空 ⇒ 该腿明确未创建（HTTP 200 不代表受保护）
        fail = None
        for ar in attach_rows or []:
            if not isinstance(ar, dict):
                continue
            same = (leg.get("attach_algo_cl_ord_id")
                    and str(ar.get("attachAlgoClOrdId") or "") == str(leg["attach_algo_cl_ord_id"]))
            if not same:
                same = (_dec_eq(ar.get("sz"), leg.get("sz"))
                        and _dec_eq(ar.get("tpTriggerPx") or ar.get("slTriggerPx") or ar.get("xPrice"),
                                    leg.get("x_price"))
                        and (ar.get("side") in (None, "", leg.get("side"))))
            fc = str(ar.get("failCode") or "")
            if same and fc and fc != "0":
                fail = (fc, str(ar.get("failReason") or ""))
                break
        if fail:
            legs_out.append({"kind": kind, "state": "failed", "failCode": fail[0],
                             "failReason": fail[1]})
            any_failed = True
            continue
        # pending 回读逐腿核验（精确匹配 -> protected；数量不足候选 -> shortfall_rows；其余中间态留在 pending_readback）
        hit = None
        shortfall_rows: list[dict[str, Any]] = []
        loose_row = False   # 见过不可量化/超量行：信息不齐时不武断判短缺
        exp_sz = _dec_num(leg.get("sz"))
        for pr in pending_rows or []:
            if not isinstance(pr, dict):
                continue
            if str(pr.get("instId") or "") != str(inst_id):
                continue
            if leg.get("side") and str(pr.get("side") or "") != str(leg["side"]):
                continue
            if leg.get("x_price") not in (None, ""):
                trig = pr.get("xPrice") or pr.get("tpTriggerPx") or pr.get("slTriggerPx")
                if not _dec_eq(trig, leg["x_price"]):
                    continue
            if exp_sz is not None:
                got_sz = _dec_num(pr.get("sz"))
                if got_sz is None or got_sz > exp_sz:
                    loose_row = True           # 不判短缺也不记精确覆盖
                    continue
                if got_sz < exp_sz:
                    shortfall_rows.append(pr)
                    continue               # 暂记短缺，继续找精确行
            hit = pr
            break
        if hit is not None:
            legs_out.append({"kind": kind, "state": "protected",
                             "algoId": str(hit.get("algoId") or "")})
        else:
            rows_sum = None
            if exp_sz is not None and shortfall_rows and not loose_row:
                from decimal import Decimal
                rows_sum = sum((_dec_num(r.get("sz")) for r in shortfall_rows),
                               Decimal("0"))
            if rows_sum is not None and rows_sum < exp_sz:
                # 结构性短缺：覆盖数量 < 主单成交量——不是「还没回读到」，
                # 等待与补挂是两回事，显式 UNPROTECTED 让下游能反应。
                legs_out.append({"kind": kind, "state": "coverage_shortfall",
                                 "reason": f"covered {_dec_text(rows_sum)} < filled {_dec_text(exp_sz)}",
                                 "algo_ids": [str(r.get("algoId") or "") for r in shortfall_rows]})
                any_shortfall = True
            else:
                legs_out.append({"kind": kind, "state": "pending_readback",
                                 "reason": "回执无 failCode 但 pending 未见——attach 于完全成交后提交，"
                                           "可能尚未生效，须再回读；期间不得宣称受保护"})
                any_pending = True
    all_ok = all(leg["state"] == "protected" for leg in legs_out) and bool(legs_out)
    if any_failed or any_shortfall or (str(main_order_state or "").lower() == "filled"
                                       and not any_pending and not all_ok):
        status = "UNPROTECTED"
        detail = ("存在未受理/缺失/覆盖数量结构性短缺（covered<filled，非等待可解）的保护腿"
                  "——按未保护处理（审计：不得凭 200 宣称保护生效）")
    elif all_ok:
        status = "PROTECTED"
        detail = "全部保护腿经 pending 回读覆盖账户/合约/方向/数量/触发值核验"
    else:
        status = "PROTECTION_PENDING"
        detail = "部分腿尚未回读到，暂不认定受保护，窗口内复核"
    return {"status": status, "legs": legs_out, "detail": detail}


def readback_attached_protection(inst_id: str, expected_legs: list[dict[str, Any]], *,
                                 attach_rows: list[dict[str, Any]] | None = None,
                                 main_order_state: str | None = None,
                                 env: OKXEnvironment | None = None) -> dict[str, Any]:
    """便利包装：私有只读回读 pending algo 后过纯函数核验（零写请求）。"""
    env = env or current_environment()
    rows = pending_algo_orders(inst_id, env=env)
    return verify_attached_protection(inst_id=inst_id, expected_legs=expected_legs,
                                      attach_rows=attach_rows, pending_rows=rows,
                                      main_order_state=main_order_state)
