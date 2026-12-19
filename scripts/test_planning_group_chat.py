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
    REVIEW_VERDICT_NEEDS_FIX,
    REVIEW_VERDICT_PASS,
    VERDICT_AGREE,
    VERDICT_NEED_USER_INPUT,
    VERDICT_REVISE,
    normalize_planning_config,
    parse_agent_verdict,
    parse_review_verdict,
)
from control_plane.runtime import ControlPlaneRuntime  # noqa: E402


class TestPlanningVotes(unittest.TestCase):
    def test_revision_resets_approvals_without_mutating_prior_votes(self) -> None:
        from control_plane.planning_chat import _apply_planning_vote, _debate_outcome

        roster = {"a", "b", "c"}
        prior = {"a", "b"}
        agreed, questions, revised = _apply_planning_vote(prior, {"c"}, "c", VERDICT_REVISE, opening=False)
        self.assertEqual(prior, {"a", "b"})
        self.assertEqual((agreed, questions, revised), ({"c"}, set(), True))
        self.assertIsNone(_debate_outcome(roster, roster, agreed, questions))
        self.assertIsNone(_debate_outcome(roster, prior, roster, set()))
        self.assertEqual(_debate_outcome(roster, roster, roster, set()), "consensus")
        self.assertEqual(_debate_outcome(roster, roster, set(), prior), "need_user_input")
        self.assertEqual(_debate_outcome({"a"}, roster, prior, set()), "solo_fallback")

    def test_executor_policy_and_explicit_verdict_precedence(self) -> None:
        participants = [{"id": "a", "adapter_id": "one"}, {"id": "b", "adapter_id": "two"}]
        verified = [{"adapter_id": aid, "production_enabled": 1} for aid in ("one", "two")]
        cfg = {"participants": participants, "executor": {"adapter_id": "unverified"}}
        self.assertEqual(normalize_planning_config(cfg, verified_adapters=verified)["executor"]["adapter_id"], "one")
        with self.assertRaises(ValueError):
            normalize_planning_config({**cfg, "auto_execute": True}, verified_adapters=verified)
        self.assertEqual(parse_agent_verdict("Ok\n[VERDICT: REVISE]", explicit_verdict="agree"), ("AGREE", "Ok"))
        self.assertEqual(parse_review_verdict("Text [VERDICT: PASS]\na\nb\nc")[0], REVIEW_VERDICT_NEEDS_FIX)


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
        self.db.close_all_connections()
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

    def test_07_auto_execute_config_and_review_verdict_parser(self) -> None:
        caps = self.db.list_adapter_capabilities()

        # Default executor picks Pragmatist when present
        norm = normalize_planning_config(
            self._three_agent_config(auto_execute=True, max_review_cycles=4),
            verified_adapters=caps,
        )
        self.assertTrue(norm["auto_execute"])
        self.assertEqual(norm["executor"]["participant_id"], "agent_3")
        self.assertEqual(norm["executor"]["name"], "Pragmatist")
        self.assertEqual(norm["executor_permission_mode"], "auto")
        self.assertEqual(norm["max_review_cycles"], 4)

        # Custom verified executor allowed; unverified rejected when auto_execute=True
        norm_custom = normalize_planning_config(
            self._three_agent_config(
                auto_execute=True,
                executor={"participant_id": "", "adapter_id": "agy_local", "model": "gemini-4-neon-xhigh", "name": "TurboWorker"},
                max_review_cycles=99,
            ),
            verified_adapters=caps,
        )
        self.assertEqual(norm_custom["executor"]["participant_id"], "")
        self.assertEqual(norm_custom["executor"]["adapter_id"], "agy_local")
        self.assertEqual(norm_custom["max_review_cycles"], 5)  # clamped to MAX_REVIEW_CYCLES_CAP

        with self.assertRaises(ValueError):
            normalize_planning_config(
                self._three_agent_config(
                    auto_execute=True,
                    executor={"participant_id": "", "adapter_id": "ollama_local", "model": "qwen"},
                ),
                verified_adapters=caps,
            )

        # Review verdict parser: strips tag and fails closed to NEEDS_FIX if missing
        rv1, rt1 = parse_review_verdict("Mọi thứ đạt 100%.\n\n[REVIEW_VERDICT: PASS]")
        self.assertEqual(rv1, REVIEW_VERDICT_PASS)
        self.assertEqual(rt1, "Mọi thứ đạt 100%.")

        rv2, rt2 = parse_review_verdict("Thiếu test case.\n**[REVIEW_VERDICT: NEEDS_FIX]**")
        self.assertEqual(rv2, REVIEW_VERDICT_NEEDS_FIX)
        self.assertEqual(rt2, "Thiếu test case.")

        rv3, rt3 = parse_review_verdict("Nhận xét chưa có tag verdict rõ ràng.")
        self.assertEqual(rv3, REVIEW_VERDICT_NEEDS_FIX)
        self.assertEqual(rt3, "Nhận xét chưa có tag verdict rõ ràng.")

    def test_08_auto_execute_full_permissions_then_critic_passes_100_percent(self) -> None:
        # Pre-existing unrelated dirty file in workspace (must NOT be misattributed to execution!)
        (self.proj_dir / "preexisting_dirty.txt").write_text("unrelated\n", encoding="utf-8")

        conv = self.chat.create_conversation(project_id="proj_alpha", session_mode="planning")
        calls: list[dict] = []

        def responder(ctx: dict) -> dict:
            calls.append(ctx)
            phase = ctx["phase"]
            if phase == "opening":
                return {"ok": True, "reply": "Architect: Create feature_x.py.\n[VERDICT: REVISE]", "model": ctx["model"]}
            if phase == "debate":
                return {"ok": True, "reply": f"{ctx['participant']['name']}: Agree 100%.\n[VERDICT: AGREE]", "model": ctx["model"]}
            if phase == "synthesis":
                return {"ok": True, "reply": "## Final Consensus Plan\n1. Create `feature_x.py`", "model": ctx["model"]}
            if phase == "execution":
                # Verify full permissions (Turbo, non-readonly) and create the planned file
                self.assertFalse(ctx["readonly"])
                self.assertEqual(ctx["execution_mode"], "turbo")
                (self.proj_dir / "feature_x.py").write_text("def ok():\n    return True\n", encoding="utf-8")
                return {
                    "ok": True,
                    "reply": "Implemented `feature_x.py` and verified tests pass.",
                    "model": ctx["model"],
                    "session_id": "real-exec-sid-100",
                }
            if phase == "exec_review":
                self.assertTrue(ctx["readonly"])
                self.assertEqual(ctx["execution_mode"], "review")
                # Workspace evidence must isolate `feature_x.py` and warn about pre-existing dirty file
                self.assertIn("feature_x.py", ctx["prompt"])
                self.assertIn("không liên quan", ctx["prompt"])
                return {
                    "ok": True,
                    "reply": f"{ctx['participant']['name']}: Verified `feature_x.py` — 100% OK.\n[REVIEW_VERDICT: PASS]",
                    "model": ctx["model"],
                }
            raise AssertionError(f"Unexpected phase: {phase}")

        cfg = self._three_agent_config(auto_execute=True, executor_permission_mode="turbo", max_review_cycles=3)
        res = self.chat.send_planning_message(
            conversation_id=conv["id"],
            content="Tạo module feature_x.py",
            planning_config=cfg,
            agent_responder=responder,
        )

        self.assertTrue(res["ok"])
        self.assertEqual(res["outcome"], "executed_verified")
        self.assertTrue(res["verified_ok"])
        self.assertEqual(res["execution_cycles"], 1)
        self.assertIsNotNone(res["exec_report_message"])
        self.assertTrue(res["exec_report_message"]["metadata"]["verified_ok"])
        self.assertIn("feature_x.py", res["execution_summary"]["changed_files"])
        self.assertNotIn("preexisting_dirty.txt", res["execution_summary"]["changed_files"])

        # Exact post-synthesis sequence: Pragmatist (execution) -> Critic (exec_review) -> Architect (exec_review)
        post_synth = [(c["phase"], c["participant"]["id"], c["readonly"], c["execution_mode"]) for c in calls if c["phase"] in ("execution", "exec_review")]
        self.assertEqual(
            post_synth,
            [
                ("execution", "agent_3", False, "turbo"),
                ("exec_review", "agent_2", True, "review"),
                ("exec_review", "agent_1", True, "review"),
            ],
        )

    def test_09_critic_needs_fix_loops_back_to_executor_until_100_percent_ok(self) -> None:
        conv = self.chat.create_conversation(project_id="proj_alpha", session_mode="planning")
        calls: list[dict] = []
        exec_attempts = 0

        def responder(ctx: dict) -> dict:
            nonlocal exec_attempts
            calls.append(ctx)
            phase = ctx["phase"]
            rnd = ctx["round"]
            pid = ctx["participant"]["id"]
            if phase == "opening":
                return {"ok": True, "reply": "Opening plan.\n[VERDICT: REVISE]", "model": ctx["model"]}
            if phase == "debate":
                return {"ok": True, "reply": "Agree.\n[VERDICT: AGREE]", "model": ctx["model"]}
            if phase == "synthesis":
                return {"ok": True, "reply": "## Final Plan\nAdd edge-case guard.", "model": ctx["model"]}
            if phase == "execution":
                exec_attempts += 1
                if exec_attempts == 1:
                    self.assertEqual(ctx["session_id"], "")
                    return {"ok": True, "reply": "Draft v1 done.", "model": ctx["model"], "session_id": "real-exec-warm-1"}
                # Cycle 2 MUST resume warm executor session and receive Critic's exact defect
                self.assertEqual(ctx["session_id"], "real-exec-warm-1")
                self.assertIn("MISSING_NULL_CHECK", ctx["prompt"])
                return {"ok": True, "reply": "Fixed MISSING_NULL_CHECK and all tests pass.", "model": ctx["model"], "session_id": "real-exec-warm-1"}
            if phase == "exec_review":
                # Reviewers ALWAYS start fresh (session_id == "") to audit actual current files
                self.assertEqual(ctx["session_id"], "")
                if rnd == 1 and pid == "agent_2":
                    return {"ok": True, "reply": "Found bug: MISSING_NULL_CHECK in handler.\n[REVIEW_VERDICT: NEEDS_FIX]", "model": ctx["model"]}
                return {"ok": True, "reply": "All defects resolved — 100% OK.\n[REVIEW_VERDICT: PASS]", "model": ctx["model"]}
            raise AssertionError(f"Unexpected phase: {phase}")

        res = self.chat.send_planning_message(
            conversation_id=conv["id"],
            content="Hardening handler",
            planning_config=self._three_agent_config(auto_execute=True, max_review_cycles=3),
            agent_responder=responder,
        )

        self.assertTrue(res["ok"])
        self.assertEqual(res["outcome"], "executed_verified")
        self.assertTrue(res["verified_ok"])
        self.assertEqual(res["execution_cycles"], 2)
        self.assertEqual(exec_attempts, 2)

        # Cycle 1 short-circuited after Critic NEEDS_FIX (Architect did NOT waste a turn in Cycle 1!)
        post_synth = [(c["round"], c["phase"], c["participant"]["id"]) for c in calls if c["phase"] in ("execution", "exec_review")]
        self.assertEqual(
            post_synth,
            [
                (1, "execution", "agent_3"),
                (1, "exec_review", "agent_2"),
                (2, "execution", "agent_3"),
                (2, "exec_review", "agent_2"),
                (2, "exec_review", "agent_1"),
            ],
        )

    def test_10_guards_no_auto_exec_without_100_consensus_and_max_cycle_cap(self) -> None:
        # Part A: 1 of 3 agents fails during debate -> NOT 100% unanimous -> MUST NOT auto-execute!
        conv1 = self.chat.create_conversation(project_id="proj_alpha", session_mode="planning")
        saw_exec_a = False

        def partial_fail_responder(ctx: dict) -> dict:
            nonlocal saw_exec_a
            if ctx["phase"] == "execution":
                saw_exec_a = True
            if ctx["participant"]["id"] == "agent_2":
                return {"ok": False, "error": "CLI timeout", "reply": "timeout", "model": ctx["model"]}
            if ctx["phase"] == "opening":
                return {"ok": True, "reply": "Plan.\n[VERDICT: REVISE]", "model": ctx["model"]}
            if ctx["phase"] == "debate":
                return {"ok": True, "reply": "Agree.\n[VERDICT: AGREE]", "model": ctx["model"]}
            return {"ok": True, "reply": "## Plan", "model": ctx["model"]}

        res1 = self.chat.send_planning_message(
            conversation_id=conv1["id"],
            content="Partial failure guard",
            planning_config=self._three_agent_config(auto_execute=True),
            agent_responder=partial_fail_responder,
        )
        self.assertFalse(saw_exec_a)
        self.assertFalse(res1["execution_summary"]["ran"])
        self.assertTrue(res1["execution_summary"]["skipped_reason"])

        # Part B: Stubborn Critic hits max_review_cycles=2 -> cleanly stops & posts warning report
        conv2 = self.chat.create_conversation(project_id="proj_alpha", session_mode="planning")
        exec_count_b = 0

        def stubborn_critic(ctx: dict) -> dict:
            nonlocal exec_count_b
            phase = ctx["phase"]
            if phase == "opening":
                return {"ok": True, "reply": "Plan.\n[VERDICT: REVISE]", "model": ctx["model"]}
            if phase == "debate":
                return {"ok": True, "reply": "Agree.\n[VERDICT: AGREE]", "model": ctx["model"]}
            if phase == "synthesis":
                return {"ok": True, "reply": "## Final Plan", "model": ctx["model"]}
            if phase == "execution":
                exec_count_b += 1
                return {"ok": True, "reply": f"Exec attempt {exec_count_b}", "model": ctx["model"]}
            return {"ok": True, "reply": "Still missing benchmark.\n[REVIEW_VERDICT: NEEDS_FIX]", "model": ctx["model"]}

        res2 = self.chat.send_planning_message(
            conversation_id=conv2["id"],
            content="Cap test",
            planning_config=self._three_agent_config(
                auto_execute=True,
                max_review_cycles=2,
                executor={"participant_id": "", "adapter_id": "codex_local", "model": "gpt-6.3-astra", "name": "CustomExec"},
            ),
            agent_responder=stubborn_critic,
        )
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["outcome"], "executed_needs_fix")
        self.assertFalse(res2["verified_ok"])
        self.assertEqual(res2["execution_cycles"], 2)
        self.assertEqual(exec_count_b, 2)
        self.assertEqual(res2["execution_summary"]["executor"]["name"], "CustomExec")
        self.assertIsNotNone(res2["exec_report_message"])
        self.assertIn("Still missing benchmark", res2["exec_report_message"]["metadata"]["remaining_feedback"])

    def test_11_server_planning_responder_enforces_turbo_and_readonly_modes(self) -> None:
        from unittest import mock

        cp = ControlPlaneRuntime(sf_root=SF_ROOT, storage_guard=self.guard, db=self.db, use_sandbox=False)
        try:
            conv = cp.chat.create_conversation(project_id="proj_alpha", session_mode="planning")
            recorded_bodies: list[dict] = []

            def fake_execute_prompt(body: dict, **_kw) -> dict:
                recorded_bodies.append(dict(body))
                prompt = str(body.get("prompt") or "")
                if "Opening Proposal" in prompt:
                    return {"ok": True, "reply": "Plan A.\n[VERDICT: REVISE]", "model": body.get("model") or "m", "session_id": "sid-p1"}
                if "Sequential Critique" in prompt or "Ý kiến mới từ đồng đội" in prompt:
                    return {"ok": True, "reply": "Agree 100%.\n[VERDICT: AGREE]", "model": body.get("model") or "m", "session_id": "sid-p2"}
                if "Final Consensus Plan" in prompt and "Execution Instructions" not in prompt and "Your Audit Task" not in prompt:
                    return {"ok": True, "reply": "## Final Plan\nDo X.", "model": body.get("model") or "m", "session_id": "sid-p1"}
                if "Execution Instructions" in prompt:
                    return {"ok": True, "reply": "Executed X cleanly.", "model": body.get("model") or "m", "session_id": "sid-exec-1"}
                return {"ok": True, "reply": "Verified X 100% OK.\n[REVIEW_VERDICT: PASS]", "model": body.get("model") or "m", "session_id": "sid-rev-1"}

            with mock.patch.object(dashboard_server.cli_adapters, "execute_prompt", side_effect=fake_execute_prompt):
                res = cp.chat.send_planning_message(
                    conversation_id=conv["id"],
                    content="Implement X",
                    planning_config=self._three_agent_config(auto_execute=True, executor_permission_mode="turbo", max_review_cycles=2),
                    agent_responder=dashboard_server._make_planning_agent_responder(cp=cp),
                )

            self.assertTrue(res["ok"])
            self.assertEqual(res["outcome"], "executed_verified")
            self.assertTrue(res["verified_ok"])

            exec_bodies = [b for b in recorded_bodies if not b.get("readonly")]
            ro_bodies = [b for b in recorded_bodies if b.get("readonly")]
            self.assertEqual(len(exec_bodies), 1)
            self.assertEqual(exec_bodies[0]["execution_mode"], "turbo")
            self.assertIn(":exec:", exec_bodies[0]["conversation_id"])
            self.assertGreaterEqual(len(ro_bodies), 6)  # 3 debate + 1 synth + 2 reviews
            for b in ro_bodies:
                self.assertEqual(b["execution_mode"], "review")

            # Verify _apply_planning_event_locked forwards tool_event & clears on agent_start
            job_stub = {
                "job_id": "j1",
                "status": "running",
                "planning_phase": "execution",
                "planning_round": 1,
                "planning_total_rounds": 3,
                "participants_status": [],
                "messages_posted": 0,
                "stage": "",
                "steps": 0,
                "tool_events": [],
                "events": [],
                "event_seq": 0,
                "cond": threading.Condition(dashboard_server._CHAT_JOBS_LOCK),
            }
            with dashboard_server._CHAT_JOBS_LOCK:
                dashboard_server._apply_planning_event_locked(
                    job_stub,
                    {"event": "agent_progress", "phase": "execution", "tool_event": {"id": "t1", "label": "Run pytest", "state": "running"}},
                    emit_sse=True,
                )
                self.assertEqual(len(job_stub["tool_events"]), 1)
                self.assertEqual(job_stub["events"][-1]["data"]["tool_event"]["label"], "Run pytest")
                dashboard_server._apply_planning_event_locked(
                    job_stub,
                    {"event": "agent_start", "phase": "exec_review", "stage": "Reviewing..."},
                    emit_sse=True,
                )
                self.assertEqual(job_stub["tool_events"], [])
                self.assertTrue(job_stub["events"][-1]["data"]["reset_tools"])
        finally:
            cp.shutdown()

    def test_12_auto_roster_cross_family_cooldown_and_security_role(self) -> None:
        from control_plane.planning_chat import normalize_model_variant

        self.assertEqual(
            normalize_model_variant("codex_local", "gpt-6.3-astra"),
            normalize_model_variant("custom_api_9router", "cx/gpt-6.3-astra"),
        )
        self.assertNotEqual(
            normalize_model_variant("agy_local", "gemini-4-carbon-high"),
            normalize_model_variant("agy_local", "gemini-4-neon-high"),
        )

        verified = [
            {"adapter_id": "agy_local", "production_enabled": 1, "supports_readonly": 1, "supports_structured_out": 1, "supports_native_resume": 1},
            {"adapter_id": "codex_local", "production_enabled": 1, "supports_readonly": 1, "supports_structured_out": 1, "supports_native_resume": 1},
            {"adapter_id": "custom_api_9router", "production_enabled": 1, "supports_readonly": 1, "supports_structured_out": 0, "supports_native_resume": 0},
        ]
        catalog = [
            {"id": "agy_local", "available_models": ["gemini-4-neon-high", "gemini-4-carbon-high"], "cli_default_model": "gemini-4-neon-high"},
            {"id": "codex_local", "available_models": ["gpt-6.3-astra"], "cli_default_model": "gpt-6.3-astra"},
            {"id": "custom_api_9router", "available_models": ["cx/gpt-6.3-astra"], "cli_default_model": "cx/gpt-6.3-astra"},
        ]

        norm = normalize_planning_config(
            {"team_mode": "auto"},
            verified_adapters=verified,
            adapter_catalog=catalog,
            user_goal="Thiết kế lại kiến trúc module chat",
        )
        self.assertEqual(norm["team_mode"], "auto")
        self.assertEqual(norm["execution_mode"], "parallel_opening")
        self.assertFalse(norm["auto_execute"])
        self.assertEqual(len(norm["participants"]), 3)
        self.assertEqual(norm["distinct_model_count"], 3)
        self.assertEqual(norm["participants"][0]["role"], "architect")
        self.assertTrue(norm["participants"][0]["is_lead"])
        self.assertEqual([p["role"] for p in norm["participants"]], ["architect", "critic", "pragmatist"])
        # Must NOT pick both codex_local/gpt-6.3-astra and custom_api_9router/cx/gpt-6.3-astra
        variants = [normalize_model_variant(p["adapter_id"], p["model"]) for p in norm["participants"]]
        self.assertEqual(len(set(variants)), 3)

        # Security goal swaps Pragmatist -> Security & Ops
        sec = normalize_planning_config(
            {},
            verified_adapters=verified,
            adapter_catalog=catalog,
            user_goal="Nâng cấp OAuth auth, phân quyền RBAC và bảo mật API",
        )
        self.assertEqual([p["role"] for p in sec["participants"]], ["architect", "critic", "security"])

        # Cooldown skips codex_local and falls back to healthy custom_api_9router for OpenAI variant
        cd = normalize_planning_config(
            {"team_mode": "auto"},
            verified_adapters=verified,
            adapter_catalog=catalog,
            cooldown_adapters={"codex_local"},
        )
        self.assertNotIn("codex_local", [p["adapter_id"] for p in cd["participants"]])
        self.assertIn("custom_api_9router", [p["adapter_id"] for p in cd["participants"]])

        # When only 2 distinct model variants exist across adapters, stop at 2 instead of duplicating a 3rd
        two_only_catalog = [
            {"id": "agy_local", "available_models": ["gemini-4-neon-high"], "cli_default_model": "gemini-4-neon-high"},
            {"id": "codex_local", "available_models": ["gpt-6.3-astra"], "cli_default_model": "gpt-6.3-astra"},
            {"id": "custom_api_9router", "available_models": ["cx/gpt-6.3-astra"], "cli_default_model": "cx/gpt-6.3-astra"},
        ]
        two = normalize_planning_config(
            {"team_mode": "auto"},
            verified_adapters=verified,
            adapter_catalog=two_only_catalog,
        )
        self.assertEqual(len(two["participants"]), 2)
        self.assertEqual([p["role"] for p in two["participants"]], ["architect", "critic"])

        # Explicit alias duplicates count as 1 distinct variant
        dup = normalize_planning_config(
            {
                "participants": [
                    {"id": "a1", "adapter_id": "codex_local", "role": "architect", "model": "gpt-6.3-astra"},
                    {"id": "a2", "adapter_id": "custom_api_9router", "role": "critic", "model": "cx/gpt-6.3-astra"},
                ]
            },
            verified_adapters=verified,
        )
        self.assertEqual(dup["distinct_model_count"], 1)

    def test_13_token_lean_prompts_and_warm_synthesis_delta(self) -> None:
        from control_plane.planning_chat import _format_transcript, build_opening_prompt, build_sequential_turn_prompt

        p1 = {"id": "a1", "name": "Architect", "role": "architect", "persona": "Arch", "adapter_id": "agy_local", "model": "gemini-4-carbon-high"}
        p2 = {"id": "a2", "name": "Critic", "role": "critic", "persona": "Crit", "adapter_id": "codex_local", "model": "gpt-6.3-astra"}
        open_p = build_opening_prompt(project_slug="alpha", feature_id=None, participant=p1, all_participants=[p1, p2], compiled_prompt_context="ctx", user_goal="goal", is_parallel=True)
        self.assertIn("<= 220 words", open_p)
        self.assertIn("parallel opening", open_p)
        seq_p = build_sequential_turn_prompt(project_slug="alpha", feature_id=None, participant=p2, all_participants=[p1, p2], round_num=2, max_rounds=4, compiled_prompt_context="ctx", user_goal="goal", prior_entries=[])
        self.assertIn("<= 30 words", seq_p)
        self.assertIn("<= 160 words", seq_p)

        long_agree = "Tôi hoàn toàn đồng ý với phương án này vì " + ("rất rõ ràng và hợp lý " * 30)
        tr = _format_transcript([
            {"participant": p1, "round": 1, "verdict": "REVISE", "content": "Key proposal"},
            {"participant": p2, "round": 1, "verdict": "AGREE", "content": long_agree},
        ])
        self.assertIn("*(đồng thuận)*", tr)
        self.assertLess(len(tr), len(long_agree))

        # Warm native session on synthesizer sends compact delta prompt (no duplicate Compiled Project header)
        conv = self.chat.create_conversation(project_id="proj_alpha", title="Warm synth", session_mode="planning", planning_config=self._three_agent_config())
        seen_prompts: dict[str, str] = {}

        def responder(ctx: dict) -> dict:
            pid = ctx["participant"]["id"]
            phase = ctx["phase"]
            seen_prompts[f"{phase}:{ctx['round']}:{pid}"] = ctx["prompt"]
            sid = f"cli_real_{pid}_99"
            if phase == "opening":
                return {"ok": True, "reply": "Arch v1.\n[VERDICT: REVISE]", "session_id": sid, "model": ctx["model"]}
            if phase == "debate":
                return {"ok": True, "reply": f"{pid} agrees.\n[VERDICT: AGREE]", "session_id": sid, "model": ctx["model"]}
            return {"ok": True, "reply": "## Final Plan\nDone.", "session_id": sid, "model": ctx["model"]}

        res = self.chat.send_message(
            conversation_id=conv["id"],
            content="Test warm synth",
            mode="planning",
            planning_config={
                "participants": self._three_agent_config()["participants"][:2],
            },
            planning_responder=responder,
        )
        self.assertTrue(res["ok"])
        synth_prompt = seen_prompts.get("synthesis:1:agent_1", "")
        self.assertIn("agent_2 agrees.", synth_prompt)
        self.assertNotIn("## Compiled Project & Thread Context", synth_prompt)

    def test_14_on_demand_execute_plan_runs_review_loop_without_redebating(self) -> None:
        conv = self.chat.create_conversation(project_id="proj_alpha", title="Plan then exec", session_mode="planning")
        cfg = {
            "team_mode": "custom",
            "auto_execute": False,
            "participants": self._three_agent_config()["participants"][:2],
        }
        plan_calls: list[str] = []

        def plan_resp(ctx: dict) -> dict:
            plan_calls.append(ctx["phase"])
            if ctx["phase"] == "opening":
                return {"ok": True, "reply": "Prop.\n[VERDICT: REVISE]", "model": ctx["model"]}
            if ctx["phase"] == "debate":
                return {"ok": True, "reply": "OK.\n[VERDICT: AGREE]", "model": ctx["model"]}
            return {"ok": True, "reply": "## Final Plan\n1. Update `app.py`.", "model": ctx["model"]}

        r1 = self.chat.send_message(
            conversation_id=conv["id"],
            content="Cập nhật app.py",
            mode="planning",
            planning_config=cfg,
            planning_responder=plan_resp,
        )
        self.assertTrue(r1["ok"])
        self.assertEqual(plan_calls, ["opening", "debate", "synthesis"])
        plan_msg_id = r1["final_plan_message"]["id"]
        plan_turn_id = r1["planning_turn_id"]
        humans_before = sum(1 for m in self.chat.get_conversation_detail(conv["id"])["messages"] if m["sender"] == "human")

        # Execute the approved plan on demand (skips debate, runs execution + exec_review, preserves auto_execute=False)
        exec_calls: list[tuple[str, bool, str]] = []

        def exec_resp(ctx: dict) -> dict:
            exec_calls.append((ctx["phase"], bool(ctx["readonly"]), str(ctx["execution_mode"])))
            if ctx["phase"] == "execution":
                self.assertIn("Update `app.py`", ctx["prompt"])
                return {"ok": True, "reply": "Updated app.py & tests pass.", "model": ctx["model"]}
            return {"ok": True, "reply": "Verified OK.\n[REVIEW_VERDICT: PASS]", "model": ctx["model"]}

        r2 = self.chat.send_message(
            conversation_id=conv["id"],
            content="Cập nhật app.py",
            mode="planning",
            planning_config={**cfg, "execute_plan_message_id": plan_msg_id},
            planning_responder=exec_resp,
            execution_responder=exec_resp,
        )
        self.assertTrue(r2["ok"])
        self.assertTrue(r2["verified_ok"])
        self.assertEqual(r2["outcome"], "executed_verified")
        self.assertEqual(r2["planning_turn_id"], plan_turn_id)
        self.assertEqual(exec_calls, [("execution", False, "auto"), ("exec_review", True, "review")])

        det = self.chat.get_conversation_detail(conv["id"])
        humans_after = sum(1 for m in det["messages"] if m["sender"] == "human")
        self.assertEqual(humans_after, humans_before)
        # Persisted conversation planning_config must stay auto_execute=False and omit transient execute_plan_message_id
        self.assertFalse(det["conversation"]["planning_config"]["auto_execute"])
        self.assertNotIn("execute_plan_message_id", det["conversation"]["planning_config"])

        # Missing plan ID rejected cleanly
        with self.assertRaises(ValueError):
            self.chat.send_message(
                conversation_id=conv["id"],
                content="nope",
                mode="planning",
                planning_config={**cfg, "execute_plan_message_id": "msg_does_not_exist"},
                planning_responder=exec_resp,
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
