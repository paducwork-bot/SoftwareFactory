#!/usr/bin/env python3
"""Standalone regression tests for compare_test_manifests and Pareto manifest comparability."""

from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path
from typing import Any

SF_ROOT = Path(__file__).resolve().parent.parent
if str(SF_ROOT / "dashboard") not in sys.path:
    sys.path.insert(0, str(SF_ROOT / "dashboard"))

from control_plane.kaizen_pareto import (  # noqa: E402
    compare_test_manifests,
    evaluate_pareto_ratchet,
)


def _structured_snapshot(
    *,
    total_passed: int = 86,
    core_passed: int = 86,
    failed: int = 0,
    status: str = "passed",
    returncode: int = 0,
    via: str | None = "verify_command",
    include_verify_entry: bool = True,
    elapsed_ms: float | None = 1200.0,
    added_passed: int | None = None,
    added_failed: int = 0,
    added_ok: bool = True,
    added_files: list[str] | None = None,
    effective_loc: int = 1000,
    context_tokens_est: int = 20000,
    container_key: str = "details",
    extra_top: dict[str, Any] | None = None,
    extra_checks: dict[str, Any] | None = None,
) -> dict[str, Any]:
    test_chk: dict[str, Any] = {
        "ok": status == "passed" and returncode == 0 and failed == 0,
        "status": status,
        "returncode": returncode,
        "infra_error": False,
        "passed": core_passed,
        "failed": failed,
    }
    if elapsed_ms is not None:
        test_chk["elapsed_ms"] = elapsed_ms
    if via is not None:
        test_chk["via"] = via

    checks: dict[str, Any] = {"test": test_chk}
    if include_verify_entry:
        checks["verify_command"] = {
            "ok": status == "passed" and returncode == 0 and failed == 0,
            "status": status,
            "returncode": returncode,
            "infra_error": False,
            "elapsed_ms": elapsed_ms if elapsed_ms is not None else 1200.0,
            "passed": core_passed,
            "failed": failed,
        }
    if added_passed is not None or added_files is not None:
        checks["added_regression_tests"] = {
            "ok": added_ok,
            "returncode": 0 if added_ok else 1,
            "elapsed_ms": 150.0,
            "files": list(added_files or []),
            "passed": int(added_passed or 0),
            "failed": int(added_failed),
        }
    if extra_checks:
        checks.update(extra_checks)

    snap: dict[str, Any] = {
        "effective_loc": effective_loc,
        "duplicate_lines_est": 20,
        "duplicate_lines_version": 2,
        "dead_export_candidates": 4,
        "context_tokens_est": context_tokens_est,
        "oversized_files_count": 2,
        "test_ms": 1200.0,
        "test_passed": total_passed,
        "test_failed": failed,
        "type_errors": 0,
        "lint_errors": 0,
        "test_status": status,
        "test_returncode": returncode,
        "infra_error": False,
        container_key: {
            "duplicate_lines_version": 2,
            "infra_error": False,
            "checks": checks,
        },
    }
    if extra_top:
        snap.update(extra_top)
    return snap


