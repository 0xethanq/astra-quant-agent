"""ASTRA 执行层风控参数 —— 单一事实源 (Single Source of Truth).

交易进程启动时加载后台保存的风控配置，旧环境变量提供首次迁移的值。

约定：
- 每个参数的环境变量键以 ASTRA_ 前缀命名，默认值与历史硬编码值完全一致；
- DEFAULTS 表同时被 astra_backend/risk_config.py（管理页 schema）引用，
  防止 UI 默认值与执行层默认值漂移；
- 提示词侧（ai_brain_trader 的 {{risk_budget}} 等）必须从这里取值插值，
  保持「提示词口径 == 代码口径」。
"""
from __future__ import annotations

import logging
import math
import sys
from pathlib import Path
from typing import Mapping
_logger = logging.getLogger(__name__)

_THIS_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = _THIS_DIR.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

# ── 默认值表（供后台风控管理页 schema 引用，键 = 环境变量名） ────
# 注意：必须是字面量默认值，绝不能引用上面「已按 .env 解析」的常量——
# 否则后台进程在用户应用过套件后重启，DEFAULTS 会被 .env 污染，
# 导致「均衡波段」套件写入用户当前值、UI「默认」提示失真。
DEFAULTS = {
    "ASTRA_PORTFOLIO_RISK_BUDGET_USDT": 0.0,
    "ASTRA_MAX_TOTAL_EXPOSURE_USDT": 0.0,
    "ASTRA_MAX_CONCURRENT_POSITIONS": 0,
    "ASTRA_MAX_SAME_DIRECTION_POSITIONS": 2,
    "ASTRA_MAX_MARGIN_EQUITY_RATIO": 0.30,
    "ASTRA_SINGLE_ASSET_EQUITY_RATIO": 0.40,
    "ASTRA_MAX_SINGLE_ASSET_MARGIN_USDT": 1200.0,
    "ASTRA_MIN_LEVERAGE": 2.0,
    "ASTRA_MAX_LEVERAGE": 8.0,
    "ASTRA_RISK_PER_TRADE_RATIO": 0.015,
    "ASTRA_MAX_RISK_PER_TRADE_USDT": 0.0,
    "ASTRA_MIN_RISK_REWARD": 1.4,
    "ASTRA_MAX_RISK_REWARD": 3.5,
    "ASTRA_MIN_ENTRY_CONFIDENCE": 62.0,
    "ASTRA_CONFIDENCE_TIER_SIZING_ENABLED": 0,
    "ASTRA_LOW_CONF_RISK_SCALE": 0.45,
    "ASTRA_MID_CONF_THRESHOLD": 70.0,
    "ASTRA_HIGH_CONF_THRESHOLD": 78.0,
    "ASTRA_TIME_DECAY_STOP_R": 0.0,
    "ASTRA_STOP_LOSS_ATR_MULT": 2.0,
    "ASTRA_MAX_DAILY_LOSS_USDT": 300.0,
    "ASTRA_DAILY_LOSS_EQUITY_RATIO": 0.075,
    "ASTRA_TIME_STOP_HOURS": 0.0,
    "ASTRA_TIME_STOP_ATR_BAND": 0.20,
    "ASTRA_STOP_COOLDOWN_MINUTES": 60,
    "ASTRA_MAX_SCALE_IN_COUNT": 1,
    "ASTRA_MIN_SCALE_IN_PROFIT_RATIO": 0.008,
    "ASTRA_MIN_SCALE_IN_CONFIDENCE": 72.0,
    "ASTRA_SCALE_OUT_ENABLED": 1,
    "ASTRA_SCALE_OUT_RATIO": 0.40,
    "ASTRA_SCALE_OUT_TRIGGER_ATR": 1.60,
    "ASTRA_MAX_TAKE_PROFIT_ATR": 3.50,
    "ASTRA_MAX_PORTFOLIO_OPEN_RISK_R": 2.5,
    "ASTRA_MAX_CORRELATED_RISK_R": 1.5,
    "ASTRA_MAX_INITIAL_ENTRY_RISK_R": 1.0,
    "ASTRA_COUNTER_4H_RISK_SCALE": 0.5,
    "ASTRA_COUNTER_4H_MIN_CONFIDENCE": 74.0,
    "ASTRA_LIMIT_ORDER_TTL_MINUTES": 15,
    "ASTRA_LIMIT_ORDER_DRIFT_ATR": 1.6,
    "ASTRA_MACRO_COUNTER_FILTER": 1,
    "ASTRA_MACRO_COUNTER_MIN_CONFIDENCE": 68.0,
    "ASTRA_MIN_STOP_LOSS_ATR_MULT": 1.15,
    "ASTRA_AI_CLOSE_MIN_HOLD_MINUTES": 45.0,
    "ASTRA_AI_CLOSE_EMERGENCY_CONFIDENCE": 88.0,
    "ASTRA_SMART_MARKET_DIST_PCT": 0.0035,
    "ASTRA_SMART_MARKET_CONFIDENCE": 70.0,
    "ASTRA_MAX_PRICE_CROSS_PCT": 0.005,
    "ASTRA_MAX_PRICE_FAR_PCT": 0.50,
    "ASTRA_MAX_VENUE_PRICE_DRIFT_PCT": 0.005,
    "ASTRA_MAX_VENUE_SPREAD_PCT": 0.003,
    "ASTRA_MAX_ADVERSE_FUNDING_PCT": 0.0005,
    "ASTRA_AI_CLOSE_MIN_PROFIT_R": 0.65,
    "ASTRA_WHIPSAW_REVERSE_COOLDOWN_MINUTES": 60,
    "ASTRA_AI_DECISION_INTERVAL_MINUTES": 60,
    "ASTRA_EVENT_WAKEUP_ENABLED": 1,
    "ASTRA_TP_AMEND_MIN_STEP_ATR": 0.25,
    "ASTRA_TP_ALLOW_ADVERSE": 1,
    "ASTRA_SCALE_OUT_LEGS_ENABLED": 1,
    "ASTRA_SHADOW_EVAL_ENABLED": 0,
    "ASTRA_NEWS_FRESH_TTL_SECONDS": 900.0,
    "ASTRA_CHANDELIER_4H_EXIT": 0,
    "ASTRA_EVOLUTION_MIN_TRADES": 0,
}

