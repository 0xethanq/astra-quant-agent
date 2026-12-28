"""Circuit breaker engine: Black swan sentinel, daily loss limits, and stop cooldowns."""
from __future__ import annotations
import datetime
from decimal import Decimal, ROUND_HALF_UP
import json
import os
import time
from pathlib import Path
from typing import Dict, Any, Tuple, Optional

from scripts.risk_constants import STOP_COOLDOWN_MINUTES
from astra_backend.config import resolve_data_dir
from astra_backend.time_utils import business_day, get_business_timezone
from astra_backend.execution.sizing import effective_daily_loss_limit
from astra_backend.file_locks import file_lock
from astra_backend.execution.cooldowns import (
    add_stop_cooldown as _cooldowns_add,
    is_in_stop_cooldown as _cooldowns_is_in,
    load_stop_cooldowns as _cooldowns_load,
    read_stop_cooldowns_state as _cooldowns_read_state,
)
import logging
from .ledger_amounts import account_mode, amount, lifecycle_rows, missing_after_start, net_pnl, outcome, validate_daily
_logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = resolve_data_dir(ROOT)
NEWS_SENTIMENT_FILE = DATA_DIR / "news_sentiment.json"
CIRCUIT_BREAKER_FILE = DATA_DIR / "circuit_breaker.json"
LEDGER_JSON_FILE = DATA_DIR / "trading_ledger.json"
# stop_cooldown.json 与交易主流程共享同一文件约定
STOP_COOLDOWN_FILE = DATA_DIR / "stop_cooldown.json"


def ledger_daily_closed_pnl(ledger, environment_mode: str, today_str: str) -> float:
    """按当前资金环境聚合当日已平仓盈亏（Decimal 精确累加；缺少环境标签或当前环境未知时保守计入）。"""
    want = str(environment_mode or "").strip().lower()
    total = Decimal("0")
    for t in ledger:
        try:
            if t.get("status") != "closed":
                continue
            if business_day(t.get("close_time")) != today_str:
                continue
            row_env = account_mode(t)
            if row_env in ("live", "demo") and want and row_env != want:
                continue
            total += net_pnl(t)
        except (TypeError, ValueError) as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            continue
    return float(total)


