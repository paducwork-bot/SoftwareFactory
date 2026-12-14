#!/usr/bin/env python3
"""Standalone regression tests for Energy proxy breakdown in Pareto verification receipts."""

from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "dashboard") not in sys.path:
    sys.path.insert(0, str(ROOT / "dashboard"))

from control_plane.autonomous_director import _format_verification_receipt  # noqa: E402
from control_plane.kaizen_pareto import evaluate_pareto_ratchet  # noqa: E402


def _make_receipt(candidate: dict, verdict: dict) -> dict:
    return {
        "immutable_harness_ok": True,
        "immutable_harness_intact": True,
        "h3_source_integrity": True,
        "violations": [],
        "verify_command": "python3 -m unittest scripts/test_autonomous_kaizen.py",
        "test_passed": int(candidate.get("test_passed") or 0),
        "test_failed": int(candidate.get("test_failed") or 0),
        "test_status": "passed",
        "type_errors": candidate.get("type_errors", 0),
        "lint_errors": candidate.get("lint_errors", 0),
        "pareto_verdict": str(verdict.get("verdict") or ""),
        "pareto_reasons": list(verdict.get("reasons") or []),
    }


class TestKaizenParetoEnergyReceipt(unittest.TestCase):
    """Verify accepted Energy verdicts expose the 5 proxy deltas without altering gating."""

    def _ab_fixture(self) -> tuple[dict, dict, dict]:
        # Mirrors persisted DB snapshots where `oversized_files_count` is omitted.
        baseline = {
            "test_passed": 40,
            "test_failed": 0,
            "lint_errors": 0,
            "type_errors": 0,
            "context_tokens_est": 18000,
            "cache_hit_rate": 0.5,
        }
        cand_a = {
            **baseline,
            "context_tokens_est": 16900,
            "cache_hit_rate": 0.5,
        }
        cand_b = {
            **baseline,
            "context_tokens_est": 18000,
            "cache_hit_rate": 0.6375,
        }
        return baseline, cand_a, cand_b

    def test_ab_candidates_with_same_5pct_energy_gain_have_distinct_receipts_in_both_modes(self) -> None:
        baseline, cand_a, cand_b = self._ab_fixture()
        imm_ok = {"ok": True, "violations": []}

        expected_first_reasons = {
            "metric_3d": (
                "Pareto Ratchet PASSED on 'energy' (+5.00% >= +3.00%), "
                "invariants intact (tests=40 passed, 0 failed), zero cross-axis tolerance breaches"
            ),
            "reliability_upgrade": (
                "Reliability & Workflow Upgrade PASSED invariants (tests=40 passed, 0 failed), "
                "zero cross-axis regression breaches (3D delta energy=+5.00%); gated by Adversarial Council"
            ),
        }
        expected_verdicts = {
            "metric_3d": "pareto_improved",
            "reliability_upgrade": "reliability_verified",
        }

        for mode in ("metric_3d", "reliability_upgrade"):
            with self.subTest(mode=mode):
                va = evaluate_pareto_ratchet(
                    baseline,
                    cand_a,
                    target_axis="energy",
                    min_improvement_pct=3.0,
                    immutable_guard=imm_ok,
                    opportunity_mode=mode,
                )
                vb = evaluate_pareto_ratchet(
                    baseline,
                    cand_b,
                    target_axis="energy",
                    min_improvement_pct=3.0,
                    immutable_guard=imm_ok,
                    opportunity_mode=mode,
                )

                # Core Pareto decision fields remain identical (+5.00% accepted)
                for v in (va, vb):
                    self.assertTrue(v["accepted"])
                    self.assertEqual(v["verdict"], expected_verdicts[mode])
                    self.assertEqual(v["target_axis"], "energy")
                    self.assertEqual(v["target_gain_pct"], 5.0)
                    self.assertEqual(v["axis_gains_pct"]["energy"], 5.0)
                    self.assertEqual(len(v["reasons"]), 2)
                    self.assertEqual(v["reasons"][0], expected_first_reasons[mode])
                    self.assertLessEqual(len(v["reasons"][1]), 200)
                    self.assertLessEqual(len("; ".join(v["reasons"])), 600)

                # Verify exact delta values underlying the breakdown
                self.assertEqual(va["deltas"]["context_tokens_pct"], 6.11)
                self.assertEqual(va["deltas"]["cache_hit_rate_pct"], 0.0)
                self.assertIsNone(va["deltas"]["oversized_files_pct"])
                self.assertEqual(vb["deltas"]["context_tokens_pct"], 0.0)
                self.assertEqual(vb["deltas"]["cache_hit_rate_pct"], 27.5)
                self.assertIsNone(vb["deltas"]["oversized_files_pct"])

                # Full verification receipt and fallback summary distinguish A vs B without truncation
                receipt_a = _format_verification_receipt(_make_receipt(cand_a, va), va)
                receipt_b = _format_verification_receipt(_make_receipt(cand_b, vb), vb)
                self.assertNotEqual(receipt_a, receipt_b)

                self.assertIn(va["reasons"][1], receipt_a)
                self.assertIn(vb["reasons"][1], receipt_b)

                self.assertIn("context_tokens=+6.11%", receipt_a)
                self.assertIn("oversized_files=N/A", receipt_a)
                self.assertIn("lint_errors=N/A", receipt_a)
                self.assertIn("type_errors=N/A", receipt_a)
                self.assertIn("cache_hit_rate(historical)=0.00%", receipt_a)

                self.assertIn("context_tokens=0.00%", receipt_b)
                self.assertIn("oversized_files=N/A", receipt_b)
                self.assertIn("lint_errors=N/A", receipt_b)
                self.assertIn("type_errors=N/A", receipt_b)
                self.assertIn("cache_hit_rate(historical)=+27.50%", receipt_b)

                # Fallback summary (when verification_receipt is None) also carries the full breakdown
                summary_a = _format_verification_receipt(None, va)
                summary_b = _format_verification_receipt(None, vb)
                self.assertNotEqual(summary_a, summary_b)
                self.assertIn(va["reasons"][1], summary_a)
                self.assertIn(vb["reasons"][1], summary_b)

    def test_all_five_energy_deltas_formatted_with_signs_and_bounded_length(self) -> None:
        baseline = {
            "test_passed": 40,
            "test_failed": 0,
            "context_tokens_est": 20000,
            "oversized_files_count": 10,
            "lint_errors": 10,
            "type_errors": 4,
            "cache_hit_rate": 0.5,
        }
        candidate = {
            "test_passed": 40,
            "test_failed": 0,
            "context_tokens_est": 20000,  # 0.00%
            "oversized_files_count": 8,   # +20.00%
            "lint_errors": 5,             # +50.00%
            "type_errors": 2,             # +50.00%
            "cache_hit_rate": 0.4,        # -20.00%
        }
        verdict = evaluate_pareto_ratchet(
            baseline,
            candidate,
            target_axis="energy",
            min_improvement_pct=3.0,
            immutable_guard={"ok": True, "violations": []},
            opportunity_mode="metric_3d",
        )
        self.assertTrue(verdict["accepted"])
        self.assertEqual(len(verdict["reasons"]), 2)
        breakdown = verdict["reasons"][1]
        self.assertLessEqual(len(breakdown), 200)
        self.assertLessEqual(len("; ".join(verdict["reasons"])), 600)
        self.assertIn("context_tokens=0.00%", breakdown)
        self.assertIn("oversized_files=+20.00%", breakdown)
        self.assertIn("lint_errors=+50.00%", breakdown)
        self.assertIn("type_errors=+50.00%", breakdown)
        self.assertIn("cache_hit_rate(historical)=-20.00%", breakdown)
        self.assertNotIn("+0.00%", breakdown)
        self.assertNotIn("-0.00%", breakdown)

    def test_rejection_branches_on_energy_are_unchanged(self) -> None:
        baseline, cand_a, _ = self._ab_fixture()
        imm_ok = {"ok": True, "violations": []}

        # 1) Immutable harness violation -> invariant_failed
        v_imm = evaluate_pareto_ratchet(
            baseline,
            cand_a,
            target_axis="energy",
            immutable_guard={"ok": False, "violations": [{"code": "TEST_EDIT", "message": "modified test"}]},
        )
        self.assertFalse(v_imm["accepted"])
        self.assertEqual(v_imm["verdict"], "invariant_failed")
        self.assertEqual(v_imm["reasons"], ["Immutable verification harness violation: modified test"])

        # 2) Test failure -> invariant_failed
        v_inv = evaluate_pareto_ratchet(
            baseline,
            {**cand_a, "test_failed": 1},
            target_axis="energy",
            immutable_guard=imm_ok,
        )
        self.assertFalse(v_inv["accepted"])
        self.assertEqual(v_inv["verdict"], "invariant_failed")
        self.assertTrue(all("Energy proxy deltas" not in r for r in v_inv["reasons"]))

        # 3) Timeout -> infra_error
        v_infra = evaluate_pareto_ratchet(
            baseline,
            {**cand_a, "test_returncode": 124},
            target_axis="energy",
            immutable_guard=imm_ok,
        )
        self.assertFalse(v_infra["accepted"])
        self.assertEqual(v_infra["verdict"], "infra_error")
        self.assertTrue(all("Energy proxy deltas" not in r for r in v_infra["reasons"]))

        # 4) Gain below threshold -> insufficient_gain
        v_insuff = evaluate_pareto_ratchet(
            baseline,
            {**baseline, "context_tokens_est": 17900},
            target_axis="energy",
            min_improvement_pct=3.0,
            immutable_guard=imm_ok,
            opportunity_mode="metric_3d",
        )
        self.assertFalse(v_insuff["accepted"])
        self.assertEqual(v_insuff["verdict"], "insufficient_gain")
        self.assertEqual(len(v_insuff["reasons"]), 1)
        self.assertNotIn("Energy proxy deltas", v_insuff["reasons"][0])

        # 5) Space bloat past tolerance -> cross_axis_regression (both modes)
        base_with_loc = {**baseline, "effective_loc": 1000}
        cand_bloat = {**cand_a, "effective_loc": 1300}
        for mode in ("metric_3d", "reliability_upgrade"):
            with self.subTest(mode=mode):
                v_reg = evaluate_pareto_ratchet(
                    base_with_loc,
                    cand_bloat,
                    target_axis="energy",
                    min_improvement_pct=3.0,
                    immutable_guard=imm_ok,
                    opportunity_mode=mode,
                )
                self.assertFalse(v_reg["accepted"])
                self.assertEqual(v_reg["verdict"], "cross_axis_regression")
                self.assertTrue(all("Energy proxy deltas" not in r for r in v_reg["reasons"]))

    def test_space_and_time_accepted_verdicts_are_unchanged(self) -> None:
        base = {
            "test_passed": 40,
            "test_failed": 0,
            "lint_errors": 0,
            "type_errors": 0,
            "effective_loc": 1000,
            "http_p95_ms": 200.0,
            "context_tokens_est": 18000,
            "cache_hit_rate": 0.5,
        }
        cand_space = {**base, "effective_loc": 850, "context_tokens_est": 16900}
        cand_time = {**base, "http_p95_ms": 150.0, "context_tokens_est": 16900}
        imm_ok = {"ok": True, "violations": []}

        for axis, cand in (("space", cand_space), ("time", cand_time)):
            for mode in ("metric_3d", "reliability_upgrade"):
                with self.subTest(axis=axis, mode=mode):
                    verdict = evaluate_pareto_ratchet(
                        base,
                        cand,
                        target_axis=axis,
                        min_improvement_pct=3.0,
                        immutable_guard=imm_ok,
                        opportunity_mode=mode,
                    )
                    self.assertTrue(verdict["accepted"])
                    self.assertEqual(len(verdict["reasons"]), 1)
                    self.assertNotIn("Energy proxy deltas", verdict["reasons"][0])

    def test_inputs_not_mutated_and_verdict_is_deterministic(self) -> None:
        baseline, cand_a, _ = self._ab_fixture()
        imm_ok = {"ok": True, "violations": []}
        tolerances = {"max_space_regression_pct": 8.0, "max_time_regression_pct": 5.0, "max_energy_regression_pct": 5.0}

        b_snap = copy.deepcopy(baseline)
        c_snap = copy.deepcopy(cand_a)
        g_snap = copy.deepcopy(imm_ok)
        t_snap = copy.deepcopy(tolerances)

        v1 = evaluate_pareto_ratchet(
            baseline,
            cand_a,
            target_axis="energy",
            tolerances=tolerances,
            min_improvement_pct=3.0,
            immutable_guard=imm_ok,
            opportunity_mode="metric_3d",
        )
        v2 = evaluate_pareto_ratchet(
            baseline,
            cand_a,
            target_axis="energy",
            tolerances=tolerances,
            min_improvement_pct=3.0,
            immutable_guard=imm_ok,
            opportunity_mode="metric_3d",
        )
        self.assertEqual(v1, v2)
        self.assertEqual(baseline, b_snap)
        self.assertEqual(cand_a, c_snap)
        self.assertEqual(imm_ok, g_snap)
        self.assertEqual(tolerances, t_snap)


if __name__ == "__main__":
    unittest.main()
