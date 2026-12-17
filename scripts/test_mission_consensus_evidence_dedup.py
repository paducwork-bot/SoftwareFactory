"""Standalone regression tests for shadow-mode G5/G6 consensus evidence dedup in mission_pacing."""
from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))

from control_plane import mission_pacing as pacing  # noqa: E402

TREE_HASH_A = "a" * 64
TREE_HASH_B = "b" * 64
GIT_HEAD_A = "1" * 40
GIT_HEAD_B = "2" * 40
ART_MOB_A = "sha256:" + "c" * 64
ART_MOB_B = "sha256:" + "d" * 64
ART_DESK_A = "sha256:" + "e" * 64
ART_E2E_A = "sha256:" + "f" * 64
INPUT_DIGEST_A = "sha256:" + "9" * 64
INPUT_DIGEST_B = "sha256:" + "8" * 64


def _mission(**overrides) -> dict:
    base = {
        "id": "mis_web_01",
        "playbook_key": "website-reverse-engineer",
        "workspace_path": "/Volumes/WD_BLACK/Documents/SoftwareFactory/projects/demo-web",
        "resolved_url": "https://example.test",
        "target_parity_pct": 99.0,
        "consensus_threshold_pct": 80.0,
        "status": "running",
        "current_phase": "verify_compare",
        "pending_consensus": {},
        "config": {
            "policy_version": "web-accept-v1",
            "strict_website_gates": True,
            "acceptance_spec": {
                "visual_threshold_pct": 95.0,
                "required_viewports": ["desktop", "mobile"],
                "required_interactions": ["login_submit", "create_task", "filter_tasks"],
            },
        },
    }
    base.update(overrides)
    return base


def _passing_interactions() -> list[dict]:
    return [
        {
            "id": "login_submit",
            "status": "passed",
            "runner_status": "ok",
            "input_digest": INPUT_DIGEST_A,
            "viewport": "desktop",
        },
        {
            "id": "create_task",
            "status": "passed",
            "runner_status": "ok",
            "input_digest": INPUT_DIGEST_A,
            "viewport": "desktop",
        },
        {
            "id": "filter_tasks",
            "status": "passed",
            "runner_status": "ok",
            "input_digest": INPUT_DIGEST_A,
            "viewport": "mobile",
        },
    ]


def _failing_g5_interactions(
    *,
    ids: tuple[str, str, str] = ("login_submit", "create_task", "filter_tasks"),
    cause: str = "AssertionError: submit button stayed disabled at http://127.0.0.1:41234/tasks",
    runner_status: str = "ok",
    input_digest: str = INPUT_DIGEST_A,
) -> list[dict]:
    return [
        {
            "id": ident,
            "status": "failed",
            "failure_reason": f"{cause} ({ident})",
            "runner_status": runner_status,
            "input_digest": input_digest,
            "viewport": "mobile",
        }
        for ident in ids
    ]


def _base_gates(*, g5_status: str = "passed", g6_status: str = "failed", extra_failed: dict | None = None) -> dict:
    gates = {
        "G1_coverage": {"status": "passed", "issues": []},
        "G2_implementation": {"status": "passed", "issues": []},
        "G3_build": {"status": "passed", "issues": []},
        "G4_runtime": {"status": "passed", "issues": []},
        "G5_interaction": {
            "status": g5_status,
            "issues": ["E2E interaction suite incomplete (0/3 passed)"] if g5_status == "failed" else [],
        },
        "G6_visual": {
            "status": g6_status,
            "issues": ["Mobile viewport check failed (visual_parity_mobile=86.9%, threshold=95.0%)"]
            if g6_status == "failed"
            else [],
        },
        "G7_evidence": {"status": "passed", "issues": []},
        "G8_consensus": {"status": "failed", "issues": ["Consensus council has not approved"]},
    }
    if extra_failed:
        gates.update(extra_failed)
    return gates