RISK_ENV_KEYS = tuple(DEFAULTS.keys())
#: Canonical strategy release identifier bumped when a new shipped strategy suite/prompt baseline deploys.
STRATEGY_RELEASE_ID = "2026.12-balanced-v2-tiers.6"

# 单一实例
# 本文件既能被 `import risk_constants`（scripts/ 在 sys.path 上，交易脚本走这条）
# 也能被 `import scripts.risk_constants`（仓库根在 sys.path 上，后端/测试走这条）导入。
# Python 对这两个名字会创建**两个模块对象**，各自独立读一次 .env，于是"单一事实源"
# 名不副实：测试 `importlib.reload(risk_constants)` 之后，`scripts.risk_constants` 里
# 仍是旧值（反向亦然），而 sizing/execution 引用的是后者。
# 这里把自己同时登记到两个名字下：先执行者胜出，后来者直接命中 sys.modules，不再二次执行。
for _alias in ("risk_constants", "scripts.risk_constants"):
    sys.modules.setdefault(_alias, sys.modules[__name__])
del _alias

# 独立运行（cron/手动）时也要拿到 .env 里的最新风控配置；backend 调度路径下重复加载无害。
try:
    from astra_backend.config import load_dotenv as _load_dotenv
    _load_dotenv(_PROJECT_ROOT / ".env")
except Exception as exc:
    logging.getLogger(__name__).debug("Standalone risk_constants dotenv load skipped: %s", exc)


from astra_backend.env_loader import env_mapping, env_value
from astra_backend.trading_settings import CONTROL_KEYS, config_path, load_into_environment

load_into_environment(config_path(_PROJECT_ROOT), (*RISK_ENV_KEYS, *CONTROL_KEYS))


def trading_parameter(key: str, values: Mapping[str, str | None] | None = None) -> float | int:
    """Read the native value, including legacy boolean encodings."""
    env = env_mapping() if values is None else values
    default = DEFAULTS[key]
    raw = env.get(key)
    if key == "ASTRA_SCALE_OUT_LEGS_ENABLED" and key not in env:
        return int(str(env.get("ASTRA_SCALE_OUT_LEG_MODE") or "").strip().lower() != "off")
    if key in {"ASTRA_MACRO_COUNTER_FILTER", "ASTRA_TP_ALLOW_ADVERSE", "ASTRA_SHADOW_EVAL_ENABLED",
               "ASTRA_SCALE_OUT_LEGS_ENABLED", "ASTRA_EVENT_WAKEUP_ENABLED",
               "ASTRA_CHANDELIER_4H_EXIT", "ASTRA_CONFIDENCE_TIER_SIZING_ENABLED"}:
        flag = str(raw or "").strip().lower()
        if flag in {"1", "true", "yes", "on"}:
            return 1
        if flag in {"0", "false", "no", "off"}:
            return 0
        return default
    try:
        number = float(raw)
        if math.isfinite(number):
            return int(number) if isinstance(default, int) else number
    except (TypeError, ValueError) as exc:
        _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
    return default


