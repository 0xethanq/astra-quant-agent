"""Comprehensive tests for AstraQuant v1.0.6 Admin Agent full-stack upgrades."""
from __future__ import annotations

import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient

from astra_backend.agent import (
    config as agent_config,
    context as agent_context,
    engine as agent_engine,
    llm_stream,
    memory_tools,
    proposal_edit,
    proposals,
    run_manager as agent_run_manager,
    store as agent_store,
    tools_read,
    tools_write,
)
from astra_backend.app import app
from astra_backend.routers import agent as agent_router


class AgentV106StoreAndContextTests(unittest.TestCase):
    def test_store_pin_search_fork_truncate_export_and_preferences(self) -> None:
        with TemporaryDirectory() as tmp:
            st = agent_store.AgentStore(path=Path(tmp) / "agent.db")
            s1 = st.create_session("alice", title="Risk Audit")
            s2 = st.create_session("bob", title="Signal Bus")
            st.rename_session(s1["id"], pinned=True)

            listed = st.list_sessions()
            self.assertEqual(listed[0]["id"], s1["id"])
            self.assertTrue(listed[0]["pinned"])
            self.assertEqual(len(st.list_sessions(search="signal")), 1)

            m1 = st.append_message(s1["id"], "user", "Check leverage")
            prop = st.create_proposal(s1["id"], "Cap lev", [{"id": "i1", "domain": "risk", "title": "Cap"}])
            st.update_proposal(prop["id"], "applied")
            m2 = st.append_message(s1["id"], "assistant", "Applied proposal", proposal_ids=[prop["id"]])
            m3 = st.append_message(s1["id"], "user", "Follow up")

            # Pending proposal counter ignores applied proposals
            self.assertEqual(st.total_pending_proposals(), 0)
            p_pending = st.create_proposal(s2["id"], "Pending one", [{"id": "i2", "domain": "order_mode", "title": "Smart"}])
            self.assertEqual(st.total_pending_proposals(), 1)
            self.assertEqual(st.list_sessions(search="signal")[0]["pending_proposals_count"], 1)
            self.assertEqual(p_pending["status"], "pending")

            # Truncating past applied proposal raises AppliedProposalConflictError
            with self.assertRaises(agent_store.AppliedProposalConflictError) as ctx:
                st.truncate_messages_from(s1["id"], m1["id"])
            self.assertIn(prop["id"], ctx.exception.proposal_ids)

            # Truncating after applied proposal succeeds
            res = st.truncate_messages_from(s1["id"], m3["id"])
            self.assertEqual(res["deleted_messages"], 1)

            # Fork preserves messages strictly before upto_message_id
            forked = st.fork_session(s1["id"], actor="alice", upto_message_id=m2["id"])
            assert forked is not None
            fork_msgs = st.list_messages(forked["id"])
            self.assertEqual(len(fork_msgs), 1)
            self.assertEqual(fork_msgs[0]["content"], "Check leverage")

            # Markdown export contains title and messages
            md = st.export_session_markdown(s1["id"]) or ""
            self.assertIn("# Risk Audit", md)
            self.assertIn("Check leverage", md)

            # Team preferences CRUD
            pref = st.add_preference("Group losses by exit cause", actor="root", category="reporting")
            self.assertEqual(len(st.list_preferences()), 1)
            updated = st.update_preference(pref["id"], actor="root", content="Group by exit cause and venue")
            assert updated is not None
            self.assertEqual(updated["content"], "Group by exit cause and venue")
            self.assertTrue(st.delete_preference(pref["id"]))
            self.assertEqual(len(st.list_preferences()), 0)

    def test_context_compaction_rich_cards_and_followups(self) -> None:
        with TemporaryDirectory() as tmp:
            st = agent_store.AgentStore(path=Path(tmp) / "agent.db")
            sess = st.create_session("root", title="Long Chat")
            for idx in range(32):
                st.append_message(sess["id"], "user" if idx % 2 == 0 else "assistant", f"Message number {idx}")
            full = st.list_messages(sess["id"], limit=100)
            summary, recent = agent_context.maybe_compact_session_history(st, sess, full, locale="en-US")
            self.assertTrue(summary)
            self.assertEqual(len(recent), agent_context.KEEP_RECENT_MESSAGES)
            reloaded = st.get_session(sess["id"])
            assert reloaded is not None
            self.assertTrue(reloaded["summary_text"])

            # Rich cards for all 4 kinds
            c_acct = agent_context.extract_rich_cards(
                "get_live_account_and_positions",
                {"available": True, "environment": "demo", "account": {"total_eq": 10000, "avail_eq": 8000}, "positions": [{"instId": "BTC-USDT-SWAP", "posSide": "long", "lever": 3, "upl": 120.5}], "pending_orders": []},
            )
            self.assertEqual(c_acct[0]["kind"], "account_positions")

            c_audit = agent_context.extract_rich_cards(
                "audit_strategy_conflicts",
                {"status": "warning", "order_mode": "smart", "critical_count": 0, "warning_count": 1, "conflicts": [{"code": "C1", "severity": "warning", "title": "Check RR"}]},
            )
            self.assertEqual(c_audit[0]["kind"], "strategy_health_funnel")

            c_bt = agent_context.extract_rich_cards(
                "backtest_risk_comparison",
                {"ok": True, "bars": 100, "baseline": {"total_return_pct": 1.2, "max_drawdown_pct": 3.0}, "candidate": {"total_return_pct": 2.4, "max_drawdown_pct": 2.1}},
            )
            self.assertEqual(c_bt[0]["kind"], "backtest_comparison")

            c_sig = agent_context.extract_rich_cards(
                "get_shared_signal_status",
                {"active": True, "role": "publisher", "sync_status": "synced", "total_estimated_saved_usd": 1.23, "subscribers": []},
            )
            self.assertEqual(c_sig[0]["kind"], "shared_signal_hub")

            fups = agent_context.build_followup_suggestions(
                [{"name": "get_shared_signal_status"}],
                has_proposal=True,
                locale="en-US",
            )
            self.assertGreaterEqual(len(fups), 2)
            self.assertLessEqual(len(fups), 3)

    def test_memory_tools_security_and_v105_tools(self) -> None:
        with TemporaryDirectory() as tmp:
            st = agent_store.AgentStore(path=Path(tmp) / "agent.db")
            with self.assertRaises(PermissionError):
                memory_tools.execute_memory_tool(
                    "save_agent_preference", {"content": "prefer concise tables"}, store=st, actor="viewer", is_superadmin=False
                )
            with self.assertRaises(ValueError):
                memory_tools.execute_memory_tool(
                    "save_agent_preference", {"content": "api_key sk-secret123456"}, store=st, actor="root", is_superadmin=True
                )
            saved = memory_tools.execute_memory_tool(
                "save_agent_preference", {"content": "Always show R:R ratio first", "category": "style"}, store=st, actor="root", is_superadmin=True
            )
            self.assertTrue(saved["ok"])
            self.assertEqual(saved["undo_id"], saved["preference"]["id"])

            # v1.0.5 read tools execute cleanly
            sig = tools_read.execute_read_tool("get_shared_signal_status", {})
            self.assertTrue(sig["ok"])
            pat = tools_read.execute_read_tool("inspect_patrol_and_alerts", {})
            self.assertTrue(pat["ok"])
            self.assertIn("execution_guardrails", pat)
            evo = tools_read.execute_read_tool("inspect_evolution_closed_loop", {"cost_bps": 12, "atr_4h_mult": 2.8})
            self.assertTrue(evo["ok"])

    def test_proposal_inline_edit_reprecheck_and_receipt(self) -> None:
        with TemporaryDirectory() as tmp:
            st = agent_store.AgentStore(path=Path(tmp) / "agent.db")
            sess = st.create_session("root", title="Edit Test")
            risk_item = tools_write.build_proposal_item("propose_risk_update", {"values": {"ASTRA_MAX_LEVERAGE": 4.0}, "reason": "test"})
            prop = st.create_proposal(sess["id"], "Risk tweak", [risk_item])

            # Editing leverage upward to extreme value recomputes required_phrase
            prev = proposal_edit.precheck_proposal_overrides(prop, {risk_item["id"]: {"ASTRA_MAX_LEVERAGE": 15.0}})
            self.assertTrue(prev["ok"])
            edited_it = prev["items"][0]
            self.assertTrue(edited_it["edited"])
            self.assertTrue(edited_it["high_risk"])
            self.assertTrue(edited_it["required_phrase"])

            # Read-only prompt item refuses inline override
            with self.assertRaises(ValueError):
                proposal_edit.recompute_item_with_overrides(
                    {"id": "p1", "domain": "prompt", "action": "edit_module", "payload": {}},
                    {"content": "hacked"},
                )

            # Reject appends automatic receipt message
            rej = proposals.reject_proposal(st, prop["id"], actor="root", reason="wait for data")
            self.assertTrue(rej["ok"])
            self.assertIsNotNone(rej["receipt_message"])
            self.assertEqual(rej["receipt_message"]["model_meta"]["kind"], "proposal_receipt")


