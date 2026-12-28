"""Durable approval plans and recovery without re-executing an interrupted command."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging

from astra_backend.audit import record as audit_record
from astra_backend.file_locks import try_file_lock

from . import change_control as control
from .proposal_edit import append_proposal_receipt
from .store import AgentStore

_logger = logging.getLogger(__name__)


@contextmanager
def exclusive(store: AgentStore):
    # A crash releases the OS lock. A slow external call never looks abandoned,
    # even with multiple workers or after an HTTP client disconnects.
    with try_file_lock(store.resolved_path().with_suffix(".execution.lock")) as lock:
        if lock is None:
            raise control.Conflict("本站正在执行变更，请稍后核对")
        yield


def _step_spec(item):
    data = json.dumps(item, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return {
        "item_id": item["id"],
        "operation": item["domain"] + "." + item["action"],
        "digest": sha256(data.encode()).hexdigest(),
        "expires": item["approval"]["expires"],
        "reversible": item["domain"]
        not in {"ops_action", "shared_signal", "instrument", "entry_pause"}
        and item["action"] not in {"create_version", "set_playbook_state"},
    }


def plan(chosen, actor):
    steps = [_step_spec(item) for item in chosen]
    return {
        "actor": actor,
        "approved_at": datetime.now(timezone.utc).isoformat(),
        "scope": control.scope(),
        "steps": steps,
    }


def run_steps(store, proposal, chosen, actor, token, snapshot, pre, apply):
    pid = proposal["id"]
    results = []
    for index, item in enumerate(chosen):
        operation = item["domain"] + "." + item["action"]
        store.begin_step(pid, token, index, operation)
        row = {"item_id": item["id"], "title": item.get("title")}
        try:
            res = control.apply_checked(item, actor, apply)
            row.update(
                ok=True,
                detail=res.get("detail", ""),
                settings=res.get("settings"),
                verification="verified"
                if res.get("settings") or res.get("verified")
                else "receipt",
            )
        except Exception as exc:
            _logger.warning("Agent step %s failed (%s)", operation, type(exc).__name__)
            row.update(
                ok=False, verification="unknown", error="执行未确认，请先核对目标状态"
            )
        results.append(row)
        store.checkpoint(pid, token, snapshot, pre, results, step=index)
        if not row["ok"]:
            break
    return results


def finish(
    store,
    proposal,
    actor,
    token,
    snapshot,
    pre,
    results,
    *,
    edited=False,
    recovered=False,
):
    pid = proposal["id"]
    applied = sum(bool(r["ok"]) for r in results)
    failed = len(results) - applied
    status = "failed" if not applied else "partially_applied" if failed else "applied"
    outcome = {
        "results": results,
        "applied_count": applied,
        "failed_count": failed,
        "edited": edited,
        "reconciled": recovered,
    }
    if recovered:
        outcome["reconciled_at"] = datetime.now(timezone.utc).isoformat()
        outcome["reconciled_by"] = actor
    updated = store.update_proposal(
        pid,
        status,
        claim_token=token,
        snapshot_hash=snapshot,
        pre_state=pre,
        applied_result=outcome,
        actor=actor,
    )
    audit_record(
        "agent.proposal.reconcile" if recovered else "agent.proposal.apply",
        "success" if not failed and applied else "partial" if applied else "failed",
        {
            "actor": actor,
            "via": "agent",
            "session_id": proposal["session_id"],
            "proposal_id": pid,
            "snapshot_hash": snapshot,
            "steps": [
                {"item_id": r["item_id"], "verification": r["verification"]}
                for r in results
            ],
        },
    )
    lines = [
        f"{'✓' if r['ok'] else '✗'} {r.get('title')}: {r.get('detail') or r.get('error') or ''}"
        for r in results
    ]
    if recovered:
        lines.insert(0, "已核对中断记录，未重发命令。")
    receipt = append_proposal_receipt(
        store, updated, event=status, actor=actor, summary_lines=lines
    )
    return {
        "ok": status == "applied",
        "status": status,
        "proposal": updated,
        "receipt_message": receipt,
        "snapshot_hash": snapshot,
        "results": results,
    }


def _observe(item):
    """A matching value after interruption cannot prove which writer set it."""
    try:
        if control.readback(item):
            return "matched"
    except (ValueError, OSError, ArithmeticError) as exc:
        _logger.warning("Agent readback unavailable (%s)", type(exc).__name__)
    return "unknown"


def reconcile(
    store: AgentStore, proposal_id: str, actor: str, *, close_unknown: bool = False
):
    with exclusive(store):
        proposal = store.get_proposal(proposal_id)
        if not proposal:
            raise KeyError("未找到变更提案")
        token, steps = store.active_execution(proposal_id)
        if not token:
            raise control.Conflict("提案没有待核对的执行记录")
        pre = proposal["pre_state"]
        execution = proposal["execution"]
        scope = control.scope()
        if any(
            state.get("scope") and state["scope"] != scope for state in (pre, execution)
        ):
            raise control.Conflict("账户已切换，拒绝跨账户核对")
        items = {item["id"]: item for item in proposal["items"]}
        expected = execution.get("steps", [])
        results = list(proposal["applied_result"].get("results", []))
        if not expected and steps:
            # Legacy plans lack selection and edits. No automatic attribution or undo.
            if not close_unknown:
                return {
                    "ok": False,
                    "status": "review_required",
                    "proposal": proposal,
                    "observation": "unknown",
                }
            results = [
                {
                    "item_id": item["id"],
                    "title": item["title"],
                    "ok": False,
                    "verification": "unknown",
                    "error": "旧记录缺少审批范围，未重发",
                }
                for item in items.values()
            ]
            return finish(
                store,
                proposal,
                actor,
                token,
                proposal["snapshot_hash"],
                pre,
                results,
                recovered=True,
            )
        if len(steps) > len(expected) or len(results) > len(steps):
            raise control.Conflict("执行记录不完整")
        for i, checkpoint in enumerate(steps):
            spec = expected[i]
            item = items.get(spec["item_id"])
            if (
                not item
                or checkpoint["step"] != i
                or checkpoint["operation"] != spec["operation"]
                or _step_spec(item) != spec
            ):
                raise control.Conflict("审批内容或执行顺序已变化")
            if i < len(results):
                row = results[i]
                if row.get("item_id") != item["id"] or checkpoint["state"] != (
                    "ok" if row["ok"] else "error"
                ):
                    raise control.Conflict("执行回执不一致")
                if row["ok"]:
                    continue
                results.pop()
            elif checkpoint["state"] != "running":
                raise control.Conflict("缺失执行回执")
            observation = _observe(item)
            detail = (
                "当前值与目标一致，但无法确认写入来源"
                if observation == "matched"
                else "执行结果未知"
            )
            if not close_unknown:
                return {
                    "ok": False,
                    "status": "review_required",
                    "proposal": proposal,
                    "observation": observation,
                    "item_id": item["id"],
                }
            results.append(
                {
                    "item_id": item["id"],
                    "title": item["title"],
                    "ok": False,
                    "verification": observation,
                    "error": detail,
                }
            )
        for spec in expected[len(steps) :]:
            item = items[spec["item_id"]]
            results.append(
                {
                    "item_id": item["id"],
                    "title": item["title"],
                    "ok": False,
                    "verification": "not_started",
                    "error": "中断前未开始，未重发",
                }
            )
        if any(r["ok"] and not r.get("settings") for r in results):
            # Never reconstruct a rollback baseline from possibly newer state.
            pre["post_version"] = None
        return finish(
            store,
            proposal,
            actor,
            token,
            proposal["snapshot_hash"],
            pre,
            results,
            edited=any(i.get("edited") for i in items.values()),
            recovered=True,
        )