def _env_float(key: str, default: float) -> float:
    try:
        return float(env_value(key, "") or default)
    except (TypeError, ValueError):
        return default


def max_initial_entry_risk_r() -> float:
    return min(1.0, max(0.15, float(trading_parameter("ASTRA_MAX_INITIAL_ENTRY_RISK_R"))))


def _env_int(key: str, default: int) -> int:
    try:
        return int(float(env_value(key, "") or default))
    except (TypeError, ValueError):
        return default


# ── 组1 · 仓位与敞口 ──────────────────────────────────────────────
# 最大并发持仓数。0 = 自动跟随标的池容量（历史行为 len(TARGET_INSTRUMENTS)）。
MAX_CONCURRENT_POSITIONS_CAP = _env_int("ASTRA_MAX_CONCURRENT_POSITIONS", DEFAULTS["ASTRA_MAX_CONCURRENT_POSITIONS"])
# 同向持仓上限（多/空各自封顶），与提示词「同向单上限」共用同一口径。
MAX_SAME_DIRECTION_POSITIONS = _env_int("ASTRA_MAX_SAME_DIRECTION_POSITIONS", DEFAULTS["ASTRA_MAX_SAME_DIRECTION_POSITIONS"])
# 单笔下单保证金占可用余额硬顶。
MAX_MARGIN_EQUITY_RATIO = _env_float("ASTRA_MAX_MARGIN_EQUITY_RATIO", DEFAULTS["ASTRA_MAX_MARGIN_EQUITY_RATIO"])
# 单标的累计占用保证金（含金字塔加仓）占可用余额比例上限。
SINGLE_ASSET_EQUITY_RATIO = _env_float("ASTRA_SINGLE_ASSET_EQUITY_RATIO", DEFAULTS["ASTRA_SINGLE_ASSET_EQUITY_RATIO"])
# 单标的累计保证金绝对封顶（USDT，小资金账户按上面的比例自动收紧）。
MAX_SINGLE_ASSET_MARGIN = _env_float("ASTRA_MAX_SINGLE_ASSET_MARGIN_USDT", DEFAULTS["ASTRA_MAX_SINGLE_ASSET_MARGIN_USDT"])
# 单笔杠杆区间（AI 在 [下限, 上限] 内按信心自主裁决，执行层强制钳制到区间）。
MAX_LEVERAGE = _env_float("ASTRA_MAX_LEVERAGE", DEFAULTS["ASTRA_MAX_LEVERAGE"])
MIN_LEVERAGE = _env_float("ASTRA_MIN_LEVERAGE", DEFAULTS["ASTRA_MIN_LEVERAGE"])
# 交叉守卫：下限只允许更保守，不允许越过上限（后台分次保存时的中间态兜底）。
if MIN_LEVERAGE > MAX_LEVERAGE:
    MIN_LEVERAGE = MAX_LEVERAGE

# ── 组2 · 单笔风险 ────────────────────────────────────────────────
# 单笔 1R 风险额占可用余额比例（与池内绝对值取小）。
RISK_PER_TRADE_EQUITY_RATIO = _env_float("ASTRA_RISK_PER_TRADE_RATIO", DEFAULTS["ASTRA_RISK_PER_TRADE_RATIO"])
# 单笔风险额绝对封顶（USDT；0 = 不设绝对硬顶，纯按可用余额×单笔风险额占比动态推导）。
MAX_RISK_PER_TRADE_USDT = _env_float("ASTRA_MAX_RISK_PER_TRADE_USDT", DEFAULTS["ASTRA_MAX_RISK_PER_TRADE_USDT"])
# 最小盈亏比 R:R 硬底线，低于该值的报价被 order_risk 物理拦截。
MIN_RISK_REWARD_RATIO = _env_float("ASTRA_MIN_RISK_REWARD", DEFAULTS["ASTRA_MIN_RISK_REWARD"])
# 最大盈亏比 R:R 上限（防把止盈画到天际线导致无法止盈，须 >= MIN_RISK_REWARD）。
MAX_RISK_REWARD_RATIO = _env_float("ASTRA_MAX_RISK_REWARD", DEFAULTS["ASTRA_MAX_RISK_REWARD"])
if MAX_RISK_REWARD_RATIO < MIN_RISK_REWARD_RATIO:
    MAX_RISK_REWARD_RATIO = MIN_RISK_REWARD_RATIO
