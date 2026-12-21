#!/usr/bin/env python3
"""Tests for Codex-style Plan & Goal modes, mixed unified threads, AGY unread checkmarks, and archive UX."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(SF_ROOT / "dashboard"), str(SF_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import server as dash_server  # noqa: E402
from control_plane.goal_chat import (  # noqa: E402
    GOAL_STATUS_ACHIEVED,
    GOAL_STATUS_BLOCKED,
    GOAL_STATUS_CONTINUE,
    build_single_plan_prompt_instruction,
    normalize_goal_config,
    parse_goal_status,
)
from control_plane.runtime import ControlPlaneRuntime  # noqa: E402
from test_control_plane_cp1 import _make_test_guard  # noqa: E402
from test_control_plane_phase4 import _dispatch_handler  # noqa: E402


class TestCodexPlanGoalAndChatUx(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_codex_modes_")
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self.cp = ControlPlaneRuntime(sf_root=SF_ROOT, storage_guard=self.guard, use_sandbox=False)
        self.cp.compiler.status_provider = lambda slug: dash_server.build_live_status_context_markdown(
            cp=self.cp, project_slug=slug
        )
        self.cp.ensure_initialized()
        for aid in ("codex_local", "agy_local"):
            self.cp.db.upsert_adapter_capability(
                aid,
                cli_version="1.0.0",
                binary_path=f"/usr/local/bin/{aid}",
                supports_streaming=True,
                supports_cancellation=True,
                supports_native_resume=True,
                supports_readonly=True,
                supports_structured_out=True,
                supports_usage_metrics=True,
                verification_status="verified",
                production_enabled=True,
            )

    def tearDown(self) -> None:
        self.cp.shutdown()
        self._tmp.cleanup()

    def test_01_goal_config_normalization_and_status_parsing(self) -> None:
        with self.assertRaises(ValueError):
            normalize_goal_config({"permission_mode": "review"})
        cfg_low = normalize_goal_config({"max_iterations": 0, "success_criteria": "  pytest pass  "})
        self.assertEqual(cfg_low["max_iterations"], 1)
        self.assertEqual(cfg_low["permission_mode"], "auto")
        self.assertEqual(cfg_low["success_criteria"], "pytest pass")

        cfg_hi = normalize_goal_config({"max_iterations": 99, "permission_mode": "turbo"})
        self.assertEqual(cfg_hi["max_iterations"], 10)
        self.assertEqual(cfg_hi["permission_mode"], "turbo")

        st, clean, explicit = parse_goal_status("All tests pass (12/12).\n\n[GOAL_STATUS: ACHIEVED]\n")
        self.assertEqual(st, GOAL_STATUS_ACHIEVED)
        self.assertEqual(clean, "All tests pass (12/12).")
        self.assertTrue(explicit)

        st2, clean2, explicit2 = parse_goal_status("Fixed bug A, still need bug B. **[GOAL_STATUS: CONTINUE]**")
        self.assertEqual(st2, GOAL_STATUS_CONTINUE)
        self.assertNotIn("GOAL_STATUS", clean2)
        self.assertTrue(explicit2)

        st3, clean3, explicit3 = parse_goal_status("Need API key from user.\n[GOAL_STATUS: BLOCKED]")
        self.assertEqual(st3, GOAL_STATUS_BLOCKED)
        self.assertEqual(clean3, "Need API key from user.")
        self.assertTrue(explicit3)

        st4, clean4, explicit4 = parse_goal_status("No status tag included here.")
        self.assertEqual(st4, "")
        self.assertEqual(clean4, "No status tag included here.")
        self.assertFalse(explicit4)

    def test_02_goal_loop_iterates_resumes_session_and_achieves(self) -> None:
        conv = self.cp.chat.create_conversation(project_id="proj_factory", title="Unified Goal Thread")
        calls: list[dict] = []
        events: list[dict] = []

        def _responder(ctx: dict) -> dict:
            calls.append({
                "execution_mode": ctx.get("execution_mode"),
                "context_mode": ctx.get("context_mode"),
                "native_session_id": ctx.get("native_session_id"),
                "content": ctx.get("content"),
            })
            if len(calls) == 1:
                return {
                    "reply": "Implemented step 1; 1 unit test still failing.\n[GOAL_STATUS: CONTINUE]",
                    "native_session_id": "cli_goal_sess_42",
                    "model": "gpt-6.3-astra",
                }
            return {
                "reply": "Fixed failing test; all 12/12 tests pass.\n[GOAL_STATUS: ACHIEVED]",
                "native_session_id": "cli_goal_sess_42",
                "model": "gpt-6.3-astra",
            }

        res = self.cp.chat.send_message(
            conversation_id=conv["id"],
            content="Refactor parser and pass all unit tests",
            mode="goal",
            adapter_override="codex_local",
            model="gpt-6.3-astra",
            goal_config={"max_iterations": 4, "success_criteria": "pytest passes 100%", "permission_mode": "turbo"},
            qa_responder=_responder,
            on_goal_event=events.append,
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["achieved"])
        self.assertEqual(res["goal_outcome"], "achieved")
        self.assertEqual(res["iterations_used"], 2)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["execution_mode"], "turbo")
        self.assertEqual(calls[1]["context_mode"], "native_resume")
        self.assertEqual(calls[1]["native_session_id"], "cli_goal_sess_42")

        detail = self.cp.chat.get_conversation_detail(conv["id"])
        self.assertIsNotNone(detail)
        # Thread remains a unified standard conversation (never hijacked!)
        self.assertEqual(detail["conversation"]["session_mode"], "standard")
        agent_msgs = [m for m in detail["messages"] if m["sender"] == "agent"]
        self.assertEqual(len(agent_msgs), 2)
        self.assertEqual(agent_msgs[0]["metadata"]["phase"], "goal_iter")
        self.assertFalse(agent_msgs[0]["metadata"]["is_goal_final"])
        self.assertEqual(agent_msgs[1]["metadata"]["phase"], "goal_final")
        self.assertTrue(agent_msgs[1]["metadata"]["is_goal_final"])
        self.assertTrue(agent_msgs[1]["metadata"]["goal_achieved"])
        self.assertNotIn("GOAL_STATUS", agent_msgs[1]["content"])
        self.assertGreaterEqual(len(events), 4)

    def test_03_goal_loop_untagged_guardrail_and_blocked_stop(self) -> None:
        conv1 = self.cp.chat.create_conversation(project_id="proj_factory", title="Untagged guard")
        n_calls = 0

        def _untagged(_ctx: dict) -> dict:
            nonlocal n_calls
            n_calls += 1
            return {"reply": f"Did work attempt {n_calls} without tag", "native_session_id": "cli_u1", "model": "m1"}

        res1 = self.cp.chat.send_message(
            conversation_id=conv1["id"],
            content="Run verification",
            mode="goal",
            adapter_override="codex_local",
            goal_config={"max_iterations": 6},
            qa_responder=_untagged,
        )
        # Should nudge once, then stop after 2 consecutive untagged replies (never burn all 6!)
        self.assertEqual(n_calls, 2)
        self.assertEqual(res1["goal_outcome"], "max_iterations")
        self.assertFalse(res1["achieved"])
        self.assertEqual(dash_server.completed_turn_stage(res1), "Goal thiếu trạng thái kết thúc")

        conv2 = self.cp.chat.create_conversation(project_id="proj_factory", title="Blocked stop")
        res2 = self.cp.chat.send_message(
            conversation_id=conv2["id"],
            content="Deploy with secret",
            mode="goal",
            adapter_override="codex_local",
            goal_config={"max_iterations": 5},
            qa_responder=lambda _ctx: {"reply": "Need deploy token.\n[GOAL_STATUS: BLOCKED]", "native_session_id": "cli_b1"},
        )
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["iterations_used"], 1)
        self.assertEqual(res2["goal_outcome"], "blocked")
        self.assertEqual(dash_server.completed_turn_stage(res2), "Goal cần xác nhận")

    def test_04_mixed_normal_plan_single_plan_multi_and_goal_in_one_thread(self) -> None:
        conv = self.cp.chat.create_conversation(project_id="proj_factory", title="Mixed Codex Workflow")
        captured_prompts: list[dict] = []

        def _fake_exec(body: dict, **_kw) -> dict:
            captured_prompts.append(dict(body))
            return {"ok": True, "reply": "Structured single-model plan.", "session_id": "cli_mix_1", "model": "gpt-6.3-astra", "usage": {}}

        # 1) Normal chat turn
        r1 = self.cp.chat.send_message(
            conversation_id=conv["id"],
            content="Explain how chat_service works",
            mode="auto",
            adapter_override="codex_local",
            qa_responder=lambda _ctx: {"reply": "It manages persistent chats.", "native_session_id": "cli_mix_1"},
        )
        self.assertTrue(r1["ok"])

        # 2) Single-model Plan turn (read-only Codex /plan)
        responder = dash_server._make_chat_qa_responder(cp=None)
        with mock.patch.object(dash_server.cli_adapters, "execute_prompt", side_effect=_fake_exec):
            r2 = self.cp.chat.send_message(
                conversation_id=conv["id"],
                content="Plan adding Goal mode to chat",
                mode="plan_single",
                adapter_override="codex_local",
                qa_responder=responder,
            )
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["route_mode"], "plan_single")
        self.assertEqual(r2["execution_mode"], "review")
        self.assertTrue(r2["agent_message"]["metadata"]["is_final_plan"])
        self.assertEqual(r2["agent_message"]["metadata"]["plan_engine"], "single")
        self.assertTrue(captured_prompts[-1]["readonly"])
        self.assertIn("PLAN MODE (1 model", captured_prompts[-1]["prompt"])

        # 3) Multi-model Plan turn inside the SAME standard conversation — must NOT flip session_mode!
        r3 = self.cp.chat.send_message(
            conversation_id=conv["id"],
            content="Debate architecture trade-offs",
            mode="planning",
            planning_config={
                "participants": [
                    {"id": "a1", "name": "Architect", "role": "architect", "adapter_id": "codex_local", "is_lead": True},
                    {"id": "a2", "name": "Critic", "role": "critic", "adapter_id": "agy_local", "is_lead": False},
                ],
                "auto_execute": False,
            },
            planning_responder=lambda _ctx: {"ok": True, "reply": "Looks solid.\n[VERDICT: AGREE]", "model": "m"},
        )
        self.assertTrue(r3["ok"])
        det_after_plan = self.cp.chat.get_conversation_detail(conv["id"])
        self.assertEqual(det_after_plan["conversation"]["session_mode"], "standard")

        # 4) Goal turn inside the SAME thread
        r4 = self.cp.chat.send_message(
            conversation_id=conv["id"],
            content="Implement the approved plan",
            mode="goal",
            adapter_override="codex_local",
            qa_responder=lambda _ctx: {"reply": "Implemented & verified.\n[GOAL_STATUS: ACHIEVED]", "native_session_id": "cli_mix_2"},
        )
        self.assertTrue(r4["ok"])
        self.assertTrue(r4["achieved"])

        # 5) Back to normal chat turn in the SAME thread
        r5 = self.cp.chat.send_message(
            conversation_id=conv["id"],
            content="Summarize what we changed",
            mode="auto",
            adapter_override="codex_local",
            qa_responder=lambda _ctx: {"reply": "Summary done.", "native_session_id": "cli_mix_2"},
        )
        self.assertTrue(r5["ok"])
        det_final = self.cp.chat.get_conversation_detail(conv["id"])
        self.assertEqual(det_final["conversation"]["session_mode"], "standard")

    def test_05_last_completed_at_for_agy_unread_checkmark_and_async_goal_job(self) -> None:
        conv = self.cp.chat.create_conversation(project_id="proj_factory", title="Background Goal Check")

        # Before any completed job, last_completed_at is None
        convs_before = self.cp.chat.list_all_conversations(limit=50)
        row_before = next(c for c in convs_before if c["id"] == conv["id"])
        self.assertIsNone(row_before["last_completed_at"])

        # A cancelled/failed job must NOT populate last_completed_at
        self.cp.db.create_chat_job(
            job_id="chatjob-fail01",
            conversation_id=conv["id"],
            mode="standard",
            started_at="2026-12-18T10:00:00.000000Z",
        )
        self.cp.db.update_chat_job(
            "chatjob-fail01",
            status="failed",
            mode="standard",
            finished_at="2026-12-18T10:00:05.000000Z",
            state_rev=1,
            only_if_active=False,
            full_snapshot=True,
        )
        row_after_fail = next(c for c in self.cp.chat.list_all_conversations(limit=50) if c["id"] == conv["id"])
        self.assertIsNone(row_after_fail["last_completed_at"])

        # Run a real async Goal job in-process (use_real_cli=False uses dry-run Goal loop) and verify completion timestamp
        job = dash_server._start_async_chat_job(
            self.cp,
            conversation_id=conv["id"],
            content="Finish objective cleanly",
            mode="goal",
            adapter_override="codex_local",
            model="",
            execution_profile=None,
            feature_id=None,
            use_real_cli=False,
            goal_config={"max_iterations": 3, "permission_mode": "auto"},
            force_detached=False,
        )
        self.assertEqual(job["mode"], "goal")
        self.assertEqual(job["goal_max_iterations"], 3)

        deadline = time.monotonic() + 5.0
        final_job = None
        while time.monotonic() < deadline:
            cur = dash_server._get_chat_job(conv["id"], job["job_id"], cp=self.cp)
            if cur and cur["status"] in ("completed", "failed", "cancelled"):
                final_job = cur
                break
            time.sleep(0.05)
        self.assertIsNotNone(final_job)
        self.assertEqual(final_job["status"], "completed")
        self.assertEqual(final_job["stage"], "Mô phỏng · Chưa thực thi")

        convs_after = self.cp.chat.list_all_conversations(limit=50)
        row_after = next(c for c in convs_after if c["id"] == conv["id"])
        self.assertTrue(bool(row_after["last_completed_at"]))

        # Also verify GET /api/conversations HTTP response includes last_completed_at
        prev_override = dash_server.DashboardHandler._control_plane_override
        dash_server.DashboardHandler._control_plane_override = self.cp
        try:
            with mock.patch.object(dash_server, "_load_auth_config", return_value=("", "")):
                st, _, raw = _dispatch_handler(dash_server.DashboardHandler, "GET", "/api/conversations")
                self.assertEqual(st, 200)
                payload = json.loads(raw.decode("utf-8"))
                http_row = next(c for c in payload["conversations"] if c["id"] == conv["id"])
                self.assertEqual(http_row["last_completed_at"], row_after["last_completed_at"])
        finally:
            dash_server.DashboardHandler._control_plane_override = prev_override

    def _post(self, path, payload):
        with (
            mock.patch.object(dash_server.DashboardHandler, "_control_plane_override", self.cp),
            mock.patch.object(dash_server, "_load_auth_config", return_value=("", "")),
        ):
            status, _, raw = _dispatch_handler(
                dash_server.DashboardHandler, "POST", path,
                headers={"X-SF-Requested-With": "SoftwareFactory", "Content-Type": "application/json"},
                body=json.dumps(payload).encode(),
            )
        return status, json.loads(raw)

    def test_http_rejects_invalid_permissions_before_queue_or_dispatch(self):
        cid = self.cp.chat.create_conversation(project_id="proj_factory")["id"]
        url = f"/api/conversations/{cid}/messages"
        with (
            mock.patch.object(dash_server, "_queue_followup_on_active_job") as queue,
            mock.patch.object(dash_server, "_start_async_chat_job") as start,
            mock.patch.object(dash_server, "_execute_tracked_cli_prompt") as run,
        ):
            for options in (
                {"mode": "revieew"}, {"mode": ""}, {"live_cli": "false"}, {"content": " "},
                {"mode": "goal", "goal_config": {"permission_mode": "review"}},
                {"mode": "planning", "planning_config": {"auto_execute": "false"}},
                {"mode": "planning", "planning_config": {"executor_permission_mode": "mistyped"}},
                {"mode": "planning", "planning_config": {"execute_plan_message_id": "1"}},
            ):
                with self.subTest(options=options):
                    payload = {"content": "Audit", "async": True, "queue_if_busy": True, **options}
                    self.assertEqual(self._post(url, payload)[0], 400)
            self.assertEqual(self._post("/api/ai-cli/run", {"_probe_mode": True})[0], 400)
            queue.assert_not_called()
            start.assert_not_called()
            run.assert_not_called()

    def test_saved_planning_permissions_are_not_reused_and_manual_run_defaults_auto(self):
        saved = {
            "participants": [{"adapter_id": aid} for aid in ("codex_local", "agy_local")],
            "auto_execute": True, "executor_permission_mode": "turbo", "execute_plan_message_id": "old",
        }
        cid = self.cp.chat.create_conversation(project_id="proj_factory", planning_config=saved)["id"]
        for request in (None, {}, {"team_mode": "auto"}):
            cfg = dash_server._resolve_planning_config_for_request(self.cp, request, conv_plan_cfg=saved)
            self.assertFalse(cfg["auto_execute"])
            self.assertEqual(cfg["executor_permission_mode"], "auto")
            self.assertNotIn("execute_plan_message_id", cfg)
            self.assertEqual(len(cfg["participants"]), 2)
        def respond(ctx):
            self.assertTrue(ctx["readonly"])
            return {"reply": "Plan" if ctx["phase"] == "synthesis" else "OK\n[VERDICT: AGREE]"}
        result = self.cp.chat.send_message(conversation_id=cid, mode="planning", content="Plan", planning_responder=respond)
        self.assertNotIn("execution_cycles", result)
        mid = result["final_plan_message"]["id"]
        url = f"/api/conversations/{cid}/execute-plan"
        with mock.patch.object(dash_server, "_start_async_chat_job", return_value={}) as start:
            self.assertEqual(self._post(url, {"plan_message_id": mid, "permission_mode": "review"})[0], 400)
            start.assert_not_called()
            self.assertEqual(self._post(url, {"plan_message_id": mid})[0], 202)
            self.assertEqual(start.call_args.kwargs["planning_config"]["executor_permission_mode"], "auto")

    def test_plan_errors_and_questions_cannot_be_executed(self):
        cid = self.cp.chat.create_conversation(project_id="proj_factory")["id"]
        for response in (
            {"reply": "Failed", "metadata": {"status": "error"}},
            {"reply": "Which platform?\n[PLAN_STATUS: NEED_USER_INPUT]"},
            {"reply": "Stopped", "cancelled": True},
            {"reply": "Interrupted", "interrupted": True},
            {"reply": "", "ok": True},
        ):
            plan = self.cp.chat.send_message(conversation_id=cid, mode="plan_single", content="Plan",
                                             qa_responder=lambda _: response)["agent_message"]
            self.assertFalse(plan["metadata"]["is_final_plan"])
            self.assertEqual(self._post(f"/api/conversations/{cid}/execute-plan", {"plan_message_id": plan["id"]})[0], 404)
        bad = self.cp.chat.append_message(conversation_id=cid, sender="agent", content="Error",
                                          metadata={"phase": "synthesis", "is_final_plan": False})
        with self.assertRaises(ValueError):
            self.cp.chat.send_message(conversation_id=cid, mode="goal", content="Run",
                                      goal_config={"from_plan_id": bad["id"]})

    def test_goal_uses_stored_plan_and_never_reuses_elevated_session(self):
        cid = self.cp.chat.create_conversation(project_id="proj_factory")["id"]
        calls = []
        def respond(ctx):
            calls.append(ctx)
            return {"reply": "Stored proposal" if ctx.get("plan_mode") else "Tests passed\n[GOAL_STATUS: ACHIEVED]",
                    "native_session_id": "native-test-session"}
        def turn(mode, **extra):
            return self.cp.chat.send_message(conversation_id=cid, content="Go", mode=mode,
                                             adapter_override="codex_local", qa_responder=respond, **extra)
        turn("turbo")
        turn("turbo")
        plan = turn("plan_single")["agent_message"]
        res = turn("goal", goal_config={"from_plan_id": plan["id"], "plan_context": "Changed on client"})
        self.assertEqual(res["goal_assessment"], "model_reported")
        self.assertEqual(dash_server.completed_turn_stage(res), "Mô hình báo đã đạt Goal")
        self.assertIn("Stored proposal", calls[-1]["content"])
        self.assertNotIn("Changed on client", calls[-1]["content"])
        self.assertEqual([c["native_session_id"] for c in calls], ["", "native-test-session", "", ""])
        self.assertEqual(res["human_message"]["metadata"]["from_plan_id"], str(plan["id"]))
        turn("review")
        self.assertEqual(calls[-1]["native_session_id"], "")

    def test_markers_in_examples_do_not_confirm_execution(self):
        from control_plane.planning_chat import parse_agent_verdict, parse_review_verdict
        for template in ("Example\n~~~\n{}\n~~~", "Example\n~~~\n{}", "Example\n> {}", "{}\nTests failed.", "Example {}"):
            self.assertFalse(parse_goal_status(template.format("[GOAL_STATUS: ACHIEVED]"))[2])
            self.assertNotEqual(parse_agent_verdict(template.format("[VERDICT: AGREE]"))[0], "AGREE")
            self.assertEqual(parse_review_verdict(template.format("[REVIEW_VERDICT: PASS]"))[0], "NEEDS_FIX")
        self.assertFalse(parse_goal_status("[GOAL_STATUS: ACHIEVED]")[2])

    def test_goal_simulation_never_claims_success_and_deadline_blocks_calls(self):
        cid = self.cp.chat.create_conversation(project_id="proj_factory")["id"]
        args = dict(conversation_id=cid, mode="goal", content="Check")
        dry = self.cp.chat.send_message(**args)
        self.assertEqual(dry["goal_outcome"], "dry_run")
        self.assertFalse(dry["achieved"])
        self.assertEqual(dry["iterations_used"], 1)
        run = mock.Mock()
        late = self.cp.chat.send_message(**args, qa_responder=run, deadline_mono=time.monotonic() - 1)
        self.assertFalse(late["ok"])
        self.assertEqual(late["error"], "timeout")
        run.assert_not_called()

    def test_project_fallback_allowlist_and_metadata_redaction(self):
        self.cp.gov.update_project_policy("proj_factory", {"allowed_adapters": ["codex_local"]})
        self.assertEqual(dash_server._cp_verified_adapter_ids(self.cp, "proj_factory"), ["codex_local"])
        with mock.patch.object(self.cp.gov, "get_or_create_project_policy", side_effect=RuntimeError):
            self.assertEqual(dash_server._cp_verified_adapter_ids(self.cp, "proj_factory"), [])
        cid = self.cp.chat.create_conversation(project_id="proj_factory")["id"]
        msg = self.cp.chat.append_message(conversation_id=cid, sender="agent", content="OK",
                                          metadata={"tool_steps": [{"detail": "TOKEN=fake123456"}]})
        self.assertNotIn("fake123456", msg["metadata_json"])
        preview = dash_server.dropped_message_previews([{"content": "TOKEN=fake123456\nother line"}])
        self.assertEqual(preview, ["TOKEN=[REDACTED]"])
        created = self.cp.chat.create_conversation(project_id="proj_factory", title="TOKEN=fake123456")
        self.assertEqual(created["title"], "TOKEN=[REDACTED]")
        renamed = self.cp.chat.rename_conversation(created["id"], "Example SECRET=fake123456")
        self.assertEqual(renamed["title"], "Example SECRET=[REDACTED]")

    def test_sync_reservation_blocks_concurrent_async_and_is_released(self):
        cid = self.cp.chat.create_conversation(project_id="proj_factory")["id"]
        url = f"/api/conversations/{cid}/messages"
        with dash_server._sync_chat_turn(cid):
            for async_mode in (True, False):
                code, _ = self._post(url, {"content": "Same thread", "live_cli": False, "async": async_mode})
                self.assertEqual(code, 409)
        self.assertEqual(self._post(url, {"content": "Next", "live_cli": False})[0], 200)

    def test_detached_ack_does_not_replay_accepted_turn_or_restore_stale_queue(self):
        job = {"job_id": "test", "conversation_id": "conv", "status": "running", "detached": True,
               "work_dir": str(self.vol), "state_rev": 0, "_use_real_cli": True}
        def complete(*args, **kwargs):
            job.update(status="completed", state_rev=2, queued_followups=[])
            return {"queued": [{}], "state_rev": 1, "queued_count": 1}
        with mock.patch.dict(dash_server._CHAT_JOBS, {"test": job}, clear=True), \
             mock.patch.object(dash_server, "_chat_enqueue_followup_locked", side_effect=complete) as enqueue:
            with self.assertRaises(RuntimeError):
                dash_server._queue_followup_on_active_job("conv", {"content": "Preview", "live_cli": False})
            enqueue.assert_not_called()
            ack = dash_server._queue_followup_on_active_job("conv", {"content": "Run", "live_cli": True})
            self.assertEqual(ack["status"], "completed")
            self.assertEqual(ack["queued_count"], 0)

    def test_06_frontend_ui_contracts_archive_icon_agy_check_and_codex_modes(self) -> None:
        js = (SF_ROOT / "dashboard" / "static" / "agent-chat.js").read_text(encoding="utf-8")
        css = (SF_ROOT / "dashboard" / "static" / "agent-chat.css").read_text(encoding="utf-8")
        html = (SF_ROOT / "dashboard" / "index.html").read_text(encoding="utf-8")

        # 1) Archive icon is an Archive Box (not trash bin `M3 6h18` + `M8 6V4h8v2`) and no `.danger` class on archive buttons
        self.assertNotIn('M3 6h18"/><path d="M8 6V4h8v2"', js)
        self.assertIn('rect x="2" y="4" width="20" height="5"', js)
        self.assertNotIn('class="ag-mini-act danger" data-archive-conv', js)

        # 2) AGY-style green checkmark on right for unread completed conversations
        self.assertIn("ag-thread-unread-check", js)
        self.assertIn("isConvUnreadCompleted", js)
        self.assertIn("markConvSeen", js)
        self.assertIn("last_completed_at", js)
        self.assertIn(".ag-thread-unread-check", css)

        # 3) No PLAN badge at start of chat (sidebar, topbar, empty hero)
        self.assertNotIn("ag-thread-mode-tag", js)
        self.assertNotIn("ag-meta-pill plan", js)
        self.assertNotIn("isPlanning ? 'Plan'", js)

        # 4) Codex-style unified Plan & Goal mode pills, engine switcher, Goal bar, slash commands, Shift+Tab
        for tok in (
            "ag-toggle-plan-mode",
            "ag-toggle-goal-mode",
            "data-plan-engine",
            "ag-goal-criteria",
            "ag-goal-max-iters",
            "data-plan-run-goal",
            "data-goal-continue",
            "cmd: '/goal'",
            "e.key === 'Tab' && e.shiftKey",
            "session_mode: 'standard'",
        ):
            self.assertIn(tok, js, f"Missing expected Codex mode token: {tok}")

        self.assertIn("agent-chat.css?v=31", html)
        self.assertIn("control-plane-pages.js?v=79", html)
        self.assertIn("vscode-workspace.js?v=38", html)
        self.assertIn("build_single_plan_prompt_instruction", build_single_plan_prompt_instruction.__name__)

        node = shutil.which("node")
        if node:
            chk = subprocess.run([node, "--check", str(SF_ROOT / "dashboard" / "static" / "agent-chat.js")], capture_output=True, text=True, timeout=15)
            self.assertEqual(chk.returncode, 0, chk.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