def ledger_today_stats(ledger, environment_mode: str, today_str: str) -> Dict[str, Any]:
    """计算当日已实现盈亏与胜负统计（与 ledger_daily_closed_pnl 保持同一环境过滤与尘单口径）。"""
    want = str(environment_mode or "").strip().lower()
    d_gross = Decimal("0")
    d_fees = Decimal("0")
    d_funding = Decimal("0")
    d_net = Decimal("0")
    win_trades = 0
    loss_trades = 0
    invalid_rows = 0
    for t in ledger:
        try:
            if t.get("status") != "closed":
                continue
            if business_day(t.get("close_time")) != today_str:
                continue
            row_env = account_mode(t)
            if row_env in ("live", "demo") and want and row_env != want:
                continue
            net = net_pnl(t)
            d_net += net
            gross = amount(t.get("gross_pnl") or 0)
            fees = amount(t.get("fee") or 0)
            funding = amount(t.get("funding_fee") or 0)
            d_gross += gross
            d_fees += fees
            d_funding += funding
            if outcome(t, net) == "scratch":
                continue
            if net > 0:
                win_trades += 1
            elif net < 0:
                loss_trades += 1
        except (TypeError, ValueError) as exc:
            invalid_rows += 1
            _logger.warning("Invalid ledger KPI row: %s", type(exc).__name__)
    closed_n = win_trades + loss_trades

    def _round2(val: Decimal) -> float:
        return float(val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

    return {
        "realized_gross": _round2(d_gross),
        "fees_paid": _round2(d_fees),
        "funding_paid": _round2(d_funding),
        "net_realized": _round2(d_net),
        "win_trades": win_trades,
        "loss_trades": loss_trades,
        "win_rate": round(win_trades / closed_n * 100, 1) if closed_n else 0.0,
        "source": "ledger",
        "invalid_rows": invalid_rows,
    }


def _read_stop_cooldowns_state() -> Tuple[Dict[str, Any], bool]:
    return _cooldowns_read_state(STOP_COOLDOWN_FILE)


def load_stop_cooldowns() -> Dict[str, Any]:
    return _cooldowns_load(STOP_COOLDOWN_FILE)


def _atomic_write_json(path, payload) -> None:
    """与 trader._atomic_write_json / secrets 同路数（mkstemp+fsync+replace）。"""
    import tempfile
    d = str(Path(path).parent)
    fd, tmp = tempfile.mkstemp(prefix="." + Path(path).name + "-", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
        raise


def _resolve_cooldown_env() -> Optional[str]:
    try:
        from scripts.okx_runtime import current_environment
        mode = str(current_environment().mode or "").strip().lower()
        return mode or None
    except Exception:
        return None


def add_stop_cooldown(inst_id: str, side: str, reason: str = "止损冷却") -> None:
    return _cooldowns_add(inst_id, side, STOP_COOLDOWN_FILE, reason=reason, lock=file_lock,
                          atomic_write_json=_atomic_write_json,
                          environment=_resolve_cooldown_env())


def is_in_stop_cooldown(inst_id: str, side: str) -> bool:
    return _cooldowns_is_in(inst_id, side, STOP_COOLDOWN_FILE,
                            STOP_COOLDOWN_MINUTES * 60,
                            environment=_resolve_cooldown_env())


def check_black_swan_sentinel(fetch_candles_fn=None) -> Tuple[bool, str]:
    """Minute-level Black Swan Sentinel: fail-closed against extreme plunges and severe news."""
    if fetch_candles_fn is None:
        from scripts.market_data_service import fetch_candles
        fetch_candles_fn = fetch_candles

    try:
        candles = fetch_candles_fn("BTC-USDT-SWAP", bar="15m", limit=3)
    except Exception as exc:
        return True, f"🚨 黑天鹅熔断：统一行情通道异常 ({type(exc).__name__})，不可判定=不放松，保守暂停新开仓"
    if not candles or len(candles) < 2:
        return True, "🚨 黑天鹅熔断：统一行情通道无有效数据（双域+备源皆断），不可判定=不放松，保守暂停新开仓"
    try:
        latest_c = candles[0]
        c_open = float(latest_c[1])
        c_close = float(latest_c[4])
        c_low = float(latest_c[3])
        if c_open <= 0:
            return True, "🚨 黑天鹅熔断：行情开盘价非正不可判定，不可判定=不放松，保守暂停新开仓"
        drop_pct = (c_close - c_open) / c_open * 100.0
        if drop_pct <= -3.0 or ((c_low - c_open) / c_open * 100.0 <= -4.0):
            return True, f"🚨 监测到 BTC 15M 级别发生断崖式暴跌插针 ({drop_pct:.2f}%)，触发全网黑天鹅紧急熔断！"
    except (ValueError, TypeError, IndexError, ZeroDivisionError):
        return True, "🚨 黑天鹅熔断：行情数据格式异常不可判定，不可判定=不放松，保守暂停新开仓"

    if NEWS_SENTIMENT_FILE.exists():
        try:
            with open(NEWS_SENTIMENT_FILE, "r", encoding="utf-8") as f:
                n_data = json.load(f)
            raw_score = n_data.get("overall_score")
            if raw_score is not None:
                score = float(raw_score)
                if score <= 20.0:
                    return True, f"🚨 监测到突发黑天鹅极度恶性利空舆情 (情绪指数: {score:.1f})，触发全网黑天鹅紧急熔断！"
        except Exception:
            return True, "🚨 黑天鹅熔断：新闻情绪缓存损坏不可判定，不可判定=不放松，保守暂停新开仓"

    return False, ""


def is_circuit_breaker_active(
    usdt_available: Optional[float] = None,
    fetch_candles_fn=None,
    *,
    open_positions=None,
) -> Tuple[bool, str]:
    """Unified circuit breaker check combining black swan sentinel, state file, and daily loss."""
    from scripts.okx_runtime import current_environment
    bs_active, bs_reason = check_black_swan_sentinel(fetch_candles_fn=fetch_candles_fn)
    if bs_active:
        return True, bs_reason

    try:
        ws_hit, ws_reason = check_ws_stream_alerts(ws_health_path=CIRCUIT_BREAKER_FILE.parent / "market_stream_health.json")
        if ws_hit:
            return True, ws_reason
    except Exception as ws_exc:
        _logger.debug("WS stream alert check skipped: %s", ws_exc)

    if CIRCUIT_BREAKER_FILE.exists():
        try:
            with open(CIRCUIT_BREAKER_FILE, "r", encoding="utf-8") as f:
                cb = json.load(f)
            expires_at = float(cb.get("expires_at_ts", 0) or 0)
            active = bool(cb.get("active")) or cb.get("status") == "triggered"
            if active and (expires_at <= 0 or time.time() < expires_at):
                return True, cb.get("reason") or cb.get("headline") or "黑天鹅极端行情熔断中"
        except Exception as e:
            return True, f"熔断状态文件损坏，安全暂停开仓: {e}"

    today_pnl = 0.0
    _equity_for_cap = _resolve_circuit_equity_usdt(usdt_available, open_positions=open_positions)
    _loss_cap = effective_daily_loss_limit(_equity_for_cap)
    if LEDGER_JSON_FILE.exists():
        try:
            with open(LEDGER_JSON_FILE, "r", encoding="utf-8") as f:
                ledger = lifecycle_rows(json.load(f))
            tz_biz = get_business_timezone()
            today_str = datetime.datetime.now(tz_biz).strftime("%Y-%m-%d")
            try:
                _mode = str(current_environment().mode or "")
            except Exception:
                _mode = ""  # 环境不可判 → ledger_daily_closed_pnl 保守全计
            validate_daily(ledger, _mode, today_str, LEDGER_JSON_FILE)
            today_pnl = ledger_daily_closed_pnl(ledger, _mode, today_str)
            if today_pnl < -_loss_cap:
                return True, f"今日累计回撤 ({today_pnl:.2f}U) 触及单日最大风控熔断限额 ({_loss_cap}U｜按可用余额自适应)"
        except Exception as e:
            return True, f"日亏损风控数据读取失败，安全暂停开仓: {e}"
    elif missing_after_start(LEDGER_JSON_FILE, current_environment) or open_positions:
        return True, "运行中台账缺失，安全暂停开仓"

    if open_positions:
        try:
            from astra_backend.execution.portfolio_risk import compute_mtm_daily_drawdown_usdt
            mtm_pnl = compute_mtm_daily_drawdown_usdt(today_pnl, open_positions)
            if mtm_pnl < -_loss_cap:
                return True, f"今日盯市回撤 ({mtm_pnl:.2f}U, 已实现 {today_pnl:.2f}U) 触及单日最大风控熔断限额 ({_loss_cap}U｜MTM)"
        except Exception as e:
            return True, f"MTM 日亏损风控核算失败，安全暂停开仓: {e}"

    return False, ""


def _resolve_circuit_equity_usdt(usdt_available: Optional[float], open_positions: Optional[list] = None) -> Optional[float]:
    """Use cached total equity (or available + open position margin) for daily loss cap."""
    avail = max(0.0, float(usdt_available or 0.0)) if usdt_available is not None else 0.0
    try:
        from scripts import okx_rest as _okx_rest

        snap = _okx_rest.last_balance_equity() if hasattr(_okx_rest, "last_balance_equity") else None
        if isinstance(snap, dict):
            eq = float(snap.get("total_eq") or snap.get("usdt_eq") or 0.0)
            if eq > 0:
                return max(eq, avail)
    except Exception as exc:
        _logger.debug("Cached balance equity unavailable for circuit_breaker: %s", exc)
    open_margin = 0.0
    for p in open_positions or ():
        if not isinstance(p, dict):
            continue
        try:
            m_val = float(p.get("margin") or p.get("imr") or 0.0)
        except (TypeError, ValueError):
            m_val = 0.0
        if m_val > 0:
            open_margin += m_val
    return (avail + open_margin) if (usdt_available is not None or open_margin > 0) else None


def check_ws_stream_alerts(
    max_age_seconds: float = 180.0,
    *,
    ws_health_path: Optional[Path | str] = None,
) -> Tuple[bool, str]:
    """检查常驻 WS 行情旁车的实时告警（稳定币脱锚 / BTC 闪崩）。"""
    ws_path = Path(ws_health_path) if ws_health_path is not None else (DATA_DIR / "market_stream_health.json")
    if not ws_path.exists():
        return False, ""
    try:
        with open(ws_path, "r", encoding="utf-8") as wf:
            ws_data = json.load(wf)
        if not isinstance(ws_data, dict):
            return True, "🚨 WS实时旁车状态格式损坏，安全暂停开仓"
        for al in ws_data.get("alerts") or ():
            if not isinstance(al, dict):
                continue
            al_ts_s = float(al.get("ts_ms") or 0.0) / 1000.0
            if al_ts_s > 0 and (time.time() - al_ts_s) <= max_age_seconds:
                return True, f"🚨 WS实时旁车黑天鹅拦截: {al.get('detail') or al.get('type')}"
    except FileNotFoundError:
        return False, ""
    except Exception as exc:
        return True, f"🚨 WS实时旁车状态损坏不可判定（fail-closed）: {exc}"
    return False, ""


def is_mtm_circuit_breaker_active(
    usdt_available: Optional[float] = None,
    fetch_candles_fn=None,
    *,
    open_positions: Optional[list] = None,
    accrued_funding_usdt: float = 0.0,
) -> Tuple[bool, str]:
    """增强版风控熔断检查：WS 实时预警 + 常规熔断 + 盯市浮亏(MTM)每日回撤限额。"""
    ws_hit, ws_reason = check_ws_stream_alerts()
    if ws_hit:
        return True, ws_reason
    active, reason = is_circuit_breaker_active(usdt_available=usdt_available, fetch_candles_fn=fetch_candles_fn)
    if active:
        return True, reason
    if open_positions is not None:
        try:
            today_realized = 0.0
            if LEDGER_JSON_FILE.exists():
                with open(LEDGER_JSON_FILE, "r", encoding="utf-8") as f:
                    ledger = lifecycle_rows(json.load(f))
                tz_biz = get_business_timezone()
                today_str = datetime.datetime.now(tz_biz).strftime("%Y-%m-%d")
                try:
                    from scripts.okx_runtime import current_environment
                    _mode = str(current_environment().mode or "")
                except Exception:
                    _mode = ""
                validate_daily(ledger, _mode, today_str, LEDGER_JSON_FILE)
                today_realized = ledger_daily_closed_pnl(ledger, _mode, today_str)
            from astra_backend.execution.portfolio_risk import compute_mtm_daily_drawdown_usdt
            today_mtm = compute_mtm_daily_drawdown_usdt(today_realized, open_positions, accrued_funding_usdt=accrued_funding_usdt)
            _loss_cap = effective_daily_loss_limit(_resolve_circuit_equity_usdt(usdt_available, open_positions=open_positions))
            if today_mtm < -_loss_cap:
                return True, f"今日盯市累计回撤 ({today_mtm:.2f}U) 触及单日风控限额 ({_loss_cap}U)"
        except Exception as e:
            return True, f"MTM 日亏损风控读取失败，安全暂停开仓: {e}"
    return False, ""
