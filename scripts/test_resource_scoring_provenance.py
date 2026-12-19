"""Regression tests for unified resource scoring, provenance, role, and benchmark logic."""

import json
import math
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "dashboard"))

import resource_scoring  # noqa: E402
import server  # noqa: E402
from control_plane import github_scout  # noqa: E402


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

                # Compare endpoint attaches evidence and trial verified flags
                fake_cp = mock.MagicMock()
                fake_cp.scout.catalog_with_safety.side_effect = lambda rows: rows
                cmp_res = server.api_resource_compare({"ids": ["obs-tool,cat-skill"]}, cp=fake_cp)
                cmp_by_id = {r["id"]: r for r in cmp_res["resources"]}
                self.assertEqual(cmp_by_id["obs-tool"]["evidence"]["benchmark"]["status"], "winner")
                self.assertEqual(cmp_by_id["cat-skill"]["evidence"]["benchmark"]["status"], "recorded_unverified")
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

    def test_dashboard_ui_removes_misleading_labels_and_keeps_unified_controls(self):
        html = (ROOT / "dashboard" / "index.html").read_text(encoding="utf-8")
        for forbidden in (
            "Auto-fit:",
            "Chưa phát hiện trong 15 projects",
            "Dự án AI tự động ưu tiên khớp khi làm việc",
            "Add Manual Evidence",
            "Refresh GitHub/npm",
        ):
            self.assertNotIn(forbidden, html)
        for required in (
            "Fit suy luận:",
            "role:blueprint",
            "usage:recorded",
            "usage:no_usage",
            "Ecosystem only",
            "formatScoreBreakdown",
        ):
            self.assertIn(required, html)


if __name__ == "__main__":
    unittest.main()
