#!/usr/bin/env python3
"""Standalone regression tests for Kaizen infra_error vs quality verdict classification."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import Any

SF_ROOT = Path(__file__).resolve().parent.parent
if str(SF_ROOT / "dashboard") not in sys.path:
    sys.path.insert(0, str(SF_ROOT / "dashboard"))

from control_plane.kaizen_pareto import (  # noqa: E402
    _detect_candidate_infra_errors,
    evaluate_pareto_ratchet,
)


def _base_snapshot() -> dict[str, Any]:
    return {
        "effective_loc": 1000,
        "duplicate_lines_est": 20,
        "duplicate_lines_version": 2,
        "dead_export_candidates": 2,
        "test_ms": 500.0,
        "typecheck_ms": 200.0,
        "test_passed": 10,
        "test_failed": 0,
        "type_errors": 0,
        "lint_errors": 0,
        "test_status": "passed",
        "test_returncode": 0,
        "infra_error": False,
        "details": {
            "duplicate_lines_version": 2,
            "infra_error": False,
            "checks": {
                "test": {
                    "ok": True,
                    "status": "passed",
                    "returncode": 0,
                    "infra_error": False,
                    "passed": 10,
                    "failed": 0,
                },
                "verify_command": {
                    "ok": True,
                    "status": "passed",
                    "returncode": 0,
                    "infra_error": False,
                    "passed": 10,
                    "failed": 0,
                },
            },
        },
    }


def _cand_snapshot(**overrides: Any) -> dict[str, Any]:
    snap = _base_snapshot()
    snap.update(overrides)
    return snap


class TestKaizenInfraClassification(unittest.TestCase):
    def test_01_confirmed_runner_env_error_with_structured_infra_flag_and_exit_126(self) -> None:
        base = _base_snapshot()
        # Matches kaizen_benchmark._run_timed_cmd output on SandboxGateError / blocked command
        cand_nested = _cand_snapshot(
            test_passed=0,
            test_failed=0,
            test_status="failed",
            test_returncode=126,
            infra_error=True,
            details={
                "duplicate_lines_version": 2,
                "infra_error": True,
                "checks": {
                    "test": {
                        "ok": False,
                        "status": "failed",
                        "returncode": 126,
                        "infra_error": True,
                        "passed": 0,
                        "failed": 0,
                        "summary": "Benchmark blocked (sandbox unavailable): seatbelt disabled",
                    },
                    "verify_command": {
                        "ok": False,
                        "status": "failed",
                        "returncode": 126,
                        "infra_error": True,
                        "passed": 0,
                        "failed": 0,
                        "summary": "Benchmark blocked (sandbox unavailable): seatbelt disabled",
                    },
                },
            },
        )
        verdict = evaluate_pareto_ratchet(
            base, cand_nested, target_axis="energy", opportunity_mode="reliability_upgrade"
        )
        self.assertFalse(verdict["accepted"])
        self.assertEqual(verdict["verdict"], "infra_error")
        self.assertTrue(verdict["infra_error"])
        # Deduplicated across test & verify_command with same rc=126
        self.assertEqual(len(verdict["reasons"]), 1)
        self.assertIn("126", verdict["reasons"][0])

        # Flat metrics snapshot (as passed by autonomous_director.py) with top-level infra_error=True
        cand_flat = {
            k: v for k, v in cand_nested.items() if k != "details"
        }
        verdict_flat = evaluate_pareto_ratchet(
            base, cand_flat, target_axis="energy", opportunity_mode="reliability_upgrade"
        )
        self.assertFalse(verdict_flat["accepted"])
        self.assertEqual(verdict_flat["verdict"], "infra_error")
        self.assertTrue(verdict_flat["infra_error"])

    def test_02_candidate_script_lost_exec_bit_exit_126_without_infra_flag_stays_quality_failure(self) -> None:
        base = _base_snapshot()
        cand = _cand_snapshot(
            test_passed=0,
            test_failed=1,
            test_status="failed",
            test_returncode=126,
            infra_error=False,
            details={
                "duplicate_lines_version": 2,
                "infra_error": False,
                "checks": {
                    "test": {
                        "ok": False,
                        "status": "failed",
                        "returncode": 126,
                        "infra_error": False,
                        "passed": 0,
                        "failed": 1,
                        "summary": "Permission denied: ./scripts/run_checks.sh",
                    },
                    "verify_command": {
                        "ok": False,
                        "status": "failed",
                        "returncode": 126,
                        "infra_error": False,
                        "passed": 0,
                        "failed": 1,
                        "summary": "Permission denied: ./scripts/run_checks.sh",
                    },
                },
            },
        )
        self.assertEqual(_detect_candidate_infra_errors(cand), [])
        verdict = evaluate_pareto_ratchet(
            base, cand, target_axis="energy", opportunity_mode="reliability_upgrade"
        )
        self.assertFalse(verdict["accepted"])
        self.assertEqual(verdict["verdict"], "invariant_failed")
        self.assertFalse(verdict["infra_error"])

    def test_03_eperm_in_test_assertion_failure_is_not_infra_error(self) -> None:
        base = _base_snapshot()
        cand = _cand_snapshot(
            test_passed=9,
            test_failed=1,
            test_status="failed",
            test_returncode=1,
            infra_error=False,
            details={
                "duplicate_lines_version": 2,
                "infra_error": False,
                "verify_output_tail": "AssertionError: expected EPERM / Operation not permitted",
                "checks": {
                    "test": {
                        "ok": False,
                        "status": "failed",
                        "returncode": 1,
                        "infra_error": False,
                        "passed": 9,
                        "failed": 1,
                        "summary": "AssertionError: PermissionError: [Errno 1] Operation not permitted (EPERM)",
                    },
                },
            },
        )
        self.assertEqual(_detect_candidate_infra_errors(cand), [])
        verdict = evaluate_pareto_ratchet(
            base, cand, target_axis="energy", opportunity_mode="reliability_upgrade"
        )
        self.assertFalse(verdict["accepted"])
        self.assertEqual(verdict["verdict"], "invariant_failed")
        self.assertFalse(verdict["infra_error"])

    def test_04_eperm_text_in_passing_check_is_not_infra_error(self) -> None:
        base = _base_snapshot()
        cand = _cand_snapshot(
            details={
                "duplicate_lines_version": 2,
                "infra_error": False,
                "verify_output_tail": "test_handles_eperm_operation_not_permitted ... ok\nRan 10 tests\nOK",
                "checks": {
                    "test": {
                        "ok": True,
                        "status": "passed",
                        "returncode": 0,
                        "infra_error": False,
                        "passed": 10,
                        "failed": 0,
                        "summary": "test_eperm Operation not permitted ... ok",
                    },
                },
            },
        )
        self.assertEqual(_detect_candidate_infra_errors(cand), [])
        verdict = evaluate_pareto_ratchet(
            base, cand, target_axis="energy", opportunity_mode="reliability_upgrade"
        )
        self.assertTrue(verdict["accepted"])
        self.assertEqual(verdict["verdict"], "reliability_verified")
        self.assertFalse(verdict["infra_error"])

    def test_05_exit_124_and_127_and_dedup_across_test_and_verify_command(self) -> None:
        base = _base_snapshot()
        for rc, expected_hint in ((124, "timeout"), (127, "command not found")):
            cand = _cand_snapshot(
                test_passed=0,
                test_failed=0,
                test_status="failed",
                test_returncode=rc,
                infra_error=False,
                details={
                    "duplicate_lines_version": 2,
                    "infra_error": False,
                    "checks": {
                        "test": {
                            "ok": False,
                            "status": "failed",
                            "returncode": rc,
                            "infra_error": False,
                        },
                        "verify_command": {
                            "ok": False,
                            "status": "failed",
                            "returncode": rc,
                            "infra_error": False,
                        },
                    },
                },
            )
            reasons = _detect_candidate_infra_errors(cand)
            self.assertEqual(len(reasons), 1, f"expected deduplicated reason for rc={rc}, got {reasons}")
            self.assertIn(expected_hint, reasons[0])
            verdict = evaluate_pareto_ratchet(
                base, cand, target_axis="energy", opportunity_mode="reliability_upgrade"
            )
            self.assertFalse(verdict["accepted"])
            self.assertEqual(verdict["verdict"], "infra_error")
            self.assertTrue(verdict["infra_error"])

    def test_06_structured_infra_error_in_details_or_extra_check(self) -> None:
        base = _base_snapshot()
        cand_detail = _cand_snapshot(
            infra_error=False,
            details={
                "duplicate_lines_version": 2,
                "infra_error": True,
                "checks": {},
            },
        )
        v_detail = evaluate_pareto_ratchet(
            base, cand_detail, target_axis="energy", opportunity_mode="reliability_upgrade"
        )
        self.assertFalse(v_detail["accepted"])
        self.assertEqual(v_detail["verdict"], "infra_error")
        self.assertTrue(v_detail["infra_error"])

        cand_extra = _cand_snapshot(
            details={
                "duplicate_lines_version": 2,
                "infra_error": False,
                "checks": {
                    "test": {"ok": True, "status": "passed", "returncode": 0, "infra_error": False},
                    "added_regression_tests": {
                        "ok": False,
                        "status": "failed",
                        "returncode": 126,
                        "infra_error": True,
                    },
                },
            },
        )
        v_extra = evaluate_pareto_ratchet(
            base, cand_extra, target_axis="energy", opportunity_mode="reliability_upgrade"
        )
        self.assertFalse(v_extra["accepted"])
        self.assertEqual(v_extra["verdict"], "infra_error")
        self.assertTrue(v_extra["infra_error"])
        self.assertEqual(len(v_extra["reasons"]), 1)
        self.assertIn("added_regression_tests", v_extra["reasons"][0])

    def test_07_immutable_harness_violation_takes_priority_over_infra_error(self) -> None:
        base = _base_snapshot()
        cand = _cand_snapshot(
            test_passed=0,
            test_failed=0,
            test_status="failed",
            test_returncode=124,
            infra_error=True,
            details={
                "duplicate_lines_version": 2,
                "infra_error": True,
                "checks": {
                    "test": {"ok": False, "status": "failed", "returncode": 124, "infra_error": True},
                },
            },
        )
        imm_guard = {
            "ok": False,
            "violations": [{"code": "modified_existing_test", "message": "Existing test file modified"}],
        }
        verdict = evaluate_pareto_ratchet(
            base,
            cand,
            target_axis="energy",
            immutable_guard=imm_guard,
            opportunity_mode="reliability_upgrade",
        )
        self.assertFalse(verdict["accepted"])
        self.assertEqual(verdict["verdict"], "invariant_failed")
        self.assertFalse(verdict["infra_error"])
        self.assertIn("Immutable verification harness violation", verdict["reasons"][0])


if __name__ == "__main__":
    unittest.main()