def _g6_record(
    *,
    prior: bool = False,
    mission: dict | None = None,
    include_policy_snapshot: bool = True,
    include_verification_context: bool = True,
    score: float = 86.9,
    tree_hash: str = TREE_HASH_A,
    git_head: str = GIT_HEAD_A,
    mobile_artifact: str = ART_MOB_A,
    viewports: list | None = None,
    policy_version: str = "web-accept-v1",
    iteration_number: int = 10,
    computed_at: str = "2026-12-17T10:00:00.000000Z",
    extra_gates: dict | None = None,
    **overrides,
) -> dict:
    gates = _base_gates(g5_status="passed", g6_status="failed", extra_failed=extra_gates)
    gates["G6_visual"]["issues"] = [
        f"Mobile viewport check failed (visual_parity_mobile={score:.1f}%, threshold=95.0%)"
    ]
    pre_failed = sorted(gk for gk, gv in gates.items() if gk != "G8_consensus" and gv["status"] == "failed")
    rec = {
        "schema_version": "1",
        "iteration_number": iteration_number,
        "run_id": f"run_{iteration_number}",
        "trace_id": f"trace_{iteration_number}",
        "policy_version": policy_version,
        "delivery_fingerprint": {
            "git_head": git_head,
            "working_tree_hash": tree_hash,
            "git_status_porcelain": "",
            "git_dirty": False,
            "file_count": 42,
            "computed_at": computed_at,
        },
        "viewports": viewports
        if viewports is not None
        else [
            {"name": "desktop", "width": 1440, "height": 900},
            {"name": "mobile", "width": 390, "height": 844},
        ],
        "artifact_digests": [
            {"name": "screenshots/desktop.png", "viewport": "desktop", "kind": "screenshot", "digest": ART_DESK_A},
            {"name": "screenshots/mobile.png", "viewport": "mobile", "kind": "screenshot", "digest": mobile_artifact},
            {"name": "reports/e2e.json", "viewport": "", "kind": "e2e_report", "digest": ART_E2E_A},
        ],
        "e2e_passed": 3,
        "e2e_total": 3,
        "interactions": _passing_interactions(),
        "gaps": [f"[G6 Visual] Mobile viewport check failed (visual_parity_mobile={score:.1f}%, threshold=95.0%)"],
        "acceptance": {
            "evidence_complete": True,
            "evidence_matches_delivery": True,
            "gates": gates,
            "pre_consensus_failed_gates": pre_failed,
            "criteria": [
                {"id": "viewport:desktop", "category": "viewport", "status": "passed"},
                {"id": "viewport:mobile", "category": "viewport", "status": "failed"},
            ],
            "blocking_reasons": [
                f"[G6 Visual] Mobile viewport check failed (visual_parity_mobile={score:.1f}%, threshold=95.0%)"
            ],
        },
    }
    if prior:
        base_mission = mission if isinstance(mission, dict) else _mission()
        rec.update({
            "status": "rejected",
            "consensus_passed": False,
            "completed_at": "2026-12-17T10:02:00.000000Z",
        })
        if include_verification_context:
            rec["verification_context"] = pacing.verification_context(base_mission)
        if include_policy_snapshot:
            snap = pacing.consensus_policy_snapshot(base_mission, policy_version=policy_version)
            if snap is not None:
                rec["policy_snapshot"] = snap
    rec.update(overrides)
    return rec


def _g5_record(
    *,
    prior: bool = False,
    mission: dict | None = None,
    include_policy_snapshot: bool = True,
    include_verification_context: bool = True,
    interactions: list[dict] | dict | None = None,
    tree_hash: str = TREE_HASH_A,
    git_head: str = GIT_HEAD_A,
    policy_version: str = "web-accept-v1",
    iteration_number: int = 20,
    extra_gates: dict | None = None,
    **overrides,
) -> dict:
    gates = _base_gates(g5_status="failed", g6_status="passed", extra_failed=extra_gates)
    pre_failed = sorted(gk for gk, gv in gates.items() if gk != "G8_consensus" and gv["status"] == "failed")
    inter = _failing_g5_interactions() if interactions is None else interactions
    rec = {
        "schema_version": "1",
        "iteration_number": iteration_number,
        "run_id": f"run_{iteration_number}",
        "policy_version": policy_version,
        "delivery_fingerprint": {
            "git_head": git_head,
            "working_tree_hash": tree_hash,
            "git_status_porcelain": "",
            "git_dirty": False,
            "file_count": 42,
            "computed_at": f"2026-12-17T11:{iteration_number:02d}:00.000000Z",
        },
        "viewports": [{"name": "mobile", "width": 390, "height": 844}],
        "artifact_digests": [
            {"name": "reports/e2e.json", "viewport": "mobile", "kind": "e2e_report", "digest": ART_E2E_A},
        ],
        "e2e_passed": 0,
        "e2e_total": 3,
        "interactions": inter,
        "gaps": ["[G5 Interaction] E2E interaction suite incomplete (0/3 passed)"],
        "acceptance": {
            "evidence_complete": True,
            "evidence_matches_delivery": True,
            "gates": gates,
            "pre_consensus_failed_gates": pre_failed,
            "criteria": [
                {"id": "interaction:login_submit", "category": "interaction", "status": "failed"},
                {"id": "interaction:create_task", "category": "interaction", "status": "failed"},
                {"id": "interaction:filter_tasks", "category": "interaction", "status": "failed"},
            ],
            "blocking_reasons": ["[G5 Interaction] E2E interaction suite incomplete (0/3 passed)"],
        },
    }
    if prior:
        base_mission = mission if isinstance(mission, dict) else _mission()
        rec.update({
            "status": "rejected",
            "consensus_passed": False,
            "completed_at": "2026-12-17T11:05:00.000000Z",
        })
        if include_verification_context:
            rec["verification_context"] = pacing.verification_context(base_mission)
        if include_policy_snapshot:
            snap = pacing.consensus_policy_snapshot(base_mission, policy_version=policy_version)
            if snap is not None:
                rec["policy_snapshot"] = snap
    rec.update(overrides)
    return rec


