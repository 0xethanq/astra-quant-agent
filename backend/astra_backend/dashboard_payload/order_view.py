"""将交易所原始挂单数据规范化为前端仪表盘挂单行（reduceOnly 按字符串比较，不参与杠杆算术）。"""
from __future__ import annotations

__all__ = ["collect_pending_order_rows"]


def _active_edition():
    try:
        from astra_backend.editions import get_edition

        return get_edition()
    except Exception:
        return None


def _clean_order_inst(inst_id: str, edition) -> str:
    raw = str(inst_id or "")
    if edition is None or edition.venue == "okx":
        return raw.replace("-USDT-SWAP", "").replace("-SWAP", "")
    if edition.symbol_suffix and raw.endswith(edition.symbol_suffix):
        return raw[: -len(edition.symbol_suffix)]
    return raw.replace("-USDT-SWAP", "").replace("-SWAP", "").replace("_USDT", "")


def collect_pending_order_rows(orders_data, pending_orders_list, *, tz_beijing, datetime):
    """把交易所挂单原始行规范化后 append 进 `pending_orders_list`。

    `orders_data` 不是 list 时什么都不做，与原文 `if isinstance(orders_data, list):`
    守卫等价。

    返回本段追加的行数（便于调用方/测试断言），不影响既有语义。
    """
    added = 0
    edition = _active_edition()
    venue_key = edition.venue if edition is not None else "okx"

    if isinstance(orders_data, list):
        for o in orders_data:
            c_ts = int(o.get("cTime", 0) or 0) / 1000.0
            c_time_str = datetime.datetime.fromtimestamp(c_ts, tz=tz_beijing).strftime("%m-%d %H:%M:%S") if c_ts > 0 else "--"
            inst_id = o.get("instId", "")
            inst_clean = _clean_order_inst(inst_id, edition)
            side_raw = str(o.get("side", "")).lower()
            pos_side = str(o.get("posSide", "net")).lower()
            reduce_only = str(o.get("reduceOnly", "false")).lower() == "true"
            ord_type = str(o.get("ordType", "limit")).lower()
            raw_px = str(o.get("px") or "").strip()

            if reduce_only:
                if side_raw == "sell":
                    side_label = "市价平多" if ord_type == "market" else "限价平多"
                    is_long = False
                    side_color = "rose"
                else:
                    side_label = "市价平空" if ord_type == "market" else "限价平空"
                    is_long = True
                    side_color = "emerald"
            else:
                if side_raw == "buy":
                    side_label = "市价买多" if ord_type == "market" else "限价买多"
                    is_long = True
                    side_color = "emerald"
                else:
                    side_label = "市价卖空" if ord_type == "market" else "限价卖空"
                    is_long = False
                    side_color = "rose"

            if not raw_px or raw_px == "0":
                px_display = "市价" if ord_type == "market" else "--"
            else:
                try:
                    px_float = float(raw_px)
                    px_display = f"{px_float:g}"
                except ValueError:
                    px_display = raw_px

            attach_list = o.get("attachAlgoOrds", [])
            tp_px = "--"
            sl_px = "--"
            if attach_list and len(attach_list) > 0:
                att = attach_list[0]
                tp_px = str(att.get("tpTriggerPx") or "--")
                sl_px = str(att.get("slTriggerPx") or "--")

            try:
                from scripts.okx_runtime import current_environment
                _okx_env = current_environment()
                _acc_mode = "DEMO" if _okx_env.simulated else "LIVE"
                _env_mode = _okx_env.mode.lower()
            except Exception:
                _acc_mode = "DEMO"
                _env_mode = "demo"

            _margin_usdt = None
            try:
                from scripts.instrument_pool import load_instruments
                # 面值只认池子（单一事实源）。池子里没有该标的 ⇒ 不猜 1.0/其它面值，
                # 直接给 None（前端回落成原生张数）—— 捏造的保证金比没有更危险。
                ct_val = 0.0
                for target_item in load_instruments():
                    if target_item.get("instId") == inst_id or target_item.get("name") == inst_clean:
                        ct_val = float(target_item.get("ctVal", 0.0) or 0.0)
                        break
                _px_float = float(raw_px) if (raw_px and raw_px != "0") else 0.0
                _sz_float = abs(float(o.get("sz", 0) or 0))
                _lev_num = float(str(o.get("lever", "3")).replace("x", "") or 3.0)
                if _lev_num <= 0:
                    _lev_num = 3.0
                if _px_float > 0 and _sz_float > 0 and ct_val > 0:
                    _margin_usdt = round((_sz_float * ct_val * _px_float) / _lev_num, 2)
            except Exception:
                _margin_usdt = None

            pending_orders_list.append({
                "venue": venue_key,
                "exchange": venue_key,
                "ordId": str(o.get("ordId", "")),
                "name": inst_clean,
                "inst": inst_clean,
                "instId": inst_id,
                "side": "buy" if side_raw == "buy" else "sell",
                "side_label": side_label,
                "side_raw": side_raw,
                "posSide": pos_side,
                "is_long": is_long,
                "side_color": side_color,
                "ord_type": ord_type,
                "lever": f"{o.get('lever', '3')}x",
                "px": px_display,
                # sz 仅作对账参考，前台统一展示保证金与名义额口径（见 scripts/trader/notifications.py）
                "sz": str(o.get("sz", "--")),
                "margin_usdt": _margin_usdt,
                "notional_usdt": (round(_margin_usdt * _lev_num, 2)
                                  if _margin_usdt else None),
                "cTime": str(o.get("cTime", "")),
                "time": c_time_str,
                "state": str(o.get("state", "live")),
                "tp_px": tp_px,
                "sl_px": sl_px,
                "account_mode": _acc_mode,
                "environment": _env_mode,
            })
            added += 1

    return added
