"""System health, audit, overview, logs, and configuration routes."""
from __future__ import annotations
import os
import platform
import subprocess
import time
from urllib.parse import parse_qs, urlparse
from typing import Any
from fastapi import APIRouter, Header, HTTPException, Request

from astra_backend import broker_attribution
from astra_backend.editions import (
    active_repo_url, edition_public_payload, get_edition, strict_promo_mode,
)
from astra_backend.version import __version__, APP_NAME, APP_REPO, get_version
from astra_backend.config import settings, refresh_settings
from astra_backend.settings_store import update_env
from astra_backend.account_baseline import load_account_baseline, update_initial_capital
from astra_backend.audit import recent as recent_audit, record as audit_record
from astra_backend.dependencies import (
    ROOT, REPO_ROOT, DATA_DIR, SCRIPTS_DIR, STARTED_AT,
    app_attr, admin_auth, require_admin_header, require_superadmin, read_json, script_state,
)
from astra_backend.deployment_updates import clear_docker_update_cache, docker_update_status
from astra_backend.schemas import AdminConfigUpdate, UpdateRequest, SystemSetupRequest
from astra_backend.llm_manager import get_active_llm_runtime, init_llm_providers, save_llm_config
from astra_gateway import __version__ as GATEWAY_VERSION
from astra_gateway.publisher import DB_PATH as GATEWAY_DB_PATH
from astra_gateway.plugins import plugin_statuses
from astra_gateway.agents import agent_statuses
from astra_gateway.secrets import save_secrets, status as secret_store_status
from astra_gateway.pidfile import process_running, read_pid
from astra_gateway.store import GatewayStore
from astra_gateway.scheduler import scheduler_snapshot

router = APIRouter(tags=["system"])

ADMIN_LOG_SOURCES = {
    "trader": "ai_factor_trader.log",
    # 审计①#6(2026-09-13)：astra_backend.log 从无写入方（uvicorn 直起写 uvicorn.log，
    # start.sh/systemd 亦然）——DecisionsPage「后台」页签因此永远空。指向真实文件。
    "backend": "uvicorn.log",
    "scheduler": "astra_gateway.log",
    "gateway": "astra_gateway.log",
}


def file_health(filename: str, expected_interval: int) -> dict[str, Any]:
    path = DATA_DIR / filename
    if not path.exists():
        return {"name": filename, "exists": False, "age_seconds": None, "fresh": False}
    age = max(0, int(time.time() - path.stat().st_mtime))
    return {"name": filename, "exists": True, "age_seconds": age, "fresh": age <= expected_interval * 2, "bytes": path.stat().st_size}


def log_tail(filename: str, lines: int = 30) -> str:
    path = ROOT / "logs" / filename
    if not path.exists():
        return "暂无日志"
    return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-max(1, min(lines, 200)):])


def decision_summary() -> list[dict[str, Any]]:
    raw = read_json("ai_brain_decisions.json", {})
    result = []
    if isinstance(raw, dict):
        for inst_id, item in raw.items():
            decision = item.get("decision", {}) if isinstance(item, dict) else {}
            result.append({
                "instId": inst_id,
                "action": decision.get("action", "WAIT"),
                "confidence": decision.get("confidence", 0),
                "summary": decision.get("summary_reason", ""),
                "updated_at": item.get("time_str", "") if isinstance(item, dict) else "",
            })
    return result


def get_admin_configuration() -> dict[str, str]:
    baseline = load_account_baseline()
    try:
        llm_rt = get_active_llm_runtime()
        model_name = llm_rt.get("model") or settings.llm_model or "默认主脑"
        effort = (llm_rt.get("reasoning_effort") or settings.llm_reasoning_effort or "HIGH").upper()
    except Exception:
        model_name = settings.llm_model or "默认主脑"
        effort = (settings.llm_reasoning_effort or "HIGH").upper()

    has_notify = bool(settings.notification_webhook or getattr(settings, "qq_bot_app_id", None) or getattr(settings, "tg_bot_token", None) or getattr(settings, "wechat_webhook", None))

    pref_venue = "auto"
    try:
        from astra_backend.exchanges import routing_policy
        pref_venue = routing_policy.load_preferred_venue()
    except Exception:
        pass

    edition = get_edition()
    venue_label = edition.display_name
    live_ok = bool(settings.okx_live_configured)
    demo_ok = bool(settings.okx_demo_configured)
    sim = bool(settings.okx_simulated)
    return {
        "交易场所与路由": f"{'模拟盘 DEMO' if sim else '实盘 LIVE'} · 选所模式: {pref_venue.upper()}",
        f"{venue_label} 当前环境": "模拟盘 DEMO" if sim else "实盘 LIVE",
        f"{venue_label} 实盘凭证": "已完整配置" if live_ok else "未配置",
        f"{venue_label} 模拟盘凭证": "已配置" if demo_ok else "未配置",
        "LLM 决策主脑": model_name,
        "LLM 思考强度": effort,
        "模型委员会": "加权共识机制 (ACTIVE)",
        "物理拦截管线": "5大物理拦截器 (FAIL-CLOSED)",
        "云端 OCO 覆盖": "100% 交易所云端挂载",
        "初始本金基准": f"{baseline.get('initial_capital', 4061.04):,.2f} USDT",
        "管理员系统": "账号密码 + 服务端会话" if admin_auth.has_users() else "尚未初始化",
        "通知告警通道": "已配置多通道" if has_notify else "未配置",
        "应急平仓机制": "一次性 Token 复核已就绪" if settings.manual_close_enabled else "已禁用",
    }