# 新开仓最低 AI 置信度门禁。
MIN_ENTRY_CONFIDENCE = _env_float("ASTRA_MIN_ENTRY_CONFIDENCE", DEFAULTS["ASTRA_MIN_ENTRY_CONFIDENCE"])

# ── 组3 · 止损与熔断 ──────────────────────────────────────────────
# 单笔基准止损 ATR 宽度（× 1H ATR）。
STOP_LOSS_ATR_MULT = _env_float("ASTRA_STOP_LOSS_ATR_MULT", DEFAULTS["ASTRA_STOP_LOSS_ATR_MULT"])
# 单日亏损熔断绝对封顶（USDT）。
MAX_DAILY_LOSS_USDT = _env_float("ASTRA_MAX_DAILY_LOSS_USDT", DEFAULTS["ASTRA_MAX_DAILY_LOSS_USDT"])
# 单日亏损熔断占可用余额比例（与绝对封顶取小）。
DAILY_LOSS_EQUITY_RATIO = _env_float("ASTRA_DAILY_LOSS_EQUITY_RATIO", DEFAULTS["ASTRA_DAILY_LOSS_EQUITY_RATIO"])
# 最长持仓时间（小时）：超时且波幅不足带宽的横盘仓位触发时间止损平仓（0=禁用）。
TIME_STOP_HOURS = _env_float("ASTRA_TIME_STOP_HOURS", DEFAULTS["ASTRA_TIME_STOP_HOURS"])
# 时间止损横盘判定带宽（×ATR），浮盈绝对值小于该带宽才视为无突破。
TIME_STOP_ATR_BAND = _env_float("ASTRA_TIME_STOP_ATR_BAND", DEFAULTS["ASTRA_TIME_STOP_ATR_BAND"])
# 止损出局后同标的同向冷静期（分钟）。
STOP_COOLDOWN_MINUTES = _env_int("ASTRA_STOP_COOLDOWN_MINUTES", DEFAULTS["ASTRA_STOP_COOLDOWN_MINUTES"])

# ── 组4 · 顺势金字塔加仓门禁 ─────────────────────────────────────
# 单标的最大顺势加仓次数（0 = 禁止加仓）。
MAX_SCALE_IN_COUNT = _env_int("ASTRA_MAX_SCALE_IN_COUNT", DEFAULTS["ASTRA_MAX_SCALE_IN_COUNT"])
# 允许加仓的最小底仓浮盈率（0.008 = +0.8%）。
MIN_SCALE_IN_PROFIT_RATIO = _env_float("ASTRA_MIN_SCALE_IN_PROFIT_RATIO", DEFAULTS["ASTRA_MIN_SCALE_IN_PROFIT_RATIO"])
# 加仓必须达到的最低 AI 置信度（%）。
MIN_SCALE_IN_CONFIDENCE = _env_float("ASTRA_MIN_SCALE_IN_CONFIDENCE", DEFAULTS["ASTRA_MIN_SCALE_IN_CONFIDENCE"])

