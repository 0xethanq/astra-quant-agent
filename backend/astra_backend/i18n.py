"""Lightweight zero-dependency backend i18n & Accept-Language resolver."""
from __future__ import annotations

import logging
from typing import Any

from astra_backend.config import env_str

_logger = logging.getLogger(__name__)

SUPPORTED_LOCALES: tuple[str, ...] = ("en-US", "zh-CN")
DEFAULT_LOCALE = "en-US"


def normalize_locale(raw: Any) -> str:
    """Map language tags such as ``zh``, ``zh-TW``, ``en_GB`` to canonical locales."""
    text = str(raw or "").strip().replace("_", "-").lower()
    if not text:
        return ""
    primary = text.split(",", 1)[0].split(";", 1)[0].strip()
    if primary.startswith("zh"):
        return "zh-CN"
    if primary.startswith("en"):
        return "en-US"
    return ""


def default_locale() -> str:
    """Return configured fallback locale from ``ASTRA_LOCALE`` (default ``en-US``)."""
    configured = normalize_locale(env_str("ASTRA_LOCALE"))
    return configured or DEFAULT_LOCALE


def resolve_locale(accept_language: str | None = None, explicit: str | None = None) -> str:
    """Resolve response locale from explicit override -> Accept-Language -> ASTRA_LOCALE."""
    if explicit:
        norm = normalize_locale(explicit)
        if norm:
            return norm
    if accept_language and isinstance(accept_language, str):
        candidates: list[tuple[float, str]] = []
        for token in accept_language.split(","):
            parts = [p.strip() for p in token.split(";") if p.strip()]
            if not parts:
                continue
            tag = normalize_locale(parts[0])
            if not tag:
                continue
            q = 1.0
            for extra in parts[1:]:
                if extra.startswith("q="):
                    try:
                        q = float(extra[2:])
                    except ValueError:
                        q = 0.0
            candidates.append((q, tag))
        if candidates:
            candidates.sort(key=lambda item: item[0], reverse=True)
            return candidates[0][1]
    return default_locale()


def request_locale(request: Any = None, *, accept_language: Any = None, lang: Any = None) -> str:
    """Safe locale resolver tolerant of FastAPI DI headers and direct Python calls."""
    explicit = lang if isinstance(lang, str) and lang.strip() else None
    header_val = accept_language if isinstance(accept_language, str) else None
    if not explicit and request is not None and hasattr(request, "query_params"):
        try:
            q_lang = request.query_params.get("lang")
            if isinstance(q_lang, str) and q_lang.strip():
                explicit = q_lang
        except Exception as exc:
            _logger.debug("Ignoring request query_params locale lookup error: %s", exc)
    if not header_val and request is not None and hasattr(request, "headers"):
        try:
            h_val = request.headers.get("accept-language")
            if isinstance(h_val, str):
                header_val = h_val
        except Exception as exc:
            _logger.debug("Ignoring request headers accept-language lookup error: %s", exc)
    return resolve_locale(header_val, explicit)


def is_zh(locale: str | None = None) -> bool:
    return resolve_locale(explicit=locale) == "zh-CN"