def runtime_overview() -> dict[str, Any]:
    health_files = [
        file_health("ai_brain_decisions.json", 15 * 60),
        file_health("factor_library_snapshot.json", 60),
        file_health("news_sentiment.json", 10 * 60),
        file_health("trading_ledger.json", 15 * 60),
    ]
    all_fresh = all(h.get("fresh", False) for h in health_files)
    health_payload = {
        "overall": "LIVE" if all_fresh else "STALE",
        "files": health_files,
    }
    positions_payload = read_json("position_trackers.json", {})
    edition = get_edition()
    venue_ready = (
        bool(settings.okx_api_key and settings.okx_secret_key and settings.okx_passphrase)
        if edition.requires_passphrase
        else bool(settings.okx_api_key and settings.okx_secret_key)
    )
    return {
        "service": {"version": __version__, "pid": os.getpid(), "uptime_seconds": int(time.time() - STARTED_AT)},
        "credentials": {edition.venue: venue_ready, "llm": bool(settings.llm_api_key)},
        "configuration": get_admin_configuration(),
        "data_health": health_payload,
        "decisions": decision_summary(),
        "trackers": len(positions_payload) if isinstance(positions_payload, dict) else 0,
        "logs": {
            "trader": log_tail("ai_factor_trader.log", 18),
            "backend": log_tail("astra_backend.log", 18),
            "scheduler": log_tail("astra_scheduler.log", 18),
        },
        "audit": recent_audit(20),
    }


def git(command: list[str]) -> str:
    try:
        result = subprocess.run(["git", *command], cwd=ROOT, text=True, capture_output=True, timeout=30)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"git command timed out after {exc.timeout}s") from exc
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or "git command failed")
    return result.stdout.strip()


_DOCKER_REVISION_FILE = REPO_ROOT / ".astra-revision"


def update_status() -> dict[str, Any]:
    if _DOCKER_REVISION_FILE.is_file():
        try:
            revision = _DOCKER_REVISION_FILE.read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            revision = ""
        return docker_update_status(revision)
    try:
        local = git(["rev-parse", "--short", "HEAD"])
        branch = git(["branch", "--show-current"])
        dirty = bool(git(["status", "--porcelain", "-uno"]))
    except Exception as exc:
        return {"branch": "", "local": "", "remote": "", "behind": 0, "ahead": 0, "dirty": False, "error": str(exc)}
    status = {"branch": branch, "local": local, "remote": "", "behind": 0, "ahead": 0, "dirty": dirty}
    if not branch:
        return {**status, "error": "当前为分离 HEAD，无法检查分支更新"}
    try:
        git(["fetch", "--quiet", "origin", branch])
        remote = git(["rev-parse", "--short", f"origin/{branch}"])
        ahead, behind = [int(item) for item in git(["rev-list", "--left-right", "--count", f"HEAD...origin/{branch}"]).split()]
    except (RuntimeError, ValueError):
        return {**status, "error": "无法比较远端分支"}
    return {**status, "remote": remote, "behind": behind, "ahead": ahead}


def update_details(status: dict[str, Any]) -> dict[str, Any]:
    if status.get("deployment") == "docker" or status.get("behind", 0) <= 0 or not status.get("branch"):
        return status
    try:
        log = app_attr("git", git)(["log", f"HEAD..origin/{status['branch']}", "--oneline", "-n", "5"])
        return {**status, "commits": [line.strip() for line in log.splitlines() if line.strip()]}
    except (OSError, RuntimeError):
        return {**status, "commits": []}


@router.get("/api/v1/system/edition")
def system_edition() -> dict[str, Any]:
    """Public read-only metadata for the active AstraQuant edition."""
    payload = edition_public_payload()
    payload["broker_code_configured"] = broker_attribution.is_code_configured(payload["venue"])
    return payload


@router.get("/api/v1/health")
def health() -> dict[str, Any]:
    edition = get_edition()
    _raw_base = settings.llm_base_url or os.getenv("LLM_BASE_URL") or os.getenv("OPENAI_BASE_URL") or ""
    _host = ""
    try:
        _host = urlparse(_raw_base).netloc if _raw_base else ""
    except Exception:
        _host = ""
    venue_ready = (
        bool(settings.okx_api_key and settings.okx_secret_key and settings.okx_passphrase)
        if edition.requires_passphrase
        else bool(settings.okx_api_key and settings.okx_secret_key)
    )
    creds: dict[str, Any] = {
        "venue_configured": venue_ready,
        f"{edition.venue}_configured": venue_ready,
        "llm_configured": bool(settings.llm_api_key),
        "simulated_trading": settings.okx_simulated,
    }
    return {
        "service": "astra-standalone-backend",
        "edition": edition.venue,
        "version": get_version(),
        "status": "ok",
        "timestamp": int(time.time()),
        "credentials": creds,
        "data_flow": {
            "llm_endpoint_host": _host or "NOT_CONFIGURED",
            "note": "所有决策提示词（含持仓与权益）仅发送至该主机；系统不内置任何默认第三方中继。",
        },
    }


