"""Standalone regression tests for G5/G6 stall detection in mission_pacing.repair_strategy."""
from __future__ import annotations

import json
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "dashboard"))

import test_factory_b_fixes as fixtures
from control_plane import mission_pacing as pacing


def _iter(
    number: int,
    gaps: list[str],
    *,
    status: str = "rejected",
    **extra,
) -> dict:
    row = {"iteration_number": number, "status": status, "gaps": list(gaps)}
    row.update(extra)
    return row


class TestMissionPacingGateStall(unittest.TestCase):
    def test_repair_targets_contract_unchanged(self):
        gaps = [
            "RELEASE GATE BLOCKED: 2 issues",
            "[G5 Interaction] E2E interaction suite incomplete (8/12 passed)",
            "[G6 Visual] Mobile viewport check failed (visual_parity_mobile=87.0%, threshold=95.0%)",
            "[G6 Visual] Desktop visual parity below threshold (91.2% < 95.0%)",
            "P1 — API validation error",
        ]
        self.assertEqual(pacing.repair_targets(gaps), ["P1 — API validation error"])
        self.assertEqual(pacing.repair_targets(gaps[:-1]), gaps[1:4])
        self.assertEqual(pacing.repair_targets([gaps[0]]), [gaps[0]])

    def test_actionable_before_stalled_g5_and_g6_summaries_triggers_diagnose(self):
        cases = [
            (
                "[G6 Visual] Mobile viewport check failed (visual_parity_mobile=87.0%, threshold=95.0%)",
                "[G6 Visual] Mobile viewport check failed (visual_parity_mobile=87.0%, threshold=95.0%)",
            ),
            (
                "[G6 Visual] Mobile viewport check failed (visual_parity_mobile=87.0%, threshold=95.0%)",
                "[G6 Visual] Mobile viewport check failed (visual_parity_mobile=85.5%, threshold=95.0%)",
            ),
            (
                "[G6 Visual] Desktop visual parity below threshold (91.2% < 95.0%)",
                "[G6 Visual] Desktop visual parity below threshold (91.2% < 95.0%)",
            ),
            (
                "[G5 Interaction] E2E interaction suite incomplete (8/12 passed)",
                "[G5 Interaction] E2E interaction suite incomplete (8/12 passed)",
            ),
            (
                "[G5 Interaction] E2E interaction suite incomplete (8/12 passed)",
                "[G5 Interaction] E2E interaction suite incomplete (7/12 passed)",
            ),
        ]
        for prior_summary, latest_summary in cases:
            with self.subTest(prior=prior_summary, latest=latest_summary):
                latest = _iter(2, ["P1 — New tasks filter bug", latest_summary])
                prior = _iter(1, ["P1 — Old oauth token bug", prior_summary])
                issues = pacing.repair_targets(latest["gaps"])
                self.assertEqual(issues, ["P1 — New tasks filter bug"])
                self.assertEqual(pacing.repair_strategy([latest, prior], issues), "diagnose")

    def test_reordered_g5_g6_concrete_gap_triggers_diagnose(self):
        g5_gap = "[G5 Interaction] Required interaction `submit_form` failed (status=failed)"
        latest = _iter(4, ["P0 — API /projects returns 500", "P2 — Spacing", g5_gap])
        prior = _iter(3, [g5_gap, "P1 — API /tasks returns 500"])
        issues = pacing.repair_targets(latest["gaps"])
        self.assertEqual(issues[0], "P0 — API /projects returns 500")
        self.assertEqual(pacing.repair_strategy([latest, prior], issues), "diagnose")

    def test_ordinary_issues_keep_existing_semantics(self):
        # Primary ordinary issue repeats across line-number change -> diagnose
        latest = _iter(2, ["P0 API invalid property at auth.ts:2", "P2 change color"])
        prior = _iter(1, ["P0 API invalid property at auth.ts:1", "P2 change color"])
        self.assertEqual(
            pacing.repair_strategy([latest, prior], pacing.repair_targets(latest["gaps"])),
            "diagnose",
        )
        # Non-G5/G6 secondary issue repeats while primary is brand new -> stay repair
        latest_new = _iter(2, ["P0 — Brand new login crash", "P2 — Minor typo"])
        prior_old = _iter(1, ["P1 — Old sidebar issue", "P2 — Minor typo"])
        self.assertEqual(
            pacing.repair_strategy([latest_new, prior_old], pacing.repair_targets(latest_new["gaps"])),
            "repair",
        )

    def test_distinct_gates_with_similar_wording_do_not_collide(self):
        pairs = [
            (
                "[G4 Runtime] Required interaction `submit_form` failed (status=failed)",
                "[G5 Interaction] Required interaction `submit_form` failed (status=failed)",
            ),
            (
                "[G5 Interaction] Required interaction `submit_form` failed (status=failed)",
                "[G4 Runtime] Required interaction `submit_form` failed (status=failed)",
            ),
            (
                "[G4 Runtime] Mobile viewport check failed (visual_parity_mobile=87.0%, threshold=95.0%)",
                "[G6 Visual] Mobile viewport check failed (visual_parity_mobile=87.0%, threshold=95.0%)",
            ),
            (
                "[G6 Visual] Desktop visual parity below threshold (87.0% < 95.0%)",
                "[G6 Visual] Mobile viewport check failed (visual_parity_mobile=87.0%, threshold=95.0%)",
            ),
            (
                "[G5 Interaction] E2E interaction suite incomplete (8/12 passed)",
                "[G6 Visual] E2E interaction suite incomplete (8/12 passed)",
            ),
        ]
        for prior_gap, latest_gap in pairs:
            with self.subTest(prior=prior_gap, latest=latest_gap):
                latest = _iter(2, [latest_gap])
                prior = _iter(1, [prior_gap])
                self.assertEqual(
                    pacing.repair_strategy([latest, prior], pacing.repair_targets(latest["gaps"])),
                    "repair",
                )

    def test_improving_g5_g6_summaries_never_trigger_false_stall(self):
        improving_pairs = [
            (
                "[G6 Visual] Mobile viewport check failed (visual_parity_mobile=82.0%, threshold=95.0%)",
                "[G6 Visual] Mobile viewport check failed (visual_parity_mobile=89.5%, threshold=95.0%)",
            ),
            (
                "[G6 Visual] Desktop visual parity below threshold (88.0% < 95.0%)",
                "[G6 Visual] Desktop visual parity below threshold (92.5% < 95.0%)",
            ),
            (
                "[G5 Interaction] E2E interaction suite incomplete (8/12 passed)",
                "[G5 Interaction] E2E interaction suite incomplete (10/12 passed)",
            ),
            (
                "[G5 Interaction] E2E interaction suite incomplete (8/12 passed)",
                "[G5 Interaction] E2E interaction suite incomplete (8/10 passed)",
            ),
            (
                "[G5 Interaction] E2E interaction suite incomplete (8/10 passed)",
                "[G5 Interaction] E2E interaction suite incomplete (9/12 passed)",
            ),
        ]
        for prior_summary, latest_summary in improving_pairs:
            # Both as fallback primary issue[0] and behind an actionable issue
            for with_actionable in (False, True):
                with self.subTest(prior=prior_summary, latest=latest_summary, actionable=with_actionable):
                    latest_gaps = (["P1 — New bug"] if with_actionable else []) + [latest_summary]
                    prior_gaps = (["P1 — Old bug"] if with_actionable else []) + [prior_summary]
                    latest = _iter(2, latest_gaps)
                    prior = _iter(1, prior_gaps)
                    issues = pacing.repair_targets(latest["gaps"])
                    self.assertEqual(pacing.repair_strategy([latest, prior], issues), "repair")

    def test_ambiguous_or_unmeasured_summaries_stay_repair(self):
        ambiguous_cases = [
            (
                ["[G6 Visual] Mobile viewport check failed"],
                ["[G6 Visual] Mobile viewport check failed"],
            ),
            (
                ["[G5 Interaction] E2E interaction suite incomplete"],
                ["[G5 Interaction] E2E interaction suite incomplete (8/12 passed)"],
            ),
            (
                ["[G6 Visual] Desktop visual parity below threshold"],
                ["[G6 Visual] Desktop visual parity below threshold"],
            ),
            (
                [
                    "[G6 Visual] Mobile viewport check failed (visual_parity_mobile=84.0%, threshold=95.0%)",
                    "[G6 Visual] Mobile viewport check failed (visual_parity_mobile=91.0%, threshold=95.0%)",
                ],
                ["[G6 Visual] Mobile viewport check failed (visual_parity_mobile=87.0%, threshold=95.0%)"],
            ),
        ]
        for latest_gaps, prior_gaps in ambiguous_cases:
            with self.subTest(latest=latest_gaps, prior=prior_gaps):
                latest = _iter(2, latest_gaps)
                prior = _iter(1, prior_gaps)
                self.assertEqual(
                    pacing.repair_strategy([latest, prior], pacing.repair_targets(latest["gaps"])),
                    "repair",
                )

    def test_disappearing_gap_returns_repair(self):
        g5 = "[G5 Interaction] E2E interaction suite incomplete (8/12 passed)"
        g6 = "[G6 Visual] Mobile viewport check failed (visual_parity_mobile=87.0%, threshold=95.0%)"
        latest = _iter(2, ["P1 — New filter bug", g6])
        prior = _iter(1, ["P1 — Old filter bug", g5])
        self.assertEqual(
            pacing.repair_strategy([latest, prior], pacing.repair_targets(latest["gaps"])),
            "repair",
        )
        cleared = _iter(2, ["P1 — New filter bug"])
        self.assertEqual(
            pacing.repair_strategy([cleared, prior], pacing.repair_targets(cleared["gaps"])),
            "repair",
        )

    def test_interrupted_or_skipped_iteration_breaks_stall(self):
        g6 = "[G6 Visual] Mobile viewport check failed (visual_parity_mobile=87.0%, threshold=95.0%)"
        it3 = _iter(3, ["P1 — New bug", g6], status="rejected")
        it2_failed = _iter(2, [], status="failed")
        it2_cancelled = _iter(2, [g6], status="cancelled")
        it2_verifying = _iter(2, [g6], status="verifying")
        it1 = _iter(1, ["P1 — Old bug", g6], status="rejected")

        for middle in (it2_failed, it2_cancelled, it2_verifying):
            with self.subTest(middle_status=middle["status"]):
                self.assertEqual(
                    pacing.repair_strategy([it3, middle, it1], pacing.repair_targets(it3["gaps"])),
                    "repair",
                )
        # Missing intermediate iteration_number must also not synthesize a consecutive stall
        self.assertEqual(
            pacing.repair_strategy([it3, it1], pacing.repair_targets(it3["gaps"])),
            "repair",
        )

    def test_loopback_denied_and_runner_faults_respected(self):
        g6 = "[G6 Visual] Mobile viewport check failed (visual_parity_mobile=87.0%, threshold=95.0%)"
        prior = _iter(1, ["P1 — Old bug", g6])

        # Explicit loopback_denied on latest iteration always takes verify_only precedence
        denied_latest = _iter(2, ["P1 — New bug", g6], verification_error="loopback_denied")
        self.assertEqual(
            pacing.repair_strategy([denied_latest, prior], pacing.repair_targets(denied_latest["gaps"])),
            "verify_only",
        )

        # Legacy loopback EPERM on latest iteration also takes verify_only precedence
        legacy_denied = _iter(2, ["connect EPERM 127.0.0.1:3310", g6], e2e_passed=0, e2e_total=4)
        self.assertEqual(
            pacing.repair_strategy([legacy_denied, prior], pacing.repair_targets(legacy_denied["gaps"])),
            "verify_only",
        )

        # Prior iteration was loopback_blocked -> not a valid measurement, cannot form a stall
        measured_latest = _iter(2, ["P1 — New bug", g6])
        denied_prior = _iter(1, ["connect EPERM 127.0.0.1:3310", g6], e2e_passed=0, e2e_total=4)
        self.assertEqual(
            pacing.repair_strategy([measured_latest, denied_prior], pacing.repair_targets(measured_latest["gaps"])),
            "repair",
        )

        # Runner fault preventing measurement on latest iteration -> verify_only (never request a rewrite)
        fault_latest = _iter(2, ["P1 — New bug", g6], verification_error="browser_unavailable")
        self.assertEqual(
            pacing.repair_strategy([fault_latest, prior], pacing.repair_targets(fault_latest["gaps"])),
            "verify_only",
        )
        # Single iteration and empty issues still honor runner fault on latest
        self.assertEqual(pacing.repair_strategy([fault_latest], []), "verify_only")

        # Runner fault recorded in artifacts on latest iteration (with prior, single iteration, empty issues)
        for err_code in ("smoke_runner_error", "browser_unavailable", "loopback_denied"):
            fault_artifact_latest = _iter(2, ["P1 — New bug", g6], artifacts={"verification_error": err_code})
            with self.subTest(artifact_error=err_code):
                self.assertEqual(
                    pacing.repair_strategy([fault_artifact_latest, prior], pacing.repair_targets(fault_artifact_latest["gaps"])),
                    "verify_only",
                )
                self.assertEqual(pacing.repair_strategy([fault_artifact_latest], []), "verify_only")

        # Prior iteration only hit a runner fault while latest is validly measured -> repair (not verify_only, not diagnose)
        fault_prior_direct = _iter(1, ["P1 — Old bug", g6], verification_error="browser_unavailable")
        self.assertEqual(
            pacing.repair_strategy([measured_latest, fault_prior_direct], pacing.repair_targets(measured_latest["gaps"])),
            "repair",
        )
        fault_prior_artifact = _iter(1, ["P1 — Old bug", g6], artifacts={"verification_error": "smoke_runner_error"})
        self.assertEqual(
            pacing.repair_strategy([measured_latest, fault_prior_artifact], pacing.repair_targets(measured_latest["gaps"])),
            "repair",
        )

        # Non-runner app/assertion verification_error on latest does not trigger verify_only or diagnose
        app_error_latest = _iter(2, ["P1 — New bug", g6], verification_error="http_500")
        self.assertEqual(
            pacing.repair_strategy([app_error_latest, prior], pacing.repair_targets(app_error_latest["gaps"])),
            "repair",
        )

    def test_metrics_probe(self):
        g6_plateau = "[G6 Visual] Mobile viewport check failed (visual_parity_mobile=87.0%, threshold=95.0%)"
        g5_plateau = "[G5 Interaction] E2E interaction suite incomplete (8/12 passed)"
        g6_improve = "[G6 Visual] Mobile viewport check failed (visual_parity_mobile=91.5%, threshold=95.0%)"
        latest_stalled = _iter(2, ["P1 — New bug", g6_plateau, g5_plateau])
        prior_stalled = _iter(1, ["P1 — Old bug", g6_plateau, g5_plateau])
        latest_improving = _iter(2, ["P1 — New bug", g6_improve])
        prior_improving = _iter(1, ["P1 — Old bug", g6_plateau])
        issues_stalled = pacing.repair_targets(latest_stalled["gaps"])
        issues_improving = pacing.repair_targets(latest_improving["gaps"])

        runs = 200
        t0 = time.perf_counter()
        stalled_res = ""
        improving_res = ""
        for _ in range(runs):
            stalled_res = pacing.repair_strategy([latest_stalled, prior_stalled], issues_stalled)
            improving_res = pacing.repair_strategy([latest_improving, prior_improving], issues_improving)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        self.assertEqual(stalled_res, "diagnose")
        self.assertEqual(improving_res, "repair")
        metrics = {
            "g5_g6_plateau_detected": stalled_res == "diagnose",
            "improving_not_false_stall": improving_res == "repair",
            "repair_targets_preserved": issues_stalled == ["P1 — New bug"],
            "avg_call_us": round((elapsed_ms * 1000.0) / (runs * 2), 2),
        }
        print("KAIZEN_METRICS " + json.dumps(metrics, sort_keys=True))