# ── 组5 · 持仓退出与分批止盈 ─────────────────────────────────────
# 是否启用分批平仓止盈机制（1 = 开启，0 = 关闭）。
SCALE_OUT_ENABLED = bool(_env_int("ASTRA_SCALE_OUT_ENABLED", DEFAULTS["ASTRA_SCALE_OUT_ENABLED"]) > 0)
# 分批平仓比例（默认 0.40 即先落袋 40%，保留 60% 主体仓位博波段）。
SCALE_OUT_RATIO = _env_float("ASTRA_SCALE_OUT_RATIO", DEFAULTS["ASTRA_SCALE_OUT_RATIO"])
# 分批平仓触发浮盈门槛（×ATR，默认 1.60x ATR）。
# ⚠️ 必须与止损的 ATR 倍数同量级（池内 `sl_atr_mult`：主流币 1.4、其余 1.6）——
#    1.60/1.6 = 1.00R >= 0.90R，且 tp1.py 对实际初始止损强制 >=1.0R 兜底，确保首批止盈不早于止损幅度落袋；
#    `tests/trading/test_risk_reward_structure.py` 是本条的常驻护栏。
SCALE_OUT_TRIGGER_ATR = _env_float("ASTRA_SCALE_OUT_TRIGGER_ATR", DEFAULTS["ASTRA_SCALE_OUT_TRIGGER_ATR"])
# 单笔最大止盈 ATR 宽度（× 1H ATR，超出此倍数的止盈单会被执行层平滑收窄钳制，防止止盈过远）。
MAX_TAKE_PROFIT_ATR = _env_float("ASTRA_MAX_TAKE_PROFIT_ATR", DEFAULTS["ASTRA_MAX_TAKE_PROFIT_ATR"])
# 组合在途净风险上限（单位 1R）：Σ open_risk_R 超过该上限时抑制新开仓，已保本/锁利仓位计 0R。
MAX_PORTFOLIO_OPEN_RISK_R = _env_float("ASTRA_MAX_PORTFOLIO_OPEN_RISK_R", DEFAULTS["ASTRA_MAX_PORTFOLIO_OPEN_RISK_R"])
# 组合相关性联合在险风险上限（sqrt(r^T Σ r)，单位 1R，须严格低于总在途风险上限才能真实约束集中暴露）。
MAX_CORRELATED_RISK_R = _env_float("ASTRA_MAX_CORRELATED_RISK_R", DEFAULTS["ASTRA_MAX_CORRELATED_RISK_R"])
# 逆 4H 宏观方向入场的风险缩放倍数与最低置信度门槛。
COUNTER_4H_RISK_SCALE = _env_float("ASTRA_COUNTER_4H_RISK_SCALE", DEFAULTS["ASTRA_COUNTER_4H_RISK_SCALE"])
COUNTER_4H_MIN_CONFIDENCE = _env_float("ASTRA_COUNTER_4H_MIN_CONFIDENCE", DEFAULTS["ASTRA_COUNTER_4H_MIN_CONFIDENCE"])
# 未成交限价单生命周期（分钟）与现价偏离 ATR 阈值（超出即自动撤单释放配额）。
LIMIT_ORDER_TTL_MINUTES = _env_int("ASTRA_LIMIT_ORDER_TTL_MINUTES", DEFAULTS["ASTRA_LIMIT_ORDER_TTL_MINUTES"])
LIMIT_ORDER_DRIFT_ATR = _env_float("ASTRA_LIMIT_ORDER_DRIFT_ATR", DEFAULTS["ASTRA_LIMIT_ORDER_DRIFT_ATR"])

# 4H 双引擎量化否决模式 / 纯 4H 吊灯追踪退出 / 自进化最小闭单样本门禁（v10）。
CHANDELIER_4H_EXIT = bool(_env_int("ASTRA_CHANDELIER_4H_EXIT", DEFAULTS["ASTRA_CHANDELIER_4H_EXIT"]) > 0)
EVOLUTION_MIN_TRADES = _env_int("ASTRA_EVOLUTION_MIN_TRADES", DEFAULTS["ASTRA_EVOLUTION_MIN_TRADES"])

# 组合风险总预算（USDT；0 表示不封顶）
PORTFOLIO_RISK_BUDGET_USDT = _env_float("ASTRA_PORTFOLIO_RISK_BUDGET_USDT", DEFAULTS["ASTRA_PORTFOLIO_RISK_BUDGET_USDT"])

# 同向合并敞口上限（USDT；0 表示不限制；超限将在下单前入场闸门拒绝开仓）
MAX_TOTAL_EXPOSURE_USDT = _env_float("ASTRA_MAX_TOTAL_EXPOSURE_USDT", DEFAULTS["ASTRA_MAX_TOTAL_EXPOSURE_USDT"])


def effective_max_positions(
    pool_size: int, *, cap: int | None = None, same_direction_cap: int | None = None,
) -> tuple[int, int]:
    """并发持仓上限 = min(配置值或池容量, 池容量)；同向上限再钳制不超过总仓上限。"""
    pool = max(int(pool_size or 0), 1)
    cap = MAX_CONCURRENT_POSITIONS_CAP if cap is None else cap
    total = pool if cap <= 0 else max(1, min(cap, pool))
    same_cap = MAX_SAME_DIRECTION_POSITIONS if same_direction_cap is None else same_direction_cap
    same = max(1, min(same_cap, total))
    return total, same