class AgentV106AsyncAndApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_manager_detach_replay_and_cancel(self) -> None:
        mgr = agent_run_manager.AgentRunManager()

        async def _slow_gen():
            yield {"type": "text_delta", "text": "part1"}
            await asyncio.sleep(0.05)
            yield {"type": "text_delta", "text": "part2"}
            yield {"type": "done"}

        run = mgr.start_run("sess_test_1", "root", _slow_gen)
        await asyncio.sleep(0.02)
        seen = [ev async for ev in mgr.subscribe(run, after_seq=0, heartbeat_interval=0.2)]
        types = [e["type"] for e in seen]
        self.assertIn("run_started", types)
        self.assertIn("text_delta", types)
        self.assertIn("run_finished", types)

        # Graceful cancel
        async def _forever():
            yield {"type": "text_delta", "text": "working"}
            await asyncio.sleep(10)

        run2 = mgr.start_run("sess_test_2", "root", _forever)
        await asyncio.sleep(0.02)
        stopped = await mgr.cancel_run("sess_test_2")
        assert stopped is not None
        self.assertEqual(stopped["status"], "cancelled")
        self.assertIsNone(mgr.get_active_run("sess_test_2"))
        self.assertEqual(run2.status, "cancelled")

    async def test_llm_stream_retry_and_fallback_switch(self) -> None:
        calls = {"n": 0}

        async def _fake_once(rt, messages, tools, temperature=0.2, timeout=None):
            calls["n"] += 1
            if rt["model"] == "primary":
                yield {"type": "error", "error": "HTTP 503 overload", "retryable": True}
            else:
                yield {"type": "text_delta", "text": "from fallback"}

        with patch.object(llm_stream, "_stream_llm_turn_once", side_effect=_fake_once):
            with patch.object(llm_stream, "_RETRY_BACKOFFS", (0.0, 0.0)):
                evs = [
                    ev async for ev in llm_stream.stream_llm_turn(
                        {"model": "primary", "base_url": "https://example.com"},
                        [],
                        [],
                        fallback_runtime={"model": "backup", "base_url": "https://example.com"},
                    )
                ]
        self.assertEqual(calls["n"], 4)  # 3 attempts on primary + 1 on fallback
        self.assertEqual(evs[0]["type"], "model_fallback")
        self.assertEqual(evs[0]["to_model"], "backup")
        self.assertEqual(evs[1]["text"], "from fallback")

    async def test_engine_persists_partial_message_on_cancel(self) -> None:
        with TemporaryDirectory() as tmp:
            st = agent_store.AgentStore(path=Path(tmp) / "agent.db")
            sess = st.create_session("root", title="Cancel Test")

            async def _fake_stream(rt, msgs, tools, **kwargs):
                yield {"type": "text_delta", "text": "Partial answer before stop"}
                await asyncio.sleep(5)

            with patch.object(agent_engine, "resolve_agent_llm_runtime", return_value={"model": "m", "api_format": "openai_chat"}):
                with patch.object(agent_engine, "resolve_fallback_llm_runtime", return_value=None):
                    with patch.object(agent_engine, "stream_llm_turn", side_effect=_fake_stream):
                        gen = agent_engine.run_agent_chat(
                            store=st,
                            session_id=sess["id"],
                            user_message="Run long task",
                            actor="root",
                            is_superadmin=True,
                        )
                        first = await gen.__anext__()
                        while first.get("type") != "text_delta":
                            first = await gen.__anext__()
                        await gen.aclose()

            # aclose triggers GeneratorExit rather than CancelledError; verify explicit cancel via Task
            got_delta = asyncio.Event()

            async def _consume():
                async for _ev in agent_engine.run_agent_chat(
                    store=st,
                    session_id=sess["id"],
                    user_message="Cancel via task",
                    actor="root",
                    is_superadmin=True,
                ):
                    if _ev.get("type") == "text_delta":
                        got_delta.set()

            with patch.object(agent_engine, "resolve_agent_llm_runtime", return_value={"model": "m", "api_format": "openai_chat"}):
                with patch.object(agent_engine, "resolve_fallback_llm_runtime", return_value=None):
                    with patch.object(agent_engine, "stream_llm_turn", side_effect=_fake_stream):
                        task = asyncio.create_task(_consume())
                        await asyncio.wait_for(got_delta.wait(), timeout=5.0)
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task

            msgs = st.list_messages(sess["id"])
            assistant_msgs = [m for m in msgs if m["role"] == "assistant"]
            self.assertTrue(assistant_msgs)
            self.assertIn("Partial answer before stop", assistant_msgs[-1]["content"])
            self.assertTrue(assistant_msgs[-1]["model_meta"].get("stopped"))


