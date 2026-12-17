#!/usr/bin/env python3
"""Standalone P1 reliability regression tests for dashboard/control_plane/planning_chat.py.

Covers:
  1. Zero synthetic `plan_*` / `sess_*` session IDs persisted; existing real CLI session +
     `last_used_at` preserved for AC-14 reconstruction; minimal mock fallback & warm resume.
  2. Adapter-aware read-only tool guard across all read-only prompts (`agy_local`/`claude_local`
     forbid shell command tools vs `codex_local` read-only sandbox inspection; execution prompt
     remains unaffected).
  3. Native-session matrix: `supports_native_resume=False`, `sess_*` rejection, legacy DB `plan_*`
     rejection on follow-up chat, empty Round-2 `session_id` preserving Round-1 valid native
     session for synthesis, and `failover_from` metadata not polluting participant sessions.
  4. Cooldown guardrails (Part B & Part C): active gateway/model cooldowns NEVER break Critic
     independence, NEVER replace a participant's configured/mandatory adapter or model, NEVER
     collapse Architect and Critic onto the same adapter/model, and NEVER forge a `consensus`
     outcome when a required participant fails.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

SF_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(SF_ROOT / "dashboard"), str(SF_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from control_plane import gateway_cooldowns  # noqa: E402
from control_plane.chat_service import ChatService  # noqa: E402
from control_plane.context_compiler import ContextCompiler  # noqa: E402
from control_plane.db import ControlPlaneDB  # noqa: E402
from control_plane.governance_store import GovernanceStore  # noqa: E402
from control_plane.planning_chat import (  # noqa: E402
    build_clarification_prompt,
    build_exec_review_prompt,
    build_execution_prompt,
    build_opening_prompt,
    build_sequential_turn_prompt,
    build_synthesis_prompt,
    run_planning_discussion,
)
from control_plane.storage_guard import wd_temp_root  # noqa: E402
from test_control_plane_cp1 import _make_test_guard  # noqa: E402
from test_control_plane_phase2 import _init_sample_git_project  # noqa: E402


def _future_iso(seconds: int = 300) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class TestPlanningChatReliabilityP1(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_plan_rel_p1_", dir=wd_temp_root())
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()
        self.gov = GovernanceStore(self.db)
        self.chat = ChatService(self.db, self.gov, ContextCompiler())

        for aid, cli_ver, binary, ro, resume in (
            ("agy_local", "1.0.0", "/usr/local/bin/agy", True, True),
            ("codex_local", "1.0.0", "/usr/local/bin/codex", True, True),
            ("custom_api_9router", "http-openai", "http://127.0.0.1:20128/v1", False, False),
            ("no_ro_adapter", "1.0.0", "/usr/local/bin/noro", False, True),
        ):
            self.db.upsert_adapter_capability(
                aid,
                cli_version=cli_ver,
                binary_path=binary,
                supports_streaming=True,
                supports_cancellation=True,
                supports_native_resume=resume,
                supports_readonly=ro,
                supports_structured_out=True,
                supports_usage_metrics=True,
                verification_status="verified",
                production_enabled=True,
            )

        self.proj_dir = self.vol / "projects" / "products" / "beta"
        _init_sample_git_project(self.proj_dir)
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO projects_ref(project_id, slug, display_name, canonical_path, status, updated_at)
                VALUES ('proj_beta', 'beta', 'beta', ?, 'active', '2026-12-01T00:00:00Z')
                """,
                (str(self.proj_dir),),
            )

    def tearDown(self) -> None:
        self.db.close_all_connections()
        self._tmp.cleanup()

    def _set_cooldown(
        self, scope: str, adapter_id: str, model_id: str = "", *, reason: str = "quota_exhausted", seconds: int = 300,
    ) -> None:
        with self.db.transaction() as conn:
            gateway_cooldowns.write_cooldown(
                conn,
                (scope, adapter_id, model_id),
                reason=reason,
                failure_kind="quota_exhausted",
                expires_at=_future_iso(seconds),
            )

    def _two_agent_cfg(self, **extra) -> dict:
        return {
            "participants": [
                {
                    "id": "a1",
                    "name": "Architect",
                    "role": "architect",
                    "adapter_id": "agy_local",
                    "model": "gemini-4-carbon-high",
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
            **extra,
        }

    def test_01_no_synthetic_plan_session_and_ac14_preservation(self) -> None:
        conv = self.chat.create_conversation(project_id="proj_beta", title="Session safety", session_mode="planning")
        cid = conv["id"]
        old_ts = "2026-12-01T00:00:00.000000Z"
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO conversation_adapter_sessions(
                    conversation_id, adapter_id, native_session_id, context_digest, last_used_at
                ) VALUES (?, 'agy_local', 'real-agy-uuid-999', 'old-digest', ?)
                """,
                (cid, old_ts),
            )

        def responder(ctx: dict) -> dict:
            if ctx["phase"] == "opening":
                return {"ok": True, "reply": "Plan A.\n[VERDICT: REVISE]", "model": ctx["model"], "session_id": "real-plan-sid-1"}
            if ctx["phase"] == "debate":
                return {"ok": True, "reply": "Agree.\n[VERDICT: AGREE]", "model": ctx["model"], "session_id": "real-plan-sid-2"}
            return {"ok": True, "reply": "## Final Consensus Plan\nDone.", "model": ctx["model"]}

        res = self.chat.send_planning_message(
            conversation_id=cid,
            content="Harden planning sessions",
            planning_config=self._two_agent_cfg(),
            agent_responder=responder,
        )
        self.assertTrue(res["ok"])

        det = self.chat.get_conversation_detail(cid)
        assert det is not None
        by_aid = {s["adapter_id"]: s for s in det["adapter_sessions"]}
        for aid, row in by_aid.items():
            sid = str(row.get("native_session_id") or "")
            self.assertFalse(sid.startswith("plan_"), f"Synthetic plan_* persisted for {aid}: {sid}")
            self.assertFalse(sid.startswith("sess_"), f"Synthetic sess_* persisted for {aid}: {sid}")

        # Existing real CLI session + last_used_at MUST remain untouched for AC-14
        self.assertEqual(by_aid["agy_local"]["native_session_id"], "real-agy-uuid-999")
        self.assertEqual(by_aid["agy_local"]["last_used_at"], old_ts)
        # Newly touched codex_local must NOT get a synthetic plan_* ID
        self.assertEqual(by_aid["codex_local"]["native_session_id"], "")

        # AC-14 follow-up turn on agy_local must see newer planning messages and reconstruct context
        qa_seen: list[dict] = []

        def qa_responder(ctx: dict) -> dict:
            qa_seen.append(ctx)
            return {"ok": True, "reply": "Reconstructed OK", "model": "gemini-4-carbon-high", "session_id": "real-agy-uuid-1000"}

        qa_res = self.chat.send_message(
            conversation_id=cid,
            content="Summarize the plan",
            mode="review",
            adapter_override="agy_local",
            qa_responder=qa_responder,
        )
        self.assertEqual(qa_res["context_mode"], "context_compiler_reconstructed")
        self.assertEqual(qa_seen[0]["native_session_id"], "")

    def test_02_minimal_mock_fallback_and_warm_resume_without_supports_native_resume(self) -> None:
        # Minimal mock chat_service lacking `_insert_adapter_session_if_absent` and omitting `supports_native_resume`
        sessions: dict[str, dict] = {
            "agy_local": {"adapter_id": "agy_local", "native_session_id": "real-existing-1", "last_used_at": "2026-12-01T00:00:00Z"}
        }
        upserts: list[dict] = []
        msgs: list[dict] = []

        class MockChat:
            db = SimpleNamespace(
                get_project_by_id=lambda _pid: {"project_id": "p1", "slug": "beta", "canonical_path": str(self.proj_dir)},
                list_adapter_capabilities=lambda: [
                    {"adapter_id": "agy_local", "production_enabled": 1},
                    {"adapter_id": "codex_local", "production_enabled": 1},
                ],
            )
            gov = SimpleNamespace(get_or_create_project_policy=lambda _pid: {"allowed_adapters": ["agy_local", "codex_local"]})
            compiler = SimpleNamespace(
                compile_context=lambda **_kw: {"prompt_context": "ctx", "context_digest": "d1", "context_tokens_est": 50}
            )

            def get_conversation_detail(self, _cid: str) -> dict:
                return {"conversation": {"id": "c1", "project_id": "p1", "status": "active", "title": "T"}, "messages": list(msgs)}

            def update_conversation_planning_config(self, *_a, **_kw) -> None:
                pass

            def rename_conversation(self, *_a, **_kw) -> None:
                pass

            def append_message(self, **kw) -> dict:
                m = {"id": len(msgs) + 1, **kw}
                msgs.append(m)
                return m

            def _get_adapter_session(self, *, conversation_id: str, adapter_id: str):
                return sessions.get(adapter_id)

            def _upsert_adapter_session(self, *, conversation_id: str, adapter_id: str, native_session_id: str, context_digest: str):
                row = {"adapter_id": adapter_id, "native_session_id": native_session_id, "context_digest": context_digest}
                upserts.append(row)
                sessions[adapter_id] = row
                return row

        seen_r2_sids: list[str] = []

        def responder(ctx: dict) -> dict:
            pid = ctx["participant"]["id"]
            if ctx["phase"] == "synthesis":
                return {"ok": True, "reply": "## Final Plan", "model": ctx["model"]}
            if ctx["round"] == 1:
                if pid == "a1":
                    return {"ok": True, "reply": "Open.\n[VERDICT: REVISE]", "model": ctx["model"], "session_id": "real-a1-sid"}
                return {"ok": True, "reply": "Critique.\n[VERDICT: REVISE]", "model": ctx["model"], "session_id": "plan_codex_local_bad"}
            seen_r2_sids.append(f"{pid}:{ctx['session_id']}")
            if ctx["round"] == 2 and pid == "a1":
                return {"ok": True, "reply": "Refine.\n[VERDICT: REVISE]", "model": ctx["model"]}
            return {"ok": True, "reply": "Agree.\n[VERDICT: AGREE]", "model": ctx["model"]}

        res = run_planning_discussion(
            chat_service=MockChat(),
            conversation_id="c1",
            content="Check warm resume",
            planning_config=self._two_agent_cfg(),
            agent_responder=responder,
        )
        self.assertTrue(res["ok"])
        # Warm real session propagated to Round 2 despite omitted `supports_native_resume`
        self.assertIn("a1:real-a1-sid", seen_r2_sids)
        # Synthetic plan_* session MUST NOT be propagated to Round 2
        self.assertIn("a2:", seen_r2_sids)
        # Existing agy_local session NOT overwritten; codex_local inserted with empty native_session_id
        self.assertEqual(sessions["agy_local"]["native_session_id"], "real-existing-1")
        self.assertEqual(len(upserts), 1)
        self.assertEqual(upserts[0]["adapter_id"], "codex_local")
        self.assertEqual(upserts[0]["native_session_id"], "")

    def test_03_adapter_aware_readonly_tool_guard_across_all_prompts(self) -> None:
        agy_p = {"id": "a1", "name": "Architect", "role": "architect", "persona": "Arch", "adapter_id": "agy_local", "model": "gemini-4-carbon-high"}
        claude_p = {**agy_p, "id": "a3", "adapter_id": "claude_local", "model": "claude-sonnet"}
        codex_p = {"id": "a2", "name": "Critic", "role": "critic", "persona": "Crit", "adapter_id": "codex_local", "model": "gpt-6.3-astra"}
        entries = [{"participant": agy_p, "phase": "opening", "round": 1, "content": "Prop 1"}]

        for p in (agy_p, claude_p):
            p_open = build_opening_prompt(project_slug="beta", feature_id=None, participant=p, all_participants=[p, codex_p], compiled_prompt_context="ctx", user_goal="goal")
            p_seq = build_sequential_turn_prompt(project_slug="beta", feature_id=None, participant=p, all_participants=[p, codex_p], round_num=1, max_rounds=3, compiled_prompt_context="ctx", user_goal="goal", prior_entries=entries)
            p_syn = build_synthesis_prompt(project_slug="beta", feature_id=None, lead=p, compiled_prompt_context="ctx", user_goal="goal", all_entries=entries)
            p_clar = build_clarification_prompt(project_slug="beta", feature_id=None, lead=p, compiled_prompt_context="ctx", user_goal="goal", all_entries=entries)
            p_rev = build_exec_review_prompt(project_slug="beta", feature_id=None, reviewer=p, executor=codex_p, user_goal="goal", final_plan_text="plan", exec_report_text="done", workspace_evidence_md="diff", cycle=1, max_cycles=2)

            for text in (p_open, p_seq, p_syn, p_clar, p_rev):
                self.assertIn("run_command", text)
                self.assertIn("bash", text)
                self.assertIn("read_file", text)
                self.assertIn("DO NOT invoke shell/terminal command tools", text)
            self.assertIn("do NOT execute shell test commands", p_rev)

        # Preserve codex_local's own read-only sandbox policy and required headings/markers
        codex_open = build_opening_prompt(project_slug="beta", feature_id=None, participant=codex_p, all_participants=[agy_p, codex_p], compiled_prompt_context="ctx", user_goal="goal")
        self.assertIn("Read-only sandbox inspection is allowed", codex_open)
        self.assertIn("NEVER run mutating, build, or test-runner commands", codex_open)
        self.assertNotIn("DO NOT invoke shell/terminal command tools", codex_open)
        self.assertIn("Opening Proposal", codex_open)
        self.assertIn("3–5 targeted source files", codex_open)
        self.assertIn("Nhu cầu người dùng", codex_open)
        self.assertIn("Logic kỹ thuật", codex_open)

        # Full-permission execution prompt MUST NOT forbid shell commands
        p_exec = build_execution_prompt(
            project_slug="beta",
            feature_id=None,
            executor=agy_p,
            compiled_prompt_context="ctx",
            user_goal="goal",
            final_plan_text="plan",
            permission_mode="turbo",
        )
        self.assertNotIn("DO NOT invoke shell/terminal command tools", p_exec)

        # Round 2+ delta prompt also carries adapter-aware tool guard
        conv = self.chat.create_conversation(project_id="proj_beta", title="Delta guard", session_mode="planning")
        r2_prompts: dict[str, str] = {}

        def delta_responder(ctx: dict) -> dict:
            pid = ctx["participant"]["id"]
            if ctx["phase"] == "synthesis":
                return {"ok": True, "reply": "## Final Consensus Plan", "model": ctx["model"]}
            if ctx["round"] == 1:
                return {"ok": True, "reply": f"{pid} r1.\n[VERDICT: REVISE]", "model": ctx["model"], "session_id": f"real-{pid}-1"}
            r2_prompts[pid] = ctx["prompt"]
            if ctx["round"] == 2 and pid == "a1":
                return {"ok": True, "reply": f"{pid} refine.\n[VERDICT: REVISE]", "model": ctx["model"], "session_id": f"real-{pid}-1"}
            return {"ok": True, "reply": f"{pid} agree.\n[VERDICT: AGREE]", "model": ctx["model"], "session_id": f"real-{pid}-1"}

        self.chat.send_planning_message(
            conversation_id=conv["id"],
            content="Check delta guard",
            planning_config=self._two_agent_cfg(),
            agent_responder=delta_responder,
        )
        self.assertIn("Ý kiến mới từ đồng đội", r2_prompts["a1"])
        self.assertIn("DO NOT invoke shell/terminal command tools", r2_prompts["a1"])
        self.assertIn("Read-only sandbox inspection is allowed", r2_prompts["a2"])
        self.assertNotIn("DO NOT invoke shell/terminal command tools", r2_prompts["a2"])

    def test_04_non_resume_adapter_sess_prefix_legacy_db_failover_meta_and_empty_sid(self) -> None:
        conv = self.chat.create_conversation(project_id="proj_beta", title="Session matrix", session_mode="planning")
        cid = conv["id"]
        # Seed legacy DB row with old synthetic plan_* ID for codex_local to ensure safe handling
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO conversation_adapter_sessions(
                    conversation_id, adapter_id, native_session_id, context_digest, last_used_at
                ) VALUES (?, 'codex_local', 'plan_codex_local_legacy_123', 'old-d', '2026-11-01T00:00:00.000000Z')
                """,
                (cid,),
            )

        cfg_mixed = {
            "participants": [
                {"id": "a1", "name": "Architect", "role": "architect", "adapter_id": "agy_local", "model": "gemini-4-carbon-high", "is_lead": True},
                {"id": "a2", "name": "Critic", "role": "critic", "adapter_id": "custom_api_9router", "model": "cx/gpt-6.3-astra", "is_lead": False},
                {"id": "a3", "name": "Pragmatist", "role": "pragmatist", "adapter_id": "codex_local", "model": "gpt-6.3-astra", "is_lead": False},
            ],
            "max_rounds": 3,
        }
        seen_calls: list[dict] = []

        def matrix_responder(ctx: dict) -> dict:
            pid = ctx["participant"]["id"]
            seen_calls.append({
                "pid": pid,
                "phase": ctx["phase"],
                "round": ctx["round"],
                "aid": ctx["adapter_id"],
                "model": ctx["model"],
                "sid": ctx["session_id"],
                "prompt": ctx["prompt"],
            })
            if ctx["phase"] == "synthesis":
                return {"ok": True, "reply": "## Final Consensus Plan", "model": ctx["model"]}
            if ctx["round"] == 1:
                if pid == "a1":
                    return {"ok": True, "reply": "Open.\n[VERDICT: REVISE]", "model": ctx["model"], "session_id": "real-agy-sid-1"}
                if pid == "a2":
                    # Non-resume adapter returns a session_id; MUST NOT be cached or forwarded
                    return {"ok": True, "reply": "Critique.\n[VERDICT: REVISE]", "model": ctx["model"], "session_id": "http-ephemeral-99"}
                # Synthetic sess_* returned by a3; MUST NOT be cached or forwarded
                return {"ok": True, "reply": "Prag.\n[VERDICT: REVISE]", "model": ctx["model"], "session_id": "sess_codex_local_fake"}
            # Round 2: a1 revises (returning NO new session_id -> must preserve real-agy-sid-1 for synthesis!),
            # forcing both a2 and a3 to run in Round 2 and agree
            if ctx["round"] == 2 and pid == "a1":
                return {"ok": True, "reply": "Refined.\n[VERDICT: REVISE]", "model": ctx["model"], "session_id": ""}
            if ctx["round"] == 2 and pid == "a3":
                # Responder-reported failover_from MUST NOT poison participant session slot
                return {
                    "ok": True,
                    "reply": "Agree.\n[VERDICT: AGREE]",
                    "model": ctx["model"],
                    "session_id": "ephemeral-failover-sid",
                    "metadata": {"failover_from": "codex_local"},
                }
            return {"ok": True, "reply": "Agree.\n[VERDICT: AGREE]", "model": ctx["model"], "session_id": ""}

        res = self.chat.send_planning_message(
            conversation_id=cid,
            content="Test session edge cases",
            planning_config=cfg_mixed,
            agent_responder=matrix_responder,
        )
        self.assertTrue(res["ok"])
        a1_r2 = next(c for c in seen_calls if c["pid"] == "a1" and c["round"] == 2 and c["phase"] == "debate")
        a1_syn = next(c for c in seen_calls if c["pid"] == "a1" and c["phase"] == "synthesis")
        a2_r2 = next(c for c in seen_calls if c["pid"] == "a2" and c["round"] == 2)
        a3_r2 = next(c for c in seen_calls if c["pid"] == "a3" and c["round"] == 2)
        # a1 valid native session resumed in Round 2 AND preserved for synthesis when Round 2 returned ""
        self.assertEqual(a1_r2["sid"], "real-agy-sid-1")
        self.assertEqual(a1_syn["sid"], "real-agy-sid-1")
        # a2 (supports_native_resume=False) NEVER forwards session_id and ALWAYS gets full prompt
        self.assertEqual(a2_r2["sid"], "")
        self.assertIn("Sequential Critique", a2_r2["prompt"])
        # a3 (returned sess_*) NEVER forwards synthetic session_id and gets full prompt
        self.assertEqual(a3_r2["sid"], "")
        self.assertIn("Sequential Critique", a3_r2["prompt"])

        # Follow-up standard chat on codex_local MUST reject legacy plan_* row and reconstruct context
        qa_calls: list[dict] = []
        qa_res = self.chat.send_message(
            conversation_id=cid,
            content="Follow up on codex",
            mode="review",
            adapter_override="codex_local",
            qa_responder=lambda c: (qa_calls.append(c) or {"ok": True, "reply": "OK", "native_session_id": "real-codex-new"}),
        )
        self.assertEqual(qa_res["context_mode"], "context_compiler_reconstructed")
        self.assertEqual(qa_calls[0]["native_session_id"], "")

    def test_05_cooldown_part_b_preserves_critic_independence_and_mandatory_models(self) -> None:
        # Part B regression: when agy_local or codex_local has active gateway/model cooldowns,
        # planning_chat MUST NOT reroute Architect onto Critic's adapter/model, MUST NOT swap
        # Critic off its configured mandatory model, and MUST NOT forge a 2-agent consensus
        # when a cooled participant fails.
        self.gov.update_project_policy("proj_beta", {"allowed_adapters": ["agy_local", "no_ro_adapter", "codex_local"]})
        self._set_cooldown("gateway", "agy_local", "", reason="agy_gateway_429")
        self._set_cooldown("model", "agy_local", "gemini-4-carbon-high", reason="carbon_rate_limit")

        for mode in ("sequential", "parallel_opening"):
            conv = self.chat.create_conversation(project_id="proj_beta", title=f"Part B {mode}", session_mode="planning")
            calls: list[dict] = []

            def responder_agy_fails(ctx: dict) -> dict:
                calls.append({
                    "pid": ctx["participant"]["id"],
                    "role": ctx["participant"]["role"],
                    "aid": ctx["adapter_id"],
                    "model": ctx["model"],
                    "phase": ctx["phase"],
                })
                if ctx["adapter_id"] == "agy_local":
                    return {"ok": False, "error": "429 agy_gateway_429", "reply": "Rate limited", "model": ctx["model"]}
                if ctx["phase"] == "synthesis":
                    return {"ok": True, "reply": "## Solo Fallback Plan", "model": ctx["model"]}
                return {"ok": True, "reply": "Critic proposal.\n[VERDICT: REVISE]", "model": ctx["model"]}

            res = self.chat.send_planning_message(
                conversation_id=conv["id"],
                content="Preserve Critic independence under agy cooldown",
                planning_config=self._two_agent_cfg(execution_mode=mode),
                agent_responder=responder_agy_fails,
            )

            a1_calls = [c for c in calls if c["pid"] == "a1"]
            a2_calls = [c for c in calls if c["pid"] == "a2"]
            self.assertTrue(a1_calls)
            self.assertTrue(a2_calls)
            # Architect MUST remain on its configured agy_local/gemini-4-carbon-high (never collapsed onto codex_local)
            for c in a1_calls:
                self.assertEqual(c["aid"], "agy_local")
                self.assertEqual(c["model"], "gemini-4-carbon-high")
            # Critic MUST remain on its configured codex_local/gpt-6.3-astra
            for c in a2_calls:
                self.assertEqual(c["aid"], "codex_local")
                self.assertEqual(c["model"], "gpt-6.3-astra")
            # Existing error-handling semantics preserved: NOT consensus!
            self.assertEqual(res["outcome"], "solo_fallback")
            self.assertFalse(res["reached_consensus"])

        # Sub-case B2: Critic gateway cooled & fails with auto_execute=True -> Critic stays on
        # codex_local/gpt-6.3-astra (never substituted with agy_local), consensus is NOT reached,
        # and auto-execution is NOT triggered.
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM gateway_cooldowns")
        self.gov.update_project_policy("proj_beta", {"allowed_adapters": ["agy_local", "codex_local", "custom_api_9router"]})
        self._set_cooldown("gateway", "codex_local", "", reason="codex_429")
        conv_critic = self.chat.create_conversation(project_id="proj_beta", title="Part B2 Critic cooled", session_mode="planning")
        critic_calls: list[dict] = []
        exec_called = False

        def responder_critic_fails(ctx: dict) -> dict:
            nonlocal exec_called
            if ctx["phase"] == "execution":
                exec_called = True
            critic_calls.append({"pid": ctx["participant"]["id"], "aid": ctx["adapter_id"], "model": ctx["model"], "phase": ctx["phase"]})
            if ctx["participant"]["role"] == "critic":
                return {"ok": False, "error": "429 codex_429", "reply": "Critic gateway cooled", "model": ctx["model"]}
            if ctx["phase"] == "synthesis":
                return {"ok": True, "reply": "## Solo Fallback Plan", "model": ctx["model"]}
            return {"ok": True, "reply": "Architect opening.\n[VERDICT: REVISE]", "model": ctx["model"]}

        res_critic = self.chat.send_planning_message(
            conversation_id=conv_critic["id"],
            content="Do not bypass Critic cooldown",
            planning_config=self._two_agent_cfg(auto_execute=True),
            agent_responder=responder_critic_fails,
        )
        for c in critic_calls:
            if c["pid"] == "a1":
                self.assertEqual((c["aid"], c["model"]), ("agy_local", "gemini-4-carbon-high"))
            elif c["pid"] == "a2":
                self.assertEqual((c["aid"], c["model"]), ("codex_local", "gpt-6.3-astra"))
        self.assertEqual(res_critic["outcome"], "solo_fallback")
        self.assertFalse(res_critic["reached_consensus"])
        self.assertFalse(res_critic["verified_ok"])
        self.assertFalse(exec_called)

    def test_06_cooldown_part_c_mid_debate_never_collapses_roles_or_forges_consensus(self) -> None:
        # Part C regression: when both agy_local and codex_local enter cooldown mid-debate
        # (before Round 2) and custom_api_9router is allowed in policy, planning_chat MUST NOT
        # silently collapse both Architect and Critic onto custom_api_9router/cx/gpt-6.3-astra
        # or manufacture a passing consensus result.
        self.gov.update_project_policy("proj_beta", {"allowed_adapters": ["agy_local", "codex_local", "custom_api_9router"]})

        # Sub-case C1: both cooled adapters fail in Round 2 -> outcome='failed', ok=False
        conv_c1 = self.chat.create_conversation(project_id="proj_beta", title="Part C1 both cooled R2", session_mode="planning")
        r2_calls_c1: list[dict] = []

        def resp_c1(ctx: dict) -> dict:
            pid = ctx["participant"]["id"]
            if ctx["round"] == 1:
                if pid == "a2":
                    self._set_cooldown("gateway", "agy_local", "", reason="agy_r2_429")
                    self._set_cooldown("gateway", "codex_local", "", reason="codex_r2_429")
                return {"ok": True, "reply": f"{pid} r1.\n[VERDICT: REVISE]", "model": ctx["model"], "session_id": f"real-{pid}-warm"}
            r2_calls_c1.append({"pid": pid, "aid": ctx["adapter_id"], "model": ctx["model"], "sid": ctx["session_id"]})
            return {"ok": False, "error": f"429 {ctx['adapter_id']} cooled", "reply": "Cooled", "model": ctx["model"]}

        res_c1 = self.chat.send_planning_message(
            conversation_id=conv_c1["id"],
            content="Mid-debate dual cooldown",
            planning_config=self._two_agent_cfg(),
            agent_responder=resp_c1,
        )
        self.assertFalse(res_c1["ok"])
        self.assertEqual(res_c1["outcome"], "failed")
        self.assertEqual(len(r2_calls_c1), 2)
        by_pid_c1 = {c["pid"]: c for c in r2_calls_c1}
        # Roles remain strictly on their distinct configured adapters & models (never collapsed to 9router)
        self.assertEqual((by_pid_c1["a1"]["aid"], by_pid_c1["a1"]["model"]), ("agy_local", "gemini-4-carbon-high"))
        self.assertEqual((by_pid_c1["a2"]["aid"], by_pid_c1["a2"]["model"]), ("codex_local", "gpt-6.3-astra"))
        self.assertNotEqual((by_pid_c1["a1"]["aid"], by_pid_c1["a1"]["model"]), (by_pid_c1["a2"]["aid"], by_pid_c1["a2"]["model"]))

        # Sub-case C2: Critic enters cooldown before Round 2 and fails while Architect agrees ->
        # Architect & Critic stay distinct, Critic is not substituted, outcome is solo_fallback (NOT consensus)
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM gateway_cooldowns")
        conv_c2 = self.chat.create_conversation(project_id="proj_beta", title="Part C2 critic cooled R2", session_mode="planning")
        r2_calls_c2: list[dict] = []

        def resp_c2(ctx: dict) -> dict:
            pid = ctx["participant"]["id"]
            if ctx["phase"] == "synthesis":
                return {"ok": True, "reply": "## Fallback Plan", "model": ctx["model"]}
            if ctx["round"] == 1:
                if pid == "a2":
                    self._set_cooldown("gateway", "codex_local", "", reason="codex_r2_429")
                return {"ok": True, "reply": f"{pid} r1.\n[VERDICT: REVISE]", "model": ctx["model"], "session_id": f"real-{pid}-warm"}
            r2_calls_c2.append({"pid": pid, "aid": ctx["adapter_id"], "model": ctx["model"], "sid": ctx["session_id"]})
            if pid == "a2":
                return {"ok": False, "error": "429 codex_r2_429", "reply": "Critic cooled", "model": ctx["model"]}
            return {"ok": True, "reply": "Architect revision.\n[VERDICT: REVISE]", "model": ctx["model"]}

        res_c2 = self.chat.send_planning_message(
            conversation_id=conv_c2["id"],
            content="Mid-debate Critic cooldown",
            planning_config=self._two_agent_cfg(),
            agent_responder=resp_c2,
        )
        by_pid_c2 = {c["pid"]: c for c in r2_calls_c2}
        self.assertEqual((by_pid_c2["a1"]["aid"], by_pid_c2["a1"]["model"]), ("agy_local", "gemini-4-carbon-high"))
        self.assertEqual((by_pid_c2["a2"]["aid"], by_pid_c2["a2"]["model"]), ("codex_local", "gpt-6.3-astra"))
        self.assertEqual(res_c2["outcome"], "solo_fallback")
        self.assertFalse(res_c2["reached_consensus"])


if __name__ == "__main__":
    unittest.main()
