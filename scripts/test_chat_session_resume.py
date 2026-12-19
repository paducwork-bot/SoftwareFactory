#!/usr/bin/env python3
"""Regression tests for Persistent Chat <-> Planning session handoff,
synthetic session ID filtering (`sess_*` / `plan_*`), `last_used_at` adapter-switch guard,
and automatic stale-session recovery in CLI responders."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(SF_ROOT / "dashboard"), str(SF_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import cli_adapters  # noqa: E402
import server as dash_server  # noqa: E402
from control_plane.runtime import ControlPlaneRuntime  # noqa: E402
from test_control_plane_cp1 import _make_test_guard  # noqa: E402
from test_control_plane_phase2 import _init_sample_git_project  # noqa: E402


class TestChatSessionResumeAndRecovery(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_sess_resume_")
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self.cp = ControlPlaneRuntime(sf_root=SF_ROOT, storage_guard=self.guard, use_sandbox=False)
        self.cp.ensure_initialized()

        for aid, binary in (
            ("agy_local", "/Users/sever/.local/bin/agy"),
            ("codex_local", "/Users/sever/.local/bin/codex"),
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

        self.proj_dir = self.vol / "projects" / "products" / "beta"
        _init_sample_git_project(self.proj_dir)
        with self.cp.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO projects_ref(project_id, slug, display_name, canonical_path, status, updated_at)
                VALUES ('proj_beta', 'beta', 'beta', ?, 'active', '2026-12-01T00:00:00Z')
                """,
                (str(self.proj_dir),),
            )

    def tearDown(self) -> None:
        self.cp.shutdown()
        self._tmp.cleanup()

    def _two_agent_plan_cfg(self) -> dict:
        return {
            "participants": [
                {
                    "id": "agent_1",
                    "name": "Architect",
                    "role": "architect",
                    "adapter_id": "agy_local",
                    "model": "gemini-4-neon-high",
                    "is_lead": True,
                },
                {
                    "id": "agent_2",
                    "name": "Critic",
                    "role": "critic",
                    "adapter_id": "codex_local",
                    "model": "gpt-6-astra",
                    "is_lead": False,
                },
            ],
            "max_rounds": 3,
        }

    def test_chat_errors_and_cancellation_are_not_successful_turns(self) -> None:
        conv = self.cp.chat.create_conversation(project_id="proj_beta", title="Failed turns")
        for result in ({"metadata": {"status": "error", "error_kind": "permission_denied"}},
                       {"cancelled": True}, {"interrupted": True}):
            with self.subTest(result=result):
                turn = self.cp.chat.send_message(
                    conversation_id=conv["id"], content="Test", adapter_override="agy_local",
                    mode="review", qa_responder=lambda ctx: {"reply": "Stopped", **result},
                )
                self.assertFalse(turn["ok"])
                self.assertEqual(turn["agent_message"]["content"], "Stopped")
                self.assertEqual(turn["cancelled"], bool(result.get("cancelled")))
                self.assertEqual(turn["interrupted"], bool(result.get("interrupted")))
                if "metadata" in result:
                    self.assertEqual(turn["error"], "permission_denied")

    def test_permission_retry_count_is_derived_from_persisted_history(self) -> None:
        conv = self.cp.chat.create_conversation(project_id="proj_beta", title="Permission retries")
        denied = lambda ctx: {"reply": "Blocked", "ok": False,
                              "metadata": {"status": "error", "error_kind": "permission_denied"}}
        first = self.cp.chat.send_message(
            conversation_id=conv["id"], content="Read file", adapter_override="agy_local",
            mode="auto", qa_responder=denied,
        )
        second = self.cp.chat.send_message(
            conversation_id=conv["id"], content="Retry read", adapter_override="agy_local",
            mode="auto", qa_responder=denied,
        )
        self.assertEqual(first["agent_message"]["metadata"]["permission_retry_count"], 0)
        self.assertEqual(second["agent_message"]["metadata"]["permission_retry_count"], 1)

    def test_vietnamese_handoff_keeps_latest_decision_and_tools(self) -> None:
        from control_plane.context_compiler import ContextCompiler
        compiler = ContextCompiler(resource_brief_provider=lambda *a, **kw: "REGISTRY " + "ệ" * 3000)
        with mock.patch("tool_connectors.build_active_tools_context", return_value="TOOL_LIST " + "ệ" * 500):
            pack = compiler.compile_context(
                project_dir=self.proj_dir, project_slug="beta", token_budget=1400,
                conversation_history=[{"sender": "human", "content": "ộ" * 4000 + " GIỮ_LẠI"}] * 14,
                custom_instructions="RULE " + "ữ" * 4000, live_status_summary="ồ" * 3500,
            )
        self.assertLessEqual(pack["context_tokens_est"], 1400)
        self.assertIn("conversation_history", pack["truncated_sections"])
        for expected in ("GIỮ_LẠI", "RULE", "TOOL_LIST", "REGISTRY"):
            self.assertIn(expected, pack["prompt_context"])
        self.assertNotIn("�", pack["prompt_context"])

    def test_codex_native_turn_and_reconstruction_after_http_fallback(self) -> None:
        conv = self.cp.chat.create_conversation(project_id="proj_beta", title="Native and fallback")
        def send(text):
            return self.cp.chat.send_message(
                conversation_id=conv["id"], content=text, adapter_override="codex_local",
                model="gpt-6.3-astra", mode="auto", qa_responder=dash_server._make_chat_qa_responder(cp=self.cp),
            )

        calls = []
        def execute(req, **kwargs):
            calls.append(req)
            if len(calls) == 3:
                fallback = kwargs["http_prompt"]()
                self.assertIn("previous-decision", fallback)
                return {"ok": True, "adapter_id": "custom_api_9router", "reply": "API-decision",
                        "failover_from": "codex_local/gpt-6.3-astra", "session_id": ""}
            return {"ok": True, "reply": "previous-decision", "session_id": "native-42"}

        with mock.patch.object(cli_adapters, "execute_prompt_with_codex_api_fallback", side_effect=execute):
            send("unique-current-goal")
            self.assertEqual(calls[0]["prompt"].count("unique-current-goal"), 1)
            with mock.patch.object(self.cp.compiler, "compile_context", side_effect=AssertionError("redundant compile")):
                second = send("second")
            self.assertEqual(second["agent_message"]["metadata"]["context_mode"], "native_resume")
            self.assertEqual(calls[1]["session_id"], "native-42")
            send("fallback")
            send("fourth")
            self.assertEqual(calls[-1]["session_id"], "")
            self.assertIn("API-decision", calls[-1]["prompt"])

    def test_session_retry_never_replays_tool_execution(self) -> None:
        stale = {"ok": False, "error": "no rollout found for thread id 123"}
        self.assertTrue(dash_server._is_stale_session_error(stale))
        self.assertFalse(dash_server._is_stale_session_error({**stale, "tool_events": [{"name": "edit"}]}))

    def test_01_planning_to_standard_chat_never_resumes_synthetic_plan_session(self) -> None:
        """Exact repro of screenshot bug: Planning (agy_local + codex_local) followed by
        standard Auto chat on agy_local MUST reconstruct context and NEVER pass plan_* to CLI."""
        conv = self.cp.chat.create_conversation(
            project_id="proj_beta",
            title="Upgrade plan",
            session_mode="planning",
        )

        def _plan_responder(ctx: dict) -> dict:
            if ctx["phase"] == "synthesis":
                return {
                    "ok": True,
                    "reply": "# Final Consensus Plan\nStep 1: Fix atomic follow-up lock.",
                    "model": ctx["model"],
                    "session_id": "b333a250-f750-4fa1-9acb-57a9d7456117",
                }
            if ctx["participant"]["id"] == "agent_1":
                return {
                    "ok": True,
                    "reply": "Proposal from Architect.\n[VERDICT: REVISE]",
                    "model": ctx["model"],
                    "session_id": "b333a250-f750-4fa1-9acb-57a9d7456117",
                }
            return {
                "ok": True,
                "reply": "Critic agrees.\n[VERDICT: AGREE]",
                "model": ctx["model"],
                "session_id": "codex-plan-sid-1",
            }

        plan_res = self.cp.chat.send_planning_message(
            conversation_id=conv["id"],
            content="Evaluate architecture and propose upgrade plan",
            planning_config=self._two_agent_plan_cfg(),
            agent_responder=_plan_responder,
        )
        self.assertTrue(plan_res["ok"])
        self.assertEqual(plan_res["outcome"], "consensus")

        # Now user switches to Auto mode on agy_local (e.g. clicking Execute Plan)
        exec_calls: list[dict] = []

        def _fake_execute_prompt(body: dict, **_kw) -> dict:
            exec_calls.append(dict(body))
            if str(body.get("session_id") or "").startswith("plan_"):
                return {
                    "ok": False,
                    "exit_code": 1,
                    "error": f'conversation "{body["session_id"]}" not found',
                    "raw_stderr": f'error: conversation "{body["session_id"]}" not found\n',
                    "session_id": body["session_id"],
                    "model": body.get("model") or "gemini-4-neon-xhigh",
                    "usage": {},
                }
            return {
                "ok": True,
                "exit_code": 0,
                "reply": "Started implementing Step 1.",
                "session_id": "real-agy-auto-session-001",
                "model": "gemini-4-neon-xhigh",
                "usage": {},
            }

        with mock.patch.object(dash_server.cli_adapters, "execute_prompt", side_effect=_fake_execute_prompt):
            chat_res = self.cp.chat.send_message(
                conversation_id=conv["id"],
                content="Execute the agreed plan now",
                mode="auto",
                adapter_override="agy_local",
                model="gemini-4-neon-xhigh",
                qa_responder=dash_server._make_chat_qa_responder(cp=self.cp),
            )

        self.assertTrue(chat_res["ok"])
        self.assertEqual(chat_res["context_mode"], "context_compiler_reconstructed")
        self.assertEqual(len(exec_calls), 1)
        self.assertEqual(exec_calls[0]["session_id"], "")
        self.assertIn("Fix atomic follow-up lock", exec_calls[0]["prompt"])
        self.assertEqual(chat_res["adapter_session"]["native_session_id"], "real-agy-auto-session-001")

    def test_02_adapter_switch_a_b_a_reconstructs_context_using_last_used_at(self) -> None:
        """A -> A uses native_resume; A -> B -> A MUST detect newer_other_msgs via `last_used_at`
        and reconstruct context instead of blindly resuming A's stale session."""
        conv = self.cp.chat.create_conversation(project_id="proj_beta", title="Adapter switch guard")
        seen_handoffs: list[dict] = []

        def _fake_qa(ctx: dict) -> dict:
            seen_handoffs.append(ctx)
            aid = ctx["adapter_id"]
            if aid == "agy_local":
                return {"reply": "AGY reply", "native_session_id": "real-agy-sid-100"}
            return {"reply": "Codex decided to refactor billing module", "native_session_id": "real-codex-sid-200"}

        t1 = self.cp.chat.send_message(
            conversation_id=conv["id"],
            content="Turn 1 on AGY",
            mode="auto",
            adapter_override="agy_local",
            qa_responder=_fake_qa,
        )
        self.assertEqual(t1["context_mode"], "context_compiler_reconstructed")

        # Turn 2: Same adapter (agy_local) -> MUST still take native_resume!
        t2 = self.cp.chat.send_message(
            conversation_id=conv["id"],
            content="Turn 2 follow-up on AGY",
            mode="auto",
            adapter_override="agy_local",
            qa_responder=_fake_qa,
        )
        self.assertEqual(t2["context_mode"], "native_resume")

        # Turn 3: Switch to codex_local
        t3 = self.cp.chat.send_message(
            conversation_id=conv["id"],
            content="Turn 3 on Codex",
            mode="auto",
            adapter_override="codex_local",
            qa_responder=_fake_qa,
        )
        self.assertEqual(t3["context_mode"], "context_compiler_reconstructed")

        # Turn 4: Switch BACK to agy_local -> Codex spoke in between, so MUST reconstruct!
        t4 = self.cp.chat.send_message(
            conversation_id=conv["id"],
            content="Turn 4 back on AGY",
            mode="auto",
            adapter_override="agy_local",
            qa_responder=_fake_qa,
        )
        self.assertEqual(t4["context_mode"], "context_compiler_reconstructed")
        self.assertIn("Codex decided to refactor billing module", seen_handoffs[-1]["compiled_context"]["prompt_context"])

    def test_03_planning_does_not_clobber_existing_real_session_and_reconstructs_after(self) -> None:
        """Entering Planning mode in a thread that already has a real agy_local session
        must NOT overwrite the real session with `plan_*`, and returning to standard chat
        after Planning must reconstruct context so the planning discussion is not missed."""
        conv = self.cp.chat.create_conversation(project_id="proj_beta", title="Pre-existing session")

        t1 = self.cp.chat.send_message(
            conversation_id=conv["id"],
            content="Initial question",
            mode="auto",
            adapter_override="agy_local",
            qa_responder=lambda _ctx: {"reply": "Initial answer", "native_session_id": "real-agy-before-plan"},
        )
        self.assertEqual(t1["adapter_session"]["native_session_id"], "real-agy-before-plan")

        def _plan_responder(ctx: dict) -> dict:
            if ctx["phase"] == "synthesis":
                return {"ok": True, "reply": "# Synthesis\nUse SQLite WAL mode.", "model": ctx["model"]}
            return {"ok": True, "reply": "Agreed.\n[VERDICT: AGREE]", "model": ctx["model"]}

        self.cp.chat.send_planning_message(
            conversation_id=conv["id"],
            content="Plan DB improvements",
            planning_config=self._two_agent_plan_cfg(),
            agent_responder=_plan_responder,
        )

        det = self.cp.chat.get_conversation_detail(conv["id"])
        assert det is not None
        agy_sess = next(s for s in det["adapter_sessions"] if s["adapter_id"] == "agy_local")
        self.assertEqual(agy_sess["native_session_id"], "real-agy-before-plan")

        # Next standard chat turn on agy_local MUST reconstruct context (Planning happened after T1!)
        seen: list[dict] = []

        def _after_plan_qa(ctx: dict) -> dict:
            seen.append(ctx)
            return {"reply": "Implementing WAL mode", "native_session_id": "real-agy-after-plan"}

        t3 = self.cp.chat.send_message(
            conversation_id=conv["id"],
            content="Apply the WAL plan",
            mode="auto",
            adapter_override="agy_local",
            qa_responder=_after_plan_qa,
        )
        self.assertEqual(t3["context_mode"], "context_compiler_reconstructed")
        self.assertIn("Use SQLite WAL mode", seen[-1]["compiled_context"]["prompt_context"])

    def test_04_stale_real_session_auto_recovers_with_recompiled_context_and_purges_dead_id(self) -> None:
        """If CLI rejects a previously real session ID with `conversation "..." not found`,
        _make_chat_qa_responder automatically clears the stale ID, recompiles thread context,
        and retries once cleanly. If the retry also fails, the dead session ID is still purged."""
        conv = self.cp.chat.create_conversation(project_id="proj_beta", title="Stale session recovery")

        # Turn 1 creates a real session in DB with meaningful history
        self.cp.chat.send_message(
            conversation_id=conv["id"],
            content="Remember secret token marker ALPHA_MARKER_77",
            mode="auto",
            adapter_override="agy_local",
            qa_responder=lambda _ctx: {"reply": "Noted ALPHA_MARKER_77", "native_session_id": "dead-agy-uuid-999"},
        )

        # Turn 2: native_resume passes dead-agy-uuid-999 -> CLI says not found -> auto retry succeeds!
        calls: list[dict] = []

        def _stale_then_ok(body: dict, **_kw) -> dict:
            calls.append(dict(body))
            if body.get("session_id") == "dead-agy-uuid-999":
                return {
                    "ok": False,
                    "exit_code": 1,
                    "error": 'conversation "dead-agy-uuid-999" not found',
                    "raw_stderr": 'error: conversation "dead-agy-uuid-999" not found\n',
                    "session_id": "dead-agy-uuid-999",
                    "model": "gemini-4-neon-xhigh",
                    "usage": {},
                }
            return {
                "ok": True,
                "exit_code": 0,
                "reply": "Recovered cleanly with context!",
                "session_id": "fresh-agy-uuid-002",
                "model": "gemini-4-neon-xhigh",
                "usage": {},
            }

        with mock.patch.object(dash_server.cli_adapters, "execute_prompt", side_effect=_stale_then_ok):
            t2 = self.cp.chat.send_message(
                conversation_id=conv["id"],
                content="Continue working on ALPHA_MARKER_77",
                mode="auto",
                adapter_override="agy_local",
                model="gemini-4-neon-xhigh",
                qa_responder=dash_server._make_chat_qa_responder(cp=self.cp),
            )

        self.assertTrue(t2["ok"])
        self.assertEqual(len(calls), 2, "Should attempt native resume first, then auto-retry without session_id")
        self.assertEqual(calls[0]["session_id"], "dead-agy-uuid-999")
        self.assertEqual(calls[1]["session_id"], "")
        self.assertIn("ALPHA_MARKER_77", calls[1]["prompt"])
        self.assertEqual(t2["agent_message"]["content"], "Recovered cleanly with context!")
        self.assertEqual(t2["adapter_session"]["native_session_id"], "fresh-agy-uuid-002")

        # Turn 3: If fresh-agy-uuid-002 also dies AND retry fails (e.g. offline), dead ID must be purged!
        calls2: list[dict] = []

        def _stale_then_offline(body: dict, **_kw) -> dict:
            calls2.append(dict(body))
            if body.get("session_id") == "fresh-agy-uuid-002":
                return {
                    "ok": False,
                    "exit_code": 1,
                    "error": 'conversation "fresh-agy-uuid-002" not found',
                    "raw_stderr": 'error: conversation "fresh-agy-uuid-002" not found\n',
                    "session_id": "fresh-agy-uuid-002",
                    "model": "gemini-4-neon-xhigh",
                    "usage": {},
                }
            return {
                "ok": False,
                "exit_code": 1,
                "error": "network unreachable",
                "raw_stderr": "network unreachable\n",
                "session_id": "",
                "model": "gemini-4-neon-xhigh",
                "usage": {},
            }

        with mock.patch.object(dash_server.cli_adapters, "execute_prompt", side_effect=_stale_then_offline):
            t3 = self.cp.chat.send_message(
                conversation_id=conv["id"],
                content="One more turn",
                mode="auto",
                adapter_override="agy_local",
                model="gemini-4-neon-xhigh",
                qa_responder=dash_server._make_chat_qa_responder(cp=self.cp),
            )

        self.assertEqual(len(calls2), 2)
        self.assertNotEqual(t3["adapter_session"]["native_session_id"], "fresh-agy-uuid-002")
        self.assertTrue(t3["adapter_session"]["native_session_id"].startswith("sess_"))

    def test_05_cli_adapters_never_forward_synthetic_ids_and_compact_rejects_plan_ids(self) -> None:
        """Defense-in-depth at cli_adapters layer: synthetic `sess_*` and `plan_*` IDs
        must never be emitted as `--conversation` or `--resume`, and compact rejects `plan_*`."""
        for bad_sid in ("plan_agy_local_1796456602610_6df79c24", "sess_agy_local_1796456602610_abc12345"):
            agy_cmd = cli_adapters.build_command("agy_local", "/usr/bin/agy", "hi", session_id=bad_sid)
            self.assertNotIn("--conversation", agy_cmd)
            self.assertNotIn(bad_sid, agy_cmd)

            warm_cmd = cli_adapters._AGY_POOL.build_persistent_cmd("/usr/bin/agy", session_id=bad_sid)
            self.assertNotIn("--conversation", warm_cmd)
            self.assertNotIn(bad_sid, warm_cmd)

            claude_cmd = cli_adapters.build_command("claude_local", "/usr/bin/claude", "hi", session_id=bad_sid)
            self.assertNotIn("--resume", claude_cmd)

            gemini_cmd = cli_adapters.build_command("gemini_local", "/usr/bin/gemini", "hi", session_id=bad_sid)
            self.assertNotIn("--resume", gemini_cmd)

            with mock.patch.object(cli_adapters.subprocess, "run") as spy_run:
                cmp_res = cli_adapters.compact_agy_conversation(bad_sid)
                self.assertFalse(cmp_res["ok"])
                spy_run.assert_not_called()

        # Real UUID session IDs MUST still be passed through normally
        real_sid = "b333a250-f750-4fa1-9acb-57a9d7456117"
        agy_ok = cli_adapters.build_command("agy_local", "/usr/bin/agy", "hi", session_id=real_sid)
        self.assertIn("--conversation", agy_ok)
        self.assertIn(real_sid, agy_ok)

        warm_ok = cli_adapters._AGY_POOL.build_persistent_cmd("/usr/bin/agy", session_id=real_sid)
        self.assertIn("--conversation", warm_ok)
        self.assertIn(real_sid, warm_ok)


if __name__ == "__main__":
    unittest.main(verbosity=2)