@router.get("/api/v1/status")
def status() -> dict[str, Any]:
    # 审计修复B(2026-09-13)：此端点无鉴权（公开面），旧版整包吐出 position_trackers
    # （全套止损/止盈/云端OCO参数）与 last_decisions，匿名 curl 即可读仓位底牌。
    # 前端/脚本零消费者实证后仅保留无害外壳；决策与tracker走各自的鉴权admin面。
    return {
        "version": get_version(),
        "mode": "read_only_control_plane",
        "scripts": [
            script_state("ai_factor_trader.py"),
            script_state("ai_brain_trader.py"),
            script_state("daemon_web_sync.py"),
            script_state("self_improvement_engine.py"),
            script_state("nightly_backup_and_clean.py"),
        ],
    }


@router.get("/api/v1/admin/overview")
def admin_overview(x_astra_admin_token: str | None = Header(default=None)) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token)
    return runtime_overview()


@router.get("/api/v1/admin/metrics")
def admin_metrics(
    format: str = "prometheus",
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
):
    """机构级指标：Prometheus 文本 exposition（`?format=json` 给结构化快照）。

    ⚠️ **必须管理员鉴权**：指标里含账户规模、风控阈值与场所状态，属控制面数据。
    抓取器（Prometheus/Grafana Agent）请在 Header 里带 `X-Astra-Admin-Token`
    （或已登录的 `X-Astra-Session`）：

    ```yaml
    scrape_configs:
      - job_name: astra
        metrics_path: /api/v1/admin/metrics
        static_configs: [{targets: ["127.0.0.1:8080"]}]
        authorization: {credentials: "<admin token>"}
    ```

    fail-soft：某个数据源读不到时不会 500，而是发 `astra_metrics_source_ok{source="…"} 0`。
    """
    require_admin_header(x_astra_admin_token, x_astra_session)
    from astra_backend import metrics as metrics_mod
    snapshot = metrics_mod.build_snapshot()
    if str(format or "").strip().lower() == "json":
        return snapshot
    from fastapi.responses import PlainTextResponse
    return PlainTextResponse(
        metrics_mod.render_prometheus(snapshot),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


@router.get("/api/v1/admin/audit")
def admin_audit(x_astra_admin_token: str | None = Header(default=None), limit: int = 50) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token)
    return {"records": recent_audit(limit)}


@router.get("/api/v1/admin/runtime")
def admin_runtime(x_astra_admin_token: str | None = Header(default=None), x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token, x_astra_session)
    payload = runtime_overview()
    raw_decisions = read_json("ai_brain_decisions.json", {})
    if isinstance(raw_decisions, dict):
        full_list = []
        for k, v in raw_decisions.items():
            if isinstance(v, dict):
                full_list.append({
                    "instId": v.get("instId", k),
                    "action": v.get("decision", {}).get("action", v.get("action", "WAIT")),
                    "confidence": (v.get("decision", {}).get("confidence", v.get("confidence", 0.0)) or 0.0) / (100.0 if (v.get("decision", {}).get("confidence", 0) or 0) > 1 else 1.0),
                    "timestamp": v.get("time_str", str(v.get("timestamp", ""))),
                    "reason": v.get("decision", {}).get("summary_reason") or v.get("thought_process", {}).get("market_structure") or v.get("reason", ""),
                })
        payload["full_decisions"] = full_list
    elif isinstance(raw_decisions, list):
        payload["full_decisions"] = raw_decisions
    else:
        payload["full_decisions"] = []
    # 审计修复A1(2026-09-13)：get_active_llm_runtime() 返回含明文 api_key/base_url，
    # 禁止整包入响应——白名单四键（与 dashboard /api/all 同口径），未配置时兜底不 500。
    try:
        _rt = get_active_llm_runtime()
        payload["llm_runtime"] = {
            "model": _rt.get("model", ""),
            "provider_name": _rt.get("provider_name", "默认"),
            "reasoning_effort": _rt.get("reasoning_effort", "high"),
            "api_format": _rt.get("api_format", "openai_chat"),
        }
    except Exception:
        payload["llm_runtime"] = {"model": "", "provider_name": "默认", "reasoning_effort": "high", "api_format": "openai_chat"}
    return payload


@router.get("/api/v1/admin/logs")
def admin_logs(source: str = "trader", lines: int = 100, x_astra_admin_token: str | None = Header(default=None)) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token)
    filename = ADMIN_LOG_SOURCES.get(source)
    if not filename:
        raise HTTPException(status_code=400, detail=f"日志来源仅支持：{', '.join(ADMIN_LOG_SOURCES)}")
    return {"source": source, "file": filename, "content": log_tail(filename, lines)}


