"""Reproduce long-horizon stalls with isolated mission DBs and simulated CLI turns."""
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_factory_b_fixes as fixtures
from control_plane import mission_engine as engine

BUILD = {"ok": True, "reply": "Built", "parsed": {"work_summary": "Built", "implemented_obligations": ["route:/"]},
         "model": "builder-1", "gateway": "agy_local"}
BUSY = {"ok": False, "resource_busy": True, "error": "busy"}
QUOTA = {"ok": False, "quota_exhausted_all": True, "next_retry_in_seconds": 600}
CANCEL = {"ok": False, "cancelled": True}


class MissionPacingTests(unittest.TestCase):
    def setUp(self):
        f = self.f = fixtures.TestLongHorizonFallbackHardening()
        f.setUp()
        self.addCleanup(f.tearDown)
        self.eng = f._make_engine()
        f._seed_mission_and_agents(self.eng, "pacing")

    def step(self, *results):
        with patch.object(self.eng, "_invoke_agent_role", side_effect=results) as invoke:
            result = self.eng._step_improvement_iteration("pacing", threading.Event())
        self.calls = [call.kwargs for call in invoke.call_args_list]
        return result

    def detail(self):
        return self.eng.get_mission_detail("pacing")

    def test_busy_critic_does_not_delete_completed_work(self):
        self.assertTrue(self.step(BUILD, BUSY)["deferred"])
        self.assertEqual(self.detail()["mission"]["iteration_count"], 1)
        self.assertEqual(self.detail()["iterations"][0]["status"], "verifying")
        self.step(CANCEL)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.calls[0]["readonly"])
        self.assertEqual(self.calls[0]["avoid_model"], "builder-1")
        self.assertEqual(self.calls[0]["iteration_number"], 1)

    def test_quota_can_resume_last_permitted_iteration(self):
        self.eng._update_mission("pacing", max_iterations=1)
        self.assertEqual(self.step(BUILD, QUOTA)["retry_in_seconds"], 600)
        self.step(CANCEL)
        self.assertTrue(self.calls and self.calls[0]["readonly"])
        self.assertEqual(len(self.detail()["iterations"]), 1)

    def test_changed_directives_force_replanning(self):
        self.step(BUILD, QUOTA)
        self.eng._update_mission("pacing", config_json={"directives": [{"text": "New scope"}]})
        self.step(CANCEL)
        self.assertFalse(self.calls[0]["readonly"])

    def test_busy_then_quota_then_success_keeps_one_builder(self):
        self.step(BUILD, BUSY)
        self.step(QUOTA)
        self.assertTrue(self.calls[0]["readonly"])
        report = {"functional_parity_pct": 91, "ux_parity_pct": 90, "gaps": ["P1 missing button"]}
        with patch.object(self.eng, "_run_consensus_council", return_value={
            "votes": [], "tally": {"passed": True, "score_pct": 100},
        }):
            self.step({"ok": True, "parsed": report})
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.detail()["iterations"][0]["status"], "approved")
        self.assertEqual(self.detail()["mission"]["iteration_count"], 1)
        self.assertNotIn("pending_verification", self.detail()["iterations"][0]["artifacts"])

    def test_critic_extraction_and_retry_share_one_deadline(self):
        clock = [1000]
        def long_review(**kwargs):
            if not kwargs["readonly"]:
                return BUILD
            clock[0] += 890
            return {"ok": True, "reply": "Unscored " * 20, "parsed": None, "gateway": "agy_local"}

        with patch.object(engine.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(self.eng, "_invoke_agent_role", side_effect=long_review) as invoke:
            self.eng._step_improvement_iteration("pacing", threading.Event())
        self.assertEqual(invoke.call_count, 2)

    def test_approval_alone_does_not_reset_stall(self):
        report = {"functional_parity_pct": 91, "ux_parity_pct": 90, "gaps": ["P1 missing button"]}
        self.eng._update_mission("pacing", current_overall_parity=90.55, no_progress_streak=2)
        with patch.object(self.eng, "_run_consensus_council", return_value={
            "votes": [], "tally": {"passed": True, "score_pct": 100},
        }):
            self.step(BUILD, {"ok": True, "parsed": report})
        self.assertEqual(self.detail()["mission"]["no_progress_streak"], 3)

    def test_changed_tree_discards_checkpoint(self):
        self.step(BUILD, QUOTA)
        (self.f.ws / "index.html").write_text("different")
        self.step(CANCEL)
        self.assertFalse(self.calls[0]["readonly"])
        self.assertEqual(self.calls[0]["iteration_number"], 2)

    def test_malformed_critic_cannot_vote_on_old_scores(self):
        prose = {"ok": True, "parsed": None, "reply": "unscored", "gateway": "agy_local"}
        with patch.object(self.eng, "_run_consensus_council", side_effect=AssertionError("unscored vote")):
            result = self.step(BUILD, prose, prose)
        self.assertFalse(result["ok"])
        self.assertEqual(result["phase"], "verify_compare")

    def test_actionable_gaps_outrank_boilerplate(self):
        issues = ["RELEASE GATE BLOCKED (Zero-Defect Gate): Còn 4 lỗi",
                  "[ceo] P1 regression, revise", "[G3 Build] Required production build did not pass (status=not_run)",
                  "[G6 Visual] Mobile viewport check failed (visual_parity_mobile=87.0%, threshold=95.0%)",
                  "P2 — Tasks mobile typography at 390px", "P1 — oauth-provider-service.ts:12 invalid property",
                  "P1 — oauth-provider-service.ts:18 corrupted cache"]
        _, ranked = engine._iteration_focus([], issues, "backend_architect")
        self.assertEqual(ranked[:2], issues[-2:])
        self.assertNotIn(issues[0], ranked)
        self.assertNotIn(issues[1], ranked)
        self.assertIn(issues[4], ranked)

    def test_mobile_and_provider_regressions_outrank_residual_notes(self):
        issues = ["Khác biệt mascot và logo clean-room được ghi nhận riêng.",
                  "Chạy lại visual diff và regression sau khi sửa",
                  "P2 — Tasks mobile: typography regression",
                  "P1 — OAuth dữ liệu không đúng", "P1 — GA4 cache",
                  "P1 — TikTok cache", "P1 — API validation"]
        _, ranked = engine._iteration_focus([], issues, "frontend_builder", recurring_mobile=True)
        self.assertEqual(ranked[0], issues[3])
        self.assertIn(issues[2], ranked)
        self.assertNotIn(issues[0], ranked)
        self.assertNotIn(issues[1], ranked)

    def test_recurring_visual_gap_keeps_measured_case_and_protects_p0(self):
        gaps = [f"P1 — API {n} failed" for n in range(4)]
        mobile = "P2 — Tasks mobile lệch 13,028% pixel"
        findings = gaps + ["P2 — Modal co còn 32px ở 390px", mobile]
        self.assertEqual(engine._iteration_focus([], findings, "backend_architect")[1], gaps)
        _, ranked = engine._iteration_focus([], findings, "backend_architect", recurring_mobile=True)
        self.assertEqual(ranked, gaps[:3] + [mobile])
        critical = [f"P0 — API {n} failed" for n in range(4)]
        _, ranked = engine._iteration_focus([], critical + [mobile], "frontend_builder", recurring_mobile=True)
        self.assertEqual(ranked, critical)

    def test_builder_follows_concrete_issue_not_even_odd_schedule(self):
        self.step(BUILD, CANCEL)
        with self.f.db.transaction() as conn:
            conn.execute("""UPDATE mission_iterations SET status='rejected',
                gaps_json='["P1 — oauth-provider-service.ts:12 invalid property"]' WHERE mission_id='pacing'""")
            conn.execute("""INSERT INTO mission_agents(id,mission_id,role_key,display_name,department,
                model_gateway,model_name,created_at,updated_at) SELECT 'front',mission_id,'frontend_builder',
                'Front','engineering',model_gateway,model_name,created_at,updated_at FROM mission_agents
                WHERE role_key='backend_architect'""")
        self.step(CANCEL)
        self.assertEqual(self.calls[0]["agent"]["role_key"], "backend_architect")
        self.assertIn("oauth-provider-service.ts", self.detail()["iterations"][0]["objective"])


if __name__ == "__main__":
    unittest.main()