_MESSAGES: dict[str, dict[str, str]] = {
    "auth.already_initialized": {
        "en-US": "System is already initialized; duplicate setup is forbidden.",
        "zh-CN": "系统已被初始化，禁止重复初始化",
    },
    "auth.rate_limited": {
        "en-US": "Too many login attempts from this IP; retry after {retry_after}s.",
        "zh-CN": "该来源 IP 登录过于频繁，请 {retry_after} 秒后重试",
    },
    "auth.password_login_required": {
        "en-US": "Please sign in with an administrator username and password.",
        "zh-CN": "请使用管理员账号密码登录",
    },
    "auth.unlock_phrase": {
        "en-US": "Confirmation phrase must exactly equal: {expected}",
        "zh-CN": "确认短语必须精确为：{expected}",
    },
    "auth.self_password_only": {
        "en-US": "You can only change your own password.",
        "zh-CN": "只能修改自己的密码",
    },
    "auth.invalid_current_password": {
        "en-US": "Current password is incorrect.",
        "zh-CN": "当前密码不正确",
    },
    "auth.legacy_session_mode": {
        "en-US": "Legacy token session invalid or missing.",
        "zh-CN": "账号密码登录验证失败",
    },
    "system.invalid_log_source": {
        "en-US": "Unsupported log source; allowed: {sources}",
        "zh-CN": "日志来源仅支持：{sources}",
    },
    "system.invalid_llm_url": {
        "en-US": "LLM Base URL must start with http:// or https://",
        "zh-CN": "LLM Base URL 必须以 http:// 或 https:// 开头",
    },
    "system.invalid_webhook_url": {
        "en-US": "Webhook URL must start with http:// or https://",
        "zh-CN": "Webhook 必须以 http:// 或 https:// 开头",
    },
    "system.trading_cycle_busy": {
        "en-US": "A trading cycle is running and {venue} environment is frozen; wait until completion.",
        "zh-CN": "交易周期正在执行，{venue} 环境已冻结；请等待本周期结束后再切换",
    },
    "system.update_confirm_phrase": {
        "en-US": "Confirmation phrase must exactly equal: UPDATE ASTRA",
        "zh-CN": "确认短语必须精确为：UPDATE ASTRA",
    },
    "system.update_recheck": {
        "en-US": "Please re-check the target stable release on the About page before upgrading.",
        "zh-CN": "请在版本页重新确认目标稳定版，并在宿主机升级",
    },
    "system.update_unavailable": {
        "en-US": "Unable to verify latest stable release right now; try again later.",
        "zh-CN": "暂时无法确认稳定版，请稍后重试",
    },
    "system.update_changed": {
        "en-US": "Target stable release changed; please refresh the update check.",
        "zh-CN": "可升级的稳定版已变更，请重新检查更新",
    },
    "system.update_dirty_workspace": {
        "en-US": "Working tree has local modifications or differs from running revision; inspect on host first.",
        "zh-CN": "源码工作区有改动或与运行版本不一致，请先在宿主机核对",
    },
    "gateway.invalid_outside_mode": {
        "en-US": "Invalid mode_outside {mode!r}; allowed values: manage_only, off",
        "zh-CN": "窗口外模式无效：{mode}；只允许 manage_only（只做机械风控）或 off（完全停跑）",
    },
    "gateway.session_restart_note": {
        "en-US": "Saved changes take effect on the next trading cycle (<=15 min) without restarting processes.",
        "zh-CN": "保存后交易引擎将在下一周期（≤15 分钟）自动读取新时段，无需重启任何进程。",
    },
    "notify.invalid_hhmm": {
        "en-US": "Invalid time {value!r}; expected HH:MM 24-hour format.",
        "zh-CN": "无效时间：{value}；必须使用 HH:MM 24 小时格式",
    },
    "notify.schedule_event_note": {
        "en-US": "Open, close, and risk alerts deliver immediately regardless of daily briefing times.",
        "zh-CN": "开仓、平仓与风险事件实时推送，不受每日简报时间限制",
    },
    "notify.schedule_restart_note": {
        "en-US": "Scheduler picks up updated briefing times within 60 seconds without restart.",
        "zh-CN": "保存后调度器将在 60 秒内读取新时间，无需重启。",
    },
    "agent.invalid_session_id": {
        "en-US": "Invalid session ID: {session_id}",
        "zh-CN": "无效会话标识：{session_id}",
    },
    "agent.invalid_proposal_id": {
        "en-US": "Invalid proposal ID: {proposal_id}",
        "zh-CN": "无效提案标识：{proposal_id}",
    },
    "agent.session_not_found": {
        "en-US": "Agent session not found.",
        "zh-CN": "会话不存在",
    },
    "agent.apply_failed": {
        "en-US": "Failed to apply proposal: {error}",
        "zh-CN": "提案应用失败：{error}",
    },
    "agent.rollback_failed": {
        "en-US": "Failed to roll back proposal: {error}",
        "zh-CN": "提案回滚失败：{error}",
    },
    "control.unsupported_target": {
        "en-US": "Unsupported quick-toggle target: {target}",
        "zh-CN": "不支持的快捷开关目标：{target}",
    },
    "control.missing_seat": {
        "en-US": "Missing council seat item_id.",
        "zh-CN": "缺少席位标识 item_id",
    },
    "control.seat_not_found": {
        "en-US": "Council seat not found: {role_id}",
        "zh-CN": "未找到投委会席位：{role_id}",
    },
    "control.missing_prompt_module": {
        "en-US": "Missing prompt module item_id.",
        "zh-CN": "缺少提示词模块标识 item_id",
    },
    "control.prompt_module_not_found": {
        "en-US": "Prompt module not found in active profile: {mod_id}",
        "zh-CN": "当前激活方案未找到模块：{mod_id}",
    },
    "control.locked_module": {
        "en-US": "Locked structural core prompt modules cannot be disabled.",
        "zh-CN": "锁定核心结构模块不可关闭",
    },
    "risk.unsupported_venue": {
        "en-US": "Unsupported close venue: {venue}",
        "zh-CN": "不支持的平仓场所：{venue}",
    },
    "risk.already_in_pool": {
        "en-US": "Instrument {inst_id} is already in the trading pool.",
        "zh-CN": "{inst_id} 已在交易池中",
    },
    "llm.missing_endpoint": {
        "en-US": "Unable to resolve credentials and endpoint for model {model_id}.",
        "zh-CN": "无法解析模型 {model_id} 的凭证与接入端点",
    },
    "llm.struct_unavailable": {
        "en-US": "Structurally unavailable: {reasons}",
        "zh-CN": "结构上不可用：{reasons}",
    },
    "llm.missing_api_key": {
        "en-US": "Missing API key.",
        "zh-CN": "缺少 API Key",
    },
    "llm.model_not_found": {
        "en-US": "Model not found.",
        "zh-CN": "未找到该模型",
    },
    "llm.provider_not_found": {
        "en-US": "Provider not found.",
        "zh-CN": "未找到该供应商",
    },
    "llm.model_provider_not_found": {
        "en-US": "Model provider not found.",
        "zh-CN": "未找到该模型供应商",
    },
    "llm.cache_cleared": {
        "en-US": "Cleared {cleared} local L1 cache entries.",
        "zh-CN": "已成功清除 {cleared} 条本地缓存记录",
    },
    "system.default_brain": {
        "en-US": "Default Brain",
        "zh-CN": "默认主脑",
    },
    "system.default_provider": {
        "en-US": "Default",
        "zh-CN": "默认",
    },
    "system.no_logs": {
        "en-US": "No logs yet.",
        "zh-CN": "暂无日志",
    },
    "system.setup_saved": {
        "en-US": "Configuration saved and applied; engine synced.",
        "zh-CN": "配置已成功保存并生效，引擎已同步更新",
    },
    "system.data_flow_note": {
        "en-US": "Decision prompts (including positions and equity) are sent only to this host; no built-in third-party relay is used.",
        "zh-CN": "所有决策提示词（含持仓与权益）仅发送至该主机；系统不内置任何默认第三方中继。",
    },
    "gateway.replay_dead_only": {
        "en-US": "Only deliveries in 'dead' status can be replayed.",
        "zh-CN": "仅允许重放当前处于 dead 状态的投递",
    },
    "gateway.job_not_found": {
        "en-US": "Gateway job not found: {job_id}",
        "zh-CN": "未找到网关任务：{job_id}",
    },
    "gateway.script_missing": {
        "en-US": "Job script not found: {script_path}",
        "zh-CN": "任务脚本不存在：{script_path}",
    },
    "gateway.job_timeout": {
        "en-US": "Job execution timed out after {timeout}s.",
        "zh-CN": "任务执行超时（限时 {timeout} 秒）",
    },
    "gateway.unknown_error": {
        "en-US": "Unknown error",
        "zh-CN": "未知错误",
    },
    "gateway.job_failed": {
        "en-US": "Job execution failed (exit code {code}): {detail}",
        "zh-CN": "任务执行异常（退出码 {code}）：{detail}",
    },
    "gateway.job_completed": {
        "en-US": "{label} completed successfully.",
        "zh-CN": "{label}已顺利完成",
    },
    "gateway.timezone_note": {
        "en-US": "Trading windows are evaluated in {timezone}.",
        "zh-CN": "交易窗口按 {timezone} 判定。",
    },
    "notify.qq_missing_warning": {
        "en-US": "QQ channel disabled due to missing OpenID (bind via Auto Fetch OpenID).",
        "zh-CN": "QQ 频道因缺少 OpenID 暂未开启（请点击「⚡ 自动获取 OpenID」绑定）",
    },
    "notify.tg_missing_warning": {
        "en-US": "Telegram channel disabled due to missing Bot Token or Chat ID.",
        "zh-CN": "Telegram 频道因缺少 Token 或 Chat ID 暂未开启",
    },
    "notify.wx_missing_warning": {
        "en-US": "WeCom channel disabled due to missing Webhook URL.",
        "zh-CN": "企业微信频道因缺少 Webhook 暂未开启",
    },
    "notify.fs_missing_warning": {
        "en-US": "Feishu/Lark channel disabled due to missing Webhook URL.",
        "zh-CN": "飞书频道因缺少 Webhook 暂未开启",
    },
    "notify.dt_missing_warning": {
        "en-US": "DingTalk channel disabled due to missing Webhook URL.",
        "zh-CN": "钉钉频道因缺少 Webhook 暂未开启",
    },
    "notify.discord_missing_warning": {
        "en-US": "Discord channel disabled due to missing Webhook URL.",
        "zh-CN": "Discord 频道因缺少 Webhook URL 暂未开启",
    },
    "notify.slack_missing_warning": {
        "en-US": "Slack channel disabled due to missing Webhook URL.",
        "zh-CN": "Slack 频道因缺少 Webhook URL 暂未开启",
    },
    "notify.email_missing_warning": {
        "en-US": "Email channel disabled due to incomplete SMTP settings.",
        "zh-CN": "邮件通知频道因 SMTP 参数不完整暂未开启",
    },
    "notify.wh_missing_warning": {
        "en-US": "Generic Webhook disabled due to missing URL.",
        "zh-CN": "通用 Webhook 因缺少 URL 暂未开启",
    },
    "notify.saved_ok": {
        "en-US": "All notification settings saved.",
        "zh-CN": "全部通知配置已成功保存",
    },
    "notify.saved_with_warnings": {
        "en-US": "All notification settings saved (warnings: {warnings}).",
        "zh-CN": "全部通知配置已成功保存（提示：{warnings}）",
    },
    "notify.test_confirm_phrase": {
        "en-US": "Confirmation phrase must be: SEND TEST {channel}",
        "zh-CN": "确认短语必须为：SEND TEST {channel}",
    },
    "notify.test_meaning": {
        "en-US": "Accepted by remote endpoint (does not guarantee client read receipt).",
        "zh-CN": "远端接口已受理不等于用户客户端已读",
    },
    "notify.qq_listen_failed": {
        "en-US": "Failed to start QQ OpenID listener gateway: {error}",
        "zh-CN": "启动 QQ OpenID 监听网关失败：{error}",
    },
    "notify.qq_bind_failed": {
        "en-US": "Failed to create QQ bind task: {error}",
        "zh-CN": "QQ 绑定任务创建失败：{error}",
    },
    "notify.alertmanager_forbidden": {
        "en-US": "Alertmanager webhook authentication failed.",
        "zh-CN": "Alertmanager webhook 鉴权失败",
    },
    "notify.alertmanager_loopback": {
        "en-US": "When ASTRA_ALERTMANAGER_WEBHOOK_TOKEN is unset, only internal/loopback callers are allowed.",
        "zh-CN": "未配置 ASTRA_ALERTMANAGER_WEBHOOK_TOKEN 时仅允许内网/环回来源调用",
    },
    "backup.default_job_missing": {
        "en-US": "Primary backup job not found.",
        "zh-CN": "主灾备任务不存在",
    },
    "backup.legacy_bypy_note": {
        "en-US": "Legacy ByPy target detected; select a new destination and save to migrate.",
        "zh-CN": "当前为旧版 ByPy 配置，请选择新的保存位置后保存完成迁移",
    },
    "backup.confirm_phrase": {
        "en-US": "Confirmation phrase must exactly equal: BACKUP {job_id}",
        "zh-CN": "确认短语必须精确为：BACKUP {job_id}",
    },
    "backup.run_failed": {
        "en-US": "Backup job failed: {detail}",
        "zh-CN": "灾备任务失败：{detail}",
    },
    "backup.verify_scope": {
        "en-US": "Only archives inside the project backups/ directory can be verified.",
        "zh-CN": "只能验证项目 backups/ 目录内的归档",
    },
    "backup.min_one_method": {
        "en-US": "Enable at least one backup method.",
        "zh-CN": "至少启用一种灾备方式",
    },
    "control.no_changes": {
        "en-US": "No changes to save.",
        "zh-CN": "没有需要保存的修改",
    },
    "control.high_risk_confirm": {
        "en-US": "The following parameters enter an extreme range; confirm verbatim with {phrase}: {detail}",
        "zh-CN": "以下参数已进入极端区间，必须逐字确认 {phrase}：{detail}",
    },
    "control.missing_lesson": {
        "en-US": "Missing lesson item_id.",
        "zh-CN": "缺少心法标识 item_id",
    },
    "control.lesson_not_found": {
        "en-US": "Lesson not found: {lesson_id}",
        "zh-CN": "未找到指定心法条目：{lesson_id}",
    },
    "control.unsupported_order_mode": {
        "en-US": "Unsupported order mode: {mode}",
        "zh-CN": "不支持的委托订单模式：{mode}",
    },
    "risk.holdings_module_unavailable": {
        "en-US": "Holdings snapshot module unavailable: {error}",
        "zh-CN": "持仓快照模块不可用：{error}",
    },
    "risk.holdings_unavailable": {
        "en-US": "Holdings snapshot unavailable.",
        "zh-CN": "持仓快照不可用",
    },
    "risk.holdings_missing": {
        "en-US": "Holdings snapshot missing.",
        "zh-CN": "持仓快照缺失",
    },
    "risk.holdings_stale": {
        "en-US": "Holdings snapshot stale ({age}s old).",
        "zh-CN": "持仓快照已过期 {age}s",
    },
    "risk.effect_get": {
        "en-US": "The trading engine inspects every 15 minutes; saved settings take effect on the next cycle without restart.",
        "zh-CN": "交易引擎每 15 分钟巡检。后台配置保存后从下一巡检周期生效，无需重启。",
    },
    "risk.no_changes": {
        "en-US": "No changes to save.",
        "zh-CN": "没有需要保存的修改",
    },
    "risk.high_risk_confirm": {
        "en-US": "The following parameters enter an extreme range; confirm verbatim with {phrase}: {detail}",
        "zh-CN": "以下参数已进入极端区间，必须逐字确认 {phrase}：{detail}",
    },
    "risk.effect_save": {
        "en-US": "Trading settings saved. Execution and AI prompts read updated parameters on the next cycle.",
        "zh-CN": "已保存交易设置。交易执行与主脑提示词从下一巡检周期读取新参数。",
    },
    "risk.confirm_reset": {
        "en-US": "Confirmation phrase must exactly equal: RESET RISK",
        "zh-CN": "确认短语必须精确为：RESET RISK",
    },
    "risk.effect_reset": {
        "en-US": "All custom risk overrides cleared; engine fell back to code baseline defaults.",
        "zh-CN": "全部自定义风控覆盖值已清除，执行层回退到代码默认基线。",
    },
    "risk.confirm_capital": {
        "en-US": "Confirmation phrase must exactly equal: UPDATE CAPITAL",
        "zh-CN": "确认短语必须精确为：UPDATE CAPITAL",
    },
    "risk.effect_capital": {
        "en-US": "Dashboard cumulative PnL, ROI, and equity baseline will recalculate from the new capital; reset timestamp is preserved.",
        "zh-CN": "主页累计盈亏、累计 ROI 与权益基准线将按新本金重算；历史起算时间保持不变。",
    },
    "risk.confirm_reset_time": {
        "en-US": "Confirmation phrase must exactly equal: UPDATE RESET TIME",
        "zh-CN": "确认短语必须精确为：UPDATE RESET TIME",
    },
    "risk.effect_reset_time": {
        "en-US": "Ledger reset baseline updated; earlier fills will be pruned on the next sync.",
        "zh-CN": "台账起算基线已更新，下次同步将自动清理更早的历史成交。",
    },
    "risk.holdings_source": {
        "en-US": "Dashboard consolidated holdings snapshot (2s refresh)",
        "zh-CN": "dashboard 多所合一持仓快照（2s 刷新）",
    },
    "risk.suffix_only": {
        "en-US": "Only active {venue} USDT perpetual contracts matching *{suffix} are allowed.",
        "zh-CN": "仅允许添加 {venue} 在线可交易的 USDT 永续合约（格式 *{suffix}）",
    },
    "risk.contract_verify_failed": {
        "en-US": "{venue} contract validation failed: {error}",
        "zh-CN": "{venue} 合约校验失败：{error}",
    },
    "risk.usdt_perp_only": {
        "en-US": "Only live tradeable {venue} USDT perpetual contracts can be added.",
        "zh-CN": "仅允许添加 {venue} 在线可交易的 USDT 永续合约",
    },
    "risk.pool_full": {
        "en-US": "Trading pool allows at most {limit} symbols; remove an unheld symbol or adjust ASTRA_MAX_POOL_SIZE.",
        "zh-CN": "交易池最多允许 {limit} 个币种；请先删除一个无持仓币种，或调整环境变量 ASTRA_MAX_POOL_SIZE",
    },
    "risk.added_to_pool": {
        "en-US": "{name} added to trading pool and synced live across dashboard and radar.",
        "zh-CN": "{name} 已成功加入交易池并实时同步全网大屏与因果雷达",
    },
    "risk.confirm_remove": {
        "en-US": "Confirmation phrase required (exact: REMOVE {inst_id}).",
        "zh-CN": "必须提供确认短语（精确为：REMOVE {inst_id}）",
    },
    "risk.btc_sentinel_protected": {
        "en-US": "BTC is the global sentinel benchmark and cannot be removed from the pool.",
        "zh-CN": "BTC 是全局黑天鹅哨兵基准，不允许从交易池删除",
    },
    "risk.pool_min": {
        "en-US": "Trading pool must retain at least {limit} symbols.",
        "zh-CN": "交易池至少保留 {limit} 个币种",
    },
    "risk.not_in_pool": {
        "en-US": "Instrument is not in the trading pool.",
        "zh-CN": "该币种不在交易池中",
    },
    "risk.remove_blocked_tracker": {
        "en-US": "Removal blocked: active position trackers exist ({keys}); removing would break risk custody.",
        "zh-CN": "该币种存在持仓追踪记录（{keys}），为防止失去风控接管，禁止删除",
    },
    "risk.remove_blocked_live": {
        "en-US": "Removal blocked: live positions open on {venues}; removing would drop trailing/time stop & AI close custody.",
        "zh-CN": "该币种在 {venues} 仍有实时持仓，删除后将失去移动止损/时间止损/AI 平仓接管，禁止删除",
    },
    "risk.remove_blocked_unknown": {
        "en-US": "Removal blocked: unable to verify live holdings ({reason}); retry once snapshot recovers.",
        "zh-CN": "无法确认实时持仓（{reason}），为防止删掉有持仓的标的而失去风控接管，已拒绝删除；请稍后重试",
    },
    "risk.removed_from_pool": {
        "en-US": "{inst_id} removed from trading pool and synced live.",
        "zh-CN": "{inst_id} 已从交易池移除并实时同步全网大屏与因果雷达",
    },
    "risk.venue_key_missing": {
        "en-US": "{venue} {mode} static API keys are not configured (NOT READY); complete Venue Connect setup first.",
        "zh-CN": "{venue} {mode} 静态 API Key 未配置（系统 NOT READY），禁止后台手动平仓；请先在「账户接入」补齐完整密钥",
    },
    "risk.manual_close_disabled": {
        "en-US": "Admin manual close is disabled.",
        "zh-CN": "后台手动平仓功能未启用",
    },
    "risk.admin_password_invalid": {
        "en-US": "Administrator password verification failed.",
        "zh-CN": "管理员密码验证失败",
    },
    "risk.cycle_lock_busy": {
        "en-US": "Trading cycle is active; wait until completion before closing manually.",
        "zh-CN": "交易主循环正在执行，暂不允许后台快速平仓；请等待本周期结束",
    },
    "risk.close_verify_failed": {
        "en-US": "{venue} fast-close confirmation failed: {error}",
        "zh-CN": "{venue} 快速平仓未完成确认：{error}",
    },
    "exchanges.exec_confirm_phrase": {
        "en-US": "Confirmation phrase to toggle execution must be: {phrase}",
        "zh-CN": "变更执行开关确认短语必须精确为：{phrase}",
    },
    "exchanges.invalid_routing_mode": {
        "en-US": "Invalid routing_mode; allowed: {allowed}",
        "zh-CN": "非法 routing_mode，允许 {allowed}",
    },
    "exchanges.not_ready_reason": {
        "en-US": "{venue} API key is not configured: enter {fields} for mode ({modes}) in Venue Connect; trading stays disabled until configured.",
        "zh-CN": "未配置 {venue} API Key：请在后台「账户接入」填入当前档位（{modes}）的 {fields}；未配置时系统禁止一切交易。",
    },
    "agent.default_session_title": {
        "en-US": "New Session",
        "zh-CN": "新会话",
    },
    "backup.schedule_note": {
        "en-US": "Daily at {time} ({tz}), executed by Gateway Scheduler for all enabled backup targets",
        "zh-CN": "每天 {time}（{tz}），由 Gateway Scheduler 执行全部已启用灾备方式",
    },
}


def tr(key: str, locale: str | None = None, **params: Any) -> str:
    """Translate ``key`` to resolved locale (`en-US` default), formatting named parameters."""
    loc = resolve_locale(explicit=locale)
    entry = _MESSAGES.get(key)
    if not entry:
        return key
    template = entry.get(loc) or entry.get(DEFAULT_LOCALE) or key
    if not params:
        return template
    try:
        return template.format(**params)
    except Exception:
        return template


def http_error(
    status_code: int,
    key: str,
    locale: str | None = None,
    *,
    headers: dict[str, str] | None = None,
    **params: Any,
) -> Any:
    """Build a FastAPI HTTPException with localized detail and X-Astra-Error-Code header."""
    from fastapi import HTTPException

    hdrs = dict(headers or {})
    hdrs["X-Astra-Error-Code"] = key
    return HTTPException(status_code=status_code, detail=tr(key, locale=locale, **params), headers=hdrs)
