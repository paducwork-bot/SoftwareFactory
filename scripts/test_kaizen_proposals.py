"""Factory proposal quality gates. All git operations use a temporary sample repository."""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import test_director_reliability_upgrades as fixtures
from audit_director_proposals import audit
from control_plane import kaizen_proposals as proposals


class ProposalTests(unittest.TestCase):
    def setUp(self):
        f = self.f = fixtures.TestDirectorReliabilityUpgrades()
        f.setUp()
        self.addCleanup(f.tearDown)
        self.d = f.director
        self.d._resolve_project_dir = Mock(return_value=f.sample_dir)
        self.d.upsert_profile("factory", {
            "merge_policy": "auto_branch", "verify_command": "python3 -m unittest discover -s tests",
            "immutable_test_globs": ["tests/**"],
        })
        self.item = {
            "title": "Avoid adding zero to large integer inputs",
            "axis": "time", "source_path": "src/app.py", "symbol": "add",
            "target_paths": ["src/app.py"], "expected_gain_pct": 15,
            "rationale": "add(large_integer, 0) allocates another large integer",
            "acceptance_check": "For a = 10**5000 verify add(a, 0) is a and add(2, 3) == 5",
        }
        self.review = dict(self.item, decision="refine_scope", guardrails=["Keep float promotion"],
                           recommended_plan=["Only shortcut exact ints"], narrowed_target_paths=["src/app.py"])

    def ingest(self, **changes):
        return self.d._ingest_critic_suggestions(project_slug="factory", source_gateway="critic",
                                                  suggestions=[dict(self.item, **changes)])

    def rows(self):
        with self.f.db.connection() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM kaizen_opportunities WHERE project_slug='factory'")]

    def test_intake(self):
        for bad in [dict(symbol="obsolete"), dict(rationale=" "), dict(acceptance_check=self.item["rationale"]),
                    dict(target_paths="src/app.py"), dict(expected_gain_pct="NaN"), dict(expected_gain_pct={}),
                    dict(target_paths=["src/app.py", "src/stale.py"]), dict(title=[]),
                    dict(source_path="src/other.py", symbol="mul"), dict(target_paths=["src/app.py", "tests/test_app.py"])]:
            with self.subTest(bad=bad):
                self.assertEqual(self.ingest(**bad), 0)
        self.assertEqual(self.ingest(), 1)
        self.assertEqual(len(self.rows()), 1)

    def test_source_and_scope(self):
        self.assertFalse(proposals.review_error(self.review, self.item["target_paths"], self.f.sample_dir))
        for bad in [dict(narrowed_target_paths=["src/other.py"]), dict(guardrails=[]),
                    dict(recommended_plan="do it"), dict(narrowed_target_paths=[])]:
            self.assertTrue(proposals.review_error(dict(self.review, **bad), self.item["target_paths"], self.f.sample_dir))
        (self.f.sample_dir / "src/link.py").symlink_to("app.py")
        self.assertEqual(self.ingest(source_path="src/link.py", target_paths=["src/link.py"]), 0)
        (self.f.sample_dir / "src/app.py").write_text('# add\nname = "add"\n')
        self.assertEqual(self.ingest(), 0)

    def test_saturation_does_not_create_false_support(self):
        for i in range(fixtures.MAX_OPEN_SUGGESTIONS_PER_FILE):
            self.d._upsert_opportunities("factory", [{
                "title": f"Clean up obsolete metadata cache {i}", "category": "critic_suggestion",
                "axis": "time", "playbook_key": "turbo-speed-optimizer", "target_paths": ["src/app.py"],
                "fingerprint": f"legacy-{i}", "evidence": {},
            }])
        self.assertEqual(self.ingest(), 0)
        self.assertFalse(any("supporting_critiques" in r["evidence_json"] for r in self.rows()))

    def test_legacy_evidence_refresh_and_priority(self):
        legacy = {k: self.item[k] for k in ("title", "target_paths", "axis")}
        base = dict(legacy, category="critic_suggestion", playbook_key="turbo-speed-optimizer",
                    evidence={"raw_suggestion": legacy}, fingerprint="old")
        old, other = self.d._upsert_opportunities("factory", [
            base, dict(base, title="Unrelated cleanup", target_paths=["src/other.py"],
                       fingerprint="other", roi_score=2000, evidence={}),
        ])
        self.assertEqual(self.ingest(), 0)
        self.assertEqual(len(self.rows()), 2)
        with self.f.db.transaction() as conn:
            candidates, _ = self.d._plan_opportunities(conn, "factory", 2, set())
            self.assertEqual([c["id"] for c in candidates], [old["id"], other["id"]])
            stored = conn.execute("SELECT evidence_json FROM kaizen_opportunities WHERE id=?", (old["id"],)).fetchone()
            self.assertEqual(json.loads(stored[0])["raw_suggestion"]["acceptance_check"], self.item["acceptance_check"])

    def cycle(self, pre, post):
        self.f._seed_gateways("agy_local", "codex_local")
        self.d.observe_project("factory", run_checks=True, write_symbol_index=False)
        self.assertEqual(self.ingest(), 1)
        self.opp_id = self.rows()[0]["id"]

        def edit(path, opp, agents, profile):
            self.assertEqual(opp["pre_critique"]["acceptance_check"], self.item["acceptance_check"])
            (path / "src/app.py").write_text(
                "def add(a, b):\n    if type(a) is int and type(b) is int and b == 0:\n        return a\n    return a + b\n"
            )
            return {"ok": True, "tokens_used": 20}

        def answer(parsed):
            return {"ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra",
                    "tokens_used": 10, "parsed": parsed}

        self.build = Mock(side_effect=edit)
        self.before = Mock(side_effect=[answer(p) for p in pre]) if isinstance(pre, list) else Mock(return_value=answer(pre))
        self.after = Mock(return_value=answer(dict(vote="approve", confidence=0.95, required_fixes=[], **post)))
        return self.d.run_cycle(
            "factory", opportunity_id=self.opp_id, force_resource=True,
            pre_critic_invoke_fn=self.before, executor_fn=self.build, benchmark_fn=self.f._passing_bench,
            critic_invoke_fn=self.after, post_merge_verify_fn=lambda *a: {"ok": True},
        )["cycle"]

    def test_bad_pre_review_never_starts_builder(self):
        cycle = self.cycle(dict(self.review, symbol="removed"), {})
        self.assertEqual(cycle["failure_reason"], "proposal_evidence_missing", cycle)
        self.assertEqual(self.before.call_count, 2)
        self.assertEqual(cycle["tokens_used"], 20)
        self.build.assert_not_called()
        with self.f.db.connection() as conn:
            self.assertEqual(audit(conn, self.f.sample_dir)["pre_review_proceed_or_refined"]["cycles"], 0)

    def test_rejection_is_final(self):
        cycle = self.cycle({"decision": "reject", "analysis": "Already covered"}, {})
        self.assertEqual(cycle["failure_reason"], "astra_pre_reject", cycle)
        self.assertEqual(self.before.call_count, 1)
        self.build.assert_not_called()

    def test_one_corrected_review_can_proceed(self):
        cycle = self.cycle([dict(self.review, guardrails=[]), self.review], {
            "acceptance_passed": True, "acceptance_evidence": "add(a, 0) returned a by identity for a=10**5000",
        })
        self.assertIn("guardrails", self.before.call_args.kwargs["opportunity"]["review_validation_error"])
        self.assertEqual(self.build.call_count, 1)
        self.assertEqual(cycle["status"], "exported", cycle)

    def test_generic_pass_and_repeated_plan_are_not_results(self):
        for text in ("all tests passed", "mul(2, 3) returned 6", self.review["acceptance_check"]):
            self.assertFalse(proposals.acceptance_confirmed(
                {"acceptance_passed": True, "acceptance_evidence": text}, self.review))

    def test_unproven_approval_blocked_after_recheck(self):
        cycle = self.cycle(self.review, {})
        self.assertEqual(cycle["failure_reason"], "contradictory_critic_approval", cycle)
        self.assertEqual(self.after.call_count, 2)

    def test_branch_collision_preserves_existing_branch_and_checkpoints_changes(self):
        def collide(root, args, **kwargs):
            if args[0] == "branch" and any(a.startswith("kaizen/") for a in args):
                self.assertNotIn("-f", args)
                fixtures._git(root, "branch", args[1], "main")
            return fixtures.run_git(root, args, **kwargs)

        with patch("control_plane.autonomous_director.run_git", side_effect=collide):
            cycle = self.cycle(self.review, {"acceptance_passed": True, "acceptance_evidence":
                                           "add(10**5000, 0) returned the same object and add(2, 3) returned 5"})
        self.assertEqual(cycle["failure_reason"], "git_branch_failed", cycle)
        self.assertFalse(cycle["exported_branch"])
        self.assertTrue(cycle["checkpoint_path"] and Path(cycle["checkpoint_path"]).exists())
        self.assertEqual(self.rows()[0]["status"], "cooldown")

    def test_validated_review_exports_and_informs_future_review(self):
        cycle = self.cycle(self.review, {"acceptance_passed": True, "acceptance_evidence":
                                       "add(10**5000, 0) returned the same object and add(2, 3) returned 5"})
        self.assertEqual(cycle["status"], "exported", cycle)
        with self.f.db.connection() as conn:
            history = proposals.related_history(conn, dict(self.item, project_slug="factory"))
            self.assertIn(cycle["exported_branch"], history)
            self.assertFalse(proposals.related_history(conn, dict(project_slug="factory", target_paths=["src/other.py"])))
            report = audit(conn, self.f.sample_dir)
            self.assertEqual(report["final_approved"]["unique_kept"], 1)
            self.assertEqual(report["all_completed"]["merged"], 0)


if __name__ == "__main__":
    unittest.main()