class TestKaizenManifestComparability(unittest.TestCase):
    def test_01_valid_comparable_manifests_unchanged_in_both_modes(self) -> None:
        base = _structured_snapshot(total_passed=86, core_passed=86, effective_loc=1000)
        cand = _structured_snapshot(total_passed=86, core_passed=86, effective_loc=850)
        base_orig = copy.deepcopy(base)
        cand_orig = copy.deepcopy(cand)

        cmp_res = compare_test_manifests(base, cand)
        self.assertIs(cmp_res["comparable"], True)
        self.assertEqual(cmp_res["classification"], "comparable_ok")
        self.assertFalse(cmp_res["blocking"])
        self.assertFalse(cmp_res["route_to_infra_verification"])
        self.assertEqual(cmp_res["issues"], [])

        for mode, expected_verdict in (
            ("metric_3d", "pareto_improved"),
            ("reliability_upgrade", "reliability_verified"),
        ):
            with self.subTest(mode=mode):
                v = evaluate_pareto_ratchet(
                    base, cand, target_axis="space", min_improvement_pct=3.0, opportunity_mode=mode
                )
                self.assertTrue(v["accepted"])
                self.assertEqual(v["verdict"], expected_verdict)
                self.assertFalse(v["infra_error"])
                self.assertEqual(v["test_manifest_comparison"]["classification"], "comparable_ok")

        # Pure & non-mutating
        self.assertEqual(base, base_orig)
        self.assertEqual(cand, cand_orig)

    def test_02_compatible_core_drop_classified_as_confirmed_regression(self) -> None:
        base = _structured_snapshot(total_passed=86, core_passed=86, effective_loc=1000)
        cand = _structured_snapshot(total_passed=80, core_passed=80, effective_loc=850)

        cmp_res = compare_test_manifests(base, cand)
        self.assertIs(cmp_res["comparable"], True)
        self.assertEqual(cmp_res["classification"], "confirmed_regression")
        self.assertTrue(cmp_res["blocking"])
        self.assertFalse(cmp_res["route_to_infra_verification"])
        self.assertIn("core_suite_pass_count_dropped", cmp_res["issues"])

        for mode in ("metric_3d", "reliability_upgrade"):
            with self.subTest(mode=mode):
                v = evaluate_pareto_ratchet(base, cand, target_axis="space", opportunity_mode=mode)
                self.assertFalse(v["accepted"])
                self.assertEqual(v["verdict"], "invariant_failed")
                self.assertFalse(v["infra_error"])
                self.assertTrue(any("Passing test count dropped from 86 to 80" in r for r in v["reasons"]))
                self.assertEqual(v["test_manifest_comparison"]["classification"], "confirmed_regression")
                self.assertFalse(v["test_manifest_comparison"]["route_to_infra_verification"])

    def test_03_new_tests_compensating_for_dropped_baseline_tests_blocks_merge(self) -> None:
        base = _structured_snapshot(total_passed=86, core_passed=86, effective_loc=1000)
        for label, cand in (
            (
                "with_added_entry",
                _structured_snapshot(
                    total_passed=92,
                    core_passed=80,
                    added_passed=12,
                    added_files=["scripts/test_new_masking.py"],
                    effective_loc=850,
                ),
            ),
            (
                "without_added_entry",
                _structured_snapshot(total_passed=92, core_passed=80, effective_loc=850),
            ),
        ):
            with self.subTest(case=label):
                cmp_res = compare_test_manifests(base, cand)
                self.assertIs(cmp_res["comparable"], True)
                self.assertEqual(cmp_res["classification"], "confirmed_regression")
                self.assertTrue(cmp_res["blocking"])
                self.assertFalse(cmp_res["route_to_infra_verification"])
                self.assertIn("core_suite_drop_masked_by_added_tests", cmp_res["issues"])
                for mode in ("metric_3d", "reliability_upgrade"):
                    v = evaluate_pareto_ratchet(base, cand, target_axis="space", opportunity_mode=mode)
                    self.assertFalse(v["accepted"])
                    self.assertEqual(v["verdict"], "invariant_failed")
                    self.assertTrue(any("Core test suite passing count dropped from 86 to 80" in r for r in v["reasons"]))

    def test_04_discovery_scope_mismatch_intact_core_blocks_and_routes_to_infra(self) -> None:
        base = _structured_snapshot(
            total_passed=101,
            core_passed=86,
            added_passed=15,
            added_files=["scripts/test_prev_cycle.py"],
            container_key="metrics_detail",
            effective_loc=1000,
        )
        cand_intact = _structured_snapshot(
            total_passed=96,
            core_passed=86,
            added_passed=10,
            added_files=["scripts/test_curr_cycle.py"],
            effective_loc=850,
        )
        for mode in ("metric_3d", "reliability_upgrade"):
            with self.subTest(mode=mode):
                v = evaluate_pareto_ratchet(base, cand_intact, target_axis="space", opportunity_mode=mode)
                self.assertFalse(v["accepted"])
                self.assertEqual(v["verdict"], "invariant_failed")
                self.assertFalse(v["infra_error"])
                self.assertTrue(any("Passing test count dropped from 101 to 96" in r for r in v["reasons"]))
                mc = v["test_manifest_comparison"]
                self.assertIs(mc["comparable"], False)
                self.assertEqual(mc["classification"], "incomparable_manifest")
                self.assertTrue(mc["route_to_infra_verification"])
                self.assertIn("discovery_scope_mismatch", mc["issues"])

    def test_05_discovery_scope_mismatch_flat_candidate_blocks_without_infra_route(self) -> None:
        base = _structured_snapshot(
            total_passed=101,
            core_passed=86,
            added_passed=15,
            added_files=["scripts/test_prev_cycle.py"],
            container_key="metrics_detail",
            effective_loc=1000,
        )
        cand_flat = {
            "effective_loc": 850,
            "duplicate_lines_est": 20,
            "duplicate_lines_version": 2,
            "test_passed": 96,
            "test_failed": 0,
            "type_errors": 0,
            "lint_errors": 0,
            "test_status": "passed",
            "test_returncode": 0,
            "infra_error": False,
        }
        for mode in ("metric_3d", "reliability_upgrade"):
            with self.subTest(mode=mode):
                v = evaluate_pareto_ratchet(base, cand_flat, target_axis="space", opportunity_mode=mode)
                self.assertFalse(v["accepted"])
                self.assertEqual(v["verdict"], "invariant_failed")
                mc = v["test_manifest_comparison"]
                self.assertIs(mc["comparable"], False)
                self.assertEqual(mc["classification"], "incomparable_manifest")
                self.assertFalse(mc["route_to_infra_verification"])
                self.assertIn("baseline_added_scope_unmatched", mc["issues"])

        # Candidate running MORE added tests (86 + 20 = 106 >= 101) with intact core is accepted
        cand_more = _structured_snapshot(
            total_passed=106,
            core_passed=86,
            added_passed=20,
            added_files=["scripts/test_more.py"],
            effective_loc=850,
        )
        v_more = evaluate_pareto_ratchet(base, cand_more, target_axis="space", opportunity_mode="reliability_upgrade")
        self.assertTrue(v_more["accepted"])
        self.assertEqual(v_more["test_manifest_comparison"]["classification"], "comparable_ok")

    def test_06_execution_mode_mismatch_blocks_without_auto_infra_exemption(self) -> None:
        base = _structured_snapshot(
            total_passed=86, core_passed=86, via="verify_command", include_verify_entry=True, effective_loc=1000
        )
        cand_fallback = _structured_snapshot(
            total_passed=86, core_passed=86, via=None, include_verify_entry=False, elapsed_ms=900.0, effective_loc=850
        )
        for mode in ("metric_3d", "reliability_upgrade"):
            with self.subTest(mode=mode):
                v = evaluate_pareto_ratchet(base, cand_fallback, target_axis="space", opportunity_mode=mode)
                self.assertFalse(v["accepted"])
                self.assertEqual(v["verdict"], "invariant_failed")
                mc = v["test_manifest_comparison"]
                self.assertIs(mc["comparable"], False)
                self.assertEqual(mc["classification"], "incomparable_manifest")
                self.assertFalse(mc["route_to_infra_verification"])
                self.assertIn("execution_mode_mismatch", mc["issues"])

    def test_07_candidate_runner_skipped_or_unavailable_blocks_without_infra_exemption(self) -> None:
        base = _structured_snapshot(
            total_passed=86, core_passed=86, via="verify_command", include_verify_entry=True, effective_loc=1000
        )
        for bad_status in ("skipped", "unavailable"):
            cand_skip = _structured_snapshot(
                total_passed=0,
                core_passed=0,
                status=bad_status,
                returncode=0,
                via=None,
                include_verify_entry=False,
                effective_loc=850,
            )
            with self.subTest(status=bad_status):
                v = evaluate_pareto_ratchet(base, cand_skip, target_axis="space", opportunity_mode="reliability_upgrade")
                self.assertFalse(v["accepted"])
                self.assertEqual(v["verdict"], "invariant_failed")
                mc = v["test_manifest_comparison"]
                self.assertIs(mc["comparable"], False)
                self.assertFalse(mc["route_to_infra_verification"])
                self.assertIn("candidate_runner_unavailable_or_skipped", mc["issues"])

    def test_08_truncated_metrics_json_blocks_and_routes_to_infra(self) -> None:
        base_trunc = {
            "effective_loc": 1000,
            "test_passed": 86,
            "test_failed": 0,
            "metrics_json": '{"checks": {"test": {"status": "passed", "passed": 86',
            "metrics_detail": {},
        }
        cand_ok = _structured_snapshot(total_passed=86, core_passed=86, effective_loc=850)
        for mode in ("metric_3d", "reliability_upgrade"):
            with self.subTest(mode=mode):
                v = evaluate_pareto_ratchet(base_trunc, cand_ok, target_axis="space", opportunity_mode=mode)
                self.assertFalse(v["accepted"])
                self.assertEqual(v["verdict"], "invariant_failed")
                mc = v["test_manifest_comparison"]
                self.assertIs(mc["comparable"], False)
                self.assertEqual(mc["classification"], "incomparable_manifest")
                self.assertTrue(mc["route_to_infra_verification"])
                self.assertIn("baseline_truncated_metrics_json", mc["issues"])

    def test_09_malformed_metadata_types_and_count_contradictions_route_to_infra(self) -> None:
        base_valid = _structured_snapshot(total_passed=86, core_passed=86, effective_loc=1000)
        cand_ok = _structured_snapshot(total_passed=86, core_passed=86, effective_loc=850)
        malformed_cases: list[tuple[str, dict[str, Any], str]] = [
            ("details_wrong_type", {**cand_ok, "details": "not-a-dict"}, "candidate_malformed_details_container"),
            ("checks_wrong_type", {**cand_ok, "details": {"checks": ["bad"]}}, "candidate_malformed_checks_container"),
            ("test_check_wrong_type", {**cand_ok, "details": {"checks": {"test": 123}}}, "candidate_malformed_check_test"),
            ("top_level_non_int_passed", {**cand_ok, "test_passed": "not-an-int"}, "candidate_malformed_test_passed"),
            (
                "bool_passed_in_check",
                {
                    **cand_ok,
                    "details": {"checks": {"test": {"status": "passed", "returncode": 0, "passed": True, "failed": 0}}},
                },
                "candidate_malformed_test_passed",
            ),
            (
                "float_passed_in_check",
                {
                    **cand_ok,
                    "details": {"checks": {"test": {"status": "passed", "returncode": 0, "passed": 85.9, "failed": 0}}},
                },
                "candidate_malformed_test_passed",
            ),
            (
                "test_vs_verify_mismatch",
                {
                    **cand_ok,
                    "details": {
                        "checks": {
                            "test": {"status": "passed", "returncode": 0, "passed": 86, "failed": 0, "via": "verify_command"},
                            "verify_command": {"status": "passed", "returncode": 0, "passed": 80, "failed": 0},
                        }
                    },
                },
                "candidate_inconsistent_test_and_verify_passed",
            ),
            (
                "total_below_core",
                _structured_snapshot(total_passed=80, core_passed=86, effective_loc=850),
                "candidate_inconsistent_total_test_passed",
            ),
            (
                "total_contradicts_core_plus_added",
                _structured_snapshot(total_passed=95, core_passed=86, added_passed=4, effective_loc=850),
                "candidate_inconsistent_total_test_passed",
            ),
            (
                "non_canonical_status",
                _structured_snapshot(total_passed=86, core_passed=86, status="weird_state", effective_loc=850),
                "candidate_malformed_test_status",
            ),
        ]
        for label, bad_cand, expected_issue in malformed_cases:
            with self.subTest(case=label):
                v = evaluate_pareto_ratchet(
                    base_valid, bad_cand, target_axis="space", opportunity_mode="reliability_upgrade"
                )
                self.assertFalse(v["accepted"])
                self.assertEqual(v["verdict"], "invariant_failed")
                mc = v["test_manifest_comparison"]
                self.assertIs(mc["comparable"], False)
                self.assertEqual(mc["classification"], "incomparable_manifest")
                self.assertTrue(mc["route_to_infra_verification"])
                self.assertIn(expected_issue, mc["issues"])

    def test_10_higher_total_with_intact_core_and_no_added_entry_remains_accepted(self) -> None:
        # Regression for cloned-baseline fixtures (e.g. test_25) where top-level test_passed rises
        # above inherited core_passed without an added_regression_tests entry while core is intact.
        base = _structured_snapshot(
            total_passed=2, core_passed=2, container_key="metrics_detail", effective_loc=100
        )
        cand = dict(base)
        cand["test_passed"] = 7
        cand["test_failed"] = 0
        cand["effective_loc"] = 80
        cand["context_tokens_est"] = 16000

        cmp_res = compare_test_manifests(base, cand)
        self.assertIs(cmp_res["comparable"], True)
        self.assertEqual(cmp_res["classification"], "comparable_ok")
        self.assertFalse(cmp_res["blocking"])
        self.assertFalse(cmp_res["route_to_infra_verification"])

        for mode in ("metric_3d", "reliability_upgrade"):
            with self.subTest(mode=mode):
                v = evaluate_pareto_ratchet(base, cand, target_axis="space", opportunity_mode=mode)
                self.assertTrue(v["accepted"])

    def test_11_unaccounted_baseline_extra_tests_drop_is_indeterminate_never_infra(self) -> None:
        # Baseline total (101) exceeded core (86) without added_regression_tests metadata;
        # candidate core (86) stayed intact while total dropped to 96 -> fail-closed indeterminate.
        base = _structured_snapshot(
            total_passed=101, core_passed=86, container_key="metrics_detail", effective_loc=1000
        )
        cand = _structured_snapshot(total_passed=96, core_passed=86, effective_loc=850)
        for mode in ("metric_3d", "reliability_upgrade"):
            with self.subTest(mode=mode):
                v = evaluate_pareto_ratchet(base, cand, target_axis="space", opportunity_mode=mode)
                self.assertFalse(v["accepted"])
                self.assertEqual(v["verdict"], "invariant_failed")
                mc = v["test_manifest_comparison"]
                self.assertIsNone(mc["comparable"])
                self.assertEqual(mc["classification"], "indeterminate")
                self.assertFalse(mc["route_to_infra_verification"])
                self.assertIn("unaccounted_baseline_extra_tests", mc["issues"])

    def test_12_legacy_flat_snapshot_drop_is_indeterminate_never_infra(self) -> None:
        legacy_base = {"effective_loc": 1000, "test_passed": 100, "test_failed": 0, "type_errors": 0, "lint_errors": 0}
        legacy_drop = {"effective_loc": 850, "test_passed": 95, "test_failed": 0, "type_errors": 0, "lint_errors": 0}
        for mode in ("metric_3d", "reliability_upgrade"):
            with self.subTest(mode=mode):
                v = evaluate_pareto_ratchet(legacy_base, legacy_drop, target_axis="space", opportunity_mode=mode)
                self.assertFalse(v["accepted"])
                self.assertEqual(v["verdict"], "invariant_failed")
                self.assertFalse(v["infra_error"])
                mc = v["test_manifest_comparison"]
                self.assertIsNone(mc["comparable"])
                self.assertEqual(mc["classification"], "indeterminate")
                self.assertFalse(mc["route_to_infra_verification"])
                self.assertIn("missing_check_metadata", mc["issues"])

    def test_13_asymmetric_snapshots_and_newly_enabled_suite_accepted(self) -> None:
        db_base = _structured_snapshot(
            total_passed=86, core_passed=86, container_key="metrics_detail", effective_loc=1000
        )
        flat_cand = {
            "effective_loc": 850,
            "duplicate_lines_est": 20,
            "duplicate_lines_version": 2,
            "test_passed": 86,
            "test_failed": 0,
            "type_errors": 0,
            "lint_errors": 0,
            "test_status": "passed",
            "test_returncode": 0,
            "infra_error": False,
        }
        v_asym = evaluate_pareto_ratchet(db_base, flat_cand, target_axis="space", opportunity_mode="metric_3d")
        self.assertTrue(v_asym["accepted"])
        self.assertEqual(v_asym["verdict"], "pareto_improved")
        self.assertEqual(v_asym["test_manifest_comparison"]["classification"], "comparable_ok")

        skipped_base = _structured_snapshot(
            total_passed=0, core_passed=0, status="skipped", returncode=0, via=None, include_verify_entry=False
        )
        passing_cand = _structured_snapshot(total_passed=20, core_passed=20, effective_loc=850)
        v_enable = evaluate_pareto_ratchet(
            skipped_base, passing_cand, target_axis="space", opportunity_mode="reliability_upgrade"
        )
        self.assertTrue(v_enable["accepted"])
        self.assertEqual(v_enable["test_manifest_comparison"]["classification"], "comparable_ok")

    def test_14_coexisting_test_failure_and_truncated_baseline_preserves_both_no_infra_route(self) -> None:
        base_trunc = {
            "effective_loc": 1000,
            "test_passed": 86,
            "test_failed": 0,
            "type_errors": 0,
            "lint_errors": 0,
            "metrics_json": '{"checks": {"test": {"status": "passed"',
            "metrics_detail": {},
        }
        cand_fail = _structured_snapshot(
            total_passed=85, core_passed=85, failed=1, status="failed", returncode=1, effective_loc=850
        )
        v_fail = evaluate_pareto_ratchet(base_trunc, cand_fail, target_axis="space", opportunity_mode="reliability_upgrade")
        self.assertFalse(v_fail["accepted"])
        self.assertEqual(v_fail["verdict"], "invariant_failed")
        mc_fail = v_fail["test_manifest_comparison"]
        self.assertIs(mc_fail["comparable"], False)
        self.assertEqual(mc_fail["classification"], "confirmed_regression")
        self.assertFalse(mc_fail["route_to_infra_verification"])
        self.assertIn("candidate_test_failures", mc_fail["issues"])
        self.assertIn("baseline_truncated_metrics_json", mc_fail["issues"])
        self.assertTrue(any("1 failing test" in r for r in v_fail["reasons"]))
        self.assertTrue(any("truncated" in r for r in v_fail["reasons"]))

    def test_15_zero_executed_tests_and_nonzero_rc_never_masked_by_manifest_issues(self) -> None:
        base_vc = _structured_snapshot(total_passed=86, core_passed=86, via="verify_command")
        cand_zero = _structured_snapshot(
            total_passed=0, core_passed=0, failed=0, status="passed", returncode=0, via=None, include_verify_entry=False
        )
        v_zero = evaluate_pareto_ratchet(base_vc, cand_zero, target_axis="space", opportunity_mode="reliability_upgrade")
        self.assertFalse(v_zero["accepted"])
        self.assertEqual(v_zero["verdict"], "invariant_failed")
        mc_zero = v_zero["test_manifest_comparison"]
        self.assertEqual(mc_zero["classification"], "confirmed_regression")
        self.assertFalse(mc_zero["route_to_infra_verification"])
        self.assertIn("candidate_zero_executed_tests", mc_zero["issues"])

        base_trunc = {
            "effective_loc": 1000,
            "test_passed": 86,
            "test_failed": 0,
            "type_errors": 0,
            "lint_errors": 0,
            "metrics_json": '{"checks": {"test": {"status": "passed"',
            "metrics_detail": {},
        }
        cand_rc1 = _structured_snapshot(
            total_passed=86, core_passed=86, failed=0, status="passed", returncode=1, effective_loc=850
        )
        v_rc1 = evaluate_pareto_ratchet(base_trunc, cand_rc1, target_axis="space", opportunity_mode="reliability_upgrade")
        self.assertFalse(v_rc1["accepted"])
        self.assertEqual(v_rc1["verdict"], "invariant_failed")
        mc_rc1 = v_rc1["test_manifest_comparison"]
        self.assertEqual(mc_rc1["classification"], "confirmed_regression")
        self.assertFalse(mc_rc1["route_to_infra_verification"])
        self.assertIn("candidate_nonzero_returncode", mc_rc1["issues"])
        self.assertIn("baseline_truncated_metrics_json", mc_rc1["issues"])

    def test_16_secondary_invariants_immutable_harness_and_gate15_infra_precedence(self) -> None:
        base_trunc = {
            "effective_loc": 1000,
            "test_passed": 86,
            "test_failed": 0,
            "type_errors": 0,
            "lint_errors": 0,
            "metrics_json": '{"checks": {"test": {"status": "passed"',
            "metrics_detail": {},
        }
        cand_type_err = _structured_snapshot(
            total_passed=86, core_passed=86, effective_loc=850, extra_top={"type_errors": 2}
        )
        v_type = evaluate_pareto_ratchet(
            base_trunc, cand_type_err, target_axis="space", opportunity_mode="reliability_upgrade"
        )
        self.assertFalse(v_type["accepted"])
        self.assertEqual(v_type["verdict"], "invariant_failed")
        self.assertFalse(v_type["test_manifest_comparison"]["route_to_infra_verification"])
        self.assertTrue(any("Type errors regressed" in r for r in v_type["reasons"]))
        self.assertTrue(any("truncated" in r for r in v_type["reasons"]))

        imm_bad = {"ok": False, "violations": [{"code": "modified_test", "message": "existing test tampered"}]}
        v_imm = evaluate_pareto_ratchet(
            base_trunc,
            cand_type_err,
            target_axis="space",
            immutable_guard=imm_bad,
            opportunity_mode="reliability_upgrade",
        )
        self.assertFalse(v_imm["accepted"])
        self.assertEqual(v_imm["verdict"], "invariant_failed")
        self.assertIn("Immutable verification harness violation", v_imm["reasons"][0])

        base_vc = _structured_snapshot(total_passed=86, core_passed=86, via="verify_command")
        cand_124 = _structured_snapshot(
            total_passed=0, core_passed=0, failed=0, status="failed", returncode=124, extra_top={"infra_error": True}
        )
        v_124 = evaluate_pareto_ratchet(base_vc, cand_124, target_axis="space", opportunity_mode="reliability_upgrade")
        self.assertFalse(v_124["accepted"])
        self.assertEqual(v_124["verdict"], "infra_error")
        self.assertTrue(v_124["infra_error"])
        cmp_124 = compare_test_manifests(base_vc, cand_124)
        self.assertEqual(cmp_124["classification"], "incomparable_manifest")
        self.assertTrue(cmp_124["route_to_infra_verification"])
        self.assertIn("candidate_infra_error", cmp_124["issues"])

    def test_17_structured_check_failed_counts_override_zero_top_level_failed_in_both_modes(self) -> None:
        base = _structured_snapshot(total_passed=86, core_passed=86, effective_loc=1000)

        # Case A: test.failed=1 while top-level test_failed=0, test.status='passed', test.passed=86
        cand_test_failed = _structured_snapshot(
            total_passed=86, core_passed=86, failed=0, status="passed", returncode=0, include_verify_entry=False, effective_loc=850
        )
        cand_test_failed["details"]["checks"]["test"]["failed"] = 1

        cmp_tf = compare_test_manifests(base, cand_test_failed)
        self.assertIs(cmp_tf["comparable"], False)
        self.assertEqual(cmp_tf["classification"], "confirmed_regression")
        self.assertTrue(cmp_tf["blocking"])
        self.assertFalse(cmp_tf["route_to_infra_verification"])
        self.assertIn("candidate_check_test_failures", cmp_tf["issues"])
        self.assertIn("candidate_inconsistent_total_test_failed", cmp_tf["issues"])
        self.assertEqual(cmp_tf["candidate"]["core_failed"], 1)

        # Case B: verify_command.failed=1 while top-level test_failed=0 and test.failed=0
        cand_verify_failed = _structured_snapshot(
            total_passed=86, core_passed=86, failed=0, status="passed", returncode=0, include_verify_entry=True, effective_loc=850
        )
        cand_verify_failed["details"]["checks"]["verify_command"]["failed"] = 1

        cmp_vf = compare_test_manifests(base, cand_verify_failed)
        self.assertIs(cmp_vf["comparable"], False)
        self.assertEqual(cmp_vf["classification"], "confirmed_regression")
        self.assertTrue(cmp_vf["blocking"])
        self.assertFalse(cmp_vf["route_to_infra_verification"])
        self.assertIn("candidate_check_verify_command_failures", cmp_vf["issues"])
        self.assertIn("candidate_inconsistent_test_and_verify_failed", cmp_vf["issues"])
        self.assertIn("candidate_inconsistent_total_test_failed", cmp_vf["issues"])
        self.assertEqual(cmp_vf["candidate"]["core_failed"], 1)

        for label, bad_cand, expected_issue, check_label in (
            ("test_failed_1", cand_test_failed, "candidate_check_test_failures", "'test'"),
            ("verify_command_failed_1", cand_verify_failed, "candidate_check_verify_command_failures", "'verify_command'"),
        ):
            for mode in ("metric_3d", "reliability_upgrade"):
                with self.subTest(case=label, mode=mode):
                    v = evaluate_pareto_ratchet(base, bad_cand, target_axis="space", opportunity_mode=mode)
                    self.assertFalse(v["accepted"])
                    self.assertEqual(v["verdict"], "invariant_failed")
                    self.assertFalse(v["infra_error"])
                    mc = v["test_manifest_comparison"]
                    self.assertEqual(mc["classification"], "confirmed_regression")
                    self.assertTrue(mc["blocking"])
                    self.assertFalse(mc["route_to_infra_verification"])
                    self.assertIn(expected_issue, mc["issues"])
                    self.assertIn("candidate_inconsistent_total_test_failed", mc["issues"])
                    self.assertTrue(any(check_label in r and "1 failing test" in r for r in v["reasons"]))

    def test_18_missing_baseline_test_passed_blocks_as_indeterminate_never_coerced_to_zero(self) -> None:
        cand_flat = {
            "effective_loc": 850,
            "test_passed": 86,
            "test_failed": 0,
            "type_errors": 0,
            "lint_errors": 0,
        }
        cand_struct = _structured_snapshot(total_passed=86, core_passed=86, effective_loc=850)

        missing_baselines: list[tuple[str, dict[str, Any], dict[str, Any]]] = [
            ("omitted_key_flat", {"effective_loc": 1000, "test_failed": 0}, cand_flat),
            ("none_value_flat", {"effective_loc": 1000, "test_passed": None, "test_failed": 0}, cand_flat),
            ("false_value_flat", {"effective_loc": 1000, "test_passed": False, "test_failed": 0}, cand_flat),
            (
                "omitted_key_structured",
                {
                    k: v
                    for k, v in _structured_snapshot(total_passed=86, core_passed=86, effective_loc=1000).items()
                    if k != "test_passed"
                },
                cand_struct,
            ),
        ]
        for label, bad_base, cand in missing_baselines:
            cmp_res = compare_test_manifests(bad_base, cand)
            self.assertIsNone(cmp_res["comparable"], label)
            self.assertEqual(cmp_res["classification"], "indeterminate", label)
            self.assertTrue(cmp_res["blocking"], label)
            self.assertFalse(cmp_res["route_to_infra_verification"], label)
            self.assertIn("missing_baseline_test_passed", cmp_res["issues"], label)
            self.assertIsNone(cmp_res["baseline"]["total_passed"], label)

            for mode in ("metric_3d", "reliability_upgrade"):
                with self.subTest(case=label, mode=mode):
                    v = evaluate_pareto_ratchet(bad_base, cand, target_axis="space", opportunity_mode=mode)
                    self.assertFalse(v["accepted"])
                    self.assertEqual(v["verdict"], "invariant_failed")
                    self.assertFalse(v["infra_error"])
                    mc = v["test_manifest_comparison"]
                    self.assertIsNone(mc["comparable"])
                    self.assertEqual(mc["classification"], "indeterminate")
                    self.assertTrue(mc["blocking"])
                    self.assertFalse(mc["route_to_infra_verification"])
                    self.assertTrue(any("Baseline is missing 'test_passed'" in r for r in v["reasons"]))

    def test_19_coexisting_infra_error_and_added_test_failure_preserves_all_and_blocks_infra_route(self) -> None:
        base_vc = _structured_snapshot(total_passed=86, core_passed=86, via="verify_command", effective_loc=1000)

        # Case A: test check timed out (rc=124, infra_error=True) AND added_regression_tests.failed=1
        cand_test_infra_plus_added_fail = _structured_snapshot(
            total_passed=0,
            core_passed=0,
            failed=0,
            status="failed",
            returncode=124,
            added_passed=0,
            added_failed=1,
            added_ok=False,
            added_files=["scripts/test_new_regression.py"],
            effective_loc=850,
            extra_top={"infra_error": True},
        )
        # Case B: non-test check (lint) timed out (rc=124) AND added_regression_tests.failed=1
        cand_lint_infra_plus_added_fail = _structured_snapshot(
            total_passed=86,
            core_passed=86,
            failed=1,
            status="passed",
            returncode=0,
            added_passed=0,
            added_failed=1,
            added_ok=False,
            added_files=["scripts/test_new_regression.py"],
            effective_loc=850,
            extra_checks={"lint": {"ok": False, "status": "failed", "returncode": 124, "infra_error": True}},
        )

        for label, bad_cand in (
            ("test_timeout_and_added_failed", cand_test_infra_plus_added_fail),
            ("lint_timeout_and_added_failed", cand_lint_infra_plus_added_fail),
        ):
            cmp_res = compare_test_manifests(base_vc, bad_cand)
            self.assertIs(cmp_res["comparable"], False, label)
            self.assertEqual(cmp_res["classification"], "confirmed_regression", label)
            self.assertTrue(cmp_res["blocking"], label)
            self.assertFalse(cmp_res["route_to_infra_verification"], label)
            self.assertIn("candidate_infra_error", cmp_res["issues"], label)
            self.assertIn("candidate_added_tests_failed", cmp_res["issues"], label)
            self.assertTrue(any("Infrastructure error" in r for r in cmp_res["reasons"]), label)
            self.assertTrue(any("added_regression_tests" in r for r in cmp_res["reasons"]), label)

            for mode in ("metric_3d", "reliability_upgrade"):
                with self.subTest(case=label, mode=mode):
                    v = evaluate_pareto_ratchet(base_vc, bad_cand, target_axis="space", opportunity_mode=mode)
                    self.assertFalse(v["accepted"])
                    self.assertEqual(v["verdict"], "invariant_failed")
                    self.assertFalse(v["infra_error"])
                    mc = v["test_manifest_comparison"]
                    self.assertEqual(mc["classification"], "confirmed_regression")
                    self.assertTrue(mc["blocking"])
                    self.assertFalse(mc["route_to_infra_verification"])
                    self.assertIn("candidate_infra_error", mc["issues"])
                    self.assertIn("candidate_added_tests_failed", mc["issues"])
                    self.assertTrue(any("Infrastructure error" in r for r in v["reasons"]))
                    self.assertTrue(any("added_regression_tests" in r for r in v["reasons"]))

    def test_20_emit_kaizen_metrics_summary(self) -> None:
        base_ok = _structured_snapshot(total_passed=86, core_passed=86, effective_loc=1000)
        cand_ok = _structured_snapshot(total_passed=86, core_passed=86, effective_loc=850)
        cand_masked = _structured_snapshot(
            total_passed=92, core_passed=80, added_passed=12, added_files=["scripts/test_m.py"], effective_loc=850
        )
        base_scope = _structured_snapshot(
            total_passed=101, core_passed=86, added_passed=15, added_files=["scripts/test_a.py"], container_key="metrics_detail"
        )
        cand_scope = _structured_snapshot(
            total_passed=96, core_passed=86, added_passed=10, added_files=["scripts/test_b.py"], effective_loc=850
        )
        base_trunc = {"effective_loc": 1000, "test_passed": 86, "test_failed": 0, "metrics_json": '{"checks": {', "metrics_detail": {}}
        legacy_base = {"effective_loc": 1000, "test_passed": 100, "test_failed": 0}
        legacy_drop = {"effective_loc": 850, "test_passed": 95, "test_failed": 0}
        base_clone = _structured_snapshot(total_passed=2, core_passed=2, container_key="metrics_detail", effective_loc=100)
        cand_clone = {**base_clone, "test_passed": 7, "test_failed": 0, "effective_loc": 80, "context_tokens_est": 16000}
        cand_chk_fail = _structured_snapshot(total_passed=86, core_passed=86, failed=0, effective_loc=850)
        cand_chk_fail["details"]["checks"]["test"]["failed"] = 1
        base_missing_tp = {"effective_loc": 1000, "test_failed": 0}
        cand_infra_and_added = _structured_snapshot(
            total_passed=0,
            core_passed=0,
            failed=0,
            status="failed",
            returncode=124,
            added_passed=0,
            added_failed=1,
            added_ok=False,
            added_files=["scripts/test_new.py"],
            effective_loc=850,
            extra_top={"infra_error": True},
        )

        v_ok = evaluate_pareto_ratchet(base_ok, cand_ok, target_axis="space", opportunity_mode="metric_3d")
        v_masked = evaluate_pareto_ratchet(base_ok, cand_masked, target_axis="space", opportunity_mode="reliability_upgrade")
        v_scope = evaluate_pareto_ratchet(base_scope, cand_scope, target_axis="space", opportunity_mode="reliability_upgrade")
        v_trunc = evaluate_pareto_ratchet(base_trunc, cand_ok, target_axis="space", opportunity_mode="reliability_upgrade")
        v_legacy = evaluate_pareto_ratchet(legacy_base, legacy_drop, target_axis="space", opportunity_mode="reliability_upgrade")
        v_clone = evaluate_pareto_ratchet(base_clone, cand_clone, target_axis="space", opportunity_mode="metric_3d")
        v_chk_fail = evaluate_pareto_ratchet(base_ok, cand_chk_fail, target_axis="space", opportunity_mode="reliability_upgrade")
        v_missing_base = evaluate_pareto_ratchet(base_missing_tp, cand_ok, target_axis="space", opportunity_mode="reliability_upgrade")
        v_infra_added = evaluate_pareto_ratchet(base_ok, cand_infra_and_added, target_axis="space", opportunity_mode="reliability_upgrade")

        metrics = {
            "manifest.valid_accepted": bool(v_ok["accepted"]),
            "manifest.cloned_higher_total_accepted": bool(v_clone["accepted"]),
            "manifest.masked_core_drop_blocked": not bool(v_masked["accepted"]),
            "manifest.scope_mismatch_blocked": not bool(v_scope["accepted"]),
            "manifest.scope_mismatch_infra_route": bool(v_scope["test_manifest_comparison"]["route_to_infra_verification"]),
            "manifest.truncated_blocked": not bool(v_trunc["accepted"]),
            "manifest.truncated_infra_route": bool(v_trunc["test_manifest_comparison"]["route_to_infra_verification"]),
            "manifest.legacy_drop_blocked": not bool(v_legacy["accepted"]),
            "manifest.legacy_drop_infra_route": bool(v_legacy["test_manifest_comparison"]["route_to_infra_verification"]),
            "manifest.structured_failed_blocked": not bool(v_chk_fail["accepted"]),
            "manifest.missing_base_indeterminate_blocked": (
                not bool(v_missing_base["accepted"])
                and v_missing_base["test_manifest_comparison"]["classification"] == "indeterminate"
                and not bool(v_missing_base["test_manifest_comparison"]["route_to_infra_verification"])
            ),
            "manifest.infra_plus_added_fail_preserves_both": (
                not bool(v_infra_added["accepted"])
                and not bool(v_infra_added["infra_error"])
                and "candidate_infra_error" in v_infra_added["test_manifest_comparison"]["issues"]
                and "candidate_added_tests_failed" in v_infra_added["test_manifest_comparison"]["issues"]
                and not bool(v_infra_added["test_manifest_comparison"]["route_to_infra_verification"])
            ),
        }
        self.assertTrue(metrics["manifest.valid_accepted"])
        self.assertTrue(metrics["manifest.cloned_higher_total_accepted"])
        self.assertTrue(metrics["manifest.masked_core_drop_blocked"])
        self.assertTrue(metrics["manifest.scope_mismatch_blocked"])
        self.assertTrue(metrics["manifest.scope_mismatch_infra_route"])
        self.assertTrue(metrics["manifest.truncated_blocked"])
        self.assertTrue(metrics["manifest.truncated_infra_route"])
        self.assertTrue(metrics["manifest.legacy_drop_blocked"])
        self.assertFalse(metrics["manifest.legacy_drop_infra_route"])
        self.assertTrue(metrics["manifest.structured_failed_blocked"])
        self.assertTrue(metrics["manifest.missing_base_indeterminate_blocked"])
        self.assertTrue(metrics["manifest.infra_plus_added_fail_preserves_both"])
        print("KAIZEN_METRICS " + json.dumps(metrics, separators=(",", ":")))


if __name__ == "__main__":
    unittest.main()
