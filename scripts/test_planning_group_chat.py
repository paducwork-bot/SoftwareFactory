#!/usr/bin/env python3
"""Test Suite — Sequential Consensus Multi-Agent Planning Group Chat.

Covers:
  1. Config validation & normalization (2-3 agents, verified adapters, policy allowed_adapters,
     single lead, execution_mode='sequential', stop_policy='consensus', max_rounds safety clamp).
  2. Verdict tag parsing & cleanup (`AGREE`, `REVISE`, `NEED_USER_INPUT`).
  3. Full sequential 3-agent debate until unanimous consensus:
       - Agent 2 reads Agent 1; Agent 3 reads Agents 1+2; Round 2 Agent 1 reads Agents 2+3 and agrees
       - Stops immediately upon unanimous 3/3 agreement (no redundant Round 2 turns!)
       - Both Governing Principles (User Needs & Technical Logic) injected into prompts
       - Live on_event callbacks increment messages_posted monotonically
  4. Tie-breaker pause (`NEED_USER_INPUT`) when 2+ options are equally logical -> posts Clarification Card
     -> user replies with preference -> resumes in same session and converges to Final Consensus Plan.
  5. Technical Logic refutes lone `NEED_USER_INPUT` without prematurely interrupting the user.
  6. Partial CLI failure resilience + Lead fallback + early abort when all agents fail.
  7. Mid-flight cancellation via cancel_event.
  8. Safety cap (`max_rounds`) prevents infinite debate loops when models stay stubborn.
  9. Async server job flow (`server._start_async_chat_job` & `_get_chat_job`).
"""

from __future__ import annotations

import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

