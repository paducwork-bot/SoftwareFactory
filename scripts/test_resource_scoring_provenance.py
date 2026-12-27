"""Regression tests for unified resource scoring, provenance, role, and benchmark logic."""

import importlib.util
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "dashboard"))

import resource_scoring  # noqa: E402
import server  # noqa: E402
from control_plane import github_scout, resource_intelligence, resource_trials  # noqa: E402
from control_plane.db import ControlPlaneDB  # noqa: E402
from test_control_plane_cp1 import _make_test_guard  # noqa: E402


def _load_scan_module():
    spec = importlib.util.spec_from_file_location("scan_resources_mod", ROOT / "scripts" / "scan-resources.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ResourceScoringProvenance(unittest.TestCase):
    def test_single_source_of_truth_bindings(self):
        self.assertIs(server._resource_evidence, resource_scoring.compute_resource_evidence)
        self.assertIs(server._get_display_score, resource_scoring.compute_display_score)
        self.assertIs(server.compute_combined_score, resource_scoring.compute_combined_score)
        self.assertIs(github_scout.compute_combined_score, resource_scoring.compute_combined_score)
        self.assertIs(github_scout.compute_display_score, resource_scoring.compute_display_score)
        self.assertIs(github_scout.resource_role_for_type, resource_scoring.resource_role_for_type)

    def test_catalog_fit_is_not_observed_usage_or_benchmark(self):
        row = {
            "id": "google-research-harness2",
            "auto_metrics": {"auto_score": 7.7},
            "auto_experience": {},
            "deep_summary": {"applicable_projects": [{"project": "factory"}]},
        }
        evidence = server._resource_evidence(row)
        self.assertEqual(evidence["usage_status"], "inferred_fit")
        self.assertEqual(evidence["score_basis"], "ecosystem_only")
        self.assertEqual(evidence["benchmark"]["status"], "not_run")
        self.assertFalse(evidence["has_experience"])

    def test_scanner_usage_and_task_trial_are_separate(self):
        row = {
            "id": "playwright",
            "auto_metrics": {"auto_score": 9.0},
            "auto_experience": {"projects_list": ["onlydict"], "experience_score": 8.0},
        }
        trial = {
            "contenders": [{"id": "playwright", "duration_ms": 1}, {"id": "other", "duration_ms": 2}],
            "winner_id": "playwright",
            "date": "2026-12-19",
        }
        evidence = server._resource_evidence(row, {"playwright": [trial]})
        self.assertEqual(evidence["usage_status"], "observed")
        self.assertEqual(evidence["score_basis"], "combined_evidence")
        self.assertEqual(evidence["benchmark"]["status"], "winner")
        self.assertEqual(evidence["benchmark"]["wins"], 1)
        self.assertEqual(evidence["benchmark"]["runs"], 1)
        self.assertEqual(evidence["benchmark"]["unverified_runs"], 0)

    def test_incomplete_and_malformed_trials_do_not_count_as_benchmark(self):
        row = {"id": "tool", "auto_metrics": {"auto_score": 8.0}}
        bad_trials = [
            {"contenders": [{"id": "tool"}, {"id": "other"}], "winner_id": "tool", "date": "2026-12-19"},
            {"contenders": [{"id": "tool", "duration_ms": 0}, {"id": "other", "duration_ms": 5}], "winner_id": "tool"},
            {"contenders": [{"id": "tool", "duration_ms": -2}, {"id": "other", "duration_ms": 5}], "winner_id": "tool"},
            {"contenders": [{"id": "tool", "duration_ms": math.nan}, {"id": "other", "duration_ms": 5}], "winner_id": "tool"},
            {"contenders": [{"id": "tool", "duration_ms": math.inf}, {"id": "other", "duration_ms": 5}], "winner_id": "tool"},
            {"contenders": [{"id": "tool", "duration_ms": True}, {"id": "other", "duration_ms": 5}], "winner_id": "tool"},
            {"contenders": [{"id": "tool", "duration_ms": 3}, {"id": "tool", "duration_ms": 4}], "winner_id": "tool"},
            {"contenders": [{"id": "tool", "duration_ms": 3}, {"id": "other", "duration_ms": 4}], "winner_id": ""},
            {"contenders": [{"id": "tool", "duration_ms": 3}], "winner_id": "tool"},
        ]
        for trial in bad_trials:
            self.assertFalse(resource_scoring.is_verified_trial(trial), f"Should reject {trial}")
            evidence = server._resource_evidence(row, {"tool": [trial]})
            self.assertEqual(evidence["benchmark"]["status"], "recorded_unverified")
            self.assertEqual(evidence["benchmark"]["runs"], 0)
            self.assertEqual(evidence["benchmark"]["unverified_runs"], 1)

    def test_manual_experience_with_inferred_fit_never_double_counts(self):
        rows = [
            {
                "id": "manual-plus-fit",
                "type": "tool",
                "auto_metrics": {"auto_score": 8.0},
                "experience": {"experience_score": 9.0},
                "usage": [],
                "deep_summary": {"applicable_projects": [{"project": "factory"}]},
            },
            {
                "id": "obs-only",
                "type": "reference",
                "auto_metrics": {},
                "auto_experience": {"projects_list": ["onlydict"], "experience_score": 7.5},
            },
            {
                "id": "fit-only",
                "type": "blueprint",
                "auto_metrics": {"auto_score": 7.7},
                "deep_summary": {"applicable_projects": [{"project": "factory"}]},
            },
            {
                "id": "bare-catalog",
                "type": "agent-skill",
            },
        ]
        for row in rows:
            row["evidence"] = resource_scoring.compute_resource_evidence(row)

        self.assertEqual(rows[0]["evidence"]["usage_status"], "recorded_evidence")
        self.assertEqual(rows[0]["evidence"]["score_basis"], "combined_evidence")
        self.assertEqual(resource_scoring.compute_display_score(rows[0]), 8.6)

        self.assertEqual(rows[1]["evidence"]["usage_status"], "observed")
        self.assertEqual(rows[1]["evidence"]["score_basis"], "experience_evidence")

        self.assertEqual(rows[2]["evidence"]["usage_status"], "inferred_fit")
        self.assertEqual(rows[2]["evidence"]["score_basis"], "ecosystem_only")

        self.assertEqual(rows[3]["evidence"]["usage_status"], "catalog_only")
        self.assertEqual(rows[3]["evidence"]["score_basis"], "unscored")

        summary = resource_scoring.summarize_resource_provenance(rows)
        self.assertEqual(summary["total"], 4)
        self.assertEqual(
            summary["observed"] + summary["recorded_evidence"] + summary["inferred_fit"] + summary["catalog_only"],
            summary["total"],
        )
        self.assertEqual(summary["observed"] + summary["unobserved"], summary["total"])
        self.assertEqual(summary["no_usage_evidence"], summary["inferred_fit"] + summary["catalog_only"])
        self.assertEqual(sum(summary["role_counts"].values()), summary["total"])
        self.assertEqual(sum(summary["score_basis_counts"].values()), summary["total"])

    def test_api_resources_filters_provenance_partitions_and_compare(self):
        reg_payload = {
            "last_scan": {"projects_scanned": 20},
            "trials": [
                {
                    "id": "trial-valid",
                    "date": "2026-12-19",
                    "task": "Valid benchmark",
                    "winner_id": "obs-tool",
                    "contenders": [
                        {"id": "obs-tool", "duration_ms": 12.5},
                        {"id": "rec-tool", "duration_ms": 25.0},
                    ],
                },
                {
                    "id": "trial-missing-ms",
                    "date": "2026-12-12",
                    "task": "Missing timing",
                    "winner_id": "cat-skill",
                    "contenders": [{"id": "cat-skill"}, {"id": "other"}],
                },
            ],
            "resources": [
                {
                    "id": "obs-tool",
                    "name": "Observed Tool",
                    "type": "tool",
                    "leverage_tier": "high_leverage",
                    "verdict": "essential",
                    "curated": True,
                    "auto_metrics": {"auto_score": 9.0},
                    "auto_experience": {"projects_list": ["onlydict"], "experience_score": 8.5},
                    "combined_score": 8.7,
                },
                {
                    "id": "rec-tool",
                    "name": "Recorded Tool",
                    "type": "reference",
                    "leverage_tier": "high_leverage",
                    "verdict": "effective",
                    "curated": True,
                    "auto_metrics": {"auto_score": 8.0},
                    "experience": {"experience_score": 9.0},
                    "usage": [],
                    "deep_summary": {"applicable_projects": [{"project": "factory"}]},
                    "combined_score": 8.6,
                },
                {
                    "id": "fit-bp",
                    "name": "Fit Blueprint",
                    "type": "blueprint",
                    "leverage_tier": "high_leverage",
                    "verdict": "not_tested",
                    "curated": True,
                    "auto_metrics": {"auto_score": 7.7},
                    "deep_summary": {"applicable_projects": [{"project": "factory"}]},
                },
                {
                    "id": "cat-skill",
                    "name": "Catalog Skill",
                    "type": "agent-skill",
                    "leverage_tier": "high_leverage",
                    "verdict": "not_tested",
                    "curated": True,
                    "auto_metrics": {"auto_score": 8.1},
                },
                {
                    "id": "base-fw",
                    "name": "Baseline FW",
                    "type": "framework",
                    "leverage_tier": "baseline",
                    "verdict": "essential",
                    "curated": True,
                    "auto_metrics": {"auto_score": 9.5},
                    "auto_experience": {"projects_list": ["onlydict"], "experience_score": 9.0},
                    "combined_score": 9.2,
                },
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            reg_path = Path(tmp) / "registry.json"
            reg_path.write_text(json.dumps(reg_payload), encoding="utf-8")
            with mock.patch.object(server, "REGISTRY_PATH", reg_path), mock.patch.object(server, "_CONTROL_PLANE", None):
                res = server.api_resources({"significant": ["all"]})
                m = res["meta"]
                self.assertEqual(m["total"], 5)
                self.assertEqual(m["filtered"], 4)
                self.assertEqual(m["runnable_count"] + m["reference_count"] + m["blueprint_type_count"], 4)
                self.assertEqual(m["observed_usage_in_pool"], 1)
                self.assertEqual(m["evidence_in_pool"], 1)
                self.assertEqual(m["inferred_fit_in_pool"], 1)
                self.assertEqual(m["catalog_only_in_pool"], 1)
                self.assertEqual(m["no_usage_in_pool"], 2)
                self.assertEqual(m["benchmarked_in_pool"], 2)
                self.assertEqual(m["unverified_trials_in_pool"], 1)

                by_id = {r["id"]: r for r in res["resources"]}
                self.assertTrue(by_id["obs-tool"]["auto_pickable"])
                self.assertFalse(by_id["fit-bp"]["auto_pickable"])
                self.assertFalse(by_id["cat-skill"]["auto_pickable"])

                # Filter queries align 1:1 with provenance partitions
                self.assertEqual([r["id"] for r in server.api_resources({"significant": ["all"], "usage": ["observed"]})["resources"]], ["obs-tool"])
                self.assertEqual([r["id"] for r in server.api_resources({"significant": ["all"], "usage": ["recorded_evidence"]})["resources"]], ["rec-tool"])
                self.assertEqual({r["id"] for r in server.api_resources({"significant": ["all"], "usage": ["no_usage"]})["resources"]}, {"fit-bp", "cat-skill"})
                self.assertEqual([r["id"] for r in server.api_resources({"significant": ["all"], "role": ["blueprint"]})["resources"]], ["fit-bp"])
                self.assertEqual({r["id"] for r in server.api_resources({"significant": ["all"], "benchmark": ["verified"]})["resources"]}, {"obs-tool", "rec-tool"})
                self.assertEqual([r["id"] for r in server.api_resources({"significant": ["all"], "benchmark": ["unverified"]})["resources"]], ["cat-skill"])

                # Compare endpoint attaches evidence, trial eligibility, and trial verified flags
                fake_cp = mock.MagicMock()
                fake_cp.scout.db = None
                fake_cp.scout.catalog_with_safety.side_effect = lambda rows: rows
                fake_cp.scout.adoption_error.side_effect = (
                    lambda item, **kw: "Không thể áp dụng tài nguyên (needs_benchmark)."
                    if item["id"] == "cat-skill"
                    else ""
                )
                cmp_res = server.api_resource_compare({"ids": ["obs-tool,cat-skill"]}, cp=fake_cp)
                cmp_by_id = {r["id"]: r for r in cmp_res["resources"]}
                self.assertEqual(cmp_by_id["obs-tool"]["evidence"]["benchmark"]["status"], "winner")
                self.assertTrue(cmp_by_id["obs-tool"]["trial_eligible"])
                self.assertEqual(cmp_by_id["obs-tool"]["trial_block_reason"], "")
                self.assertEqual(cmp_by_id["cat-skill"]["evidence"]["benchmark"]["status"], "recorded_unverified")
                self.assertFalse(cmp_by_id["cat-skill"]["trial_eligible"])
                self.assertIn("needs_benchmark", cmp_by_id["cat-skill"]["trial_block_reason"])
                trial_flags = {t["id"]: t["verified"] for t in cmp_res["trials"]}
                self.assertTrue(trial_flags["trial-valid"])
                self.assertFalse(trial_flags["trial-missing-ms"])

    def test_write_champion_records_timing_honestly_and_does_not_fake_auto_score(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg_path = Path(tmp) / "registry.json"
            reg_path.write_text(json.dumps({"resources": [], "trials": []}), encoding="utf-8")
            scout = object.__new__(github_scout.GitHubScoutEngine)
            scout.registry_path = reg_path
            scout.sync_ai_tooling_index_markdown = lambda: ""

            ok_timed = scout._write_champion(
                slot_key="code-pruning-analysis",
                winner_full_name="acme/fast-pruner",
                winner_url="https://github.com/acme/fast-pruner",
                arena_report={
                    "challenger_score": 88.0,
                    "champion_id": "softwarefactory/kaizen-3d-scanner",
                    "champion_score": 70.0,
                    "champion_execution_ms": 42.0,
                    "verification_tier": "slot_benchmark",
                    "smoke": {"execution_ms": 18.5},
                },
                retired_ids=[],
                candidate={"stars": 250, "language": "Python"},
                install_path="/Volumes/WD_BLACK/System/Tools/pruner.sh",
            )
            self.assertTrue(ok_timed)
            reg = json.loads(reg_path.read_text(encoding="utf-8"))
            entry = reg["resources"][0]
            self.assertEqual(entry["resource_role"], "runnable_asset")
            self.assertEqual(entry["leverage_tier"], "high_leverage")
            self.assertIsNone(entry["auto_metrics"]["auto_score"])
            self.assertEqual(entry["combined_score"], 8.8)

            by_id = resource_scoring.index_trials_by_resource(reg["trials"])
            ev = resource_scoring.compute_resource_evidence(entry, by_id)
            self.assertEqual(ev["score_basis"], "experience_evidence")
            self.assertEqual(ev["benchmark"]["status"], "winner")
            self.assertEqual(ev["benchmark"]["runs"], 1)

            # Untimed incumbent must stay recorded_unverified (never fabricated)
            ok_untimed = scout._write_champion(
                slot_key="agent-skills-orchestration",
                winner_full_name="acme/untimed-skill",
                winner_url="https://github.com/acme/untimed-skill",
                arena_report={
                    "challenger_score": 90.0,
                    "champion_id": "softwarefactory/context-compiler-v3",
                    "champion_score": 70.0,
                    "champion_execution_ms": None,
                    "verification_tier": "skill_verified",
                    "smoke": {"execution_ms": 0.0},
                },
                retired_ids=[],
                candidate={"stars": 120},
                install_path="",
            )
            self.assertTrue(ok_untimed)
            reg2 = json.loads(reg_path.read_text(encoding="utf-8"))
            untimed_entry = next(r for r in reg2["resources"] if r["id"] == "acme-untimed-skill")
            by_id2 = resource_scoring.index_trials_by_resource(reg2["trials"])
            ev2 = resource_scoring.compute_resource_evidence(untimed_entry, by_id2)
            self.assertEqual(ev2["benchmark"]["status"], "recorded_unverified")
            self.assertEqual(ev2["benchmark"]["runs"], 0)

    def test_docker_trial_eligibility_typed_validation(self):
        self.assertTrue(resource_trials.has_supported_test_paths(["README.md", "tests/test_core.py"]))
        self.assertTrue(resource_trials.has_supported_test_paths(["src/a.test.mjs"]))
        self.assertFalse(resource_trials.has_supported_test_paths(["node_modules/pkg/a.test.js", "src/app.ts"]))
        self.assertFalse(resource_trials.has_supported_test_paths(["tests/helper.py", "spec/foo.rb"]))

        # Legacy minimal fixture and malformed JSON remain safely eligible
        self.assertEqual(resource_trials.trial_eligibility({"license": "MIT"}), (True, []))
        self.assertEqual(resource_trials.trial_eligibility("{not-json"), (True, []))
        self.assertEqual(resource_trials.trial_eligibility({"size_kb": 65536, "has_supported_tests": True}), (True, []))
        self.assertEqual(resource_trials.trial_eligibility({"size_kb": True, "structure": {"files_count": True}}), (True, []))

        ok_over, reasons_over = resource_trials.trial_eligibility({
            "truncated": True,
            "size_kb": 65537,
            "has_supported_tests": False,
            "structure": {"files_count": 20001, "has_tests": False},
        })
        self.assertFalse(ok_over)
        self.assertEqual(
            set(reasons_over),
            {"truncated_tree", "oversized_repo", "too_many_files", "no_tests_detected", "no_supported_test_runner"},
        )

    def test_scan_project_skills_lock_requires_verified_disk_files_and_rejects_symlinks(self):
        scan_mod = _load_scan_module()
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "demo-app"
            outside = Path(tmp) / "outside.md"
            outside.write_text("# outside", encoding="utf-8")
            (proj / ".agents" / "skills" / "tdd").mkdir(parents=True)
            (proj / ".agents" / "skills" / "tdd" / "SKILL.md").write_text("# tdd", encoding="utf-8")
            (proj / ".claude" / "skills" / "review").mkdir(parents=True)
            (proj / ".claude" / "skills" / "review" / "SKILL.md").write_text("# review", encoding="utf-8")
            # Symlink escaping project must be rejected
            (proj / ".agents" / "skills" / "evil").mkdir(parents=True)
            (proj / ".agents" / "skills" / "evil" / "SKILL.md").symlink_to(outside)

            lock = {
                "version": 2,
                "skills": {
                    "tdd": {"source": "addyosmani/agent-skills", "commit": "e997ac5b9a74eab332d5e9793bb38a38c8cfdd74"},
                    "review": {"source": "https://github.com/addyosmani/agent-skills.git", "commit": "e997ac5b9a74eab332d5e9793bb38a38c8cfdd74"},
                    "missing-skill": {"source": "mattpocock/skills", "commit": "1111111111111111111111111111111111111111"},
                    "evil": {"source": "anthropics/skills", "commit": "2222222222222222222222222222222222222222"},
                },
            }
            (proj / "skills-lock.json").write_text(json.dumps(lock), encoding="utf-8")
            detected = scan_mod.scan_project_skills_lock(proj)
            self.assertEqual(set(detected.keys()), {"addyosmani-agent-skills"})
            self.assertEqual(detected["addyosmani-agent-skills"]["version"], "2 skills@e997ac5b")
            self.assertNotIn("mattpocock-skills", detected)
            self.assertNotIn("anthropics-skills", detected)

    def test_slot_matrix_active_champion_blueprint_score_and_compare_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sf_root = tmp_path / "sf"
            (sf_root / "shared" / "resource-registry").mkdir(parents=True)
            (sf_root / "knowledge-base" / "patterns" / "github-blueprints").mkdir(parents=True)
            reg_path = sf_root / "shared" / "resource-registry" / "registry.json"
            reg_path.write_text(json.dumps({"resources": [], "trials": []}), encoding="utf-8")

            guard = _make_test_guard(tmp_path)
            db = ControlPlaneDB(guard)
            try:
                db.initialize()
                scout = github_scout.GitHubScoutEngine(db, guard, sf_root=sf_root)
                scout.ensure_default_slots()

                # 1. Server-computed active_champion & blocked_primary when primary is unavailable
                with db.transaction() as conn:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO capability_slot_entries (
                            slot_key, resource_id, display_name, role, repo_url, install_path,
                            arena_score, execution_ms, footprint_kb, dependency_count,
                            runnable_verified, evidence_json, promoted_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            "agent-skills-orchestration",
                            "acme/blocked-primary",
                            "Blocked Primary",
                            "primary",
                            "https://github.com/acme/blocked-primary",
                            "/nonexistent/blocked.sh",
                            95.0,
                            10.0,
                            12.0,
                            0,
                            1,
                            "{}",
                            "2026-12-19T00:00:00Z",
                            "2026-12-19T00:00:00Z",
                        ),
                    )
                matrix = scout.get_slot_matrix()
                slot = next(s for s in matrix if s["slot_key"] == "agent-skills-orchestration")
                self.assertEqual(slot["primary"]["resource_id"], "acme/blocked-primary")
                self.assertEqual(slot["blocked_primary"]["resource_id"], "acme/blocked-primary")
                self.assertEqual(slot["active_reason"], "fallback_due_to_unavailable_primary")
                self.assertEqual(slot["active_champion"]["resource_id"], "softwarefactory/context-compiler-v3")
                self.assertEqual(slot["preferred"]["resource_id"], slot["active_champion"]["resource_id"])

                # 2. distill_repo_blueprint does NOT fabricate star-heuristic auto_score
                bp = scout.distill_repo_blueprint(
                    "acme/clean-blueprint",
                    inspection={
                        "ok": True,
                        "complete": True,
                        "repo_full_name": "acme/clean-blueprint",
                        "repo_url": "https://github.com/acme/clean-blueprint",
                        "meta": {
                            "full_name": "acme/clean-blueprint",
                            "html_url": "https://github.com/acme/clean-blueprint",
                            "stargazers_count": 50000,
                            "language": "Python",
                            "description": "Clean-room orchestration blueprint",
                            "topics": ["agent", "workflow"],
                            "license": {"spdx_id": "MIT"},
                            "private": False,
                            "archived": False,
                            "disabled": False,
                        },
                        "pre_audit": {"ok": True, "risk_level": "low"},
                        "tree_paths": ["README.md", "src/orchestrator.py", "tests/test_core.py"],
                        "manifests": {"README.md": "# Clean Blueprint\nUses checkpoint recovery and budget caps."},
                    },
                )
                self.assertTrue(bp["ok"], bp)
                reg_after_bp = json.loads(reg_path.read_text(encoding="utf-8"))
                self.assertEqual(len(reg_after_bp["resources"]), 1)
                bp_entry = reg_after_bp["resources"][0]
                bp_id = bp_entry["id"]
                self.assertIsNone(bp_entry["auto_metrics"]["auto_score"])
                self.assertIsNone(bp_entry["auto_metrics"]["fetched_at"])
                self.assertIsNone(bp_entry["combined_score"])

                # 3. api_resource_compare matches _validate_resource_evidence for unscreened GitHub repo
                reg_after_bp["resources"].append({
                    "id": "unscreened-gh-tool",
                    "name": "Unscreened GH Tool",
                    "type": "tool",
                    "url": "https://github.com/acme/unscreened-tool",
                    "verdict": "not_tested",
                    "leverage_tier": "high_leverage",
                })
                reg_path.write_text(json.dumps(reg_after_bp), encoding="utf-8")
                fake_rt = SimpleNamespace(scout=scout)
                with mock.patch.object(server, "REGISTRY_PATH", reg_path):
                    cmp_out = server.api_resource_compare(
                        {"ids": [f"{bp_id},unscreened-gh-tool"]},
                        cp=fake_rt,
                    )
                cmp_by_id = {r["id"]: r for r in cmp_out["resources"]}
                self.assertFalse(cmp_by_id["unscreened-gh-tool"]["trial_eligible"])
                self.assertEqual(
                    cmp_by_id["unscreened-gh-tool"]["trial_block_reason"],
                    "Cần xác minh đúng phiên bản GitHub.",
                )

                # 4. ResourceIntelligence.summary() exposes trial_prefilter_excluded
                ri = resource_intelligence.ResourceIntelligence(scout)
                scout.upsert_candidate(
                    {
                        "full_name": "acme/no-tests-repo",
                        "html_url": "https://github.com/acme/no-tests-repo",
                        "stargazers_count": 500,
                        "language": "Python",
                        "archived": False,
                        "description": "Code pruning tool",
                    },
                    hint_slot="code-pruning-analysis",
                    hint_track="direct_code",
                    allow_low_stars=True,
                )
                with db.transaction() as conn:
                    conn.execute(
                        "UPDATE github_candidates SET status='discovered', track='direct_code', execution_policy='track_a_sandbox', slot_key='code-pruning-analysis' WHERE repo_full_name=?",
                        ("acme/no-tests-repo",),
                    )
                    conn.execute(
                        """
                        INSERT INTO resource_reviews (
                            repo, sha, decision, checked_at, evidence_json, ai_json
                        ) VALUES (?, ?, ?, datetime('now'), ?, ?)
                        """,
                        (
                            "acme/no-tests-repo",
                            "a" * 40,
                            "screened",
                            json.dumps({
                                "license": "MIT",
                                "size_kb": 120,
                                "has_supported_tests": False,
                                "structure": {"files_count": 12, "has_tests": False},
                            }),
                            "{}",
                        ),
                    )
                summary = ri.summary()
                prefilter = summary["supply"]["trial_prefilter_excluded"]
                self.assertEqual(prefilter.get("no_tests_detected"), 1)
                self.assertEqual(prefilter.get("no_supported_test_runner"), 1)
            finally:
                db.close_all_connections()

    def test_dashboard_ui_removes_misleading_labels_and_keeps_unified_controls(self):
        html = (ROOT / "dashboard" / "index.html").read_text(encoding="utf-8")
        catalog_js = (ROOT / "dashboard" / "static" / "resource-catalog.js").read_text(encoding="utf-8")
        self.assertIn("/static/resource-catalog.js", html)
        for text in (html, catalog_js):
            for forbidden in (
                "Auto-fit:",
                "Chưa phát hiện trong 15 projects",
                "Dự án AI tự động ưu tiên khớp khi làm việc",
                "Add Manual Evidence",
                "Refresh GitHub/npm",
            ):
                self.assertNotIn(forbidden, text)
        for required in (
            "Fit suy luận:",
            "role:blueprint",
            "usage:recorded",
            "usage:no_usage",
            "Ecosystem only",
            "formatScoreBreakdown",
            "open-custom-compare",
            "trial_eligible",
        ):
            self.assertIn(required, catalog_js)


if __name__ == "__main__":
    unittest.main()
