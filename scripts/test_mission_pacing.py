"""Reproduce long-horizon stalls with isolated mission DBs and simulated CLI turns."""
import json
from contextlib import nullcontext
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_factory_b_fixes as fixtures
from test_control_plane_cp1 import _inside_benchmark_sandbox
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
        if _inside_benchmark_sandbox():
            # The test server is simulated. Don't bind a real port inside the offline verifier.
            self.enterContext(patch.object(engine.mission_checks, "probe_loopback", return_value=None))
        f._seed_mission_and_agents(self.eng, "pacing")

    def step(self, *results):
        with patch.object(self.eng, "_invoke_agent_role", side_effect=results) as invoke:
            result = self.eng._step_improvement_iteration("pacing", threading.Event())
        self.calls = [call.kwargs for call in invoke.call_args_list]
        return result

    def detail(self):
        return self.eng.get_mission_detail("pacing")

    def test_revoked_gateway_never_reappears_on_fallback(self):
        caps = [dict(adapter_id="agy_local",production_enabled=0,verification_status="verified"),
                dict(adapter_id="codex_local",production_enabled=1,verification_status="unverified"),
                dict(adapter_id="custom_api_9router",production_enabled=1,verification_status="verified")]
        with patch.object(self.eng.db,"list_adapter_capabilities",return_value=caps):
            self.assertEqual(self.eng._build_gateway_fallback_chain("agy_local",readonly=False), ([],0))
            chain,_ = self.eng._build_gateway_fallback_chain("codex_local",readonly=True)
            self.assertEqual({g for g,_ in chain}, {"custom_api_9router"})

    def test_busy_critic_does_not_delete_completed_work(self):
        self.assertTrue(self.step(BUILD, BUSY)["deferred"])
        self.assertEqual(self.detail()["mission"]["iteration_count"], 1)
        self.assertEqual(self.detail()["iterations"][0]["status"], "verifying")
        self.step(CANCEL)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.calls[0]["readonly"])
        self.assertEqual(self.calls[0]["avoid_model"], "builder-1")
        self.assertEqual(self.calls[0]["iteration_number"], 1)

    def test_denied_browser_pauses_before_scoring_and_reuses_last_iteration(self):
        self.eng._update_mission("pacing", max_iterations=1, current_overall_parity=91)
        with patch.object(self.eng, "_run_consensus_council", side_effect=AssertionError("no evidence")):
            result = self.step(BUILD, {"ok": True, "parsed": {"verification_error": "loopback_denied"}})
        self.assertEqual(result["reason"], "loopback_denied")
        detail = self.detail()
        self.assertEqual(detail["mission"]["status"], "paused")
        self.assertEqual(detail["mission"]["current_overall_parity"], 91)
        self.assertEqual(detail["iterations"][0]["status"], "verifying")
        self.eng.resume_mission("pacing", auto_step=False)
        self.step(CANCEL)
        self.assertEqual(self.detail()["mission"]["max_iterations"], 1)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.calls[0]["readonly"])

    def test_legacy_report_distinguishes_permission_errors_from_broken_apps(self):
        denied = engine.mission_pacing.loopback_blocked
        report = {"e2e_passed": 0, "e2e_total": 3, "gaps": ["connect EPERM 127.0.0.1:3310"]}
        self.assertTrue(denied(report))
        self.assertFalse(denied(dict(report, e2e_total=0)))  # early build failure with inherited gaps
        self.assertFalse(denied(dict(report, e2e_passed=1)))
        for error in ("connect ECONNREFUSED 127.0.0.1", "HTTP 500 localhost", "EPERM writing screenshot"):
            self.assertFalse(denied(dict(report, gaps=[error])))

    def test_long_release_evidence_keeps_actual_gate_results_and_target(self):
        snapshot = {"residual_notes": ["long note " * 900], "blocking_defects_count": 0,
                    "workspace_evidence": {"build_tail": "x" * 6000, "build_status": "pass",
                                           "reality_audit": {"passed": False}},
                    "acceptance_pre": {"gates": {"G3_build": {"status": "passed"}}},
                    "target_parity_pct": 99, "clean_room_passed": True, "e2e_passed": 20, "e2e_total": 20}
        text = engine.mission_pacing.vote_evidence(snapshot)
        self.assertLessEqual(len(text), 3800)
        report = json.loads(text)
        self.assertEqual(report["target_parity_pct"], 99)
        self.assertFalse(report["reality_passed"])
        self.assertEqual(report["workspace_evidence"]["build_status"], "pass")
        self.assertEqual(report["gate_status"]["G3_build"], "passed")
        self.assertEqual(report["e2e_total"], 20)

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

    def test_latest_visual_score_can_drop_without_losing_peak(self):
        key = "ux:mobile_390_pixel_parity"
        with self.f.db.transaction() as conn:
            conn.execute("""INSERT INTO mission_obligations (id,mission_id,obligation_key,category,title,updated_at)
                VALUES ('phone','pacing',?,'ux_visual','Mobile','now')""", (key,))
        for number, score in enumerate([99.1, 86.86, None], 1):
            self.eng._update_obligations_after_iteration(
                mission_id="pacing", iteration_number=number, verified_keys=[key] if number == 1 else [],
                implemented_keys=[], clean_room_ok=True, desktop_score=96, mobile_score=score)
        ob = self.detail()["obligations"][0]
        self.assertEqual((ob["mobile_score_pct"], ob["best_mobile_score_pct"]), (86.86, 99.1))
        self.assertEqual((ob["parity_score_pct"], ob["best_parity_score_pct"]), (86.86, 99.1))
        self.assertEqual((ob["status"], ob["verified_by_iteration"]), ("gap", 2))

    def test_missing_visual_evidence_does_not_inherit_high_ux(self):
        report = {"functional_parity_pct": 99.2, "ux_parity_pct": 99.5, "visual_parity_desktop": 97.4}
        with (patch.object(engine, "evaluate_website_acceptance_gates", wraps=engine.evaluate_website_acceptance_gates) as gates,
              patch.object(self.eng, "_run_consensus_council", return_value={
                  "votes": [], "tally": {"passed": False, "score_pct": 0}})):
            self.step(BUILD, {"ok": True, "parsed": report})
        evaluated = gates.call_args_list[0].kwargs["critic_eval"]
        self.assertEqual(evaluated["visual_parity_mobile"], 0)
        self.assertEqual(evaluated["visual_parity_desktop"], 97.4)
        self.assertEqual(self.detail()["iterations"][0]["artifacts"]["checks"]["strategy"], "repair")

    def test_explicit_ai_upgrade_on_paused_mission_only(self):
        self.eng._update_mission("pacing", status="paused", current_phase="build_loop")
        with self.assertRaises(ValueError):
            self.eng.resume_mission("pacing", enable_project_ai="false", auto_step=False)
        self.assertFalse(self.detail()["mission"]["config"].get("project_ai"))
        cfg = self.eng.resume_mission("pacing", enable_project_ai=True, auto_step=False)["mission"]["config"]
        self.assertIs(cfg["project_ai"], True)
        self.assertEqual(cfg["project_ai_calls"], 6)
        with self.assertRaises(ValueError):
            self.eng.resume_mission("pacing", enable_project_ai=True, auto_step=False)

    def test_invalid_project_smoke_returns_to_builder(self):
        self.eng._run_external_tools = True
        with patch.object(engine.mission_checks, "registered_smoke", side_effect=ValueError("missing")):
            result = self.step(BUILD)
        self.assertTrue(result["fast_gate_failed"])
        self.assertIn("missionSmoke", result["errors"][0])
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(self.calls[0]["readonly"])

    def test_failed_inspection_retries_once_before_planning(self):
        self.eng._run_external_tools = True
        self.eng._update_mission("pacing", current_phase="discovery_rea", config_json={"auto_blackbox_login":False})
        with (patch.object(engine, "mission_capture_lease", side_effect=lambda *args: nullcontext(9222)),
              patch.object(engine, "run_rea_discovery_step", return_value={"capture_status":"inspection_failed"}) as run):
            first = self.eng._step_discovery_rea("pacing", threading.Event())
            self.assertTrue(first["deferred"])
            self.assertFalse(run.call_args.kwargs["force_refresh"])
            second = self.eng._step_discovery_rea("pacing", threading.Event())
            self.assertTrue(second["paused"])
            self.assertTrue(run.call_args.kwargs["force_refresh"])
        m = self.detail()["mission"]
        self.assertEqual((m["current_phase"],m["status"],m["iteration_count"]), ("discovery_rea","paused",0))

    def test_environment_check_does_not_reserve_round(self):
        self.eng._run_external_tools = True
        with patch.object(engine.mission_checks, "probe_loopback", side_effect=PermissionError("EPERM")):
            self.assertTrue(self.step()["paused"])
        self.assertEqual(self.detail()["mission"]["iteration_count"], 0)
        self.assertFalse(self.calls)

    def test_retry_after_browser_block_checks_without_builder(self):
        self.step(BUILD, CANCEL)
        with self.f.db.transaction() as conn:
            conn.execute("""UPDATE mission_iterations SET status='rejected',e2e_passed=0,e2e_total=3,
                gaps_json='["connect EPERM 127.0.0.1:3310"]' WHERE mission_id='pacing'""")
        self.step(BUSY)
        self.assertTrue(self.calls[0]["readonly"])
        self.assertNotIn("EPERM 127.0.0.1:3310", self.calls[0]["prompt"])
        self.assertIn("verify_only", self.calls[0]["prompt"])

    def test_repeated_failure_changes_builder_prompt(self):
        self.step(BUILD, CANCEL)
        self.step(BUILD, CANCEL)
        with self.f.db.transaction() as conn:
            for n in (1, 2):
                conn.execute("""UPDATE mission_iterations SET status='rejected',gaps_json=?
                    WHERE mission_id='pacing' AND iteration_number=?""",
                    (json.dumps([f"P0 API invalid property at auth.ts:{n}", "P2 change color"]), n))
        self.step(CANCEL)
        self.assertIn("Tạo ca tái hiện tối thiểu", self.calls[0]["prompt"])
        self.assertNotIn("P2 change color", self.calls[0]["prompt"])

    def test_only_live_review_receives_engine_port_and_current_smoke(self):
        self.eng._run_external_tools = True
        with (patch.object(engine.mission_checks, "registered_smoke", return_value=(self.f.ws/"smoke.py", "DEMO_DB_PATH")),
              patch.object(engine, "_start_ephemeral_verify_server", return_value=(None, "http://127.0.0.1:3327")),
              patch.object(engine.mission_checks, "smoke_test", return_value="")):
            self.step(BUILD, CANCEL)
        self.assertIsNone(self.calls[0].get("verify_port"))
        self.assertEqual(self.calls[1]["verify_port"], 3327)
        self.assertIn("smoke.py", self.calls[1]["prompt"])
        self.assertIn("PASS", self.calls[1]["prompt"])

    def test_smoke_error_pauses_then_assertion_rejects_without_voting(self):
        self.eng._run_external_tools = True
        with (patch.object(engine.mission_checks, "registered_smoke", return_value=(self.f.ws/"smoke.py", "DEMO_DB_PATH")),
              patch.object(engine, "_start_ephemeral_verify_server", return_value=(None, "http://127.0.0.1:3399")) as start,
              patch.object(engine.mission_checks, "smoke_test", side_effect=["", OSError("EPERM"), "broken drawer"]),
              patch.object(self.eng, "_run_consensus_council", side_effect=AssertionError("no vote"))):
            self.assertTrue(self.step(BUILD)["paused"])
            self.assertEqual(self.detail()["iterations"][0]["status"], "verifying")
            self.eng.resume_mission("pacing", auto_step=False)
            self.assertTrue(self.step()["fast_gate_failed"])
            self.assertFalse(self.calls)
            self.assertFalse(Path(start.call_args.kwargs["demo_db"]["DEMO_DB_PATH"]).parent.exists())
        self.assertEqual(self.detail()["iterations"][0]["artifacts"]["checks"]["smoke"], "fail")
        self.assertEqual(self.detail()["mission"]["iteration_count"], 1)

    def test_generated_files_do_not_drop_checkpoint(self):
        path = self.f.ws / "next-env.d.ts"
        path.write_text('import "./.next/types/routes.d.ts";')
        self.step(BUILD, BUSY)
        (self.f.ws / "tsconfig.tsbuildinfo").write_text("{}")
        path.write_text('import "./.next/dev/types/routes.d.ts";')
        self.step(BUSY)
        self.assertTrue(self.calls[0]["readonly"])
        path.write_text("declare const something: string")
        self.step(CANCEL)
        self.assertFalse(self.calls[0]["readonly"])

    def test_api_proof_rejected_when_source_changes_during_review(self):
        self.eng._run_external_tools = True
        self.eng._update_mission("pacing", summary_json={"discovery":{"response_contracts":{
            "/api/catalog":{"root":"array","fields":{}}}}})
        def smoke(*args):
            (self.f.ws / "changed.js").write_text("export default 123")
            return ""
        with (patch.object(engine.mission_checks, "registered_smoke", return_value=(self.f.ws/"ui.py","DEMO_DB_PATH")),
              patch.object(engine, "_start_ephemeral_verify_server", return_value=(None,"http://127.0.0.1:3308")),
              patch.object(engine.mission_schema, "verify", return_value={"/api/catalog":"pass"}),
              patch.object(engine.mission_checks,"smoke_test", side_effect=smoke),
              patch.object(self.eng, "_run_consensus_council", side_effect=AssertionError("no vote"))):
            report = {"functional_parity_pct": 100, "ux_parity_pct": 100, "gaps": 7}
            result = self.step(BUILD, {"ok":True, "parsed":report})
        self.assertTrue(result["fast_gate_failed"])
        self.assertIn("Mã nguồn thay đổi", result["errors"][0])

    def test_full_suite_failure_vetoes_candidate_before_vote(self):
        self.eng._run_external_tools = True
        ev = engine._collect_workspace_evidence(self.f.ws, run_typecheck=False)
        narrow = dict(ev, unit_test_scope="affected", unit_test_status="pass", selected_test_files=1)
        full = dict(ev, unit_test_scope="full", unit_test_status="fail(1)", unit_test_tail="other fail")
        with (patch.object(engine, "_collect_workspace_evidence", side_effect=[narrow, full]) as run,
              patch.object(self.eng, "_run_consensus_council", side_effect=AssertionError("no vote"))):
            report = {"functional_parity_pct": 100, "ux_parity_pct": 100}
            result = self.step(BUILD, {"ok": True, "parsed": report})
        self.assertTrue(result["fast_gate_failed"])
        self.assertTrue(run.call_args.kwargs["run_unit_tests"])
        self.assertFalse(run.call_args.kwargs.get("test_base"))
        self.assertIn("other fail", result["errors"][0])
        checks = self.detail()["iterations"][0]["artifacts"]["checks"]
        self.assertEqual((checks["unit_test_scope"], checks["unit_test_status"]), ("full", "fail(1)"))

    def test_selector_follows_imports_and_defaults_to_full(self):
        from subprocess import check_output
        root = self.f.ws
        def git(*args):
            return check_output(["git", *args], cwd=root, text=True).strip()
        git("init", "-q")
        (root / "src/components").mkdir(parents=True)
        (root / "tests").mkdir()
        leaf = root / "src/components/Leaf.tsx"
        leaf.write_text("initial")
        (root / "src/components/Parent.tsx").write_text('import Leaf from "./Leaf"')
        for module in ("Leaf", "Parent", "Other"):
            (root / f"tests/{module}.test.ts").write_text(module)
        (root / "package.json").write_text('{"scripts":{"test":"node --import tsx --test tests/*.test.ts"}}')
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=local@example.invalid", "-c", "commit.gpgsign=false",
            "commit", "-qm", "baseline")
        base = git("rev-parse", "--short", "HEAD")
        leaf.write_text("changed")
        select = engine.mission_checks.affected_tests
        self.assertEqual(select(root, base), ["tests/Leaf.test.ts", "tests/Parent.test.ts"])
        (root / "src/shared.ts").write_text("common")
        self.assertEqual(select(root, base), [])

    def test_growth_warns_on_duplicate_lines_or_deps(self):
        before = dict(effective_loc=100, duplicate_lines_est=0, dependency_count=2, dev_dependency_count=1)
        growth = engine.mission_checks.growth
        self.assertFalse(growth(before, dict(before, effective_loc=105))["review"])
        for key in ("duplicate_lines_est", "dependency_count", "dev_dependency_count"):
            self.assertTrue(growth(before, {**before, key: before[key]+1})["review"])

    def test_smoke_test_defaults_playwright_cache_and_surfaces_runtime_line(self):
        import os
        from subprocess import CompletedProcess
        script = self.f.ws / "smoke.py"
        with (patch.dict(os.environ, {"PATH": "/usr/bin", "TMPDIR": "/tmp"}, clear=True),
              patch.object(engine.mission_checks.subprocess, "run",
                           return_value=CompletedProcess([], 0, "", "")) as run):
            self.assertEqual(engine.mission_checks.smoke_test(script, "http://127.0.0.1:4123"), "")
        self.assertEqual(run.call_args.kwargs["env"]["PLAYWRIGHT_BROWSERS_PATH"],
                         "/Volumes/WD_BLACK/System/Caches/playwright")
        with (patch.dict(os.environ, {"PLAYWRIGHT_BROWSERS_PATH": "   "}, clear=True),
              patch.object(engine.mission_checks.subprocess, "run",
                           return_value=CompletedProcess([], 1, "", "trace\nBrowserType.launch: Executable doesn't exist\nbox\n"))):
            with self.assertRaises(OSError) as ctx:
                engine.mission_checks.smoke_test(script, "http://127.0.0.1:4123")
        self.assertIn("Browser runtime unavailable", str(ctx.exception))
        self.assertIn("Executable doesn't exist", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