SF_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(SF_ROOT / "dashboard"), str(SF_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import server as dashboard_server  # noqa: E402
from test_control_plane_cp1 import _make_test_guard  # noqa: E402
from test_control_plane_phase2 import _init_sample_git_project  # noqa: E402
from control_plane.chat_service import ChatService  # noqa: E402
from control_plane.context_compiler import ContextCompiler  # noqa: E402
from control_plane.db import ControlPlaneDB  # noqa: E402
from control_plane.governance_store import GovernanceStore  # noqa: E402
from control_plane.planning_chat import (  # noqa: E402
    VERDICT_AGREE,
    VERDICT_NEED_USER_INPUT,
    VERDICT_REVISE,
    normalize_planning_config,
    parse_agent_verdict,
)
from control_plane.runtime import ControlPlaneRuntime  # noqa: E402


class TestSequentialConsensusPlanningChat(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_plan_seq_")
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()
        self.gov = GovernanceStore(self.db)
        self.compiler = ContextCompiler()
        self.chat = ChatService(self.db, self.gov, self.compiler)

        self.db.upsert_adapter_capability(
            "agy_local",
            cli_version="1.5.16",
            binary_path="/Users/sever/.local/bin/agy",
            supports_streaming=True,
            supports_cancellation=True,
            supports_native_resume=True,
            supports_readonly=True,
            supports_structured_out=True,
            supports_usage_metrics=True,
            verification_status="verified",
            production_enabled=True,
        )
        self.db.upsert_adapter_capability(
            "codex_local",
            cli_version="0.159.2",
            binary_path="/Users/sever/.local/bin/codex",
            supports_streaming=True,
            supports_cancellation=True,
            supports_native_resume=True,
            supports_readonly=True,
            supports_structured_out=True,
            supports_usage_metrics=True,
            verification_status="verified",
            production_enabled=True,
        )
        self.db.upsert_adapter_capability(
            "ollama_local",
            cli_version="0.5.0",
            binary_path="/opt/homebrew/bin/ollama",
            supports_streaming=False,
            supports_cancellation=False,
            supports_native_resume=False,
            supports_readonly=False,
            supports_structured_out=False,
            supports_usage_metrics=False,
            verification_status="unverified",
            production_enabled=False,
        )

        self.proj_dir = self.vol / "projects" / "products" / "alpha"
        _init_sample_git_project(self.proj_dir)
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO projects_ref(project_id, slug, display_name, canonical_path, status, updated_at)
                VALUES ('proj_alpha', 'alpha', 'alpha', ?, 'active', '2026-12-01T00:00:00Z')
                """,
                (str(self.proj_dir),),
            )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _three_agent_config(self, **extra) -> dict:
        return {
            "participants": [
                {
                    "id": "agent_1",
                    "name": "Architect",
                    "role": "architect",
                    "adapter_id": "agy_local",
                    "model": "gemini-4-neon-xhigh",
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
                {
                    "id": "agent_3",
                    "name": "Pragmatist",
                    "role": "pragmatist",
                    "adapter_id": "codex_local",
                    "model": "gpt-6.1-sol",
                    "is_lead": False,
                },
            ],
            **extra,
        }

    def test_01_config_validation_and_verdict_parser(self) -> None:
        caps = self.db.list_adapter_capabilities()
        norm = normalize_planning_config(self._three_agent_config(), verified_adapters=caps)
        self.assertEqual(len(norm["participants"]), 3)
        self.assertEqual(norm["execution_mode"], "sequential")
        self.assertEqual(norm["stop_policy"], "consensus")
        self.assertEqual(norm["distinct_model_count"], 3)
        self.assertEqual(norm["max_rounds"], 5)

        # Reject <2, >3, unverified adapter, disallowed by policy
        with self.assertRaises(ValueError):
            normalize_planning_config({"participants": [self._three_agent_config()["participants"][0]]}, verified_adapters=caps)
        with self.assertRaises(ValueError):
            normalize_planning_config(
                {"participants": self._three_agent_config()["participants"] + [self._three_agent_config()["participants"][0]]},
                verified_adapters=caps,
            )
        bad = self._three_agent_config()
        bad["participants"][1]["adapter_id"] = "ollama_local"
        with self.assertRaises(ValueError):
            normalize_planning_config(bad, verified_adapters=caps)
        with self.assertRaises(ValueError):
            normalize_planning_config(self._three_agent_config(), verified_adapters=caps, allowed_adapters=["agy_local"])

        # Verdict parser extracts & strips raw boilerplate line cleanly
        v1, txt1 = parse_agent_verdict("Đồng ý hoàn toàn.\n\n[VERDICT: AGREE]")
        self.assertEqual(v1, VERDICT_AGREE)
        self.assertEqual(txt1, "Đồng ý hoàn toàn.")

        v2, txt2 = parse_agent_verdict("Cần sửa bước 2.\n**VERDICT: REVISE**")
        self.assertEqual(v2, VERDICT_REVISE)
        self.assertEqual(txt2, "Cần sửa bước 2.")

        v3, txt3 = parse_agent_verdict("2 phương án ngang nhau.\n`[VERDICT: NEED_USER_INPUT]`")
        self.assertEqual(v3, VERDICT_NEED_USER_INPUT)
        self.assertEqual(txt3, "2 phương án ngang nhau.")

    def test_02_sequential_debate_reaches_early_unanimous_consensus(self) -> None:
        conv = self.chat.create_conversation(
            project_id="proj_alpha",
            title="New Conversation",
            session_mode="planning",
            planning_config=self._three_agent_config(),
        )
        cid = conv["id"]
        calls: list[dict] = []
        events: list[dict] = []

        def sequential_responder(ctx: dict) -> dict:
            calls.append(ctx)
            pid = ctx["participant"]["id"]
            phase = ctx["phase"]
            rnd = ctx["round"]
            if phase == "opening":
                return {"ok": True, "reply": "Architect Proposal v1: SQLite WAL + Polling.\n[VERDICT: REVISE]", "model": ctx["model"]}
            if phase == "debate":
                if rnd == 1 and pid == "agent_2":
                    return {"ok": True, "reply": "Critic Fix X: Add idempotency key to Architect Proposal v1.\n[VERDICT: REVISE]", "model": ctx["model"]}
                if rnd == 1 and pid == "agent_3":
                    return {"ok": True, "reply": "Pragmatist: Endorse Critic Fix X.\n[VERDICT: AGREE]", "model": ctx["model"]}
                if rnd == 2 and pid == "agent_1":
                    return {"ok": True, "reply": "Architect: Accept Critic Fix X, ready to lock.\n[VERDICT: AGREE]", "model": ctx["model"]}
            return {"ok": True, "reply": "## Final Consensus Plan\n1. SQLite WAL + idempotency key", "model": ctx["model"]}

        res = self.chat.send_message(
            conversation_id=cid,
            content="Thiết kế đồng bộ trạng thái cho alpha",
            mode="planning",
            planning_config=self._three_agent_config(),
            planning_responder=sequential_responder,
            on_planning_event=events.append,
        )

        self.assertTrue(res["ok"])
        self.assertEqual(res["outcome"], "consensus")
        self.assertTrue(res["reached_consensus"])
        self.assertEqual(res["rounds_completed"], 2)
        self.assertIsNotNone(res["final_plan_message"])
        self.assertTrue(res["final_plan_message"]["metadata"]["is_final_plan"])

        # Exact turn sequence: R1 Architect -> R1 Critic -> R1 Pragmatist -> R2 Architect (3/3 consensus!) -> Synthesis = 5 calls
        self.assertEqual(
            [(c["round"], c["phase"], c["participant"]["id"]) for c in calls],
            [
                (1, "opening", "agent_1"),
                (1, "debate", "agent_2"),
                (1, "debate", "agent_3"),
                (2, "debate", "agent_1"),
                (2, "synthesis", "agent_1"),
            ],
        )

        # Verify strictly sequential context propagation & 2 governing principles
        self.assertIn("Nhu cầu người dùng", calls[0]["prompt"])
        self.assertIn("Logic kỹ thuật", calls[0]["prompt"])
        self.assertIn("Architect Proposal v1", calls[1]["prompt"])
        self.assertIn("Architect Proposal v1", calls[2]["prompt"])
        self.assertIn("Critic Fix X", calls[2]["prompt"])
        self.assertIn("Pragmatist: Endorse Critic Fix X", calls[3]["prompt"])

        # Verify raw [VERDICT: ...] tag was stripped from stored content while stored cleanly in metadata
        det = self.chat.get_conversation_detail(cid)
        assert det is not None
        agent_msgs = [m for m in det["messages"] if m["sender"] == "agent"]
        self.assertEqual(len(agent_msgs), 5)
        for m in agent_msgs:
            self.assertNotIn("[VERDICT:", m["content"])
        self.assertEqual(agent_msgs[1]["metadata"]["verdict"], VERDICT_REVISE)
        self.assertEqual(agent_msgs[2]["metadata"]["verdict"], VERDICT_AGREE)
        self.assertEqual(agent_msgs[3]["metadata"]["verdict"], VERDICT_AGREE)

        # Live messages_posted incremented monotonically
        done_counts = [e["messages_posted"] for e in events if e["event"] == "agent_done"]
        self.assertEqual(done_counts, [2, 3, 4, 5, 6])

    def test_03_tie_breaker_pauses_for_user_input_and_resumes_to_consensus(self) -> None:
        conv = self.chat.create_conversation(project_id="proj_alpha", session_mode="planning")
        cid = conv["id"]

        # Turn 1: Critic & Pragmatist both agree Option A and Option B are equally sound logically -> pause & ask user!
        def tie_responder(ctx: dict) -> dict:
            pid = ctx["participant"]["id"]
            phase = ctx["phase"]
            if phase == "opening":
                return {"ok": True, "reply": "Architect: Option A (polling) or Option B (SSE) both work.\n[VERDICT: REVISE]", "model": ctx["model"]}
            if phase == "debate":
                return {
                    "ok": True,
                    "reply": f"{ctx['participant']['name']}: Option A and Option B are equally valid on logic; depends on user's realtime latency need.\n[VERDICT: NEED_USER_INPUT]",
                    "model": ctx["model"],
                }
            self.assertEqual(phase, "clarification")
            return {
                "ok": True,
                "reply": "## Cần bạn chọn ưu tiên\n- Option A: Polling đơn giản\n- Option B: SSE realtime tức thì\nBạn ưu tiên hướng nào?",
                "model": ctx["model"],
            }

        res1 = self.chat.send_planning_message(
            conversation_id=cid,
            content="Làm cập nhật trạng thái live",
            planning_config=self._three_agent_config(),
            agent_responder=tie_responder,
        )
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["outcome"], "need_user_input")
        self.assertTrue(res1["needs_user_input"])
        self.assertIsNone(res1["final_plan_message"])
        self.assertIsNotNone(res1["clarification_message"])
        self.assertTrue(res1["clarification_message"]["metadata"]["needs_user_input"])

        # Turn 2: User replies with preference -> group sees prior clarification & immediately reaches consensus!
        seen_prompts: list[str] = []

        def converge_responder(ctx: dict) -> dict:
            seen_prompts.append(ctx["prompt"])
            phase = ctx["phase"]
            if phase == "opening":
                return {"ok": True, "reply": "Architect: Chốt Option A (Polling) theo nhu cầu đơn giản của user.\n[VERDICT: REVISE]", "model": ctx["model"]}
            if phase == "debate":
                return {"ok": True, "reply": f"{ctx['participant']['name']}: Đồng thuận Option A.\n[VERDICT: AGREE]", "model": ctx["model"]}
            return {"ok": True, "reply": "## Final Consensus Plan — Option A (Polling)", "model": ctx["model"]}

        res2 = self.chat.send_planning_message(
            conversation_id=cid,
            content="Tôi ưu tiên đơn giản ổn định, chọn Option A (Polling)",
            planning_config=None,  # Reuses saved roster
            agent_responder=converge_responder,
        )
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["outcome"], "consensus")
        self.assertEqual(res2["rounds_completed"], 1)
        self.assertIsNotNone(res2["final_plan_message"])
        self.assertTrue(any("agent:Architect/clarification" in p for p in seen_prompts))

    def test_04_logic_refutes_lone_need_user_input_without_bothering_user(self) -> None:
        conv = self.chat.create_conversation(project_id="proj_alpha", session_mode="planning")
        two_agents = {"participants": self._three_agent_config()["participants"][:2]}

        def refute_responder(ctx: dict) -> dict:
            pid = ctx["participant"]["id"]
            rnd = ctx["round"]
            phase = ctx["phase"]
            if phase == "opening":
                return {"ok": True, "reply": "Architect: Use Option A.\n[VERDICT: REVISE]", "model": ctx["model"]}
            if phase == "debate":
                if rnd == 1 and pid == "agent_2":
                    return {"ok": True, "reply": "Critic: Maybe Option B ties on logic?\n[VERDICT: NEED_USER_INPUT]", "model": ctx["model"]}
                if rnd == 2 and pid == "agent_1":
                    return {"ok": True, "reply": "Architect: Codebase proves Option B breaks CSRF — Option A strictly wins on logic.\n[VERDICT: REVISE]", "model": ctx["model"]}
                if rnd == 2 and pid == "agent_2":
                    return {"ok": True, "reply": "Critic: Good proof, Option A strictly wins.\n[VERDICT: AGREE]", "model": ctx["model"]}
            return {"ok": True, "reply": "## Final Plan — Option A", "model": ctx["model"]}

        res = self.chat.send_planning_message(
            conversation_id=conv["id"],
            content="Fix auth flow",
            planning_config=two_agents,
            agent_responder=refute_responder,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["outcome"], "consensus")
        self.assertFalse(res["needs_user_input"])
        self.assertIsNotNone(res["final_plan_message"])

    def test_05_partial_failure_lead_fallback_and_safety_cap(self) -> None:
        # Part A: Designated Lead fails -> surviving teammates still converge and fallback Lead synthesizes
        conv = self.chat.create_conversation(project_id="proj_alpha", session_mode="planning")

        def flaky_responder(ctx: dict) -> dict:
            if ctx["participant"]["id"] == "agent_1":
                return {"ok": False, "error": "CLI timeout", "reply": "⚠️ Architect timed out", "model": ctx["model"]}
            if ctx["phase"] == "opening":
                return {"ok": True, "reply": "Critic opening.\n[VERDICT: REVISE]", "model": ctx["model"]}
            if ctx["phase"] == "debate":
                return {"ok": True, "reply": "Pragmatist agrees.\n[VERDICT: AGREE]", "model": ctx["model"]}
            return {"ok": True, "reply": "## Fallback Synthesis by Critic", "model": ctx["model"]}

        res = self.chat.send_planning_message(
            conversation_id=conv["id"],
            content="Resilience check",
            planning_config=self._three_agent_config(),
            agent_responder=flaky_responder,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["outcome"], "consensus")
        self.assertEqual(res["final_plan_message"]["metadata"]["participant_id"], "agent_2")

        # Part B: Safety cap stops stubborn infinite REVISE loop cleanly and still synthesizes
        conv2 = self.chat.create_conversation(project_id="proj_alpha", session_mode="planning")
        two_agents = {"participants": self._three_agent_config()["participants"][:2], "max_rounds": 2}
        stubborn_calls = 0

        def stubborn_responder(ctx: dict) -> dict:
            nonlocal stubborn_calls
            stubborn_calls += 1
            if ctx["phase"] == "synthesis":
                return {"ok": True, "reply": "## Best Effort Synthesis", "model": ctx["model"]}
            return {"ok": True, "reply": f"Disagree #{stubborn_calls}\n[VERDICT: REVISE]", "model": ctx["model"]}

        res2 = self.chat.send_planning_message(
            conversation_id=conv2["id"],
            content="Stubborn debate",
            planning_config=two_agents,
            agent_responder=stubborn_responder,
        )
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["outcome"], "max_rounds")
        self.assertFalse(res2["reached_consensus"])
        self.assertEqual(res2["rounds_completed"], 2)
        self.assertEqual(stubborn_calls, 5)  # 2 rounds * 2 agents + 1 synthesis

    def test_06_mid_flight_cancellation_and_async_server_job(self) -> None:
        # Part A: Cancellation
        conv = self.chat.create_conversation(project_id="proj_alpha", session_mode="planning")
        cancel_ev = threading.Event()
        seen = 0

        def cancelling_responder(ctx: dict) -> dict:
            nonlocal seen
            seen += 1
            if seen == 2:
                cancel_ev.set()
            return {"ok": True, "reply": f"Turn {seen}\n[VERDICT: REVISE]", "model": ctx["model"]}

        res = self.chat.send_planning_message(
            conversation_id=conv["id"],
            content="Cancel test",
            planning_config=self._three_agent_config(),
            agent_responder=cancelling_responder,
            cancel_event=cancel_ev,
        )
        self.assertTrue(res["cancelled"])
        self.assertEqual(res["outcome"], "cancelled")
        self.assertEqual(seen, 2)

        # Part B: Async server job with sequential stub responder
        cp = ControlPlaneRuntime(sf_root=SF_ROOT, storage_guard=self.guard, db=self.db, use_sandbox=False)
        conv2 = cp.chat.create_conversation(project_id="proj_alpha", session_mode="planning")
        job = dashboard_server._start_async_chat_job(
            cp,
            conversation_id=conv2["id"],
            content="Plan dashboard notifications",
            mode="planning",
            adapter_override="",
            model="",
            execution_profile=None,
            feature_id=None,
            use_real_cli=False,
            planning_config=self._three_agent_config(),
        )
        self.assertEqual(job["mode"], "planning")
        self.assertEqual(len(job["participants_status"]), 3)

        deadline = time.monotonic() + 5.0
        final_job = job
        while time.monotonic() < deadline:
            cur = dashboard_server._get_chat_job(conv2["id"], job["job_id"])
            assert cur is not None
            final_job = cur
            if cur["status"] in ("completed", "failed", "cancelled"):
                break
            time.sleep(0.05)

        self.assertEqual(final_job["status"], "completed")
        # Stub: R1 Architect(REVISE) -> R1 Critic(REVISE) -> R1 Pragmatist(AGREE) -> R2 Architect(AGREE) -> Synthesis
        # +1 planning_start = 6 posted messages (+1 human = 7 total in DB)
        self.assertEqual(final_job["messages_posted"], 6)
        det = cp.chat.get_conversation_detail(conv2["id"])
        assert det is not None
        self.assertEqual(len(det["messages"]), 7)
        cp.shutdown()


if __name__ == "__main__":
    unittest.main(verbosity=2)
