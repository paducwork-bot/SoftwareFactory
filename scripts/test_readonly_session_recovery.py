#!/usr/bin/env python3
"""Standalone regression tests for single-shot read-only session_resume_not_found recovery
in planning_chat.py and chat_service.py (Slice B).
"""

from __future__ import annotations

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
from control_plane.planning_chat import is_session_resume_not_found_failure  # noqa: E402
from control_plane.runtime import ControlPlaneRuntime  # noqa: E402
from control_plane.storage_guard import wd_temp_root  # noqa: E402
from test_control_plane_cp1 import _make_test_guard  # noqa: E402
from test_control_plane_phase2 import _init_sample_git_project  # noqa: E402


class TestReadOnlySessionRecovery(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_ro_sess_rec_", dir=wd_temp_root())
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self.cp = ControlPlaneRuntime(sf_root=SF_ROOT, storage_guard=self.guard, use_sandbox=False)
        self.cp.ensure_initialized()

        for aid, binary in (
            ("agy_local", "/usr/local/bin/agy"),
            ("codex_local", "/usr/local/bin/codex"),
        ):
            self.cp.db.upsert_adapter_capability(
                aid,
                cli_version="1.0.0",
                binary_path=binary,
                supports_streaming=True,
                supports_cancellation=True,
                supports_native_resume=True,
                supports_readonly=True,
                supports_structured_out=True,
                supports_usage_metrics=True,
                verification_status="verified",
                production_enabled=True,
            )

        self.proj_dir = self.vol / "projects" / "products" / "gamma"
        _init_sample_git_project(self.proj_dir)
        with self.cp.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO projects_ref(project_id, slug, display_name, canonical_path, status, updated_at)
                VALUES ('proj_gamma', 'gamma', 'gamma', ?, 'active', '2026-12-01T00:00:00Z')
                """,
                (str(self.proj_dir),),
            )

    def tearDown(self) -> None:
        self.cp.shutdown()
        self._tmp.cleanup()

    def _two_agent_cfg(self, *, auto_execute: bool = False) -> dict:
        return {
            "participants": [
                {
                    "id": "a1",
                    "name": "Architect",
                    "role": "architect",
                    "adapter_id": "agy_local",
                    "model": "gemini-4-neon-high",
                    "is_lead": True,
                },
                {
                    "id": "a2",
                    "name": "Critic",
                    "role": "critic",
                    "adapter_id": "codex_local",
                    "model": "gpt-6.3-astra",
                    "is_lead": False,
                },
            ],
            "max_rounds": 3,
            "auto_execute": auto_execute,
            "max_review_cycles": 2,
        }

    def test_01_planning_readonly_resume_recovers_once_with_fresh_prompt_and_participant_isolation(self) -> None:
        """Stale participant session in Round 2 recovers once with full prompt; peer session stays intact."""
        conv = self.cp.chat.create_conversation(project_id="proj_gamma", title="Plan recover", session_mode="planning")
        calls: list[dict] = []
        a1_r2_attempts = 0

        def _responder(ctx: dict) -> dict:
            nonlocal a1_r2_attempts
            calls.append({
                "pid": ctx["participant"]["id"],
                "phase": ctx["phase"],
                "round": ctx["round"],
                "session_id": ctx["session_id"],
                "prompt": ctx["prompt"],
                "recovery": ctx.get("session_recovery_attempt", 0),
            })
            pid = ctx["participant"]["id"]
            phase = ctx["phase"]
            rnd = ctx["round"]
            if phase == "synthesis":
                return {"ok": True, "reply": "# Final Plan\nAll agreed.", "model": ctx["model"], "session_id": ctx["session_id"] or "sid-a1-fresh"}
            if rnd == 1 and pid == "a1":
                return {"ok": True, "reply": "ARCH_PROPOSAL_MARKER_1\n[VERDICT: REVISE]", "model": ctx["model"], "session_id": "sid-a1-dead"}
            if rnd == 1 and pid == "a2":
                return {"ok": True, "reply": "CRITIC_NOTE_MARKER_2\n[VERDICT: REVISE]", "model": ctx["model"], "session_id": "sid-a2-healthy"}
            if rnd == 2 and pid == "a1":
                a1_r2_attempts += 1
                if a1_r2_attempts == 1:
                    return {
                        "ok": False,
                        "error": 'conversation "sid-a1-dead" not found',
                        "raw_stderr": 'error: conversation "sid-a1-dead" not found\n',
                        "reply": "",
                        "model": ctx["model"],
                        "session_id": "sid-a1-dead",
                    }
                return {"ok": True, "reply": "Architect recovered and agrees.\n[VERDICT: AGREE]", "model": ctx["model"], "session_id": "sid-a1-fresh"}
            return {"ok": True, "reply": "Critic agrees.\n[VERDICT: AGREE]", "model": ctx["model"], "session_id": "sid-a2-healthy"}

        res = self.cp.chat.send_planning_message(
            conversation_id=conv["id"],
            content="UNIQUE_GOAL_TOKEN_42",
            planning_config=self._two_agent_cfg(),
            agent_responder=_responder,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["outcome"], "consensus")

        # a1 Round 2 ran exactly twice: first with stale sid, second with empty sid + full reconstructed prompt
        a1_r2_calls = [c for c in calls if c["pid"] == "a1" and c["round"] == 2 and c["phase"] == "debate"]
        self.assertEqual(len(a1_r2_calls), 2)
        self.assertEqual(a1_r2_calls[0]["session_id"], "sid-a1-dead")
        self.assertEqual(a1_r2_calls[1]["session_id"], "")
        self.assertEqual(a1_r2_calls[1]["recovery"], 1)
        self.assertIn("UNIQUE_GOAL_TOKEN_42", a1_r2_calls[1]["prompt"])
        self.assertIn("ARCH_PROPOSAL_MARKER_1", a1_r2_calls[1]["prompt"])
        self.assertIn("CRITIC_NOTE_MARKER_2", a1_r2_calls[1]["prompt"])

        # Synthesis reused a1's freshly recovered session, NOT the dead one
        synth_calls = [c for c in calls if c["phase"] == "synthesis"]
        self.assertEqual(len(synth_calls), 1)
        self.assertEqual(synth_calls[0]["session_id"], "sid-a1-fresh")

        # Peer a2's session was completely unaffected
        a2_r2_calls = [c for c in calls if c["pid"] == "a2" and c["round"] == 2]
        if a2_r2_calls:
            self.assertEqual(a2_r2_calls[0]["session_id"], "sid-a2-healthy")

        # Only ONE logical message persisted for a1 Round 2 (zero duplicate error messages)
        det = self.cp.chat.get_conversation_detail(conv["id"])
        assert det is not None
        a1_r2_msgs = [
            m for m in det["messages"]
            if m["sender"] == "agent"
            and (m.get("metadata") or {}).get("participant_id") == "a1"
            and (m.get("metadata") or {}).get("round") == 2
            and (m.get("metadata") or {}).get("phase") == "debate"
        ]
        self.assertEqual(len(a1_r2_msgs), 1)
        self.assertEqual((a1_r2_msgs[0].get("metadata") or {}).get("status"), "ok")

    def test_02_planning_double_failure_caps_at_two_calls_no_loop(self) -> None:
        conv = self.cp.chat.create_conversation(project_id="proj_gamma", title="Double fail", session_mode="planning")
        a1_r2_count = 0

        def _responder(ctx: dict) -> dict:
            nonlocal a1_r2_count
            pid, rnd, phase = ctx["participant"]["id"], ctx["round"], ctx["phase"]
            if phase == "synthesis":
                return {"ok": True, "reply": "# Fallback plan", "model": ctx["model"]}
            if rnd == 1 and pid == "a1":
                return {"ok": True, "reply": "Init A1\n[VERDICT: REVISE]", "model": ctx["model"], "session_id": "sid-a1-dead"}
            if rnd == 1 and pid == "a2":
                return {"ok": True, "reply": "Init A2\n[VERDICT: REVISE]", "model": ctx["model"], "session_id": "sid-a2-ok"}
            if rnd == 2 and pid == "a1":
                a1_r2_count += 1
                return {"ok": False, "error": 'session "sid-a1-dead" not found', "reply": "", "model": ctx["model"]}
            return {"ok": True, "reply": "A2 done\n[VERDICT: AGREE]", "model": ctx["model"], "session_id": "sid-a2-ok"}

        self.cp.chat.send_planning_message(
            conversation_id=conv["id"],
            content="Test double failure",
            planning_config=self._two_agent_cfg(),
            agent_responder=_responder,
        )
        self.assertEqual(a1_r2_count, 2)

    def test_03_planning_cancellation_and_expired_deadline_block_retry(self) -> None:
        # 3a) Cancellation between attempt 1 and attempt 2
        conv = self.cp.chat.create_conversation(project_id="proj_gamma", title="Cancel mid-retry", session_mode="planning")
        cancel_ev = threading.Event()
        a1_r2_count = 0

        def _cancel_responder(ctx: dict) -> dict:
            nonlocal a1_r2_count
            pid, rnd = ctx["participant"]["id"], ctx["round"]
            if rnd == 1 and pid == "a1":
                return {"ok": True, "reply": "A1\n[VERDICT: REVISE]", "model": ctx["model"], "session_id": "sid-a1-1"}
            if rnd == 1 and pid == "a2":
                return {"ok": True, "reply": "A2\n[VERDICT: REVISE]", "model": ctx["model"], "session_id": "sid-a2-1"}
            if rnd == 2 and pid == "a1":
                a1_r2_count += 1
                cancel_ev.set()
                return {"ok": False, "error": 'conversation "sid-a1-1" not found', "reply": "", "model": ctx["model"]}
            return {"ok": True, "reply": "OK\n[VERDICT: AGREE]", "model": ctx["model"]}

        res = self.cp.chat.send_planning_message(
            conversation_id=conv["id"],
            content="Cancel test",
            planning_config=self._two_agent_cfg(),
            agent_responder=_cancel_responder,
            cancel_event=cancel_ev,
        )
        self.assertEqual(res["outcome"], "cancelled")
        self.assertEqual(a1_r2_count, 1)

        # 3b) Expired time budget blocks retry without resetting deadline
        conv2 = self.cp.chat.create_conversation(project_id="proj_gamma", title="Expired budget", session_mode="planning")
        a1_r2_budget_calls = 0

        def _budget_responder(ctx: dict) -> dict:
            nonlocal a1_r2_budget_calls
            pid, rnd, phase = ctx["participant"]["id"], ctx["round"], ctx["phase"]
            if phase == "synthesis":
                return {"ok": True, "reply": "# Plan", "model": ctx["model"]}
            if rnd == 1 and pid == "a1":
                return {"ok": True, "reply": "A1\n[VERDICT: REVISE]", "model": ctx["model"], "session_id": "sid-a1-b"}
            if rnd == 1 and pid == "a2":
                return {"ok": True, "reply": "A2\n[VERDICT: REVISE]", "model": ctx["model"], "session_id": "sid-a2-b"}
            if rnd == 2 and pid == "a1":
                a1_r2_budget_calls += 1
                return {"ok": False, "error": 'conversation "sid-a1-b" not found', "reply": "", "model": ctx["model"]}
            return {"ok": True, "reply": "OK\n[VERDICT: AGREE]", "model": ctx["model"]}

        self.cp.chat.send_planning_message(
            conversation_id=conv2["id"],
            content="Budget test",
            planning_config=self._two_agent_cfg(),
            agent_responder=_budget_responder,
            deadline_mono=time.monotonic() - 1.0,
        )
        self.assertEqual(a1_r2_budget_calls, 1)

    def test_04_planning_never_retries_executor_partial_output_or_non_recoverable_errors(self) -> None:
        # 4a) Executor cycle 2 stale session MUST NOT retry
        conv_exec = self.cp.chat.create_conversation(project_id="proj_gamma", title="Exec no retry", session_mode="planning")
        exec_cycle2_calls = 0

        def _plan_ok(ctx: dict) -> dict:
            if ctx["phase"] == "synthesis":
                return {"ok": True, "reply": "# Final Plan\nBuild X", "model": ctx["model"]}
            if ctx["phase"] == "exec_review":
                return {"ok": True, "reply": "Need fix.\n[REVIEW_VERDICT: NEEDS_FIX]", "model": ctx["model"]}
            if ctx["round"] == 1 and ctx["participant"]["id"] == "a1":
                return {"ok": True, "reply": "Proposal\n[VERDICT: REVISE]", "model": ctx["model"]}
            return {"ok": True, "reply": "Agree\n[VERDICT: AGREE]", "model": ctx["model"]}

        def _exec_resp(ctx: dict) -> dict:
            nonlocal exec_cycle2_calls
            if ctx["round"] == 1:
                return {"ok": True, "reply": "Done cycle 1", "model": ctx["model"], "session_id": "exec-real-sid-1"}
            exec_cycle2_calls += 1
            return {
                "ok": False,
                "error": 'conversation "exec-real-sid-1" not found',
                "reply": "",
                "model": ctx["model"],
                "session_id": "exec-real-sid-1",
            }

        res_exec = self.cp.chat.send_planning_message(
            conversation_id=conv_exec["id"],
            content="Auto execute plan",
            planning_config=self._two_agent_cfg(auto_execute=True),
            agent_responder=_plan_ok,
            execution_responder=_exec_resp,
        )
        self.assertEqual(res_exec["outcome"], "execution_failed")
        self.assertEqual(exec_cycle2_calls, 1)

        # 4b) Partial output, streamed delta, timeout, rate limit, auth, unrelated, and prior recovery MUST NOT retry
        blocked_cases = [
            ("partial_reply_field", {"ok": False, "error": 'conversation "sid" not found', "partial_reply": "Half answer"}, False),
            ("substantive_reply_text", {"ok": False, "error": 'conversation "sid" not found', "reply": "Step 1 of my analysis..."}, False),
            ("streamed_progress_delta", {"ok": False, "error": 'conversation "sid" not found', "reply": ""}, True),
            ("timeout_flag", {"ok": False, "timed_out": True, "error": 'conversation "sid" not found', "reply": ""}, False),
            ("rate_limit", {"ok": False, "error": "429 rate limit exceeded (session not found)", "reply": ""}, False),
            ("auth_error", {"ok": False, "error": "401 unauthorized: session not found", "reply": ""}, False),
            ("unrelated_error", {"ok": False, "error": "file config.yaml not found", "reply": ""}, False),
            ("already_reset_session", {"ok": False, "reset_session": True, "error": 'conversation "sid" not found', "reply": ""}, False),
            ("already_two_attempts", {"ok": False, "attempts": 2, "error": 'conversation "sid" not found', "reply": ""}, False),
            ("failover_already_ran", {"ok": False, "failover_from": "codex_local", "error": 'conversation "sid" not found', "reply": ""}, False),
        ]
        for label, bad_resp, emit_stream_delta in blocked_cases:
            with self.subTest(case=label):
                c = self.cp.chat.create_conversation(project_id="proj_gamma", title=label, session_mode="planning")
                r2_calls = 0

                def _case_resp(ctx: dict) -> dict:
                    nonlocal r2_calls
                    pid, rnd, phase = ctx["participant"]["id"], ctx["round"], ctx["phase"]
                    if phase == "synthesis":
                        return {"ok": True, "reply": "# Plan", "model": ctx["model"]}
                    if rnd == 1 and pid == "a1":
                        return {"ok": True, "reply": "A1\n[VERDICT: REVISE]", "model": ctx["model"], "session_id": "sid-a1-x"}
                    if rnd == 1 and pid == "a2":
                        return {"ok": True, "reply": "A2\n[VERDICT: REVISE]", "model": ctx["model"], "session_id": "sid-a2-x"}
                    if rnd == 2 and pid == "a1":
                        r2_calls += 1
                        if emit_stream_delta and callable(ctx.get("on_progress")):
                            ctx["on_progress"]({"delta": "partial streamed token"})
                        return dict(bad_resp)
                    return {"ok": True, "reply": "Agree\n[VERDICT: AGREE]", "model": ctx["model"]}

                self.cp.chat.send_planning_message(
                    conversation_id=c["id"],
                    content=f"Check {label}",
                    planning_config=self._two_agent_cfg(),
                    agent_responder=_case_resp,
                )
                self.assertEqual(r2_calls, 1, f"{label} must never retry")

    def test_05_chat_service_readonly_recovery_and_strict_write_mode_guards(self) -> None:
        """chat_service recovers ONCE on strictly read-only turns with recompiled context, never on write modes."""
        conv = self.cp.chat.create_conversation(project_id="proj_gamma", title="RO chat recovery")
        # Turn 1 creates a real session + historical marker
        t1 = self.cp.chat.send_message(
            conversation_id=conv["id"],
            content="Remember marker GAMMA_HISTORY_88",
            mode="review",
            adapter_override="agy_local",
            qa_responder=lambda _ctx: {"ok": True, "reply": "Noted GAMMA_HISTORY_88", "native_session_id": "real-agy-stale-1"},
        )
        self.assertEqual(t1["adapter_session"]["native_session_id"], "real-agy-stale-1")

        # Turn 2: strictly read-only (mode='review') -> stale session fails once -> recompiles context & succeeds
        seen_t2: list[dict] = []

        def _ro_recover(ctx: dict) -> dict:
            seen_t2.append({
                "sid": ctx["native_session_id"],
                "context_mode": ctx["context_mode"],
                "prompt_ctx": ctx["compiled_context"]["prompt_context"],
                "deadline_mono": ctx.get("deadline_mono"),
                "remaining_budget_seconds": ctx.get("remaining_budget_seconds"),
            })
            if ctx["native_session_id"] == "real-agy-stale-1":
                return {
                    "ok": False,
                    "error": 'conversation "real-agy-stale-1" not found',
                    "reply": "",
                    "native_session_id": "real-agy-stale-1",
                }
            return {
                "ok": True,
                "reply": "Recovered read-only answer!",
                "native_session_id": "real-agy-fresh-2",
                "model": "gemini-4-neon-high",
            }

        fixed_deadline = time.monotonic() + 60.0
        t2 = self.cp.chat.send_message(
            conversation_id=conv["id"],
            content="Explain GAMMA_HISTORY_88",
            mode="review",
            adapter_override="agy_local",
            qa_responder=_ro_recover,
            deadline_mono=fixed_deadline,
        )
        self.assertEqual(len(seen_t2), 2)
        self.assertEqual(seen_t2[0]["sid"], "real-agy-stale-1")
        self.assertEqual(seen_t2[0]["context_mode"], "native_resume")
        self.assertEqual(seen_t2[1]["sid"], "")
        self.assertEqual(seen_t2[1]["context_mode"], "context_compiler_reconstructed")
        self.assertIn("GAMMA_HISTORY_88", seen_t2[1]["prompt_ctx"])
        self.assertEqual(seen_t2[1]["deadline_mono"], fixed_deadline)
        self.assertGreater(seen_t2[1]["remaining_budget_seconds"], 0.0)
        self.assertEqual(t2["agent_message"]["content"], "Recovered read-only answer!")
        self.assertEqual(t2["adapter_session"]["native_session_id"], "real-agy-fresh-2")

        # Exactly 4 messages total (T1 human/agent + T2 human/agent — no duplicate error turn)
        det = self.cp.chat.get_conversation_detail(conv["id"])
        assert det is not None
        self.assertEqual(len(det["messages"]), 4)

        with self.assertRaises(ValueError):
            self.cp.chat.send_message(conversation_id=conv["id"], content="Do something", mode="unknown_mode_xyz")
        # Write modes & mismatched profiles MUST NEVER retry
        for mode, prof in (
            ("auto", None),
            ("auto", "investigate"),
            ("turbo", None),
            ("review", "build"),
            ("review", "fix"),
        ):
            with self.subTest(mode=mode, execution_profile=prof):
                c = self.cp.chat.create_conversation(project_id="proj_gamma", title=f"No retry {mode}/{prof}")
                self.cp.chat.send_message(
                    conversation_id=c["id"],
                    content="Seed session",
                    mode="review",
                    adapter_override="agy_local",
                    qa_responder=lambda _ctx: {"ok": True, "reply": "Seeded", "native_session_id": "real-seed-sid"},
                )
                calls_n = 0

                def _fail_stale(_ctx: dict) -> dict:
                    nonlocal calls_n
                    calls_n += 1
                    return {"ok": False, "error": 'conversation "real-seed-sid" not found', "reply": ""}

                self.cp.chat.send_message(
                    conversation_id=c["id"],
                    content="Do something",
                    mode=mode,
                    execution_profile=prof,
                    adapter_override="agy_local",
                    qa_responder=_fail_stale,
                )
                self.assertEqual(calls_n, 1, f"mode={mode}, profile={prof} must not retry")

    def test_06_chat_service_adapter_switch_cancel_and_concurrent_session_cas(self) -> None:
        # 6a) Adapter switch uses fresh context (no real native_session_id) -> never retries even on stale-looking error
        conv_sw = self.cp.chat.create_conversation(project_id="proj_gamma", title="Adapter switch")
        self.cp.chat.send_message(
            conversation_id=conv_sw["id"],
            content="Turn 1 on AGY",
            mode="review",
            adapter_override="agy_local",
            qa_responder=lambda _ctx: {"ok": True, "reply": "AGY ok", "native_session_id": "real-agy-sw"},
        )
        sw_calls = 0

        def _codex_fail(_ctx: dict) -> dict:
            nonlocal sw_calls
            sw_calls += 1
            return {"ok": False, "error": 'session "x" not found', "reply": ""}

        self.cp.chat.send_message(
            conversation_id=conv_sw["id"],
            content="Turn 2 on Codex",
            mode="review",
            adapter_override="codex_local",
            qa_responder=_codex_fail,
        )
        self.assertEqual(sw_calls, 1)

        # 6b) Concurrent session update during read-only recovery MUST NOT be clobbered (CAS protection)
        conv_cas = self.cp.chat.create_conversation(project_id="proj_gamma", title="Concurrent CAS")
        self.cp.chat.send_message(
            conversation_id=conv_cas["id"],
            content="Seed",
            mode="review",
            adapter_override="agy_local",
            qa_responder=lambda _ctx: {"ok": True, "reply": "Seeded", "native_session_id": "stale-sid-old"},
        )
        cas_calls = 0

        def _concurrent_update_qa(ctx: dict) -> dict:
            nonlocal cas_calls
            cas_calls += 1
            if cas_calls == 1:
                # Simulate another concurrent turn updating the DB row to a newer valid session!
                self.cp.chat._upsert_adapter_session(
                    conversation_id=conv_cas["id"],
                    adapter_id="agy_local",
                    native_session_id="concurrent-newer-sid-999",
                    context_digest="newer-digest",
                )
                return {"ok": False, "error": 'conversation "stale-sid-old" not found', "reply": ""}
            return {"ok": True, "reply": "Recovered reply", "native_session_id": "recovered-sid-from-stale-turn"}

        self.cp.chat.send_message(
            conversation_id=conv_cas["id"],
            content="Concurrent read-only turn",
            mode="review",
            adapter_override="agy_local",
            qa_responder=_concurrent_update_qa,
        )
        self.assertEqual(cas_calls, 2)
        det_cas = self.cp.chat.get_conversation_detail(conv_cas["id"])
        assert det_cas is not None
        agy_row = next(s for s in det_cas["adapter_sessions"] if s["adapter_id"] == "agy_local")
        self.assertEqual(
            agy_row["native_session_id"],
            "concurrent-newer-sid-999",
            "Recovery must never clobber a session ID updated concurrently by another turn",
        )

        # 6c) Cancellation before retry in chat_service blocks second call
        conv_c = self.cp.chat.create_conversation(project_id="proj_gamma", title="Cancel chat")
        self.cp.chat.send_message(
            conversation_id=conv_c["id"],
            content="Seed",
            mode="review",
            adapter_override="agy_local",
            qa_responder=lambda _ctx: {"ok": True, "reply": "Seeded", "native_session_id": "real-cancel-sid"},
        )
        cancel_ev = threading.Event()
        c_calls = 0

        def _cancel_qa(_ctx: dict) -> dict:
            nonlocal c_calls
            c_calls += 1
            cancel_ev.set()
            return {"ok": False, "error": 'conversation "real-cancel-sid" not found', "reply": ""}

        self.cp.chat.send_message(
            conversation_id=conv_c["id"],
            content="Read only cancel",
            mode="review",
            adapter_override="agy_local",
            qa_responder=_cancel_qa,
            cancel_event=cancel_ev,
        )
        self.assertEqual(c_calls, 1)

    def test_07_no_double_retry_when_server_responder_already_retries(self) -> None:
        """When server._make_planning_agent_responder or _make_chat_qa_responder is used,
        total CLI calls for one logical turn MUST NEVER exceed 2 even if both calls fail."""
        conv = self.cp.chat.create_conversation(project_id="proj_gamma", title="No double retry", session_mode="planning")
        a1_r2_cli_calls = 0

        def _fake_exec(body: dict, **_kw) -> dict:
            nonlocal a1_r2_cli_calls
            prompt = str(body.get("prompt") or "")
            if "Vòng 2/" in prompt and body.get("adapter_id") == "agy_local":
                a1_r2_cli_calls += 1
                return {
                    "ok": False,
                    "exit_code": 1,
                    "error": 'conversation "sid-a1-real" not found',
                    "raw_stderr": 'error: conversation "sid-a1-real" not found\n',
                    "session_id": body.get("session_id") or "",
                    "model": "(default)",
                    "usage": {},
                }
            if "Final Consensus Plan" in prompt or "tổng hợp" in prompt.lower():
                return {"ok": True, "exit_code": 0, "reply": "# Plan", "session_id": "sid-a2-real", "model": "(default)", "usage": {}}
            if body.get("adapter_id") == "agy_local":
                return {"ok": True, "exit_code": 0, "reply": "Init A1\n[VERDICT: REVISE]", "session_id": "sid-a1-real", "model": "(default)", "usage": {}}
            return {"ok": True, "exit_code": 0, "reply": "A2\n[VERDICT: REVISE]", "session_id": "sid-a2-real", "model": "(default)", "usage": {}}

        with mock.patch.object(dash_server.cli_adapters, "execute_prompt", side_effect=_fake_exec):
            self.cp.chat.send_planning_message(
                conversation_id=conv["id"],
                content="Check server responder double retry cap",
                planning_config=self._two_agent_cfg(),
                agent_responder=dash_server._make_planning_agent_responder(cp=self.cp),
            )
        self.assertLessEqual(a1_r2_cli_calls, 2, "Total CLI invocations per logical turn must be <= 2")
        self.assertEqual(a1_r2_cli_calls, 2)

    def test_08_chat_service_normal_qa_and_recovery_cas_during_second_responder_call(self) -> None:
        """Verify normal QA upsert works cleanly and recovery CAS protects sessions inserted during attempt 2."""
        # 8a) Normal successful QA turn updates session via _upsert_adapter_session cleanly
        conv_ok = self.cp.chat.create_conversation(project_id="proj_gamma", title="Normal QA upsert")
        t1 = self.cp.chat.send_message(
            conversation_id=conv_ok["id"],
            content="Normal QA turn 1",
            mode="review",
            adapter_override="agy_local",
            qa_responder=lambda _ctx: {
                "ok": True,
                "reply": "Normal QA reply 1",
                "native_session_id": "normal-sid-1",
                "model": "gemini-4-neon-high",
            },
        )
        self.assertTrue(t1["ok"])
        self.assertEqual(t1["adapter_session"]["native_session_id"], "normal-sid-1")
        t2 = self.cp.chat.send_message(
            conversation_id=conv_ok["id"],
            content="Normal QA turn 2",
            mode="review",
            adapter_override="agy_local",
            qa_responder=lambda _ctx: {
                "ok": True,
                "reply": "Normal QA reply 2",
                "native_session_id": "normal-sid-2",
                "model": "gemini-4-neon-high",
            },
        )
        self.assertTrue(t2["ok"])
        self.assertEqual(t2["adapter_session"]["native_session_id"], "normal-sid-2")

        # 8b) Concurrent session creation DURING the second responder call (after stale DELETE succeeded!)
        conv_race = self.cp.chat.create_conversation(project_id="proj_gamma", title="Mid-retry CAS race")
        self.cp.chat.send_message(
            conversation_id=conv_race["id"],
            content="Seed stale session",
            mode="review",
            adapter_override="agy_local",
            qa_responder=lambda _ctx: {"ok": True, "reply": "Seeded", "native_session_id": "stale-sid-to-delete"},
        )

        race_calls = 0
        row_was_deleted_before_second_call = False

        def _mid_retry_race_qa(ctx: dict) -> dict:
            nonlocal race_calls, row_was_deleted_before_second_call
            race_calls += 1
            if race_calls == 1:
                return {
                    "ok": False,
                    "error": 'conversation "stale-sid-to-delete" not found',
                    "raw_stderr": 'error: conversation "stale-sid-to-delete" not found\n',
                    "reply": "",
                }
            # Confirm stale DELETE already succeeded before attempt 2 ran
            row_was_deleted_before_second_call = (
                self.cp.chat._get_adapter_session(conversation_id=conv_race["id"], adapter_id="agy_local") is None
            )
            # Simulate another turn inserting a brand-new session + context_digest DURING attempt 2
            self.cp.chat._upsert_adapter_session(
                conversation_id=conv_race["id"],
                adapter_id="agy_local",
                native_session_id="concurrent-attempt2-sid-777",
                context_digest="concurrent-attempt2-digest-abc",
            )
            return {
                "ok": True,
                "reply": "Recovered after concurrent insert",
                "native_session_id": "stale-recovery-sid-loser",
                "model": "gemini-4-neon-high",
            }

        res_race = self.cp.chat.send_message(
            conversation_id=conv_race["id"],
            content="Trigger recovery with mid-retry concurrent write",
            mode="review",
            adapter_override="agy_local",
            qa_responder=_mid_retry_race_qa,
        )
        self.assertEqual(race_calls, 2)
        self.assertTrue(row_was_deleted_before_second_call, "Expected stale DELETE to have succeeded before attempt 2")
        self.assertEqual(res_race["adapter_session"]["native_session_id"], "concurrent-attempt2-sid-777")
        self.assertEqual(res_race["adapter_session"]["context_digest"], "concurrent-attempt2-digest-abc")

        persisted = self.cp.chat._get_adapter_session(conversation_id=conv_race["id"], adapter_id="agy_local")
        assert persisted is not None
        self.assertEqual(
            persisted["native_session_id"],
            "concurrent-attempt2-sid-777",
            "Atomic recovery CAS must preserve concurrent native_session_id inserted during attempt 2",
        )
        self.assertEqual(
            persisted["context_digest"],
            "concurrent-attempt2-digest-abc",
            "Atomic recovery CAS must preserve concurrent context_digest inserted during attempt 2",
        )

    def test_09_metadata_retry_flags_and_structured_error_kinds_block_recovery(self) -> None:
        """metadata.recovery_attempted, equivalent retry flags, and structured error kinds must block recovery."""
        structured_blocked = [
            (
                "meta_recovery_attempted_true",
                {
                    "ok": False,
                    "error": 'conversation "sid-1" not found',
                    "raw_stderr": 'error: conversation "sid-1" not found\n',
                    "reply": "",
                    "metadata": {"recovery_attempted": True},
                },
            ),
            (
                "meta_auth_error_kind_with_matching_stderr",
                {
                    "ok": False,
                    "error": "request failed",
                    "raw_stderr": 'error: session_resume_not_found: conversation "sid-1" not found\n',
                    "reply": "",
                    "metadata": {"error_kind": "authentication_error"},
                },
            ),
            (
                "meta_rate_limit_error_kind",
                {
                    "ok": False,
                    "raw_stderr": 'session "sid-1" not found',
                    "reply": "",
                    "metadata": {"error_kind": "rate_limit"},
                },
            ),
            (
                "meta_cancelled_error_kind",
                {
                    "ok": False,
                    "raw_stderr": 'conversation "sid-1" not found',
                    "reply": "",
                    "metadata": {"error_kind": "cancelled"},
                },
            ),
            (
                "meta_unknown_error_kind",
                {
                    "ok": False,
                    "raw_stderr": 'conversation "sid-1" not found',
                    "reply": "",
                    "metadata": {"error_kind": "unknown"},
                },
            ),
            (
                "meta_retried_true",
                {
                    "ok": False,
                    "raw_stderr": 'conversation "sid-1" not found',
                    "reply": "",
                    "metadata": {"retried": True},
                },
            ),
            (
                "meta_retry_count_gt_zero",
                {
                    "ok": False,
                    "raw_stderr": 'conversation "sid-1" not found',
                    "reply": "",
                    "metadata": {"retry_count": 1},
                },
            ),
            (
                "meta_attempts_gt_one",
                {
                    "ok": False,
                    "raw_stderr": 'conversation "sid-1" not found',
                    "reply": "",
                    "metadata": {"attempts": 2},
                },
            ),
            (
                "resp_http_status_401",
                {
                    "ok": False,
                    "http_status": 401,
                    "raw_stderr": 'conversation "sid-1" not found',
                    "reply": "",
                },
            ),
            (
                "resp_error_code_auth_failed",
                {
                    "ok": False,
                    "error_code": "AUTH_FAILED",
                    "raw_stderr": 'conversation "sid-1" not found',
                    "reply": "",
                },
            ),
        ]

        # Direct classifier check + end-to-end planning_chat and chat_service checks (each calls adapter exactly once)
        for label, bad_resp in structured_blocked:
            with self.subTest(case=label):
                self.assertFalse(
                    is_session_resume_not_found_failure(bad_resp),
                    f"{label} must be rejected before regex matching",
                )

                # planning_chat end-to-end check
                conv_p = self.cp.chat.create_conversation(project_id="proj_gamma", title=f"plan-{label}", session_mode="planning")
                p_r2_calls = 0

                def _plan_resp(ctx: dict) -> dict:
                    nonlocal p_r2_calls
                    pid, rnd, phase = ctx["participant"]["id"], ctx["round"], ctx["phase"]
                    if phase == "synthesis":
                        return {"ok": True, "reply": "# Plan", "model": ctx["model"]}
                    if rnd == 1 and pid == "a1":
                        return {"ok": True, "reply": "A1\n[VERDICT: REVISE]", "model": ctx["model"], "session_id": "sid-1"}
                    if rnd == 1 and pid == "a2":
                        return {"ok": True, "reply": "A2\n[VERDICT: REVISE]", "model": ctx["model"], "session_id": "sid-2"}
                    if rnd == 2 and pid == "a1":
                        p_r2_calls += 1
                        return dict(bad_resp)
                    return {"ok": True, "reply": "Agree\n[VERDICT: AGREE]", "model": ctx["model"]}

                self.cp.chat.send_planning_message(
                    conversation_id=conv_p["id"],
                    content=f"Verify {label}",
                    planning_config=self._two_agent_cfg(),
                    agent_responder=_plan_resp,
                )
                self.assertEqual(p_r2_calls, 1, f"planning_chat must call adapter once for {label}")

                # chat_service end-to-end check
                conv_c = self.cp.chat.create_conversation(project_id="proj_gamma", title=f"chat-{label}")
                self.cp.chat.send_message(
                    conversation_id=conv_c["id"],
                    content="Seed",
                    mode="review",
                    adapter_override="agy_local",
                    qa_responder=lambda _ctx: {"ok": True, "reply": "Seeded", "native_session_id": "sid-1"},
                )
                c_calls = 0

                def _chat_resp(_ctx: dict) -> dict:
                    nonlocal c_calls
                    c_calls += 1
                    return dict(bad_resp)

                self.cp.chat.send_message(
                    conversation_id=conv_c["id"],
                    content=f"Readonly check {label}",
                    mode="review",
                    adapter_override="agy_local",
                    qa_responder=_chat_resp,
                )
                self.assertEqual(c_calls, 1, f"chat_service must call adapter once for {label}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
