#!/usr/bin/env python3
"""Standalone regression tests for '(default)' model placeholder normalization
in planning_chat.py and chat_service.py (Slice A).
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

SF_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(SF_ROOT / "dashboard"), str(SF_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from control_plane.planning_chat import (  # noqa: E402
    normalize_model_name,
    normalize_planning_config,
    resolve_effective_model,
)
from control_plane.runtime import ControlPlaneRuntime  # noqa: E402
from control_plane.storage_guard import wd_temp_root  # noqa: E402
from test_control_plane_cp1 import _make_test_guard  # noqa: E402
from test_control_plane_phase2 import _init_sample_git_project  # noqa: E402


class TestPlanningAndChatModelNormalization(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_model_norm_", dir=wd_temp_root())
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

        self.proj_dir = self.vol / "projects" / "products" / "alpha"
        _init_sample_git_project(self.proj_dir)
        with self.cp.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO projects_ref(project_id, slug, display_name, canonical_path, status, updated_at)
                VALUES ('proj_alpha', 'alpha', 'alpha', ?, 'active', '2026-12-01T00:00:00Z')
                """,
                (str(self.proj_dir),),
            )

    def tearDown(self) -> None:
        self.cp.shutdown()
        self._tmp.cleanup()

    def test_01_normalize_model_name_exact_placeholder_and_valid_preservation(self) -> None:
        self.assertEqual(normalize_model_name("(default)"), "")
        self.assertEqual(normalize_model_name(" (DeFaUlT) "), "")
        self.assertEqual(normalize_model_name("   (DEFAULT)\t\n"), "")
        self.assertEqual(normalize_model_name(""), "")
        self.assertEqual(normalize_model_name(None), "")
        self.assertEqual(normalize_model_name("   "), "")

        # Preserve exact casing, length bounds, and non-placeholder names
        self.assertEqual(normalize_model_name("  Gemini-4-Neon-High  "), "Gemini-4-Neon-High")
        self.assertEqual(normalize_model_name("default"), "default")
        self.assertEqual(normalize_model_name("(default)-custom"), "(default)-custom")
        long_model = "M" * 150
        self.assertEqual(len(normalize_model_name(long_model, max_len=120)), 120)
        self.assertEqual(normalize_model_name(long_model), long_model)

        # Normalize each candidate before fallback
        self.assertEqual(resolve_effective_model("(default)", "Gemini-4-Neon-High", max_len=120), "Gemini-4-Neon-High")
        self.assertEqual(resolve_effective_model(" (DeFaUlT) ", " (DEFAULT) ", max_len=120), "")
        self.assertEqual(resolve_effective_model("gpt-6.3-astra", "gpt-6-astra", max_len=120), "gpt-6.3-astra")

    def test_02_normalize_planning_config_and_conversation_persistence_boundaries(self) -> None:
        verified = self.cp.db.list_adapter_capabilities()
        raw_cfg = {
            "participants": [
                {"id": "a1", "adapter_id": "agy_local", "role": "architect", "model": "(default)", "is_lead": True},
                {"id": "a2", "adapter_id": "codex_local", "role": "critic", "model": " (DeFaUlT) "},
                {"id": "a3", "adapter_id": "agy_local", "role": "pragmatist", "model": "Gemini-4-Neon-High"},
            ],
            "executor": {"participant_id": "", "adapter_id": "codex_local", "model": " (DEFAULT) ", "name": "Exec"},
        }
        norm = normalize_planning_config(raw_cfg, verified_adapters=verified)
        self.assertEqual([p["model"] for p in norm["participants"]], ["", "", "Gemini-4-Neon-High"])
        self.assertEqual(norm["executor"]["model"], "")
        self.assertEqual(norm["distinct_model_count"], 3)

        # Direct create_conversation & update_conversation_planning_config also sanitize without mutating caller dict
        conv = self.cp.chat.create_conversation(
            project_id="proj_alpha",
            title="Model boundary test",
            session_mode="planning",
            planning_config=raw_cfg,
        )
        self.assertEqual(raw_cfg["participants"][0]["model"], "(default)")
        self.assertEqual(conv["planning_config"]["participants"][0]["model"], "")
        self.assertEqual(conv["planning_config"]["participants"][1]["model"], "")
        self.assertEqual(conv["planning_config"]["participants"][2]["model"], "Gemini-4-Neon-High")
        self.assertEqual(conv["planning_config"]["executor"]["model"], "")

        updated = self.cp.chat.update_conversation_planning_config(
            conv["id"],
            planning_config={
                "participants": [
                    {"id": "a1", "adapter_id": "agy_local", "model": " (DeFaUlT) "},
                    {"id": "a2", "adapter_id": "codex_local", "model": "GPT-6.3-Astra"},
                ],
                "executor": {"adapter_id": "agy_local", "model": "(default)"},
            },
        )
        self.assertIsNotNone(updated)
        self.assertEqual(updated["planning_config"]["participants"][0]["model"], "")
        self.assertEqual(updated["planning_config"]["participants"][1]["model"], "GPT-6.3-Astra")
        self.assertEqual(updated["planning_config"]["executor"]["model"], "")

    def test_03_planning_turns_filter_cli_placeholder_and_preserve_configured_model(self) -> None:
        """Placeholder '(default)' from CLI must never overwrite configured model or leak into next round."""
        for exec_mode in ("sequential", "parallel_opening"):
            with self.subTest(execution_mode=exec_mode):
                conv = self.cp.chat.create_conversation(
                    project_id="proj_alpha",
                    title=f"Planning {exec_mode}",
                    session_mode="planning",
                )
                seen_turn_models: list[tuple[str, str, int, str]] = []

                def _responder(ctx: dict) -> dict:
                    pid = ctx["participant"]["id"]
                    phase = ctx["phase"]
                    rnd = ctx["round"]
                    seen_turn_models.append((pid, phase, rnd, ctx["model"]))
                    if phase == "synthesis":
                        return {"ok": True, "reply": "# Final Plan\nShip cleanly.", "model": "(default)", "session_id": "sid-a1"}
                    if pid == "a1":
                        # Configured with explicit model 'Gemini-4-Neon-High', CLI returns '(default)'
                        verdict = "REVISE" if rnd == 1 else "AGREE"
                        return {"ok": True, "reply": f"A1 r{rnd}.\n[VERDICT: {verdict}]", "model": " (DeFaUlT) ", "session_id": "sid-a1"}
                    if pid == "a2":
                        # Configured with empty model '', CLI returns '(default)'
                        verdict = "REVISE" if rnd == 1 else "AGREE"
                        return {"ok": True, "reply": f"A2 r{rnd}.\n[VERDICT: {verdict}]", "model": "(default)", "session_id": "sid-a2"}
                    # a3 configured with 'GPT-6-Astra', CLI returns failover model on round 1 -> must NOT mutate config
                    if rnd == 1:
                        return {"ok": True, "reply": "A3 r1.\n[VERDICT: REVISE]", "model": "cx/gpt-6.3-astra", "session_id": "sid-a3"}
                    return {"ok": True, "reply": "A3 r2.\n[VERDICT: AGREE]", "model": "(default)", "session_id": "sid-a3"}

                res = self.cp.chat.send_planning_message(
                    conversation_id=conv["id"],
                    content="Design model normalization",
                    planning_config={
                        "execution_mode": exec_mode,
                        "participants": [
                            {"id": "a1", "adapter_id": "agy_local", "role": "architect", "model": "Gemini-4-Neon-High", "is_lead": True},
                            {"id": "a2", "adapter_id": "agy_local", "role": "critic", "model": "(default)"},
                            {"id": "a3", "adapter_id": "codex_local", "role": "pragmatist", "model": "GPT-6-Astra"},
                        ],
                        "max_rounds": 3,
                    },
                    agent_responder=_responder,
                )
                self.assertTrue(res["ok"])
                # Never pass '(default)' to any turn_ctx; a3 keeps its configured 'GPT-6-Astra' on round 2
                for pid, _phase, _rnd, sent_model in seen_turn_models:
                    self.assertNotEqual(sent_model.lower(), "(default)")
                    if pid == "a1":
                        self.assertEqual(sent_model, "Gemini-4-Neon-High")
                    elif pid == "a2":
                        self.assertEqual(sent_model, "")
                    elif pid == "a3":
                        self.assertEqual(sent_model, "GPT-6-Astra")

                # Returned config preserves user's normalized configured models (not mutated by CLI failover/default)
                cfg_models = {p["id"]: p["model"] for p in res["config"]["participants"]}
                self.assertEqual(cfg_models, {"a1": "Gemini-4-Neon-High", "a2": "", "a3": "GPT-6-Astra"})
                self.assertEqual(res["model"], "Gemini-4-Neon-High")

                # Persisted chat_messages have zero '(default)' placeholders and preserve valid fallback/actual models
                det = self.cp.chat.get_conversation_detail(conv["id"])
                assert det is not None
                agent_msgs = [m for m in det["messages"] if m["sender"] == "agent"]
                self.assertGreaterEqual(len(agent_msgs), 4)
                for m in agent_msgs:
                    self.assertNotEqual(str(m["model"]).strip().lower(), "(default)")
                    mpid = (m.get("metadata") or {}).get("participant_id")
                    mrnd = (m.get("metadata") or {}).get("round")
                    if mpid == "a1":
                        self.assertEqual(m["model"], "Gemini-4-Neon-High")
                    elif mpid == "a2":
                        self.assertEqual(m["model"], "")
                    elif mpid == "a3" and mrnd == 1:
                        self.assertEqual(m["model"], "cx/gpt-6.3-astra")
                    elif mpid == "a3" and mrnd == 2:
                        self.assertEqual(m["model"], "GPT-6-Astra")

    def test_04_historical_db_planning_config_sanitized_at_runtime_without_altering_message_hydration(self) -> None:
        """Legacy DB rows containing '(default)' keep hydration API intact while runtime normalizes at boundary."""
        conv = self.cp.chat.create_conversation(project_id="proj_alpha", title="Legacy row", session_mode="planning")
        legacy_cfg = {
            "participants": [
                {"id": "a1", "adapter_id": "agy_local", "role": "architect", "model": "(default)", "is_lead": True},
                {"id": "a2", "adapter_id": "codex_local", "role": "critic", "model": " (DeFaUlT) "},
            ],
            "max_rounds": 2,
        }
        # Inject legacy DB rows directly to simulate pre-fix stored history
        with self.cp.db.transaction() as conn:
            conn.execute(
                "UPDATE conversations SET planning_config_json = ? WHERE id = ?",
                (json.dumps(legacy_cfg), conv["id"]),
            )
            conn.execute(
                """
                INSERT INTO chat_messages(conversation_id, sender, content, adapter_id, model, metadata_json, created_at)
                VALUES (?, 'agent', 'historical msg', 'agy_local', '(default)', '{}', '2026-12-01T00:00:00Z')
                """,
                (conv["id"],),
            )

        # Hydration does not rewrite historical chat_messages
        pre_det = self.cp.chat.get_conversation_detail(conv["id"])
        assert pre_det is not None
        self.assertEqual(pre_det["messages"][0]["model"], "(default)")

        seen_models: list[str] = []

        def _responder(ctx: dict) -> dict:
            seen_models.append(ctx["model"])
            if ctx["phase"] == "synthesis":
                return {"ok": True, "reply": "# Plan", "model": "(default)"}
            return {"ok": True, "reply": "Agreed.\n[VERDICT: AGREE]", "model": "(default)"}

        res = self.cp.chat.send_planning_message(
            conversation_id=conv["id"],
            content="Resume legacy planning thread",
            planning_config=None,
            agent_responder=_responder,
        )
        self.assertTrue(res["ok"])
        self.assertTrue(all(m == "" for m in seen_models), f"Expected empty models in turn_ctx, got {seen_models}")
        post_det = self.cp.chat.get_conversation_detail(conv["id"])
        assert post_det is not None
        # Historical message untouched; all new messages normalized
        self.assertEqual(post_det["messages"][0]["model"], "(default)")
        new_msgs = post_det["messages"][1:]
        self.assertTrue(all(m["model"] == "" for m in new_msgs))
        self.assertEqual([p["model"] for p in post_det["conversation"]["planning_config"]["participants"]], ["", ""])

    def test_05_chat_service_send_message_normalization_and_adapter_switch(self) -> None:
        conv = self.cp.chat.create_conversation(project_id="proj_alpha", title="Direct chat models")
        seen_handoff: list[tuple[str, str]] = []

        def _qa_factory(cli_returned_model: str):
            def _qa(ctx: dict) -> dict:
                seen_handoff.append((ctx["adapter_id"], ctx["model"]))
                return {
                    "ok": True,
                    "reply": f"Reply from {ctx['adapter_id']}",
                    "native_session_id": f"real-sid-{ctx['adapter_id']}",
                    "model": cli_returned_model,
                }
            return _qa

        # Turn 1: placeholder request + placeholder CLI response -> ''
        t1 = self.cp.chat.send_message(
            conversation_id=conv["id"],
            content="Explain architecture",
            mode="review",
            adapter_override="agy_local",
            model=" (DeFaUlT) ",
            qa_responder=_qa_factory("(default)"),
        )
        self.assertEqual(seen_handoff[-1], ("agy_local", ""))
        self.assertEqual(t1["model"], "")
        self.assertEqual(t1["agent_message"]["model"], "")

        # Turn 2: switch adapter to codex_local with valid model, CLI returns '(default)' -> keeps valid request model
        t2 = self.cp.chat.send_message(
            conversation_id=conv["id"],
            content="Review diff",
            mode="review",
            adapter_override="codex_local",
            model="GPT-6.3-Astra",
            qa_responder=_qa_factory(" (DEFAULT) "),
        )
        self.assertEqual(seen_handoff[-1], ("codex_local", "GPT-6.3-Astra"))
        self.assertEqual(t2["model"], "GPT-6.3-Astra")
        self.assertEqual(t2["agent_message"]["model"], "GPT-6.3-Astra")

        # Turn 3: switch back to agy_local with placeholder request, CLI returns real model -> uses CLI real model
        t3 = self.cp.chat.send_message(
            conversation_id=conv["id"],
            content="Summarize",
            mode="review",
            adapter_override="agy_local",
            model="(default)",
            qa_responder=_qa_factory("Gemini-4-Neon-High"),
        )
        self.assertEqual(seen_handoff[-1], ("agy_local", ""))
        self.assertEqual(t3["model"], "Gemini-4-Neon-High")
        self.assertEqual(t3["agent_message"]["model"], "Gemini-4-Neon-High")

        # Work-item route also strips '(default)'
        t4 = self.cp.chat.send_message(
            conversation_id=conv["id"],
            content="Run explicit work item",
            mode="work_item",
            adapter_override="agy_local",
            model=" (DeFaUlT) ",
        )
        self.assertEqual(t4["agent_message"]["model"], "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
