"""Factory self-audit rotation and same-case verification using only local fixtures."""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import test_director_reliability_upgrades as fixtures
from test_control_plane_cp1 import _inside_benchmark_sandbox
from control_plane import factory_self_optimizer as optimizer, kaizen_proposals, kaizen_workflows as workflows
from control_plane.budget_reservation import select_scoped_verify_tests
from control_plane.contracts import utc_now_iso
from control_plane.github_scout import analyze_blueprint_from_tree

CHROME = "scripts/chrome_profiles.py"
PROBE = "scripts/test_profile_busy.py"
TEST = """import unittest
from scripts.chrome_profiles import may_close

class Probe(unittest.TestCase):
    def test_borrowed(self):
        self.assertFalse(may_close(borrowed=True))
"""
ITEM = dict(title="Guard borrowed Chrome windows on release", axis="energy", target_paths=[CHROME],
            source_path=CHROME, symbol="may_close", rationale="A borrowed window is closed by may_close(True)",
            acceptance_check="may_close(borrowed=True) must be false")


class TestWorkflowAudit(unittest.TestCase):
    def setUp(self):
        f = self.fixture = fixtures.TestDirectorReliabilityUpgrades()
        if _inside_benchmark_sandbox():
            # macOS denies a nested sandbox. Only fixtures may inherit the outer offline one.
            def fixture_command(argv, *, execution_cwd, scratch_dir, **kwargs):
                self.assertTrue(Path(execution_cwd).resolve().is_relative_to(f.tmp_root))
                return argv, Path(scratch_dir)
            self.enterContext(patch("control_plane.sandbox.wrap_cmd_in_seatbelt", fixture_command))
        f.setUp()
        self.addCleanup(f.tearDown)
        self.root = f.sample_dir
        self.db = f.db
        self.d = f.director
        self.d.sf_root = self.root
        self.d._resolve_project_dir = Mock(return_value=self.root)
        f._seed_gateways("agy_local", "codex_local")
        self.d.upsert_profile("factory", {"merge_policy": "auto_branch",
                                          "verify_command": "python3 -m unittest discover -s tests"})
        for key in ("mission", "chrome"):
            for path in workflows.WORKFLOWS[key].paths[:2]:
                file = self.root / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text("def may_close(borrowed):\n    return True\n")
        (self.root / "factory.example.yaml").write_text("factory: {}\n")
        (self.root / "scripts/__init__.py").touch()
        fixtures._git(self.root, "add", ".")
        fixtures._git(self.root, "commit", "-m", "seed workflow")
        self.now = utc_now_iso()

    def request(self, text):
        with self.db.transaction() as conn:
            conn.execute("""INSERT OR IGNORE INTO conversations
                (id,project_id,title,active_adapter,status,created_at,updated_at)
                VALUES ('wf','proj_factory','audit','agy_local','active',?,?)""", (self.now, self.now))
            conn.execute("""INSERT INTO chat_messages(conversation_id,sender,content,adapter_id,created_at)
                VALUES('wf','human',?,'agy_local',?)""", (text, self.now))

    def audit(self, *items, synth=None, ok=True, digest=None):
        def reply(**kw):
            proposals = list(items)
            if synth is not None and kw["role_tag"] == "self_audit_synthesizer":
                proposals = synth
            return {"ok": ok, "parsed": {"proposals": proposals}, "tokens_used": 20}
        self.invoke = Mock(side_effect=reply)
        return self.d.run_factory_self_audit(force=True, factory_signals={"signal_digest": digest or {}}, invoke_fn=self.invoke)

    def test_no_chat_rotation_dirty_files_and_failed_provider(self):
        self.assertEqual(self.audit(ok=False)["workflow"], "mission")
        self.assertEqual(self.audit()["workflow"], "mission")
        self.assertEqual(self.audit()["workflow"], "chrome")
        with self.db.connection() as conn:
            self.assertEqual([r["attempts"] for r in workflows.coverage(conn)][:2], [1, 1])
        self.assertIn(CHROME, optimizer._list_core_factory_modules(ROOT))
        self.assertNotIn(CHROME, optimizer._list_core_factory_modules(ROOT, busy={CHROME}))
        self.assertEqual(workflows.event_signal("error", "Đã đạt giới hạn chạy đồng thời (chrome-automation)"),
                         ("resources", "resource_busy"))
        self.assertEqual(workflows.event_signal("error", "CDP setup timed out")[0], "chrome")
        self.assertIn("scripts/test_web_qa_flow.py", select_scoped_verify_tests(ROOT, list(workflows.WORKFLOWS["chrome"].paths)))

    def test_signals_are_separate_from_legacy_feedback_and_raw_chat(self):
        self.assertEqual(workflows.requested_workflows("nâng cấp lõi mission rồi rà soát luồng Chrome"), ["mission", "chrome"])
        self.assertEqual(workflows.requested_workflows("Chrome có mấy tab?"), [])
        self.request("rà soát luồng Chrome token=private-marker")
        with self.db.transaction() as conn:
            conn.execute("""INSERT INTO missions(id,playbook_key,title,created_at,updated_at)
                VALUES('m','non-website','test',?,?)""", (self.now, self.now))
            for _ in range(2):
                conn.execute("""INSERT INTO mission_events(mission_id,iteration_number,event_type,severity,message,created_at)
                    VALUES('m',1,'error','error','Chrome CDP private-marker',?)""", (self.now,))
        digest = optimizer.collect_factory_self_signals(self.db, self.root)
        snippet = digest["sessions"]["human_friction_messages"][0]["snippet"]
        self.assertIn("Chrome", snippet)
        self.assertNotIn("private-marker", snippet)
        audit = self.audit(dict(ITEM, symbol="missing"), dict(ITEM, target_paths=[CHROME, "../outside"]), ITEM, digest=digest)
        self.assertEqual(audit["workflow"], "chrome")
        self.assertNotIn("private-marker", str(self.invoke.call_args_list))
        self.assertEqual(audit["opportunities_upserted"], 1)
        self.assertEqual(audit["evidence_validation"]["blocked"], 2)
        opp = audit["opportunities"][0]
        self.assertTrue(kaizen_proposals.factory_suggestion(opp))
        self.assertEqual(opp["evidence"]["affected_iterations"], {"browser_warning_or_error": 1})
        self.assertEqual(self.audit()["workflow"], "mission")
        self.assertEqual(self.audit(dict(ITEM, title="An alternative title for this same issue"))["opportunities_upserted"], 0)

    def test_every_flow_gets_a_turn_without_requests(self):
        paths = optimizer.workflow_paths(ROOT, set())
        with self.db.transaction() as conn:
            seen = []
            for _ in workflows.WORKFLOWS:
                choice = workflows.plan(conn, paths)[0]
                seen.append(choice["workflow"])
                workflows.record(conn, choice["workflow"], utc_now_iso(), 0)
            self.assertCountEqual(seen, workflows.WORKFLOWS.keys())
            self.assertEqual(workflows.plan(conn, paths)[0]["workflow"], seen[0])
            locked = optimizer.workflow_paths(ROOT, set(workflows.WORKFLOWS["chrome"].paths))
            self.assertNotIn("chrome", [row["workflow"] for row in workflows.plan(conn, locked)])
        self.assertEqual(workflows.event_signal("quota_backoff", "Chrome"), ("resources", "quota_backoff"))
        self.assertEqual(workflows.event_signal("resource_backoff", "Chrome"), ("resources", "resource_busy"))

    def test_audit_cannot_escape_selected_flow(self):
        self.request("Review Chrome")
        mission = workflows.WORKFLOWS["mission"].paths[0]
        audit = self.audit(dict(ITEM, source_path=mission, target_paths=[mission]),
                           dict(ITEM, target_paths=[CHROME, mission]))
        self.assertEqual(audit["workflow"], "chrome")
        self.assertEqual(audit["evidence_validation"]["mode"], "workflow")
        self.assertEqual(audit["evidence_validation"]["blocked"], 2)
        self.assertFalse(audit["opportunities"])

    def test_optional_component_probe_remains_a_hypothesis(self):
        self.request("rà soát Chrome")
        suggestion = [{"case":"Simulate duplicate CDP events", "source":"https://github.com/org/repo/blob/"+"a"*40+"/x.py#L1"}]
        scout = Mock()
        scout.component_probes.return_value = suggestion
        with patch.object(self.d, "scout", scout):
            self.assertFalse(self.audit()["opportunities"])
        scout.component_probes.assert_called_once_with(workflows.COMPONENT_CASES["chrome"])
        self.assertIn("Simulate duplicate CDP events",str(self.invoke.call_args_list))
        self.assertIn("Do not fetch",str(self.invoke.call_args_list))

    def test_consensus_can_decline_all(self):
        self.request("Review Chrome profile handling")
        self.assertFalse(self.audit(ITEM, synth=[])["opportunities"])

    def test_workflow_probe_must_be_an_assertion_not_an_error(self):
        base = self.fixture.tmp_root / "base"
        (base / "scripts").mkdir(parents=True)
        (base / "scripts/__init__.py").touch()
        (base / CHROME).write_text("def may_close(borrowed):\n    return True\n")
        (self.root / PROBE).write_text(TEST)
        run = fixtures._run_added_standalone_python_tests
        for old in ("def may_close(borrowed): return False", "def may_close(borrowed): raise RuntimeError()"):
            (base / CHROME).write_text(old)
            result = workflows.compare_probe(self.root, base, [PROBE], run)
            self.assertFalse(result["ok"])
            self.assertIn("assertion", result["reason"])
            (base / PROBE).unlink()
        self.assertFalse(workflows.compare_probe(self.root, base, [], run)["ok"])
        def mutate(root, files, **kwargs):
            result = run(root, files, **kwargs)
            (root / PROBE).unlink()
            (root / PROBE).symlink_to(self.root / PROBE)
            return result
        self.assertIn("changed probe", workflows.compare_probe(self.root, base, [PROBE], mutate)["reason"])
        (base / PROBE).unlink()
        (self.root / PROBE).unlink()
        (self.root / PROBE).symlink_to(self.root / CHROME)
        self.assertFalse(workflows.compare_probe(self.root, base, [PROBE], run)["ok"])

    def execute_review(self, benchmark=None):
        self.request("rà soát luồng Chrome")
        self.d.observe_project("factory", run_checks=True, write_symbol_index=False)
        opp = self.audit(ITEM)["opportunities"][0]
        review = dict(ITEM, decision="proceed", guardrails=["keep owned behavior"],
                      recommended_plan=["check borrowed"], narrowed_target_paths=[CHROME])
        def answer(payload):
            return dict(ok=True, gateway="codex_local", model="gpt-6.3-astra", tokens_used=10, parsed=payload)
        def edit(root, *args):
            (root / CHROME).write_text("def may_close(borrowed):\n    return not borrowed\n")
            (root / PROBE).write_text(TEST)
            return {"ok": True, "tokens_used": 15}
        critic = Mock(return_value=answer(dict(vote="approve", confidence=0.97, required_fixes=[],
            acceptance_passed=True, acceptance_evidence="Probe.test_borrowed verifies may_close is false")))
        cycle = self.d.run_cycle("factory", opportunity_id=opp["id"], force_resource=True,
            pre_critic_invoke_fn=Mock(return_value=answer(review)), executor_fn=edit,
            benchmark_fn=benchmark or self.fixture._passing_bench, critic_invoke_fn=critic,
            post_merge_verify_fn=lambda *a: {"ok": True})["cycle"]
        return cycle, critic

    def test_modified_source_during_verification_never_reaches_council(self):
        def mutating_benchmark(root, profile, baseline):
            with (root / CHROME).open("a") as source:
                source.write("# introduced after scope validation\n")
            return self.fixture._passing_bench(root, profile, baseline)
        cycle, critic = self.execute_review(mutating_benchmark)
        critic.assert_not_called()
        self.assertEqual(cycle["failure_reason"], "pareto_workflow_unproven")
        self.assertIn("Candidate changed", cycle["summary"])

    def test_audit_to_isolated_execution_and_verified_history(self):
        cycle, critic = self.execute_review()
        self.assertEqual(cycle["status"], "exported", (cycle["failure_reason"], cycle["summary"]))
        receipt = critic.call_args.kwargs["verification_receipt"]["workflow_probe"]
        self.assertEqual((receipt["before"]["failed"], receipt["after"]["passed"]), (1, 1))
        self.assertNotIn("not borrowed", (self.root / CHROME).read_text())
        with self.db.transaction() as conn:
            self.assertNotIn("verified_commit", workflows.history(conn, [CHROME])[0])
            conn.execute("UPDATE kaizen_cycles SET status='merged', merged_sha='abc' WHERE id=?", (cycle["id"],))
            self.assertEqual(workflows.history(conn, [CHROME]), [])
            conn.execute("UPDATE kaizen_cycles SET post_merge_h1_json=? WHERE id=?", (json.dumps({"ok": True}), cycle["id"]))
            item = workflows.history(conn, [CHROME])[0]
            self.assertEqual(item["verified_commit"], "abc")
            self.assertIn("may_close", item["confirmed_case"])
            conn.execute("UPDATE kaizen_cycles SET council_verdict_json=? WHERE id=?",
                         (json.dumps({"votes": "[broken"}), cycle["id"]))
            self.assertNotIn("confirmed_case", workflows.history(conn, [CHROME])[0])
            self.assertFalse(workflows.history(conn, ["src/unrelated.py"]))

    def test_harness_blueprint_from_architecture_not_demo(self):
        bp = analyze_blueprint_from_tree(repo_meta={"full_name":"example/agent"},
            tree_paths=["assets/video.mp4", "third_party/guardrails.md", "h/core/recursion.py",
                        "h/core/library.py", "h/core/selection.py"],
            manifests={"README.md":"Recursive Agent Harnessing\n## Video overview\nsandbox disabled"})
        self.assertEqual(bp["architecture_layers"], ["Recursive Agent Harnessing"])
        self.assertIn("self-improvement", bp["future_feature_hooks"])
        self.assertEqual(bp["reuse_mode"], "extract_pattern_blueprint")