@router.get("/api/v1/admin/config")
def admin_config(x_astra_admin_token: str | None = Header(default=None)) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token)
    from astra_backend.dependencies import app_attr
    baseline_fn = app_attr("load_account_baseline", load_account_baseline)
    baseline = baseline_fn()
    edition = get_edition()
    return {
        "authentication_mode": "account-password",
        "edition": edition.venue,
        "configuration": get_admin_configuration(),
        "editable": {
            "edition": edition.venue,
            "venue_environment": settings.okx_environment,
            "venue_live_configured": settings.okx_live_configured,
            "venue_demo_configured": settings.okx_demo_configured,
            "venue_simulated": settings.okx_simulated,
            "okx_environment": settings.okx_environment,
            "okx_live_configured": settings.okx_live_configured,
            "okx_demo_configured": settings.okx_demo_configured,
            "okx_simulated": settings.okx_simulated,
            "llm_base_url": settings.llm_base_url,
            "llm_model": settings.llm_model,
            "llm_reasoning_effort": settings.llm_reasoning_effort,
            "notification_webhook": settings.notification_webhook,
            "manual_close_enabled": settings.manual_close_enabled,
            "order_mode": settings.order_mode,
            "scale_out_enabled": bool(int(os.getenv("ASTRA_SCALE_OUT_ENABLED", "1") or 1)),
            "scale_out_ratio": float(os.getenv("ASTRA_SCALE_OUT_RATIO", "0.5") or 0.5),
            "scale_out_trigger_atr": float(os.getenv("ASTRA_SCALE_OUT_TRIGGER_ATR", "1.2") or 1.2),
            "initial_capital": baseline.get("initial_capital", 4061.04),
            "initial_capital_reset_time": baseline.get("reset_time", ""),
        },
    }


@router.put("/api/v1/admin/config")
def update_admin_config(payload: AdminConfigUpdate, x_astra_admin_token: str | None = Header(default=None), x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict[str, Any]:
    refresh_settings()
    data = payload.model_dump(exclude_none=True)
    edition = get_edition()
    sensitive = any(
        key.startswith("okx_") or key.startswith("venue_") or key in ("manual_close_enabled",)
        for key in data
    )
    if sensitive:
        require_superadmin(x_astra_session)
    else:
        require_admin_header(x_astra_admin_token, x_astra_session)
    if "llm_base_url" in data and data["llm_base_url"] and not data["llm_base_url"].startswith(("https://", "http://")):
        raise HTTPException(status_code=400, detail="LLM Base URL 必须以 http:// 或 https:// 开头")
    if "notification_webhook" in data and data["notification_webhook"] and not data["notification_webhook"].startswith(("https://", "http://")):
        raise HTTPException(status_code=400, detail="Webhook 必须以 http:// 或 https:// 开头")
    selected_mode = (
        data.get("venue_environment")
        or data.get("okx_environment")
        or ("demo" if data.get("okx_simulated") else "live" if "okx_simulated" in data else None)
    )
    if selected_mode and selected_mode != settings.okx_environment:
        import fcntl
        lock_path = DATA_DIR / ".ai_factor_trader.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+", encoding="utf-8") as lock_handle:
            try:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise HTTPException(status_code=409, detail=f"交易周期正在执行，{edition.display_name} 环境已冻结；请等待本周期结束后再切换")
            finally:
                try:
                    fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
    vprefix = edition.venue.upper()
    live_ak = data.get("venue_live_api_key") or data.get("okx_live_api_key")
    live_sk = data.get("venue_live_secret_key") or data.get("okx_live_secret_key")
    live_pp = data.get("venue_live_passphrase") or data.get("okx_live_passphrase")
    demo_ak = data.get("venue_demo_api_key") or data.get("okx_demo_api_key")
    demo_sk = data.get("venue_demo_secret_key") or data.get("okx_demo_secret_key")
    demo_pp = data.get("venue_demo_passphrase") or data.get("okx_demo_passphrase")
    secret_values: dict[str, Any] = {
        f"{vprefix}_LIVE_API_KEY": live_ak,
        f"{vprefix}_LIVE_SECRET_KEY": live_sk,
        f"{vprefix}_DEMO_API_KEY": demo_ak,
        f"{vprefix}_DEMO_SECRET_KEY": demo_sk,
        f"{vprefix}_API_KEY": data.get("okx_api_key"),
        f"{vprefix}_SECRET_KEY": data.get("okx_secret_key"),
        "LLM_API_KEY": data.get("llm_api_key"),
    }
    if edition.requires_passphrase:
        secret_values[f"{vprefix}_LIVE_PASSPHRASE"] = live_pp
        secret_values[f"{vprefix}_DEMO_PASSPHRASE"] = demo_pp
        secret_values[f"{vprefix}_PASSPHRASE"] = data.get("okx_passphrase")
    save_secrets({key: value for key, value in secret_values.items() if value})
    env_values: dict[str, Any] = {
        edition.env_var_name: selected_mode,
        "LLM_BASE_URL": data.get("llm_base_url"),
        "LLM_MODEL": data.get("llm_model"),
        "LLM_REASONING_EFFORT": data.get("llm_reasoning_effort"),
        "ASTRA_NOTIFICATION_WEBHOOK": data.get("notification_webhook"),
        "ASTRA_MANUAL_CLOSE_ENABLED": "1" if data.get("manual_close_enabled") else "0" if "manual_close_enabled" in data else None,
        "ASTRA_ORDER_MODE": data.get("order_mode"),
        "ASTRA_SCALE_OUT_ENABLED": "1" if data.get("scale_out_enabled") else "0" if "scale_out_enabled" in data else None,
        "ASTRA_SCALE_OUT_RATIO": str(data["scale_out_ratio"]) if data.get("scale_out_ratio") is not None else None,
        "ASTRA_SCALE_OUT_TRIGGER_ATR": str(data["scale_out_trigger_atr"]) if data.get("scale_out_trigger_atr") is not None else None,
    }
    if edition.venue == "okx":
        env_values["OKX_IS_SIMULATED"] = "1" if selected_mode == "demo" else "0" if selected_mode else None
    update_env(env_values)
    if data.get("order_mode"):
        os.environ["ASTRA_ORDER_MODE"] = data["order_mode"]
        settings.order_mode = data["order_mode"]
    refresh_settings()
    if any(k.startswith("llm_") for k in data):
        try:
            cfg = init_llm_providers()
            active_mid = cfg.get("active_model_id", "")
            active_model = next((m for m in cfg.get("models", []) if m.get("id") == active_mid), None)
            active_pid = (active_model or {}).get("provider_id")
            active_p = next((p for p in cfg.get("providers", []) if p.get("id") == active_pid), None) if active_pid else None
            dirty = False
            if active_p:
                if "llm_base_url" in data and data["llm_base_url"]:
                    active_p["base_url"] = data["llm_base_url"].rstrip("/")
                    dirty = True
                if "llm_api_key" in data and data["llm_api_key"]:
                    active_p["api_key"] = data["llm_api_key"]
                    dirty = True
            if "llm_model" in data and data["llm_model"]:
                cfg["active_model_id"] = data["llm_model"]
                dirty = True
            if "llm_reasoning_effort" in data and data["llm_reasoning_effort"]:
                cfg["active_reasoning_effort"] = data["llm_reasoning_effort"]
                dirty = True
            if dirty:
                if active_p:
                    for mm in cfg.get("models", []):
                        if mm.get("provider_id") == active_p.get("id"):
                            mm["base_url"] = active_p.get("base_url", mm.get("base_url", ""))
                            mm["api_key"] = active_p.get("api_key", mm.get("api_key", ""))
                save_llm_config(cfg)
        except Exception:
            pass
    return admin_config(x_astra_admin_token)


