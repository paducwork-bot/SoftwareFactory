#!/usr/bin/env python3
"""Standalone regression tests for fallback infra_error diagnostic reason in kaizen_pareto."""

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


def _baseline_snapshot() -> dict[str, Any]:
    return {
        "effective_loc": 1000,
        "duplicate_lines_est": 20,
        "duplicate_lines_version": 2,
        "test_passed": 10,
        "test_failed": 0,
        "type_errors": 0,
        "lint_errors": 0,
        "test_status": "passed",
        "test_returncode": 0,
        "infra_error": False,
    }


class TestKaizenInfraFallbackReason(unittest.TestCase):
    def test_01_fallback_infra_flag_without_exit_code_omits_unverified_124_127(self) -> None:
        baseline = _baseline_snapshot()
        fallback_candidates: list[tuple[str, dict[str, Any]]] = [
            ("metrics_detail", {"metrics_detail": {"infra_error": True}}),
            ("details", {"details": {"infra_error": True}}),
            ("top_level", {"infra_error": True}),
        ]

        expected_verdict_fields = {
            "accepted": False,
            "verdict": "infra_error",
            "infra_error": True,
            "target_axis": "energy",
            "target_gain_pct": 0.0,
            "min_improvement_pct": 3.0,
            "axis_gains_pct": {"space": 0.0, "time": 0.0, "energy": 0.0},
            "deltas": {},
        }

        for label, cand in fallback_candidates:
            with self.subTest(case=label):
                reasons = _detect_candidate_infra_errors(cand)
                self.assertEqual(reasons, ["Infrastructure error reported by benchmark"])
                self.assertNotIn("124", reasons[0])
                self.assertNotIn("127", reasons[0])

                verdict = evaluate_pareto_ratchet(
                    baseline,
                    cand,
                    target_axis="energy",
                    opportunity_mode="reliability_upgrade",
                )
                for key, expected_val in expected_verdict_fields.items():
                    self.assertEqual(verdict[key], expected_val)
                self.assertEqual(verdict["reasons"], ["Infrastructure error reported by benchmark"])

    def test_02_verified_exit_124_and_127_preserve_detailed_reasons(self) -> None:
        baseline = _baseline_snapshot()
        cases = [
            (
                "top_level_124",
                {"test_returncode": 124, "infra_error": True},
                "Infrastructure error during 'test' check (exit code 124: timeout)",
            ),
            (
                "top_level_127",
                {"test_returncode": 127, "infra_error": True},
                "Infrastructure error during 'test' check (exit code 127: command not found / execution error)",
            ),
            (
                "nested_typecheck_124",
                {
                    "metrics_detail": {
                        "infra_error": True,
                        "checks": {
                            "typecheck": {"status": "failed", "returncode": 124, "infra_error": True},
                        },
                    }
                },
                "Infrastructure error during 'typecheck' check (exit code 124: timeout)",
            ),
            (
                "nested_lint_127",
                {
                    "details": {
                        "infra_error": True,
                        "checks": {
                            "lint": {"status": "failed", "returncode": 127, "infra_error": True},
                        },
                    }
                },
                "Infrastructure error during 'lint' check (exit code 127: command not found / execution error)",
            ),
        ]

        for label, cand, expected_reason in cases:
            with self.subTest(case=label):
                reasons = _detect_candidate_infra_errors(cand)
                self.assertEqual(reasons, [expected_reason])
                verdict = evaluate_pareto_ratchet(
                    baseline,
                    cand,
                    target_axis="energy",
                    opportunity_mode="reliability_upgrade",
                )
                self.assertFalse(verdict["accepted"])
                self.assertEqual(verdict["verdict"], "infra_error")
                self.assertTrue(verdict["infra_error"])
                self.assertEqual(verdict["reasons"], [expected_reason])

    def test_03_non_infra_candidates_unchanged(self) -> None:
        baseline = _baseline_snapshot()
        passing_cand = _baseline_snapshot()
        self.assertEqual(_detect_candidate_infra_errors(passing_cand), [])
        v_pass = evaluate_pareto_ratchet(
            baseline,
            passing_cand,
            target_axis="energy",
            opportunity_mode="reliability_upgrade",
        )
        self.assertTrue(v_pass["accepted"])
        self.assertEqual(v_pass["verdict"], "reliability_verified")
        self.assertFalse(v_pass["infra_error"])

        failing_cand = {
            **_baseline_snapshot(),
            "test_passed": 9,
            "test_failed": 1,
            "test_status": "failed",
            "test_returncode": 1,
            "infra_error": False,
        }
        self.assertEqual(_detect_candidate_infra_errors(failing_cand), [])
        v_fail = evaluate_pareto_ratchet(
            baseline,
            failing_cand,
            target_axis="energy",
            opportunity_mode="reliability_upgrade",
        )
        self.assertFalse(v_fail["accepted"])
        self.assertEqual(v_fail["verdict"], "invariant_failed")
        self.assertFalse(v_fail["infra_error"])


if __name__ == "__main__":
    unittest.main()