class AgentV106RouterApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self._old_store = agent_router._STORE
        agent_router._STORE = agent_store.AgentStore(path=Path(self._tmp.name) / "agent.db")
        self._old_cfg = patch.object(
            agent_config,
            "_config_file",
            return_value=Path(self._tmp.name) / "agent_config.json",
        )
        self._old_cfg.start()
        self.client = TestClient(app)

    def tearDown(self) -> None:
        agent_router._STORE = self._old_store
        self._old_cfg.stop()
        self._tmp.cleanup()

    def test_v106_endpoints_rbac_fork_truncate_export_and_preferences(self) -> None:
        with patch.object(agent_router, "require_admin_header", return_value={"username": "viewer", "role": "admin"}):
            with patch.object(agent_router, "require_superadmin", side_effect=agent_router.HTTPException(status_code=403, detail="forbidden")):
                self.assertEqual(self.client.get("/api/v1/admin/agent/pending-count").status_code, 200)
                self.assertEqual(self.client.get("/api/v1/admin/agent/preferences").status_code, 200)
                self.assertEqual(
                    self.client.post("/api/v1/admin/agent/preferences", json={"content": "no perms", "category": "general"}).status_code,
                    403,
                )

        with patch.object(agent_router, "require_admin_header", return_value={"username": "root", "role": "superadmin"}):
            with patch.object(agent_router, "require_superadmin", return_value={"username": "root", "role": "superadmin"}):
                # Preferences CRUD
                cp = self.client.post("/api/v1/admin/agent/preferences", json={"content": "Prefer concise tables", "category": "style"})
                self.assertEqual(cp.status_code, 200, cp.text)
                pref_id = cp.json()["preference"]["id"]
                up = self.client.patch(f"/api/v1/admin/agent/preferences/{pref_id}", json={"content": "Always show concise tables"})
                self.assertEqual(up.status_code, 200)
                self.assertEqual(self.client.delete(f"/api/v1/admin/agent/preferences/{pref_id}").status_code, 200)

                # Session pin, fork, protected truncate & export
                s = self.client.post("/api/v1/admin/agent/sessions", json={"title": "Ops"}).json()["session"]
                sid = s["id"]
                self.assertTrue(self.client.patch(f"/api/v1/admin/agent/sessions/{sid}", json={"pinned": True}).json()["session"]["pinned"])
                m1 = agent_router._STORE.append_message(sid, "user", "First turn")
                prop = agent_router._STORE.create_proposal(sid, "P1", [{"id": "i1", "domain": "risk", "title": "T"}])
                agent_router._STORE.update_proposal(prop["id"], "applied")
                agent_router._STORE.append_message(sid, "assistant", "Done", proposal_ids=[prop["id"]])

                tr_res = self.client.post(f"/api/v1/admin/agent/sessions/{sid}/messages/{m1['id']}/truncate")
                self.assertEqual(tr_res.status_code, 409)
                self.assertEqual(tr_res.json()["code"], "applied_proposal_protected")

                fork_res = self.client.post(f"/api/v1/admin/agent/sessions/{sid}/fork", json={})
                self.assertEqual(fork_res.status_code, 200)
                exp = self.client.get(f"/api/v1/admin/agent/sessions/{sid}/export")
                self.assertEqual(exp.status_code, 200)
                self.assertIn("First turn", exp.text)

                # Reconnect returns no_active_run cleanly when idle
                reconn = self.client.get(f"/api/v1/admin/agent/sessions/{sid}/run/stream?after=0")
                self.assertEqual(reconn.status_code, 200)
                self.assertIn("no_active_run", reconn.text)

                # Precheck endpoint
                pc = self.client.post(f"/api/v1/admin/agent/proposals/{prop['id']}/precheck", json={"item_overrides": {}})
                self.assertEqual(pc.status_code, 200)
                self.assertTrue(pc.json()["ok"])


if __name__ == "__main__":
    unittest.main()