@router.get("/api/v1/admin/agents")
def admin_agents(x_astra_admin_token: str | None = Header(default=None)) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token)
    store = GatewayStore(GATEWAY_DB_PATH)
    return {
        "agents": agent_statuses(store.job_runs(100)),
        "model_stats": store.model_stats(),
        "model_calls": store.model_calls(50),
        "prompt_policy": "交易主脑和自进化均由 Python 直接构造并传输提示词；Gateway 只记录无内容遥测。",
        "secret_store": secret_store_status(),
    }


@router.get("/api/v1/admin/plugins")
def admin_plugins(x_astra_admin_token: str | None = Header(default=None)) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token)
    return {"plugins": plugin_statuses(), "installation_policy": "builtin-only", "reason": "实盘控制面不允许远程上传或执行任意插件代码"}


@router.get("/api/v1/admin/about")
def admin_about(
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    require_admin_header(x_astra_admin_token, x_astra_session)
    refresh_settings()
    pid = read_pid()
    gw_running = process_running(pid)
    store = GatewayStore(GATEWAY_DB_PATH)
    gw_status = {"version": GATEWAY_VERSION, "running": gw_running, "pid": pid or None, "stats": store.stats(), "event_health": store.event_health(), "scheduler": scheduler_snapshot(store)}
    current_v = get_version()
    update = update_details(dict(app_attr("update_status", update_status)()))
    edition = get_edition()
    channel_attr = f"{edition.venue}_invite_url"
    channels_map = (
        {}
        if strict_promo_mode()
        else {edition.venue: {"name": edition.display_name, "invite_url": getattr(settings, channel_attr, "")}}
    )
    return {
        "product": {"name": APP_NAME, "version": current_v, "control_plane": "ASTRA Gateway Runtime", "gateway_version": GATEWAY_VERSION, "edition": edition.venue},
        "runtime": {"python": platform.python_version(), "platform": platform.platform(), "backend_pid": os.getpid(), "gateway": gw_status},
        "components": [
            {"name": "FastAPI Control Plane", "version": current_v},
            {"name": "Gateway Event Runtime", "version": GATEWAY_VERSION},
            {"name": "SQLite", "version": __import__("sqlite3").sqlite_version},
        ],
        "repository": {"url": APP_REPO if edition.venue == "okx" else active_repo_url(), "branch": update.get("branch", ""), "commit": update.get("local", "")},
        "update": update,
        # 注册/返佣通道（后台「关于」页渲染成可复制入口）。
        # ⚠️ URL 走 settings（可被 *_INVITE_URL 覆盖，便于分发副本替换）。
        "channels": channels_map,
        "security": {"authentication": "PBKDF2-SHA256 + server-side sessions", "session_hours": 12, "plugin_policy": "builtin-only", "prompt_transport": "python-direct"},
    }


_SYSTEM_UPDATE_CACHE: dict[str, Any] = {}
_SYSTEM_UPDATE_CACHE_TIME: float = 0.0


@router.get("/api/v1/system/update-status")
def system_update_status() -> dict[str, Any]:
    """公开只读版本与更新通知摘要（用于前后台顶栏更新徽标与提醒），走 5 分钟安全缓存。"""
    global _SYSTEM_UPDATE_CACHE, _SYSTEM_UPDATE_CACHE_TIME
    now = time.time()
    if _SYSTEM_UPDATE_CACHE and (now - _SYSTEM_UPDATE_CACHE_TIME < 300):
        return _SYSTEM_UPDATE_CACHE
    fn_status = app_attr("update_status", update_status)
    try:
        st = fn_status()
    except Exception as exc:
        st = {"behind": 0, "ahead": 0, "dirty": False, "error": str(exc)}
    st = update_details(st)
    check_ok = bool(st.get("remote") and not st.get("error"))
    result = {
        "version": get_version(),
        "local": st.get("local", ""),
        "remote": st.get("remote", ""),
        "branch": st.get("branch", ""),
        "behind": int(st.get("behind") or 0),
        "ahead": int(st.get("ahead") or 0),
        "dirty": bool(st.get("dirty", False)),
        "check_ok": check_ok,
        "update_available": check_ok and bool(st.get("behind")) and not bool(st.get("ahead")),
        "commits": st.get("commits", []),
        "checked_at": int(now),
    }
    _SYSTEM_UPDATE_CACHE = result
    _SYSTEM_UPDATE_CACHE_TIME = now
    return result


@router.post("/api/v1/system/setup/apply")
def system_setup_apply(
    payload: SystemSetupRequest,
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    """极速部署开箱向导配置应用：若已有管理员账号，必须提供鉴权头；首次启动无需鉴权。"""
    if admin_auth.has_users():
        require_admin_header(x_astra_admin_token, x_astra_session)

    edition = get_edition()
    env_updates: dict[str, str] = {}
    raw_env = (payload.venue_env or payload.okx_env or "demo").strip().lower()
    env_mode = raw_env if raw_env in edition.env_modes else "demo"
    env_updates[edition.env_var_name] = env_mode

    tier = "LIVE" if env_mode == "live" else ("TESTNET" if env_mode == "testnet" else "DEMO")
    prefix = f"{edition.venue.upper()}_{tier}_"
    ak = (payload.venue_api_key if payload.venue_api_key is not None else payload.okx_api_key).strip()
    sk = (payload.venue_secret_key if payload.venue_secret_key is not None else payload.okx_secret_key).strip()
    pp = (payload.venue_passphrase if payload.venue_passphrase is not None else payload.okx_passphrase).strip()
    secret_updates: dict[str, str] = {}
    if ak:
        secret_updates[f"{prefix}API_KEY"] = ak
    if sk:
        secret_updates[f"{prefix}SECRET_KEY"] = sk
    if pp and edition.requires_passphrase:
        secret_updates[f"{prefix}PASSPHRASE"] = pp
    if secret_updates:
        if edition.venue == "okx":
            env_updates.update(secret_updates)
        else:
            app_attr("save_secrets", save_secrets)(secret_updates)

    if payload.llm_base_url:
        env_updates["LLM_BASE_URL"] = payload.llm_base_url.strip()
    if payload.llm_model:
        env_updates["LLM_MODEL"] = payload.llm_model.strip()
    if payload.llm_api_key:
        env_updates["LLM_API_KEY"] = payload.llm_api_key.strip()
    if payload.llm_reasoning_effort:
        env_updates["LLM_REASONING_EFFORT"] = payload.llm_reasoning_effort.strip()

    # 风控配置预设
    if payload.risk_profile == "conservative":
        env_updates["ASTRA_MIN_LEVERAGE"] = "2.0"
        env_updates["ASTRA_MAX_LEVERAGE"] = "3.0"
        env_updates["ASTRA_RISK_PER_TRADE_RATIO"] = "0.015"
        env_updates["ASTRA_MAX_CONCURRENT_POSITIONS"] = "2"
    elif payload.risk_profile == "aggressive":
        env_updates["ASTRA_MIN_LEVERAGE"] = "6.0"
        env_updates["ASTRA_MAX_LEVERAGE"] = "9.9"
        env_updates["ASTRA_RISK_PER_TRADE_RATIO"] = "0.045"
        env_updates["ASTRA_MAX_MARGIN_EQUITY_RATIO"] = "0.40"
        env_updates["ASTRA_SINGLE_ASSET_EQUITY_RATIO"] = "0.48"
        env_updates["ASTRA_MAX_CONCURRENT_POSITIONS"] = "5"
        env_updates["ASTRA_MIN_ENTRY_CONFIDENCE"] = "68.0"
        env_updates["ASTRA_MAX_SCALE_IN_COUNT"] = "2"
        env_updates["ASTRA_MIN_SCALE_IN_CONFIDENCE"] = "68.0"
        env_updates["ASTRA_STOP_COOLDOWN_MINUTES"] = "15"
    else:
        env_updates["ASTRA_MIN_LEVERAGE"] = "3.0"
        env_updates["ASTRA_MAX_LEVERAGE"] = "8.0"
        env_updates["ASTRA_RISK_PER_TRADE_RATIO"] = "0.035"
        env_updates["ASTRA_MAX_MARGIN_EQUITY_RATIO"] = "0.35"
        env_updates["ASTRA_SINGLE_ASSET_EQUITY_RATIO"] = "0.45"
        env_updates["ASTRA_MAX_CONCURRENT_POSITIONS"] = "4"
        env_updates["ASTRA_MIN_ENTRY_CONFIDENCE"] = "70.0"
        env_updates["ASTRA_MAX_SCALE_IN_COUNT"] = "2"
        env_updates["ASTRA_MIN_SCALE_IN_CONFIDENCE"] = "68.0"
        env_updates["ASTRA_STOP_COOLDOWN_MINUTES"] = "15"

    # 首次接入向导的初始本金基线（可选）。只写基线，不改 reset_time：
    # 用户若要从当前权益重新起算，可另在后台设置统计起点。
    if payload.initial_capital is not None:
        update_initial_capital(float(payload.initial_capital))

    if payload.admin_password and len(payload.admin_password) >= 12:
        env_updates["ASTRA_ADMIN_TOKEN"] = payload.admin_password.strip()
        if not admin_auth.has_users():
            try:
                admin_auth.create_user("admin", payload.admin_password.strip(), role="superadmin")
            except Exception:
                pass

    update_env(env_updates)
    if payload.llm_model:
        try:
            cfg = init_llm_providers()
            new_mid = payload.llm_model.strip()
            new_base = payload.llm_base_url.strip().rstrip("/") if payload.llm_base_url else ""
            new_key = payload.llm_api_key.strip() if payload.llm_api_key else ""
            new_effort = payload.llm_reasoning_effort.strip() if payload.llm_reasoning_effort else "high"

            providers = cfg.setdefault("providers", [])
            p_match = None
            if new_base:
                p_match = next((p for p in providers if (p.get("base_url") or "").rstrip("/") == new_base), None)
            if not p_match:
                p_match = next((p for p in providers if p.get("id") == "custom"), None)
            if not p_match:
                p_match = {
                    "id": "custom",
                    "name": "自定义",
                    "type": "OpenAI 兼容",
                    "group": "自定义",
                    "enabled": True,
                    "base_url": new_base,
                    "api_key": new_key,
                    "api_format": "openai_chat",
                    "api_path": "/chat/completions",
                    "models": [],
                }
                providers.append(p_match)
            else:
                p_match["enabled"] = True
                if new_base:
                    p_match["base_url"] = new_base
                if new_key:
                    p_match["api_key"] = new_key

            prov_id = p_match.get("id", "custom")
            models = cfg.setdefault("models", [])
            m_found = next((m for m in models if m.get("id") == new_mid), None)
            if m_found:
                if new_base:
                    m_found["base_url"] = new_base
                if new_key:
                    m_found["api_key"] = new_key
                m_found["provider_id"] = prov_id
                m_found["reasoning_effort"] = new_effort
            else:
                models.append({
                    "id": new_mid,
                    "name": new_mid,
                    "provider_id": prov_id,
                    "provider_name": p_match.get("name", "自定义"),
                    "base_url": new_base or p_match.get("base_url", ""),
                    "api_key": new_key or p_match.get("api_key", ""),
                    "api_format": p_match.get("api_format", "openai_chat"),
                    "reasoning_type": "auto",
                    "reasoning_effort": new_effort,
                    "capabilities": ["chat"],
                    "description": "自定义模型",
                })

            cfg["active_model_id"] = new_mid
            cfg["active_provider_id"] = prov_id
            cfg["active_reasoning_effort"] = new_effort
            save_llm_config(cfg)
        except Exception:
            pass

    refresh_settings()
    audit_record("system.setup_wizard", "success", {
        "edition": edition.venue,
        "env": env_updates.get(edition.env_var_name),
        "risk": payload.risk_profile,
        "initial_capital": payload.initial_capital,
    })
    return {"ok": True, "message": "配置已成功保存并生效，引擎已同步更新"}


@router.get("/api/v1/admin/update-status")
@router.post("/api/v1/admin/update/check")
@router.get("/api/v1/admin/update/check")
def admin_update_status(
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    global _SYSTEM_UPDATE_CACHE_TIME
    refresh_settings()
    require_admin_header(x_astra_admin_token, x_astra_session)
    clear_docker_update_cache()
    _SYSTEM_UPDATE_CACHE_TIME = 0
    return update_details(dict(app_attr("update_status", update_status)()))


@router.post("/api/v1/admin/update")
def update_application(
    payload: UpdateRequest,
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    global _SYSTEM_UPDATE_CACHE_TIME
    refresh_settings()
    actor = require_admin_header(x_astra_admin_token, x_astra_session)
    if payload.confirmation.strip().upper() != "UPDATE ASTRA":
        raise HTTPException(status_code=400, detail="确认短语必须精确为：UPDATE ASTRA")
    if _DOCKER_REVISION_FILE.is_file():
        raise HTTPException(status_code=409, detail="Docker 部署由宿主机更新，请通过发布流程重建后端和网关镜像")
    fn_status = app_attr("update_status", update_status)
    fn_git = app_attr("git", git)
    status_before = fn_status()
    if status_before.get("error"):
        raise HTTPException(status_code=502, detail=status_before["error"])
    if status_before["dirty"]:
        raise HTTPException(status_code=409, detail="工作区存在未提交修改；为防止覆盖本地改动，后台拒绝更新")
    if not status_before["remote"]:
        raise HTTPException(status_code=502, detail="无法读取远程仓库状态")
    try:
        output = fn_git(["pull", "--ff-only", "origin", status_before["branch"]])
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=f"更新失败：{exc}") from exc
    status_after = fn_status()
    if not status_after.get("local"):
        raise HTTPException(status_code=502, detail="已执行代码拉取，但无法读取更新后的提交")
    updated = status_before["local"] != status_after["local"]
    frontend_built = None
    if updated:
        _SYSTEM_UPDATE_CACHE_TIME = 0
        try:
            subprocess.run(["npm", "run", "build"], cwd=str(REPO_ROOT / "frontend"), timeout=60, check=True)
            frontend_built = True
        except (OSError, subprocess.SubprocessError):
            frontend_built = False
    restart_note = "当前代码已是最新，无需重启服务。"
    if frontend_built is False:
        restart_note = "代码已同步，前端构建失败。请先完成前端构建，再重启后台和调度服务。"
    elif updated:
        restart_note = "请重启后台和调度服务，让新代码生效。"
    rec_audit = app_attr("audit_record", audit_record)
    rec_audit("application.update", "partial" if frontend_built is False else "success", {
        "actor": actor.get("username", "admin"), "before": status_before.get("local"),
        "after": status_after.get("local"), "frontend_built": frontend_built,
    })
    return {
        "updated": updated,
        "before": status_before,
        "after": status_after,
        "git_output": output,
        "frontend_built": frontend_built,
        "restart_required": updated,
        "restart_note": restart_note,
    }


# =====================================================================
# 注册/返佣通道（**公开只读**，2026-09）
# =====================================================================
#
# 为什么单独开一个**无鉴权**的端点：这条地址是要给**跑这套程序的人**看的
# （`dashboard/AboutModal` 与首次启动引导），而它此前是**前端硬编码**的
# （`AboutModal.vue` 里的字面量），与 `config.py` 的 `*_invite_url` 各说各话 ——
# 于是"用环境变量换成自己的通道"这个能力**对用户可见的那一处完全失效**
# （改了后端，前端照旧显示旧链接）。现收敛成单一事实源：后端出值，前端只渲染。
#
# 公开是安全的：这本就是给人点的邀请链接，不含任何凭证。

CHANNEL_SPECS = (
    ("okx", "OKX", "okx_invite_url", "okx_invite_url_global", "20%"),
)

PARTNER_CHANNEL_SPECS = (
    ("binance", "Binance", "binance_invite_url", "binance_invite_url_global", "20%"),
    ("gate", "Gate.io", "gate_invite_url", "gate_invite_url_global", "20%"),
    ("bitget", "Bitget", "bitget_invite_url", "bitget_invite_url_global", "15%"),
)

_EDITION_CHANNEL_SPEC_MAP = {
    "okx": CHANNEL_SPECS,
    "gate": (("gate", "Gate", "gate_invite_url", "gate_invite_url_global", "20%"),),
    "binance": (("binance", "Binance", "binance_invite_url", "binance_invite_url_global", "20%"),),
}


def _build_channels(specs: tuple[tuple[str, str, str, str, str], ...]) -> list[dict[str, str]]:
    refresh_settings()
    channels = []
    for key, name, attr, global_attr, rebate in specs:
        url = str(getattr(settings, attr, "") or "").strip()
        global_url = str(getattr(settings, global_attr, "") or "").strip()
        channels.append({
            "key": key,
            "name": name,
            "invite_url": url,
            "global_url": global_url,
            "code": _invite_code(url) if url else "",
            "rebate": rebate,
        })
    return channels


def _invite_code(url: str) -> str:
    """从邀请链接里取「给人看的短码」（纯展示用，不是鉴权值）。

    优先取查询串里的 `ref`/`code`/`invite`（把码放在 `?ref=` 的形态），
    否则取路径末段（OKX `/join/48039151`）。
    取不到就返回空串 —— 前端据此退化成"只显示整条链接"，不编造。
    """
    parts = urlparse(str(url or "").strip())
    # 只认绝对的 http(s) 链接：否则 `not-a-url` 这类垃圾输入会把整串当成"短码"显示出去，
    # 那就成了编造（本函数的契约是"抽不到就空串，前端退化成只显示链接"）。
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return ""
    query = parse_qs(parts.query)
    for key in ("ref", "clacCode", "code", "invite", "affiliate"):
        values = [str(v).strip() for v in (query.get(key) or []) if str(v).strip()]
        if values:
            return values[0]
    tail = (parts.path or "").rstrip("/").rsplit("/", 1)[-1]
    return "" if "." in tail else tail


def _channel_payload() -> list[dict[str, Any]]:
    """当前专版主通道的载荷。"""
    if strict_promo_mode():
        return []
    edition = get_edition()
    specs = _EDITION_CHANNEL_SPEC_MAP.get(edition.venue, CHANNEL_SPECS)
    return _build_channels(specs)


def _partner_channel_payload() -> list[dict[str, Any]]:
    """社区生态推广通道载荷（仅 OKX 主站非严格合规模式下返回）。"""
    if strict_promo_mode() or get_edition().venue != "okx":
        return []
    return _build_channels(PARTNER_CHANNEL_SPECS)


@router.get("/api/v1/referral-channels")
def referral_channels() -> dict[str, Any]:
    """公开只读：注册/返佣通道（用户可见；**不需要任何鉴权**）。

    ⚠️ 与 `scripts/okx_rest.py` 的经纪商 tag 是两件事，别混：
    - **tag** 随每一笔订单发出，负责把成交**归属**到经纪商 —— 这才是返佣的机制，
      与用户是否走过下列链接**无关**；
    - 本接口这几条链接是给用户**开户**用的入口（顺带可叠加节点返佣）。
    """
    return {
        "channels": _channel_payload(),
        "partner_channels": _partner_channel_payload(),
    }