class TestMissionEngineGateStallIntegration(unittest.TestCase):
    def setUp(self):
        f = self.f = fixtures.TestLongHorizonFallbackHardening()
        f.setUp()
        self.addCleanup(f.tearDown)
        self.eng = f._make_engine()
        f._seed_mission_and_agents(self.eng, "pacing_gate")

    def _step(self, *results):
        with patch.object(self.eng, "_invoke_agent_role", side_effect=results) as invoke:
            res = self.eng._step_improvement_iteration("pacing_gate", threading.Event())
        return res, [c.kwargs for c in invoke.call_args_list]

    def test_engine_enters_diagnose_on_hidden_g6_plateau_and_stays_repair_on_improvement(self):
        build = {
            "ok": True,
            "reply": "Built",
            "parsed": {"work_summary": "Built", "implemented_obligations": ["route:/"]},
            "model": "builder-1",
            "gateway": "agy_local",
        }
        cancel = {"ok": False, "cancelled": True}

        self._step(build, cancel)
        self._step(build, cancel)
        with self.f.db.transaction() as conn:
            conn.execute(
                """UPDATE mission_iterations SET status='rejected', gaps_json=?
                   WHERE mission_id='pacing_gate' AND iteration_number=1""",
                (json.dumps([
                    "P1 — Old oauth token bug",
                    "[G6 Visual] Mobile viewport check failed (visual_parity_mobile=82.0%, threshold=95.0%)",
                ]),),
            )
            conn.execute(
                """UPDATE mission_iterations SET status='rejected', gaps_json=?
                   WHERE mission_id='pacing_gate' AND iteration_number=2""",
                (json.dumps([
                    "P1 — New tasks filter bug",
                    "[G6 Visual] Mobile viewport check failed (visual_parity_mobile=89.5%, threshold=95.0%)",
                ]),),
            )
        _, calls_improving = self._step(cancel)
        self.assertEqual(len(calls_improving), 1)
        self.assertNotIn("Tạo ca tái hiện tối thiểu", calls_improving[0]["prompt"])

        # Now plateau at 89.5% across two consecutive measured iterations (2 and 3)
        with self.f.db.transaction() as conn:
            conn.execute(
                """UPDATE mission_iterations SET status='rejected', gaps_json=?
                   WHERE mission_id='pacing_gate' AND iteration_number=3""",
                (json.dumps([
                    "P1 — Another unrelated bug",
                    "[G6 Visual] Mobile viewport check failed (visual_parity_mobile=89.5%, threshold=95.0%)",
                ]),),
            )
        _, calls_stalled = self._step(cancel)
        self.assertEqual(len(calls_stalled), 1)
        self.assertIn("Tạo ca tái hiện tối thiểu", calls_stalled[0]["prompt"])


if __name__ == "__main__":
    unittest.main()