# 统一「绝对封顶 ∩ 权益占比」限额口径，确保引擎、执行层与提示词一致
def effective_daily_loss_limit(usdt_available: float = None) -> float:
    """单日亏损熔断线 = min(绝对封顶, 可用余额 5%)，小资金账户自动收紧。"""
    cap = MAX_DAILY_LOSS_USDT
    if usdt_available and usdt_available > 0:
        cap = min(cap, max(round(float(usdt_available) * DAILY_LOSS_EQUITY_RATIO, 2), 1.0))
    return cap


def effective_single_asset_margin(usdt_available: float = None) -> float:
    """单标的累计保证金上限 = min(绝对封顶, 可用余额 × 比例)；0=不设绝对硬顶，纯按比例。"""
    ratio_cap = max(round(float(usdt_available or 0.0) * SINGLE_ASSET_EQUITY_RATIO, 2), 1.0) if (usdt_available and usdt_available > 0) else 0.0
    if MAX_SINGLE_ASSET_MARGIN and MAX_SINGLE_ASSET_MARGIN > 0:
        return min(MAX_SINGLE_ASSET_MARGIN, ratio_cap) if ratio_cap > 0 else MAX_SINGLE_ASSET_MARGIN
    return ratio_cap


# ── ATR 分级波动地板（上下游统一口径：execution + factor_library + brain/packages 共用） ──
ATR_FLOOR_RATIOS: dict[str, float] = {
    "tier_1_bluechip": 0.005,
    "tier_2_momentum": 0.008,
    "tier_3_high_vol": 0.012,
}


def minimum_stop_loss_atr_multiplier() -> float:
    """Runtime minimum distance for the initial protective stop."""
    return float(trading_parameter("ASTRA_MIN_STOP_LOSS_ATR_MULT"))


def macro_counter_filter_enabled() -> bool:
    return bool(trading_parameter("ASTRA_MACRO_COUNTER_FILTER"))


def macro_counter_min_confidence(values: Mapping[str, float | int] | None = None) -> float:
    """Confidence floor for a new entry aligned with the instrument's 4H trend."""
    if values is None:
        confidence = trading_parameter("ASTRA_MACRO_COUNTER_MIN_CONFIDENCE")
        entry_min, counter_min = MIN_ENTRY_CONFIDENCE, COUNTER_4H_MIN_CONFIDENCE
    else:
        confidence = values["ASTRA_MACRO_COUNTER_MIN_CONFIDENCE"]
        entry_min = values["ASTRA_MIN_ENTRY_CONFIDENCE"]
        counter_min = values["ASTRA_COUNTER_4H_MIN_CONFIDENCE"]
    if not 0.0 <= confidence <= 100.0:
        return counter_min
    return max(entry_min, min(confidence, counter_min))


def effective_atr_floor_ratio(tier: str = "") -> float:
    """按标的波动分层返回最小 ATR/价格 比例地板（默认 0.008 = 0.80%）。"""
    return float(ATR_FLOOR_RATIOS.get(str(tier or "").strip(), 0.008))


def apply_atr_floor(atr_1h: float, price: float, tier: str = "", atr_15m: float = 0.0) -> float:
    """统一执行层与主脑侧 ATR 地板：仅在已有有效正 ATR 时生效，不捏造缺失值。"""
    raw_1h = float(atr_1h or 0.0)
    raw_15m = float(atr_15m or 0.0)
    px = float(price or 0.0)
    base = max(raw_1h, raw_15m * 1.5)
    if base <= 0:
        return 0.0
    if px <= 0:
        return base
    return max(base, px * effective_atr_floor_ratio(tier))


def effective_risk_per_trade(pool_risk_usd: float = 0.0, usdt_available: float = None) -> float:
    """单笔基准风险额 = min(绝对封顶, 可用余额 × 比例)；0=不设绝对硬顶，纯按比例。"""
    ratio_cap = max(round(float(usdt_available or 0.0) * RISK_PER_TRADE_EQUITY_RATIO, 4), 0.05) if (usdt_available and usdt_available > 0) else 0.0
    caps = [c for c in (float(pool_risk_usd or 0.0), float(MAX_RISK_PER_TRADE_USDT or 0.0)) if c > 0]
    if ratio_cap > 0:
        return round(min(min(caps), ratio_cap), 4) if caps else ratio_cap
    return min(caps) if caps else 0.0