class TestMissionConsensusEvidenceDedup(unittest.TestCase):
    def test_g6_86_9_same_artifact_is_equivalent_ignoring_volatile_fields(self):
        mission = _mission()
        prior = _g6_record(prior=True, score=86.9, iteration_number=10, computed_at="2026-12-17T10:00:00Z")
        current = _g6_record(prior=False, score=86.9, iteration_number=11, computed_at="2026-12-17T10:15:42Z")

        res = pacing.classify_consensus_evidence(mission, current, prior)
        self.assertEqual(res["classification"], "equivalent")
        self.assertTrue(res["shadow_only"])
        self.assertTrue(res["would_avoid_consensus"])
        self.assertEqual(res["recommended_action"], "repair_or_collect_new_evidence")
        self.assertEqual(res["changed_components"], [])
        self.assertEqual(res["current_fingerprint"], res["prior_fingerprint"])
        self.assertIn("viewport:mobile", res["repair_focus"])

    def test_g5_0_of_3_same_interaction_is_equivalent(self):
        mission = _mission()
        prior = _g5_record(
            prior=True,
            iteration_number=20,
            interactions=_failing_g5_interactions(
                cause="TimeoutError at 2026-12-17T10:00:01Z http://127.0.0.1:41001/api req=11111111-2222-3333-4444-555555555555",
            ),
        )
        current = _g5_record(
            prior=False,
            iteration_number=21,
            interactions=_failing_g5_interactions(
                cause="TimeoutError at 2026-12-17T10:25:09Z http://127.0.0.1:49876/api req=aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            ),
        )

        res = pacing.classify_consensus_evidence(mission, current, prior)
        self.assertEqual(res["classification"], "equivalent")
        self.assertTrue(res["would_avoid_consensus"])
        self.assertEqual(res["changed_components"], [])
        self.assertIn("interaction:login_submit", res["repair_focus"])

    def test_same_g6_score_different_artifact_is_changed(self):
        mission = _mission()
        prior = _g6_record(prior=True, score=86.9, mobile_artifact=ART_MOB_A)
        current = _g6_record(prior=False, score=86.9, mobile_artifact=ART_MOB_B)

        res = pacing.classify_consensus_evidence(mission, current, prior)
        self.assertEqual(res["classification"], "changed")
        self.assertFalse(res["would_avoid_consensus"])
        self.assertEqual(res["changed_components"], ["artifact_digests"])

    def test_same_g5_ratio_different_test_cause_or_input_is_changed(self):
        mission = _mission()
        prior = _g5_record(prior=True)

        diff_test = _g5_record(
            prior=False,
            interactions=_failing_g5_interactions(ids=("login_submit", "create_task", "delete_task")),
        )
        r_test = pacing.classify_consensus_evidence(mission, diff_test, prior)
        self.assertEqual(r_test["classification"], "changed")
        self.assertIn("interactions", r_test["changed_components"])

        diff_cause = _g5_record(
            prior=False,
            interactions=_failing_g5_interactions(cause="HTTP 500 Internal Server Error on /api/tasks"),
        )
        r_cause = pacing.classify_consensus_evidence(mission, diff_cause, prior)
        self.assertEqual(r_cause["classification"], "changed")
        self.assertEqual(r_cause["changed_components"], ["interactions"])

        diff_input = _g5_record(
            prior=False,
            interactions=_failing_g5_interactions(input_digest=INPUT_DIGEST_B),
        )
        r_input = pacing.classify_consensus_evidence(mission, diff_input, prior)
        self.assertEqual(r_input["classification"], "changed")
        self.assertEqual(r_input["changed_components"], ["interactions"])

    def test_changed_revision_or_working_tree_is_changed(self):
        mission = _mission()
        prior = _g6_record(prior=True, git_head=GIT_HEAD_A, tree_hash=TREE_HASH_A)

        diff_head = _g6_record(prior=False, git_head=GIT_HEAD_B, tree_hash=TREE_HASH_A)
        r_head = pacing.classify_consensus_evidence(mission, diff_head, prior)
        self.assertEqual(r_head["classification"], "changed")
        self.assertEqual(r_head["changed_components"], ["candidate_digest"])

        diff_tree = _g6_record(prior=False, git_head=GIT_HEAD_A, tree_hash=TREE_HASH_B)
        r_tree = pacing.classify_consensus_evidence(mission, diff_tree, prior)
        self.assertEqual(r_tree["classification"], "changed")
        self.assertEqual(r_tree["changed_components"], ["candidate_digest"])

    def test_changed_viewport_is_changed(self):
        mission = _mission()
        prior = _g6_record(
            prior=True,
            viewports=[
                {"name": "desktop", "width": 1440, "height": 900},
                {"name": "mobile", "width": 390, "height": 844},
            ],
        )
        current = _g6_record(
            prior=False,
            viewports=[
                {"name": "desktop", "width": 1440, "height": 900},
                {"name": "mobile", "width": 375, "height": 812},
            ],
        )

        res = pacing.classify_consensus_evidence(mission, current, prior)
        self.assertEqual(res["classification"], "changed")
        self.assertEqual(res["changed_components"], ["viewports"])

    def test_changed_policy_or_verification_context_is_changed(self):
        mission_v1 = _mission()
        prior = _g6_record(prior=True, policy_version="web-accept-v1")

        current_v2 = _g6_record(prior=False, policy_version="web-accept-v2")
        r_pol = pacing.classify_consensus_evidence(mission_v1, current_v2, prior)
        self.assertEqual(r_pol["classification"], "changed")
        self.assertEqual(r_pol["changed_components"], ["policy"])

        mission_v2 = copy.deepcopy(mission_v1)
        mission_v2["config"]["acceptance_spec"]["visual_threshold_pct"] = 96.0
        current_thresh = _g6_record(prior=False, policy_version="web-accept-v1")
        r_ctx = pacing.classify_consensus_evidence(mission_v2, current_thresh, prior, prior_mission=mission_v1)
        self.assertEqual(r_ctx["classification"], "changed")
        self.assertIn("policy", r_ctx["changed_components"])
        self.assertIn("verification_context", r_ctx["changed_components"])

    def test_missing_digests_abridged_vote_evidence_and_invalid_schema_return_unknown(self):
        mission = _mission()
        prior = _g6_record(prior=True)

        cases = [
            ("missing_artifact_digests", _g6_record(artifact_digests=[])),
            ("invalid_artifact_digest", _g6_record(artifact_digests=[{"name": "mobile.png", "viewport": "mobile", "digest": "not-a-hash"}])),
            ("missing_failing_vp_artifact", _g6_record(artifact_digests=[{"name": "desktop.png", "viewport": "desktop", "digest": ART_DESK_A}])),
            ("missing_candidate_digest", _g6_record(delivery_fingerprint={})),
            ("git_error_head", _g6_record(git_head="git-error")),
            ("missing_policy_version", _g6_record(policy_version="")),
            ("unsupported_schema", _g6_record(schema_version="2")),
            ("abridged_snapshot", _g6_record(abridged=True)),
            ("bare_g5_no_identities", _g5_record(interactions=[])),
            ("bare_g5_status_only", _g5_record(interactions={"login_submit": "failed", "create_task": "failed", "filter_tasks": "failed"})),
            ("incomplete_g5_count", _g5_record(interactions=_failing_g5_interactions()[:2])),
            ("missing_g5_input", _g5_record(interactions=[
                {"id": k, "status": "failed", "failure_reason": "err", "runner_status": "ok"}
                for k in ("login_submit", "create_task", "filter_tasks")
            ])),
        ]
        for label, cur in cases:
            with self.subTest(case=label):
                res = pacing.classify_consensus_evidence(mission, cur, prior)
                self.assertEqual(res["classification"], "unknown")
                self.assertFalse(res["would_avoid_consensus"])

        # Raw abridged vote_evidence() output must never be accepted
        long_snap = {
            "workspace_evidence": {"build_status": "pass", "build_tail": "x" * 5000},
            "acceptance_pre": {"gates": {"G6_visual": {"status": "failed"}}},
            "gaps": ["[G6 Visual] Mobile viewport check failed (visual_parity_mobile=86.9%, threshold=95.0%)"],
        }
        abridged_json = pacing.vote_evidence(long_snap)
        self.assertEqual(pacing.classify_consensus_evidence(mission, abridged_json, prior)["classification"], "unknown")
        self.assertEqual(
            pacing.classify_consensus_evidence(mission, json.loads(abridged_json), prior)["reason"],
            "abridged_evidence_rejected",
        )

        # Non-website mission must fail closed
        non_web = _mission(playbook_key="turbo-speed-optimizer")
        self.assertEqual(pacing.classify_consensus_evidence(non_web, _g6_record(), prior)["reason"], "non_website_mission")

    def test_runner_unavailable_and_infra_retry_return_unknown(self):
        mission = _mission()
        prior_g5 = _g5_record(prior=True)
        prior_g6 = _g6_record(prior=True)

        runner_cases = [
            ("runner_unavailable_error", _g5_record(verification_error="runner_unavailable"), prior_g5, ""),
            ("loopback_denied", _g6_record(verification_error="loopback_denied"), prior_g6, ""),
            (
                "interaction_runner_fault",
                _g5_record(interactions=_failing_g5_interactions(runner_status="unavailable")),
                prior_g5,
                "",
            ),
            ("verified_infra_retry", _g6_record(), prior_g6, "gateway_timeout"),
        ]
        for label, cur, prev, retry_reason in runner_cases:
            with self.subTest(case=label):
                res = pacing.classify_consensus_evidence(mission, cur, prev, infra_retry_reason=retry_reason)
                self.assertEqual(res["classification"], "unknown")
                self.assertFalse(res["would_avoid_consensus"])

    def test_mixed_gates_behavior(self):
        mission = _mission()
        # Mixed G6 + G3_build (non-G5/G6 gate present) must NOT dedup
        g6_plus_g3_prior = _g6_record(
            prior=True,
            extra_gates={"G3_build": {"status": "failed", "issues": ["Required production build did not pass"]}},
        )
        g6_plus_g3_cur = _g6_record(
            prior=False,
            extra_gates={"G3_build": {"status": "failed", "issues": ["Required production build did not pass"]}},
        )
        r_mixed_non = pacing.classify_consensus_evidence(mission, g6_plus_g3_cur, g6_plus_g3_prior)
        self.assertEqual(r_mixed_non["classification"], "unknown")
        self.assertEqual(r_mixed_non["reason"], "non_g5_g6_gate_present")
        self.assertFalse(r_mixed_non["would_avoid_consensus"])

        # Pure G5 + G6 mixed: requires BOTH complete G5 and complete G6 evidence to match
        g5_g6_gates = _base_gates(g5_status="failed", g6_status="failed")
        both_prior = _g6_record(
            prior=True,
            e2e_passed=0,
            e2e_total=3,
            interactions=_failing_g5_interactions(),
            gaps=[
                "[G5 Interaction] E2E interaction suite incomplete (0/3 passed)",
                "[G6 Visual] Mobile viewport check failed (visual_parity_mobile=86.9%, threshold=95.0%)",
            ],
            acceptance={
                "evidence_complete": True,
                "evidence_matches_delivery": True,
                "gates": g5_g6_gates,
                "pre_consensus_failed_gates": ["G5_interaction", "G6_visual"],
                "criteria": [
                    {"id": "interaction:login_submit", "category": "interaction", "status": "failed"},
                    {"id": "viewport:mobile", "category": "viewport", "status": "failed"},
                ],
                "blocking_reasons": [
                    "[G5 Interaction] E2E interaction suite incomplete (0/3 passed)",
                    "[G6 Visual] Mobile viewport check failed (visual_parity_mobile=86.9%, threshold=95.0%)",
                ],
            },
        )
        both_same = copy.deepcopy(both_prior)
        both_same.pop("status")
        both_same.pop("consensus_passed")
        both_same.pop("completed_at")
        self.assertEqual(pacing.classify_consensus_evidence(mission, both_same, both_prior)["classification"], "equivalent")

        both_g5_changed = copy.deepcopy(both_same)
        both_g5_changed["interactions"] = _failing_g5_interactions(cause="Different assertion failure")
        r_both_diff = pacing.classify_consensus_evidence(mission, both_g5_changed, both_prior)
        self.assertEqual(r_both_diff["classification"], "changed")
        self.assertEqual(r_both_diff["changed_components"], ["interactions"])

    def test_checkpoint_resume_prior_approval_and_pending_verification_contract(self):
        mission = _mission()
        prior = _g6_record(prior=True)
        cur = _g6_record()

        # Resume / crash recovery flags must never avoid consensus
        self.assertEqual(pacing.classify_consensus_evidence(mission, cur, prior, is_resume=True)["reason"], "checkpoint_resume_active")
        self.assertEqual(
            pacing.classify_consensus_evidence(mission, _g6_record(checkpoint_resume=True), prior)["reason"],
            "checkpoint_resume_active",
        )
        self.assertEqual(
            pacing.classify_consensus_evidence(mission, _g6_record(crash_recovery=True), prior)["reason"],
            "checkpoint_resume_active",
        )
        self.assertEqual(
            pacing.classify_consensus_evidence(
                _mission(status="consensus_review", current_phase="consensus_gate"),
                cur,
                prior,
            )["reason"],
            "checkpoint_resume_active",
        )
        self.assertEqual(
            pacing.classify_consensus_evidence(
                mission,
                _g6_record(artifacts={"pending_verification": {"context": pacing.verification_context(mission)}}),
                prior,
            )["reason"],
            "checkpoint_resume_active",
        )

        # Prior approval or unsettled voting must never be reused
        approved_prior = _g6_record(prior=True, status="approved", consensus_passed=True)
        self.assertEqual(
            pacing.classify_consensus_evidence(mission, cur, approved_prior)["reason"],
            "prior_consensus_not_valid_rejection",
        )
        unsettled_prior = _g6_record(prior=True, completed_at=None)
        self.assertEqual(
            pacing.classify_consensus_evidence(mission, cur, unsettled_prior)["reason"],
            "prior_consensus_incomplete",
        )

        # Verify pending_verification() contract remains completely unchanged
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "index.html").write_text("<html>ok</html>", encoding="utf-8")
            m = _mission(workspace_path=str(ws), current_phase="verify_compare")
            fp = pacing.compute_delivery_fingerprint(ws, verification=True)
            cp = {
                "context": pacing.verification_context(m),
                "implemented": ["route:/"],
                "tokens_before": 100,
                "elapsed": 1.5,
                "builder_model": "builder-1",
                "fingerprint": fp,
            }
            iters = [{"iteration_number": 3, "status": "verifying", "completed_at": None, "artifacts": {"pending_verification": cp}}]
            self.assertEqual(pacing.pending_verification(m, iters, 3), cp)

    def test_shadow_replay_zero_io_and_kaizen_metrics(self):
        mission = _mission()
        sequence = [
            _g6_record(prior=True, score=86.9, mobile_artifact=ART_MOB_A, iteration_number=1),  # baseline (unknown: no prior)
            _g6_record(prior=True, score=86.9, mobile_artifact=ART_MOB_A, iteration_number=2),  # equivalent (#1)
            _g6_record(prior=True, score=86.9, mobile_artifact=ART_MOB_A, iteration_number=3),  # equivalent (#2)
            _g6_record(prior=True, score=86.9, mobile_artifact=ART_MOB_B, iteration_number=4),  # changed (artifact)
            _g5_record(prior=True, iteration_number=5),  # changed (G6 -> G5)
            _g5_record(prior=True, iteration_number=6),  # equivalent (#3)
            _g5_record(prior=True, interactions=_failing_g5_interactions(ids=("login_submit", "create_task", "delete_task")), iteration_number=7),  # changed (test identity)
            _g5_record(prior=True, verification_error="runner_unavailable", iteration_number=8),  # unknown (runner fault)
            _g5_record(prior=True, checkpoint_resume=True, iteration_number=9),  # unknown (checkpoint resume)
        ]
        before = copy.deepcopy(sequence)

        with patch.object(Path, "read_bytes", side_effect=AssertionError("hot path must not read files")), \
             patch.object(os, "walk", side_effect=AssertionError("hot path must not scan workspace")):
            replay = pacing.replay_consensus_evidence_shadow(mission, sequence)
            runs = 100
            t0 = time.perf_counter()
            for _ in range(runs):
                replay = pacing.replay_consensus_evidence_shadow(mission, sequence)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0

        self.assertEqual(sequence, before)  # zero state mutation
        self.assertTrue(replay["shadow_only"])
        self.assertEqual(replay["total_records"], 9)
        self.assertEqual(replay["equivalent_count"], 3)
        self.assertEqual(replay["changed_count"], 3)
        self.assertEqual(replay["unknown_count"], 3)
        self.assertEqual([e["classification"] for e in replay["events"]], [
            "unknown",
            "equivalent",
            "equivalent",
            "changed",
            "changed",
            "equivalent",
            "changed",
            "unknown",
            "unknown",
        ])

        metrics = {
            "shadow_only": replay["shadow_only"],
            "replay_total_records": replay["total_records"],
            "replay_equivalent_count": replay["equivalent_count"],
            "replay_changed_count": replay["changed_count"],
            "replay_unknown_count": replay["unknown_count"],
            "replay_avoidable_ratio": replay["avoidable_ratio"],
            "zero_io_verified": True,
            "avg_classify_us": round((elapsed_ms * 1000.0) / (runs * len(sequence)), 2),
        }
        print("KAIZEN_METRICS " + json.dumps(metrics, sort_keys=True))

    def test_policy_changes_with_same_policy_version_never_equivalent(self):
        mission_v1 = _mission()
        prior_with_snapshot = _g6_record(prior=True, mission=mission_v1, policy_version="web-accept-v1")
        snap_v1 = pacing.consensus_policy_snapshot(mission_v1, policy_version="web-accept-v1")
        self.assertIsNotNone(snap_v1)
        digest_v1 = pacing.consensus_policy_digest(snap_v1)
        self.assertIsNotNone(digest_v1)
        prior_with_digest = _g6_record(
            prior=True,
            mission=mission_v1,
            include_policy_snapshot=False,
            policy_digest="sha256:" + digest_v1,
        )
        prior_without_snapshot = _g6_record(
            prior=True,
            mission=mission_v1,
            include_policy_snapshot=False,
            include_verification_context=False,
        )
        prior_context_only = _g6_record(
            prior=True,
            mission=mission_v1,
            include_policy_snapshot=False,
            include_verification_context=True,
        )

        # Control: unchanged mission with immutable policy_digest is equivalent
        ctrl = pacing.classify_consensus_evidence(mission_v1, _g6_record(prior=False), prior_with_digest)
        self.assertEqual(ctrl["classification"], "equivalent")
        self.assertTrue(ctrl["shadow_only"])
        self.assertTrue(ctrl["would_avoid_consensus"])

        def _mut_viewports(m: dict) -> None:
            m["config"]["acceptance_spec"]["required_viewports"] = ["desktop", "tablet", "mobile"]

        def _mut_interactions(m: dict) -> None:
            m["config"]["acceptance_spec"]["required_interactions"] = [
                "login_submit",
                "create_task",
                "filter_tasks",
                "delete_task",
            ]

        def _mut_strict_gates(m: dict) -> None:
            m["config"]["strict_website_gates"] = False

        def _mut_visual_threshold(m: dict) -> None:
            m["config"]["acceptance_spec"]["visual_threshold_pct"] = 96.0

        def _mut_target_parity(m: dict) -> None:
            m["target_parity_pct"] = 99.5

        def _mut_consensus_threshold(m: dict) -> None:
            m["consensus_threshold_pct"] = 85.0

        mutations = [
            ("required_viewports", _mut_viewports),
            ("required_interactions", _mut_interactions),
            ("strict_website_gates", _mut_strict_gates),
            ("visual_threshold_pct", _mut_visual_threshold),
            ("target_parity_pct", _mut_target_parity),
            ("consensus_threshold_pct", _mut_consensus_threshold),
        ]

        for label, mutate in mutations:
            mission_v2 = copy.deepcopy(mission_v1)
            mutate(mission_v2)
            current = _g6_record(prior=False, policy_version="web-accept-v1")

            with self.subTest(mutation=label, mode="prior_policy_snapshot"):
                res = pacing.classify_consensus_evidence(mission_v2, current, prior_with_snapshot)
                self.assertEqual(res["classification"], "changed")
                self.assertTrue(res["shadow_only"])
                self.assertFalse(res["would_avoid_consensus"])
                self.assertIn("policy", res["changed_components"])

            with self.subTest(mutation=label, mode="prior_policy_digest"):
                res = pacing.classify_consensus_evidence(mission_v2, current, prior_with_digest)
                self.assertEqual(res["classification"], "changed")
                self.assertTrue(res["shadow_only"])
                self.assertFalse(res["would_avoid_consensus"])
                self.assertIn("policy", res["changed_components"])

            with self.subTest(mutation=label, mode="verified_prior_mission_with_snapshot"):
                res = pacing.classify_consensus_evidence(
                    mission_v2,
                    current,
                    prior_with_snapshot,
                    prior_mission=mission_v1,
                )
                self.assertEqual(res["classification"], "changed")
                self.assertTrue(res["shadow_only"])
                self.assertFalse(res["would_avoid_consensus"])
                self.assertIn("policy", res["changed_components"])

            with self.subTest(mutation=label, mode="mismatched_prior_mission_with_snapshot"):
                res = pacing.classify_consensus_evidence(
                    mission_v2,
                    current,
                    prior_with_snapshot,
                    prior_mission=mission_v2,
                )
                self.assertEqual(res["classification"], "unknown")
                self.assertTrue(res["shadow_only"])
                self.assertFalse(res["would_avoid_consensus"])

            with self.subTest(mutation=label, mode="missing_historical_snapshot_no_prior_mission"):
                res = pacing.classify_consensus_evidence(mission_v2, current, prior_without_snapshot)
                self.assertEqual(res["classification"], "unknown")
                self.assertTrue(res["shadow_only"])
                self.assertFalse(res["would_avoid_consensus"])

            with self.subTest(mutation=label, mode="missing_historical_snapshot_with_current_mission_as_prior_mission"):
                for pm in (mission_v2, copy.deepcopy(mission_v2), mission_v1):
                    res = pacing.classify_consensus_evidence(
                        mission_v2,
                        current,
                        prior_without_snapshot,
                        prior_mission=pm,
                    )
                    self.assertEqual(res["classification"], "unknown")
                    self.assertTrue(res["shadow_only"])
                    self.assertFalse(res["would_avoid_consensus"])

            with self.subTest(mutation=label, mode="context_only_without_policy_snapshot_with_prior_mission"):
                for pm in (None, mission_v2, mission_v1):
                    res = pacing.classify_consensus_evidence(
                        mission_v2,
                        current,
                        prior_context_only,
                        prior_mission=pm,
                    )
                    self.assertEqual(res["classification"], "unknown")
                    self.assertTrue(res["shadow_only"])
                    self.assertFalse(res["would_avoid_consensus"])

    def test_missing_or_incomplete_historical_policy_snapshot_returns_unknown(self):
        mission_v1 = _mission()
        mission_v2 = copy.deepcopy(mission_v1)
        mission_v2["config"]["acceptance_spec"]["required_viewports"] = ["desktop", "tablet", "mobile"]
        current = _g6_record(prior=False)

        snap_v1 = pacing.consensus_policy_snapshot(mission_v1, policy_version="web-accept-v1")
        self.assertIsNotNone(snap_v1)

        incomplete_no_vps = dict(snap_v1)
        incomplete_no_vps.pop("required_viewports")
        incomplete_no_inters = dict(snap_v1)
        incomplete_no_inters.pop("required_interactions")
        incomplete_no_strict = dict(snap_v1)
        incomplete_no_strict.pop("strict_website_gates")
        incomplete_no_thresh = dict(snap_v1)
        incomplete_no_thresh.pop("visual_threshold_pct")

        prior_cases = [
            ("missing_policy_snapshot_and_digest", _g6_record(prior=True, include_policy_snapshot=False)),
            ("missing_verification_context", _g6_record(prior=True, include_verification_context=False)),
            ("missing_both_snapshot_and_context", _g6_record(prior=True, include_policy_snapshot=False, include_verification_context=False)),
            ("incomplete_missing_required_viewports", _g6_record(prior=True, policy_snapshot=incomplete_no_vps)),
            ("incomplete_missing_required_interactions", _g6_record(prior=True, policy_snapshot=incomplete_no_inters)),
            ("incomplete_missing_strict_gates", _g6_record(prior=True, policy_snapshot=incomplete_no_strict)),
            ("incomplete_missing_visual_threshold", _g6_record(prior=True, policy_snapshot=incomplete_no_thresh)),
            ("invalid_policy_digest", _g6_record(prior=True, include_policy_snapshot=False, policy_digest="not-a-digest")),
            ("short_non_sha256_policy_digest", _g6_record(prior=True, include_policy_snapshot=False, policy_digest="0123456789abcdef")),
            ("conflicting_snapshot_and_digest", _g6_record(prior=True, policy_digest="sha256:" + "0" * 64)),
        ]
        for label, prior in prior_cases:
            with self.subTest(case=label):
                res = pacing.classify_consensus_evidence(mission_v1, current, prior)
                self.assertEqual(res["classification"], "unknown")
                self.assertTrue(res["shadow_only"])
                self.assertFalse(res["would_avoid_consensus"])

        # Passing prior_mission=mission (or a deep copy) must NEVER bypass a missing historical snapshot
        prior_no_snap = _g6_record(prior=True, mission=mission_v1, include_policy_snapshot=False)
        prior_no_both = _g6_record(
            prior=True,
            mission=mission_v1,
            include_policy_snapshot=False,
            include_verification_context=False,
        )
        for label, prior_rec in (("missing_snapshot_only", prior_no_snap), ("missing_snapshot_and_context", prior_no_both)):
            for pm_label, pm in (("same_object", mission_v1), ("deepcopy", copy.deepcopy(mission_v1))):
                with self.subTest(case=f"{label}_{pm_label}"):
                    res = pacing.classify_consensus_evidence(mission_v1, current, prior_rec, prior_mission=pm)
                    self.assertEqual(res["classification"], "unknown")
                    self.assertTrue(res["shadow_only"])
                    self.assertFalse(res["would_avoid_consensus"])
            with self.subTest(case=f"direct_fp_{label}"):
                fp_direct = pacing.consensus_evidence_fingerprint(mission_v1, prior_rec)
                self.assertFalse(fp_direct["ok"])

        # Mismatched explicit prior_mission against prior's attached snapshot must fail closed
        prior_v1 = _g6_record(prior=True, mission=mission_v1)
        res_mismatch_pm = pacing.classify_consensus_evidence(mission_v2, current, prior_v1, prior_mission=mission_v2)
        self.assertEqual(res_mismatch_pm["classification"], "unknown")
        self.assertTrue(res_mismatch_pm["shadow_only"])
        self.assertFalse(res_mismatch_pm["would_avoid_consensus"])

        # Different mission id on prior_mission must fail closed
        other_mission = copy.deepcopy(mission_v1)
        other_mission["id"] = "mis_web_other"
        res_other_id = pacing.classify_consensus_evidence(mission_v1, current, prior_v1, prior_mission=other_mission)
        self.assertEqual(res_other_id["classification"], "unknown")
        self.assertEqual(res_other_id["reason"], "prior_mission_id_mismatch")
        self.assertTrue(res_other_id["shadow_only"])
        self.assertFalse(res_other_id["would_avoid_consensus"])

        # Current record carrying stale policy_snapshot against mutated mission_v2 must fail closed
        stale_current = _g6_record(prior=False, policy_snapshot=snap_v1)
        res_stale_cur = pacing.classify_consensus_evidence(mission_v2, stale_current, prior_v1)
        self.assertEqual(res_stale_cur["classification"], "unknown")
        self.assertTrue(res_stale_cur["shadow_only"])
        self.assertFalse(res_stale_cur["would_avoid_consensus"])

        # Shadow replay of historical v1 rejections against mutated mission_v2 never counts avoidable calls
        stale_seq = [
            _g6_record(prior=True, mission=mission_v1, iteration_number=1),
            _g6_record(prior=True, mission=mission_v1, iteration_number=2),
        ]
        replay_stale = pacing.replay_consensus_evidence_shadow(mission_v2, stale_seq)
        self.assertTrue(replay_stale["shadow_only"])
        self.assertEqual([e["classification"] for e in replay_stale["events"]], ["unknown", "unknown"])
        self.assertTrue(all(not e["would_avoid_consensus"] for e in replay_stale["events"]))
        self.assertEqual(replay_stale["avoidable_consensus_calls"], 0)
        self.assertEqual(replay_stale["equivalent_count"], 0)

        # Shadow replay over historical rejections lacking policy snapshots never counts avoidable calls
        no_snap_seq = [
            _g6_record(prior=True, include_policy_snapshot=False, iteration_number=1),
            _g6_record(prior=True, include_policy_snapshot=False, iteration_number=2),
            _g6_record(prior=True, include_policy_snapshot=False, iteration_number=3),
        ]
        replay = pacing.replay_consensus_evidence_shadow(mission_v1, no_snap_seq)
        self.assertTrue(replay["shadow_only"])
        self.assertEqual([e["classification"] for e in replay["events"]], ["unknown", "unknown", "unknown"])
        self.assertTrue(all(not e["would_avoid_consensus"] for e in replay["events"]))
        self.assertEqual(replay["avoidable_consensus_calls"], 0)
        self.assertEqual(replay["equivalent_count"], 0)

    def test_shadow_replay_invalidates_anchor_on_incomplete_voting_or_undetermined_record(self):
        mission = _mission()
        valid_a = _g6_record(prior=True, mission=mission, score=86.9, mobile_artifact=ART_MOB_A, iteration_number=1)
        same_as_a_completed = _g6_record(prior=True, mission=mission, score=86.9, mobile_artifact=ART_MOB_A, iteration_number=3)
        same_as_a_followup = _g6_record(prior=True, mission=mission, score=86.9, mobile_artifact=ART_MOB_A, iteration_number=4)
        same_as_a_live = _g6_record(prior=False, score=86.9, mobile_artifact=ART_MOB_A, iteration_number=3)

        intervening_cases = [
            ("voting_status_incomplete", _g6_record(prior=True, mission=mission, status="voting", completed_at=None, iteration_number=2)),
            ("rejected_without_completed_at", _g6_record(prior=True, mission=mission, completed_at=None, iteration_number=2)),
            ("consensus_votes_incomplete", _g6_record(prior=True, mission=mission, consensus_votes_incomplete=True, iteration_number=2)),
            ("consensus_deferred", _g6_record(prior=True, mission=mission, consensus_deferred=True, iteration_number=2)),
            ("version_mismatch", _g6_record(prior=True, mission=mission, version_mismatch=True, iteration_number=2)),
            ("approved_record", _g6_record(prior=True, mission=mission, status="approved", consensus_passed=True, iteration_number=2)),
            ("missing_artifact_digest", _g6_record(prior=True, mission=mission, artifact_digests=[], iteration_number=2)),
            ("missing_policy_snapshot", _g6_record(prior=True, mission=mission, include_policy_snapshot=False, iteration_number=2)),
            ("runner_unavailable", _g6_record(prior=True, mission=mission, verification_error="runner_unavailable", iteration_number=2)),
            ("checkpoint_resume", _g6_record(prior=True, mission=mission, checkpoint_resume=True, iteration_number=2)),
        ]

        for label, middle in intervening_cases:
            with self.subTest(intervening=label, trailing="live_evidence_C"):
                replay = pacing.replay_consensus_evidence_shadow(mission, [valid_a, middle, same_as_a_live])
                self.assertTrue(replay["shadow_only"])
                self.assertEqual([e["classification"] for e in replay["events"]], ["unknown", "unknown", "unknown"])
                self.assertTrue(all(not e["would_avoid_consensus"] for e in replay["events"]))
                self.assertEqual(replay["avoidable_consensus_calls"], 0)
                self.assertEqual(replay["equivalent_count"], 0)

            with self.subTest(intervening=label, trailing="completed_C_then_D"):
                replay = pacing.replay_consensus_evidence_shadow(
                    mission,
                    [valid_a, middle, same_as_a_completed, same_as_a_followup],
                )
                self.assertTrue(replay["shadow_only"])
                self.assertEqual(
                    [e["classification"] for e in replay["events"]],
                    ["unknown", "unknown", "unknown", "equivalent"],
                )
                self.assertFalse(replay["events"][2]["would_avoid_consensus"])
                self.assertEqual(replay["events"][2]["reason"], "no_prior_valid_rejection")
                self.assertTrue(replay["events"][3]["would_avoid_consensus"])
                self.assertEqual(replay["avoidable_consensus_calls"], 1)
                self.assertEqual(replay["equivalent_count"], 1)


if __name__ == "__main__":
    unittest.main()
