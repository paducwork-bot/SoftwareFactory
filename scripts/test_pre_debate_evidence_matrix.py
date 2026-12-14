#!/usr/bin/env python3
"""In-memory pre-debate evidence invariant matrix (Meta-Kaizen regression suite).

Verifies the real pre-debate decision chain without adding runtime probe overhead
before production debates or introducing parallel evaluators:

  1. Producer parser: `kaizen_benchmark._parse_test_counts(output, returncode)`
  2. Mode classifier: `factory_self_optimizer.is_factory_self_opt_opportunity(opp)`
  3. Final pre-debate gate: `kaizen_pareto.evaluate_pareto_ratchet(..., opportunity_mode=...)`
  4. Receipt renderer: `autonomous_director._format_verification_receipt(receipt, pareto_verdict)`

Properties enforced:
  - 100% deterministic and in-memory (no LLM, network, subprocess, DB, or Director mutation).
  - Covers non-zero exit codes, exit 0 controls, skipped/dropped tests, null, missing keys,
    explicit 0/False truthiness edge cases, contradictory evidence, and both opportunity modes
    (`metric_3d` and `reliability_upgrade`).
"""

from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path
from typing import Any

SF_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(SF_ROOT / "dashboard"), str(SF_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from control_plane.autonomous_director import _format_verification_receipt  # noqa: E402
from control_plane.factory_self_optimizer import (  # noqa: E402
    FACTORY_SELF_OPT_CATEGORIES,
    is_factory_self_opt_opportunity,
)
from control_plane.kaizen_benchmark import _parse_test_counts  # noqa: E402
from control_plane.kaizen_pareto import evaluate_pareto_ratchet  # noqa: E402

_MISSING = object()


def _base_snapshot(**overrides: Any) -> dict[str, Any]:
    snap: dict[str, Any] = {
        "effective_loc": 1000,
        "bundle_size_kb": 500.0,
        "duplicate_lines_est": 100,
        "dead_export_candidates": 20,
        "dependency_count": 10,
        "http_p95_ms": 200.0,
        "http_ttfb_ms": 50.0,
        "test_ms": 1000.0,
        "typecheck_ms": 800.0,
        "perf_hotspots_count": 10,
        "context_tokens_est": 50000,
        "oversized_files_count": 5,
        "lint_errors": 0,
        "type_errors": 0,
        "test_passed": 20,
        "test_failed": 0,
    }
    for key, val in overrides.items():
        if val is _MISSING:
            snap.pop(key, None)
        else:
            snap[key] = val
    return snap


def _space_win_candidate(**overrides: Any) -> dict[str, Any]:
    """Candidate with clear +Space gain that should pass both modes if invariants hold."""
    params: dict[str, Any] = {
        "effective_loc": 800,
        "dead_export_candidates": 5,
        "context_tokens_est": 46000,
    }
    params.update(overrides)
    return _base_snapshot(**params)


def _small_reliability_fix_candidate(**overrides: Any) -> dict[str, Any]:
    """Small bugfix (+10 LOC, 0% gain): valid in reliability_upgrade, insufficient in metric_3d."""
    params: dict[str, Any] = {"effective_loc": 1010}
    params.update(overrides)
    return _base_snapshot(**params)


class TestPreDebateEvidenceMatrix(unittest.TestCase):
    """Deterministic in-memory invariant matrix for pre-debate evidence & mode gating."""

    def test_01_opportunity_mode_classification_and_truthiness_matrix(self) -> None:
        """is_factory_self_opt_opportunity normalizes strings without coercing 0/False/None."""
        cases: list[tuple[str, Any, bool]] = [
            # Non-dict / falsy opportunity inputs
            ("opp_none", None, False),
            ("opp_zero", 0, False),
            ("opp_false", False, False),
            ("opp_empty_str", "", False),
            ("opp_list", [], False),
            ("opp_empty_dict", {}, False),
            # Factory self-opt categories (positive controls, incl. case/whitespace)
            *[
                (f"factory_cat_{cat}", {"category": f" {cat.upper()} ", "project_slug": "other"}, True)
                for cat in sorted(FACTORY_SELF_OPT_CATEGORIES)
            ],
            # critic_suggestion scoped strictly to factory unless evidence requests reliability_upgrade
            ("critic_factory", {"category": "critic_suggestion", "project_slug": "factory"}, True),
            ("critic_factory_upper", {"category": "CRITIC_SUGGESTION", "project_slug": " FACTORY "}, True),
            ("critic_other_no_ev", {"category": "critic_suggestion", "project_slug": "other-app"}, False),
            (
                "critic_other_reliability_ev",
                {
                    "category": "critic_suggestion",
                    "project_slug": "other-app",
                    "evidence": {"opportunity_mode": "reliability_upgrade"},
                },
                True,
            ),
            # Explicit evidence.opportunity_mode normalization (matches kaizen_pareto.py strip/lower)
            (
                "ev_mode_exact",
                {"category": "dead_exports", "project_slug": "app", "evidence": {"opportunity_mode": "reliability_upgrade"}},
                True,
            ),
            (
                "ev_mode_case_and_whitespace",
                {"category": "dead_exports", "project_slug": "app", "evidence": {"opportunity_mode": " RELIABILITY_UPGRADE "}},
                True,
            ),
            (
                "ev_mode_metric_3d",
                {"category": "dead_exports", "project_slug": "app", "evidence": {"opportunity_mode": "metric_3d"}},
                False,
            ),
            # Explicit 0 / False / None / "" / missing key cases (no truthiness or type-coercion bugs)
            ("ev_mode_zero", {"category": "dead_exports", "evidence": {"opportunity_mode": 0}}, False),
            ("ev_mode_false", {"category": "dead_exports", "evidence": {"opportunity_mode": False}}, False),
            ("ev_mode_none", {"category": "dead_exports", "evidence": {"opportunity_mode": None}}, False),
            ("ev_mode_empty", {"category": "dead_exports", "evidence": {"opportunity_mode": ""}}, False),
            ("ev_mode_missing_key", {"category": "dead_exports", "evidence": {}}, False),
            ("ev_none", {"category": "dead_exports", "evidence": None}, False),
            ("ev_zero", {"category": "dead_exports", "evidence": 0}, False),
            ("ev_false", {"category": "dead_exports", "evidence": False}, False),
            ("ev_missing", {"category": "dead_exports"}, False),
            ("cat_zero_slug_false", {"category": 0, "project_slug": False, "evidence": {}}, False),
            ("cat_false_slug_none", {"category": False, "project_slug": None, "evidence": {}}, False),
            # Contradictory category vs evidence.opportunity_mode (preserves existing precedence)
            (
                "contradictory_factory_cat_vs_metric_3d",
                {
                    "category": "factory_reliability_fix",
                    "project_slug": "factory",
                    "evidence": {"opportunity_mode": "metric_3d"},
                },
                True,
            ),
            (
                "contradictory_factory_critic_vs_metric_3d",
                {
                    "category": "critic_suggestion",
                    "project_slug": "factory",
                    "evidence": {"opportunity_mode": "metric_3d"},
                },
                True,
            ),
            (
                "static_factory_cat_with_metric_3d",
                {
                    "category": "dead_exports",
                    "project_slug": "factory",
                    "evidence": {"opportunity_mode": "metric_3d"},
                },
                False,
            ),
        ]
        for name, opp, expected in cases:
            with self.subTest(case=name):
                snap = copy.deepcopy(opp)
                self.assertIs(is_factory_self_opt_opportunity(opp), expected)
                self.assertEqual(opp, snap, "Classifier must not mutate opportunity input")

    def test_02_exit_code_and_parser_contradictions_gate_both_modes(self) -> None:
        """Non-zero exits and contradictory failure output fail Gate 2 in both opportunity modes."""
        base = _base_snapshot(test_passed=20, test_failed=0)
        imm_ok = {"ok": True, "violations": []}

        parser_cases: list[tuple[str, str, int, bool, str]] = [
            # Exit 0 positive controls
            ("tap_exit0_pass", "# pass 20\n# fail 0\n", 0, True, "pass"),
            ("unittest_exit0_pass", "Ran 20 tests in 0.42s\n\nOK\n", 0, True, "pass"),
            ("pytest_exit0_pass", "20 passed in 0.42s\n", 0, True, "pass"),
            # Non-zero exit codes overriding contradictory "all passed" stdout
            ("tap_rc1_contradicts_ok", "# pass 20\n# fail 0\n", 1, False, "invariant_failed"),
            ("tap_rc2_contradicts_ok", "# pass 20\n# fail 0\n", 2, False, "invariant_failed"),
            ("unittest_rc1_contradicts_ok", "Ran 20 tests in 0.42s\n\nOK\n", 1, False, "invariant_failed"),
            ("unittest_rc124_timeout", "Ran 20 tests in 120.0s\n\nOK\n", 124, False, "invariant_failed"),
            ("unittest_rc127_missing_bin", "Ran 20 tests in 0.01s\n\nOK\n", 127, False, "invariant_failed"),
            ("pytest_rc1_contradicts_ok", "20 passed in 0.42s\n", 1, False, "invariant_failed"),
            ("pytest_rc_neg1_signal", "20 passed in 0.42s\n", -1, False, "invariant_failed"),
            ("empty_output_rc1", "", 1, False, "invariant_failed"),
            ("empty_output_rc124", "", 124, False, "invariant_failed"),
            # Contradictory exit 0 with explicit failure markers in stdout
            ("tap_exit0_with_fail", "# pass 18\n# fail 2\n", 0, False, "invariant_failed"),
            ("unittest_exit0_with_failures", "Ran 20 tests in 0.5s\n\nFAILED (failures=2, errors=1)\n", 0, False, "invariant_failed"),
            ("pytest_exit0_with_failed", "18 passed, 2 failed in 0.5s\n", 0, False, "invariant_failed"),
            # Skipped / dropped test count vs preserved passing count
            ("unittest_zero_ran_exit0", "Ran 0 tests in 0.000s\n\nOK\n", 0, False, "invariant_failed"),
            ("unittest_zero_ran_rc1", "Ran 0 tests in 0.000s\n\nOK\n", 1, False, "invariant_failed"),
            ("pytest_all_skipped_zero_passed", "0 passed, 20 skipped in 0.1s\n", 0, False, "invariant_failed"),
            ("pytest_partial_skipped_dropped_passed", "18 passed, 2 skipped in 0.1s\n", 0, False, "invariant_failed"),
            ("tap_skipped_dropped_passed", "# tests 20\n# pass 18\n# fail 0\n# skipped 2\n", 0, False, "invariant_failed"),
            ("empty_output_exit0_drops_from_20_to_1", "", 0, False, "invariant_failed"),
            # Skipped subset where baseline passing count (20) is still met -> NOT falsely rejected
            ("pytest_20_passed_2_skipped_preserves_base", "20 passed, 2 skipped in 0.2s\n", 0, True, "pass"),
            ("unittest_20_ran_with_skipped_note", "Ran 20 tests in 0.2s\n\nOK (skipped=2)\n", 0, True, "pass"),
        ]

        for name, output, rc, expect_accept, expect_verdict_tag in parser_cases:
            passed, failed = _parse_test_counts(output, rc)
            cand = _space_win_candidate(test_passed=passed, test_failed=failed)
            for mode in ("metric_3d", "reliability_upgrade"):
                with self.subTest(case=name, mode=mode, rc=rc):
                    verdict = evaluate_pareto_ratchet(
                        base,
                        cand,
                        target_axis="space",
                        min_improvement_pct=3.0,
                        immutable_guard=imm_ok,
                        opportunity_mode=mode,
                    )
                    self.assertIs(verdict["accepted"], expect_accept, f"verdict={verdict}")
                    if expect_verdict_tag == "pass":
                        expected_v = "pareto_improved" if mode == "metric_3d" else "reliability_verified"
                        self.assertEqual(verdict["verdict"], expected_v)
                    else:
                        self.assertEqual(verdict["verdict"], expect_verdict_tag)

    def test_03_mode_divergence_preserves_distinct_debate_sufficiency(self) -> None:
        """Both opportunity_modes share the evaluator yet enforce distinct gain sufficiency rules."""
        base = _base_snapshot(test_passed=20, test_failed=0)
        small_fix = _small_reliability_fix_candidate(test_passed=20, test_failed=0)
        imm_ok = {"ok": True, "violations": []}

        v_metric = evaluate_pareto_ratchet(
            base,
            small_fix,
            target_axis="energy",
            min_improvement_pct=3.0,
            immutable_guard=imm_ok,
            opportunity_mode="metric_3d",
        )
        self.assertFalse(v_metric["accepted"])
        self.assertEqual(v_metric["verdict"], "insufficient_gain")

        v_rel = evaluate_pareto_ratchet(
            base,
            small_fix,
            target_axis="energy",
            min_improvement_pct=3.0,
            immutable_guard=imm_ok,
            opportunity_mode="reliability_upgrade",
        )
        self.assertTrue(v_rel["accepted"])
        self.assertEqual(v_rel["verdict"], "reliability_verified")

        # Unknown / null / falsy opportunity_mode falls back strictly to metric_3d (never relaxes)
        for bad_mode in (None, "", 0, False, "unknown_mode", "   "):
            with self.subTest(bad_mode=bad_mode):
                v_fb = evaluate_pareto_ratchet(
                    base,
                    small_fix,
                    target_axis="energy",
                    min_improvement_pct=3.0,
                    immutable_guard=imm_ok,
                    opportunity_mode=bad_mode,  # type: ignore[arg-type]
                )
                self.assertFalse(v_fb["accepted"])
                self.assertEqual(v_fb["verdict"], "insufficient_gain")

    def test_04_null_missing_zero_false_truthiness_matrix(self) -> None:
        """Explicitly separate 0, False, None, and missing fields across invariants and guards."""
        imm_ok = {"ok": True, "violations": []}

        # 1) Baseline has 20 passing tests -> null / False / 0 / missing test_passed MUST block both modes
        base_20 = _base_snapshot(test_passed=20, test_failed=0)
        for label, val in (
            ("zero", 0),
            ("false", False),
            ("null", None),
            ("missing", _MISSING),
        ):
            cand = _space_win_candidate(test_passed=val)
            for mode in ("metric_3d", "reliability_upgrade"):
                with self.subTest(section="dropped_test_passed", val=label, mode=mode):
                    v = evaluate_pareto_ratchet(
                        base_20,
                        cand,
                        target_axis="space",
                        immutable_guard=imm_ok,
                        opportunity_mode=mode,
                    )
                    self.assertFalse(v["accepted"])
                    self.assertEqual(v["verdict"], "invariant_failed")

        # 2) Explicit 0 vs None vs missing on test_failed / type_errors / lint_errors (existing contract)
        base_0 = _base_snapshot(test_passed=0, test_failed=0, type_errors=0, lint_errors=0)
        for label, ov in (
            ("explicit_zeros", {"test_passed": 0, "test_failed": 0, "type_errors": 0, "lint_errors": 0}),
            ("null_counts", {"test_passed": None, "test_failed": None, "type_errors": None, "lint_errors": None}),
            ("missing_counts", {"test_passed": _MISSING, "test_failed": _MISSING, "type_errors": _MISSING, "lint_errors": _MISSING}),
            ("false_counts", {"test_passed": False, "test_failed": False, "type_errors": False, "lint_errors": False}),
        ):
            cand_win = _space_win_candidate(**ov)
            cand_noop = _small_reliability_fix_candidate(**ov)
            with self.subTest(section="zero_baseline_contract", case=label):
                v_m_win = evaluate_pareto_ratchet(base_0, cand_win, target_axis="space", immutable_guard=imm_ok, opportunity_mode="metric_3d")
                self.assertTrue(v_m_win["accepted"])
                self.assertEqual(v_m_win["verdict"], "pareto_improved")

                v_m_noop = evaluate_pareto_ratchet(base_0, cand_noop, target_axis="space", immutable_guard=imm_ok, opportunity_mode="metric_3d")
                self.assertFalse(v_m_noop["accepted"])
                self.assertEqual(v_m_noop["verdict"], "insufficient_gain")

                v_r_noop = evaluate_pareto_ratchet(base_0, cand_noop, target_axis="space", immutable_guard=imm_ok, opportunity_mode="reliability_upgrade")
                self.assertTrue(v_r_noop["accepted"])
                self.assertEqual(v_r_noop["verdict"], "reliability_verified")

        # 3) Zero-to-one regression on type_errors / lint_errors triggers both -100% delta and invariant_failed
        for err_field in ("type_errors", "lint_errors"):
            cand_err = _space_win_candidate(**{err_field: 1})
            for mode in ("metric_3d", "reliability_upgrade"):
                with self.subTest(section="zero_to_one_error", field=err_field, mode=mode):
                    v = evaluate_pareto_ratchet(
                        base_20,
                        cand_err,
                        target_axis="space",
                        immutable_guard=imm_ok,
                        opportunity_mode=mode,
                    )
                    self.assertFalse(v["accepted"])
                    self.assertEqual(v["verdict"], "invariant_failed")
                    self.assertEqual(v["deltas"][f"{err_field}_pct"], -100.0)

        # 4) Immutable guard truthiness: None bypasses Gate 1; empty dict / ok=False / ok=0 / ok=None fail-closed
        good = _space_win_candidate()
        for label, guard, expect_ok in (
            ("guard_none_bypass", None, True),
            ("guard_ok_true", {"ok": True, "violations": []}, True),
            ("guard_missing_ok_key", {}, False),
            ("guard_ok_false", {"ok": False, "violations": []}, False),
            ("guard_ok_zero", {"ok": 0, "violations": []}, False),
            ("guard_ok_null", {"ok": None, "violations": []}, False),
            ("guard_ok_empty_str", {"ok": "", "violations": []}, False),
        ):
            for mode in ("metric_3d", "reliability_upgrade"):
                with self.subTest(section="immutable_guard", case=label, mode=mode):
                    v = evaluate_pareto_ratchet(
                        base_20,
                        good,
                        target_axis="space",
                        immutable_guard=guard,
                        opportunity_mode=mode,
                    )
                    self.assertIs(v["accepted"], expect_ok)
                    if not expect_ok:
                        self.assertEqual(v["verdict"], "invariant_failed")

    def test_05_contradictory_evidence_precedence_in_both_modes(self) -> None:
        """Contradictory metrics respect existing gate precedence (Gate 1 > Gate 2 > Gate 3 > Gate 4)."""
        base = _base_snapshot(test_passed=20, test_failed=0, type_errors=0, lint_errors=0)
        imm_ok = {"ok": True, "violations": []}

        contradiction_cases: list[tuple[str, dict[str, Any], dict[str, Any] | None, str]] = [
            # More passing tests (25 > 20) CANNOT mask 1 failing test
            (
                "higher_passed_with_nonzero_failed",
                _space_win_candidate(test_passed=25, test_failed=1),
                imm_ok,
                "invariant_failed",
            ),
            # Big Space gain + passing tests CANNOT override immutable harness ok=False
            (
                "space_win_with_guard_failed",
                _space_win_candidate(test_passed=25, test_failed=0),
                {"ok": False, "violations": [{"code": "immutable_harness_tampering", "message": "tampered"}]},
                "invariant_failed",
            ),
            # Big Space gain + passing tests CANNOT mask lint/type regression
            (
                "space_win_with_type_and_lint_regression",
                _space_win_candidate(test_passed=20, test_failed=0, type_errors=2, lint_errors=1),
                imm_ok,
                "invariant_failed",
            ),
            # Big Space gain + passing tests CANNOT violate cross-axis Energy non-degradation (>12% tolerance)
            (
                "space_win_with_severe_energy_regression",
                _space_win_candidate(
                    test_passed=20,
                    test_failed=0,
                    context_tokens_est=75000,  # -50%
                    oversized_files_count=9,   # -80%
                ),
                imm_ok,
                "cross_axis_regression",
            ),
        ]

        for name, cand, guard, expected_verdict in contradiction_cases:
            for mode in ("metric_3d", "reliability_upgrade"):
                with self.subTest(case=name, mode=mode):
                    v = evaluate_pareto_ratchet(
                        base,
                        cand,
                        target_axis="space",
                        min_improvement_pct=3.0,
                        immutable_guard=guard,
                        opportunity_mode=mode,
                    )
                    self.assertFalse(v["accepted"], f"Expected rejection for {name} in {mode}, got {v}")
                    self.assertEqual(v["verdict"], expected_verdict)

    def test_06_verification_receipt_formatting_and_determinism_no_mutation(self) -> None:
        """Pure functions are deterministic, non-mutating, and safe on 0/False/None/missing receipt fields."""
        base = _base_snapshot()
        cand = _space_win_candidate()
        guard = {"ok": True, "violations": []}
        tolerances = {"max_space_regression_pct": 6.0, "max_time_regression_pct": 5.0, "max_energy_regression_pct": 5.0}

        base_copy = copy.deepcopy(base)
        cand_copy = copy.deepcopy(cand)
        guard_copy = copy.deepcopy(guard)
        tol_copy = copy.deepcopy(tolerances)

        v1 = evaluate_pareto_ratchet(
            base, cand, target_axis="space", tolerances=tolerances, immutable_guard=guard, opportunity_mode="metric_3d"
        )
        v2 = evaluate_pareto_ratchet(
            base, cand, target_axis="space", tolerances=tolerances, immutable_guard=guard, opportunity_mode="metric_3d"
        )
        self.assertEqual(v1, v2)
        self.assertEqual(base, base_copy)
        self.assertEqual(cand, cand_copy)
        self.assertEqual(guard, guard_copy)
        self.assertEqual(tolerances, tol_copy)

        # Receipt formatter handles 0, False, None, and missing keys without truthiness corruption
        receipt = {
            "immutable_harness_ok": False,
            "immutable_harness_intact": 0,
            "h3_source_integrity": None,
            "violations": None,
            "test_passed": 0,
            "test_failed": 0,
            "test_status": "",
            "type_errors": 0,
            "lint_errors": None,
        }
        receipt_copy = copy.deepcopy(receipt)
        rendered = _format_verification_receipt(receipt, v1)
        self.assertEqual(receipt, receipt_copy)
        self.assertIn("ok=False, intact=False, h3_source_integrity=False", rendered)
        self.assertIn("passed=0, failed=0, status=unknown, type_errors=0, lint_errors=None", rendered)

        # Empty / None receipt falls back cleanly to pareto reasons
        self.assertIn("Pareto Verification Summary:", _format_verification_receipt(None, v1))
        self.assertIn("Pareto Verification Summary:", _format_verification_receipt({}, v1))


if __name__ == "__main__":
    unittest.main()
