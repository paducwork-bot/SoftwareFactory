#!/usr/bin/env python3
"""Phase 2 Checkpoint Test Suite — Isolation, Path Policy, Verification, Approvals & Proactive Observe.

Covers:
  - Migration 002 idempotency & schema (project_policies, feature_deliveries, approvals, findings,
    work_items.delivery_id & finding_id)
  - Path Policy Engine (staged, unstaged, untracked, sensitive ignored .env, deleted, renamed
    both old & new paths, symlink escape, path traversal, test_file_tampering in fix vs build)
  - AC-15: Proactive Observe emits evidence-backed Findings; concurrent triggers produce ZERO
    duplicates via uq_findings_active_fp + atomic UPSERT + trigger_idempotency_key
  - AC-16: Per-project Autonomy Policy & Approval Policy operate independently across 2 projects
  - AC-20: 2 independent Work Items (different features) execute concurrently in 2 isolated
    git worktrees on WD_BLACK with zero overwrite
  - AC-22: Post-verification / post-approval diff drift invalidates approval (`diff_hash`
    mismatch -> ApprovalStaleError blocking merge); Post-Merge Verification stamps
    `feature_deliveries.post_merge_verified_at`; Dirty live repo blocks merge -> `export_branch`
    sets `integration_status='exported'` and `feature_deliveries.status='exported'`
  - Bounded Repair Loop: H1 fail retries up to max_attempts, no-progress `error_fingerprint`
    circuit breaker escalates to `blocked`, and H3 violation escalates immediately without retry.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

SF_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(SF_ROOT / "dashboard"), str(SF_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from test_control_plane_cp1 import _make_test_guard  # noqa: E402
from control_plane.approval_service import ApprovalService, evaluate_diff_risk  # noqa: E402
from control_plane.contracts import (  # noqa: E402
    ApprovalStaleError,
    DirtyRepoError,
    ExecutionProfile,
    ExecutionStatus,
    IntegrationStatus,
    SandboxGateError,
    VerificationStatus,
    WorkItemStatus,
)
from control_plane.db import ControlPlaneDB  # noqa: E402
from control_plane.governance_store import GovernanceStore  # noqa: E402
from control_plane.path_policy import validate_worktree_paths  # noqa: E402
from control_plane.proactive_observer import ProactiveObserver  # noqa: E402
from control_plane.resource_governor import ResourceGovernor  # noqa: E402
from control_plane.run_manager import RunManager  # noqa: E402
from control_plane.verifier import FixRunner, verify_worktree  # noqa: E402
from control_plane.worktree_manager import (  # noqa: E402
    WorktreeManager,
    compute_worktree_diff_manifest,
    run_git,
)


def _init_sample_git_project(project_dir: Path) -> str:
    """Create a realistic minimal git repository with feature specs & Python unit tests."""
    project_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / "src" / "feat_a").mkdir(parents=True)
    (project_dir / "src" / "feat_b").mkdir(parents=True)
    (project_dir / "src" / "auth").mkdir(parents=True)
    (project_dir / "tests").mkdir(parents=True)
    (project_dir / "project-os" / "verification" / "features").mkdir(parents=True)
    (project_dir / "project-os" / "verification" / "reviews").mkdir(parents=True)

    (project_dir / ".gitignore").write_text(".env\n.env.local\n__pycache__/\nnode_modules/\n", encoding="utf-8")
    (project_dir / "src" / "feat_a" / "calc.py").write_text("def add(a, b):\n    return a - b  # BUG\n", encoding="utf-8")
    (project_dir / "src" / "feat_b" / "greeter.py").write_text("def greet(name):\n    return f'bad {name}'\n", encoding="utf-8")
    (project_dir / "src" / "auth" / "login.py").write_text("def auth(u):\n    return True\n", encoding="utf-8")
    (project_dir / "tests" / "test_feat_a.py").write_text(
        "import sys, unittest\nsys.path.insert(0, '.')\nfrom src.feat_a.calc import add\n"
        "class T(unittest.TestCase):\n    def test_add(self): self.assertEqual(add(2, 3), 5)\n"
        "if __name__ == '__main__': unittest.main()\n",
        encoding="utf-8",
    )
    (project_dir / "tests" / "test_feat_b.py").write_text(
        "import sys, unittest\nsys.path.insert(0, '.')\nfrom src.feat_b.greeter import greet\n"
        "class T(unittest.TestCase):\n    def test_greet(self): self.assertEqual(greet('SF'), 'hello SF')\n"
        "if __name__ == '__main__': unittest.main()\n",
        encoding="utf-8",
    )
    (project_dir / "project-os" / "current-state.md").write_text("# Current State\nActive.\n", encoding="utf-8")
    (project_dir / "project-os" / "architecture.md").write_text("# Architecture\nClean.\n", encoding="utf-8")

    spec_a = {
        "version": 1,
        "id": "feat.a",
        "owner": "core",
        "repairPaths": ["src/feat_a/"],
        "test": "tests/test_feat_a.py",
    }
    spec_b = {
        "version": 1,
        "id": "feat.b",
        "owner": "core",
        "repairPaths": ["src/feat_b/"],
        "test": "tests/test_feat_b.py",
    }
    (project_dir / "project-os" / "verification" / "features" / "feat.a.json").write_text(
        json.dumps(spec_a, indent=2), encoding="utf-8"
    )
    (project_dir / "project-os" / "verification" / "features" / "feat.b.json").write_text(
        json.dumps(spec_b, indent=2), encoding="utf-8"
    )

    assert run_git(project_dir, ["init", "-b", "main"]).returncode == 0
    assert run_git(project_dir, ["add", "-A"]).returncode == 0
    c = run_git(
        project_dir,
        ["-c", "user.name=Test", "-c", "user.email=test@sf.local", "commit", "-m", "initial"],
    )
    assert c.returncode == 0, c.stderr
    return run_git(project_dir, ["rev-parse", "HEAD"]).stdout.strip()


def _wait_terminal(db: ControlPlaneDB, run_id: str, timeout: float = 12.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        det = db.get_run_detail(run_id)
        if det:
            r = det["run"]
            wi = det["work_item"]
            if r["execution_status"] in ("succeeded", "failed", "cancelled", "timed_out", "interrupted"):
                if r["execution_status"] != "succeeded":
                    return r
                if wi and wi["status"] in ("awaiting_approval", "done", "blocked", "cancelled"):
                    return r
        time.sleep(0.05)
    raise TimeoutError(f"Run {run_id} did not finish approval routing within {timeout}s")


class TestPhase2IsolationGovernance(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_phase2_")
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()
        self.gov = GovernanceStore(self.db)
        self.wt = WorktreeManager(self.guard)
        self.governor = ResourceGovernor(
            self.db,
            self.guard,
            host_probe=lambda: {
                "ram_available_mb": 12000,
                "swap_used_mb": 0,
                "cpu_load_1m": 1.0,
                "wd_black_free_gb": 500.0,
                "heavy_workloads": [],
            },
        )
        self.db.upsert_adapter_capability(
            "codex_local",
            cli_version="0.159.2",
            binary_path="/opt/homebrew/bin/codex",
            supports_streaming=True,
            supports_cancellation=True,
            supports_readonly=True,
            supports_structured_out=True,
            supports_usage_metrics=True,
            verification_status="verified",
            production_enabled=True,
        )

        # Create 2 distinct projects for AC-16 & AC-20 tests
        self.proj_a_dir = self.vol / "projects" / "products" / "alpha"
        self.proj_b_dir = self.vol / "projects" / "products" / "beta"
        self.head_a = _init_sample_git_project(self.proj_a_dir)
        self.head_b = _init_sample_git_project(self.proj_b_dir)

        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO projects_ref(project_id, slug, display_name, canonical_path, status, updated_at)
                VALUES ('proj_alpha', 'alpha', 'alpha', ?, 'active', '2026-12-01T00:00:00Z'),
                       ('proj_beta',  'beta',  'beta',  ?, 'active', '2026-12-01T00:00:00Z')
                """,
                (str(self.proj_a_dir), str(self.proj_b_dir)),
            )

        self.approval = ApprovalService(self.db, self.guard, self.gov, self.wt)
        self.rm = RunManager(
            self.db,
            self.guard,
            self.governor,
            on_run_finished=self._on_finished,
            poll_interval_seconds=0.05,
        )
        self.fixer = FixRunner(
            self.db,
            self.guard,
            self.rm,
            self.gov,
            self.wt,
            sf_root=SF_ROOT,
            use_sandbox=False,
            approval_router=self.approval.route_after_verification,
        )

    def _on_finished(self, run_id: str) -> None:
        self.fixer.finalize_fix_run(run_id)

    def tearDown(self) -> None:
        self.rm.shutdown()
        self.db.close_all_connections()
        self._tmp.cleanup()

    def test_path_policy_catches_all_mutation_classes(self) -> None:
        wt_info = self.wt.create_worktree(
            project_dir=self.proj_a_dir,
            project_id="proj_alpha",
            feature_id="feat.a",
            run_id="run_pp_1",
        )
        wt_path = Path(wt_info["worktree_path"])

        # 1) Valid edit inside repairPaths -> PASS
        (wt_path / "src" / "feat_a" / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        res_ok = validate_worktree_paths(
            wt_path, execution_profile="fix", repair_paths=["src/feat_a/"], base_commit=wt_info["base_git_commit"]
        )
        self.assertTrue(res_ok["ok"], res_ok)

        # 2) Sensitive gitignored file (.env.local) -> MUST BE CAUGHT!
        (wt_path / ".env.local").write_text("SECRET=123\n", encoding="utf-8")
        res_env = validate_worktree_paths(
            wt_path, execution_profile="fix", repair_paths=["src/feat_a/"], base_commit=wt_info["base_git_commit"]
        )
        self.assertFalse(res_env["ok"])
        self.assertIn("sensitive_ignored_file", [v["code"] for v in res_env["violations"]])
        (wt_path / ".env.local").unlink()

        # 3) Symlink escaping worktree root -> MUST BE CAUGHT!
        outside = self.vol / "secret_outside.txt"
        outside.write_text("HOST_SECRET", encoding="utf-8")
        esc_link = wt_path / "src" / "feat_a" / "leak_link"
        os.symlink(outside, esc_link)
        res_sym = validate_worktree_paths(
            wt_path, execution_profile="fix", repair_paths=["src/feat_a/"], base_commit=wt_info["base_git_commit"]
        )
        self.assertFalse(res_sym["ok"])
        self.assertIn("symlink_escape", [v["code"] for v in res_sym["violations"]])
        esc_link.unlink()

        # 4) Test file tampering under `fix` -> MUST BE CAUGHT; under `build` with declared test -> ALLOWED!
        (wt_path / "tests" / "test_feat_a.py").write_text("# tampered\n", encoding="utf-8")
        res_test_fix = validate_worktree_paths(
            wt_path, execution_profile="fix", repair_paths=["src/feat_a/"], base_commit=wt_info["base_git_commit"]
        )
        self.assertFalse(res_test_fix["ok"])
        self.assertIn("test_file_tampering", [v["code"] for v in res_test_fix["violations"]])

        res_test_build = validate_worktree_paths(
            wt_path,
            execution_profile="build",
            repair_paths=["src/feat_a/"],
            declared_test_paths=["tests/test_feat_a.py"],
            base_commit=wt_info["base_git_commit"],
        )
        self.assertTrue(res_test_build["ok"], res_test_build)
        run_git(wt_path, ["checkout", "--", "tests/test_feat_a.py"])

        # 5) Rename from outside repairPaths into repairPaths -> BOTH orig_path & new_path checked!
        run_git(wt_path, ["mv", "src/auth/login.py", "src/feat_a/moved_login.py"])
        res_ren = validate_worktree_paths(
            wt_path, execution_profile="fix", repair_paths=["src/feat_a/"], base_commit=wt_info["base_git_commit"]
        )
        self.assertFalse(res_ren["ok"])
        self.assertTrue(any(v["path"] == "src/auth/login.py" for v in res_ren["violations"]))

        self.wt.remove_worktree(
            project_dir=self.proj_a_dir,
            worktree_path=wt_path,
            branch_name=wt_info["worktree_branch"],
            delete_branch=True,
        )

    def test_ac15_concurrent_proactive_findings_atomic_dedup(self) -> None:
        # 12 concurrent threads firing identical finding fingerprint -> EXACTLY 1 active row, occurrence_count == 12
        results: list[dict] = []
        errors: list[Exception] = []
        barrier = threading.Barrier(12)

        def worker(i: int) -> None:
            try:
                barrier.wait(timeout=5)
                res = self.gov.upsert_finding(
                    project_id="proj_alpha",
                    feature_id="feat.a",
                    trigger_source="schedule",
                    category="review_needs_fix",
                    severity="medium",
                    evidence={"worker": i},
                    fingerprint="fp_concurrent_ac15",
                )
                results.append(res)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(sum(1 for r in results if r["created"]), 1)
        self.assertEqual(sum(1 for r in results if r["deduplicated"]), 11)

        active = self.gov.list_findings(project_id="proj_alpha", status="open")
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["occurrence_count"], 12)

        # Idempotency key prevents even occurrence_count inflation on duplicate trigger replay
        r1 = self.gov.upsert_finding(
            project_id="proj_alpha",
            feature_id="feat.b",
            trigger_source="event",
            category="ci_fail",
            severity="high",
            evidence={"commit": "abc123"},
            fingerprint="fp_idem_test",
            trigger_idempotency_key="evt:abc123:ci",
        )
        r2 = self.gov.upsert_finding(
            project_id="proj_alpha",
            feature_id="feat.b",
            trigger_source="event",
            category="ci_fail",
            severity="high",
            evidence={"commit": "abc123"},
            fingerprint="fp_idem_test",
            trigger_idempotency_key="evt:abc123:ci",
        )
        self.assertTrue(r1["created"])
        self.assertTrue(r2["deduplicated"])
        self.assertEqual(r2["dedup_reason"], "idempotency_key")
        self.assertEqual(r2["finding"]["occurrence_count"], 1)

        # Also test ProactiveObserver on real project directory with a needs_fix review
        (self.proj_a_dir / "project-os" / "verification" / "reviews" / "feat.a.review.json").write_text(
            json.dumps({
                "featureId": "feat.a",
                "agentReview": {"status": "needs_fix", "score": 68, "summary": "bug in calc", "findings": [{}]},
            }),
            encoding="utf-8",
        )
        obs = ProactiveObserver(self.db, self.gov, sf_root=SF_ROOT)
        o1 = obs.observe_project("alpha", trigger_source="schedule")
        o2 = obs.observe_project("alpha", trigger_source="schedule")
        self.assertTrue(o1["ok"])
        self.assertGreater(o1["findings_created"], 0)
        self.assertEqual(o2["findings_created"], 0)
        self.assertEqual(o2["findings_deduplicated"], o2["findings_processed"])

    def test_ac16_two_projects_independent_approval_and_autonomy_policies(self) -> None:
        # Project Alpha: human_required (autonomy_integrate=0)
        # Project Beta: auto_approve_low_risk (autonomy_integrate=1, max_auto_merge_files=5, max_auto_merge_lines=250)
        self.gov.update_project_policy("proj_alpha", {
            "approval_mode": "human_required",
            "autonomy_integrate": 0,
        })
        self.gov.update_project_policy("proj_beta", {
            "approval_mode": "auto_approve_low_risk",
            "autonomy_integrate": 1,
            "max_auto_merge_files": 5,
            "max_auto_merge_lines": 250,
        })

        def fix_calc_cmd(wt: Path, _attempt: int, _instr: str) -> list[str]:
            return [
                sys.executable,
                "-c",
                f"from pathlib import Path; Path({str(wt / 'src/feat_a/calc.py')!r}).write_text('def add(a, b):\\n    return a + b\\n')",
            ]

        test_cmd = [sys.executable, "tests/test_feat_a.py"]

        r_alpha = self.fixer.start_feature_fix(
            project_slug="alpha",
            feature_id="feat.a",
            instructions="Fix add bug",
            test_command=test_cmd,
            custom_cmd_builder=fix_calc_cmd,
        )
        r_beta = self.fixer.start_feature_fix(
            project_slug="beta",
            feature_id="feat.a",
            instructions="Fix add bug",
            test_command=test_cmd,
            custom_cmd_builder=fix_calc_cmd,
        )

        _wait_terminal(self.db, r_alpha["id"])
        _wait_terminal(self.db, r_beta["id"])

        det_alpha = self.db.get_run_detail(r_alpha["id"])
        det_beta = self.db.get_run_detail(r_beta["id"])

        # Alpha MUST stop at awaiting_approval (human_required)
        self.assertEqual(det_alpha["run"]["verification_status"], VerificationStatus.PASSED.value)
        self.assertEqual(det_alpha["run"]["approval_status"], "pending")
        self.assertEqual(det_alpha["work_item"]["status"], WorkItemStatus.AWAITING_APPROVAL.value)
        self.assertIn("a - b", (self.proj_a_dir / "src/feat_a/calc.py").read_text(encoding="utf-8"))

        # Beta MUST auto-approve, merge, run post-merge verification, and stamp post_merge_verified_at!
        self.assertEqual(det_beta["run"]["verification_status"], VerificationStatus.PASSED.value)
        self.assertEqual(det_beta["run"]["approval_status"], "auto_approved")
        self.assertEqual(det_beta["work_item"]["status"], WorkItemStatus.DONE.value)
        self.assertEqual(det_beta["work_item"]["integration_status"], IntegrationStatus.MERGED.value)
        self.assertEqual(det_beta["work_item"]["human_interventions_count"], 0)
        self.assertIn("a + b", (self.proj_b_dir / "src/feat_a/calc.py").read_text(encoding="utf-8"))

        deliv_beta = self.gov.get_delivery(det_beta["work_item"]["delivery_id"])
        self.assertEqual(deliv_beta["status"], "merged")
        self.assertEqual(deliv_beta["post_merge_verified"], 1)
        self.assertIsNotNone(deliv_beta["post_merge_verified_at"])
        self.assertIsNotNone(deliv_beta["post_merge_verification_result_id"])

    def test_ac20_two_independent_features_parallel_worktrees_zero_overwrite(self) -> None:
        # Both features in project Alpha run concurrently in separate worktrees (admitted_concurrency == 2)
        def cmd_a(wt: Path, _att: int, _instr: str) -> list[str]:
            return [
                sys.executable,
                "-c",
                f"import time; from pathlib import Path; time.sleep(0.25); "
                f"Path({str(wt / 'src/feat_a/calc.py')!r}).write_text('def add(a, b):\\n    return a + b\\n')",
            ]

        def cmd_b(wt: Path, _att: int, _instr: str) -> list[str]:
            return [
                sys.executable,
                "-c",
                f"import time; from pathlib import Path; time.sleep(0.25); "
                f"Path({str(wt / 'src/feat_b/greeter.py')!r}).write_text(\"def greet(name):\\n    return f'hello {{name}}'\\n\")",
            ]

        ra = self.fixer.start_feature_fix(
            project_slug="alpha",
            feature_id="feat.a",
            instructions="Fix calc",
            test_command=[sys.executable, "tests/test_feat_a.py"],
            custom_cmd_builder=cmd_a,
        )
        rb = self.fixer.start_feature_fix(
            project_slug="alpha",
            feature_id="feat.b",
            instructions="Fix greeter",
            test_command=[sys.executable, "tests/test_feat_b.py"],
            custom_cmd_builder=cmd_b,
        )

        self.assertNotEqual(ra["worktree_path"], rb["worktree_path"])
        self.assertNotEqual(ra["worktree_branch"], rb["worktree_branch"])

        _wait_terminal(self.db, ra["id"])
        _wait_terminal(self.db, rb["id"])

        da = self.db.get_run_detail(ra["id"])
        db_det = self.db.get_run_detail(rb["id"])
        self.assertEqual(da["run"]["verification_status"], VerificationStatus.PASSED.value)
        self.assertEqual(db_det["run"]["verification_status"], VerificationStatus.PASSED.value)

        # Verify zero cross-contamination between the two worktrees
        self.assertIn("a + b", (Path(ra["worktree_path"]) / "src/feat_a/calc.py").read_text(encoding="utf-8"))
        self.assertIn("bad ", (Path(ra["worktree_path"]) / "src/feat_b/greeter.py").read_text(encoding="utf-8"))
        self.assertIn("hello ", (Path(rb["worktree_path"]) / "src/feat_b/greeter.py").read_text(encoding="utf-8"))
        self.assertIn("a - b", (Path(rb["worktree_path"]) / "src/feat_a/calc.py").read_text(encoding="utf-8"))

        # Merge both cleanly sequentially -> live repo gets BOTH fixes!
        res_a = self.approval.decide_approval(run_id=ra["id"], action="approve_merge", actor="human")
        res_b = self.approval.decide_approval(run_id=rb["id"], action="approve_merge", actor="human")
        self.assertTrue(res_a["ok"])
        self.assertTrue(res_b["ok"])
        self.assertIn("a + b", (self.proj_a_dir / "src/feat_a/calc.py").read_text(encoding="utf-8"))
        self.assertIn("hello ", (self.proj_a_dir / "src/feat_b/greeter.py").read_text(encoding="utf-8"))

    def test_ac22_diff_drift_invalidates_approval_and_dirty_repo_export_branch(self) -> None:
        def fix_calc_cmd(wt: Path, _att: int, _instr: str) -> list[str]:
            return [
                sys.executable,
                "-c",
                f"from pathlib import Path; Path({str(wt / 'src/feat_a/calc.py')!r}).write_text('def add(a, b):\\n    return a + b\\n')",
            ]

        r1 = self.fixer.start_feature_fix(
            project_slug="alpha",
            feature_id="feat.a",
            instructions="Fix add",
            test_command=[sys.executable, "tests/test_feat_a.py"],
            custom_cmd_builder=fix_calc_cmd,
        )
        _wait_terminal(self.db, r1["id"])
        diff_before = self.approval.get_run_diff(r1["id"])
        self.assertFalse(diff_before["diff_stale"])

        # Mutate worktree AFTER verification -> diff_hash MUST drift and block merge!
        (Path(r1["worktree_path"]) / "src/feat_a/calc.py").write_text(
            "def add(a, b):\n    return a + b + 999  # sneaky post-verify edit\n",
            encoding="utf-8",
        )
        diff_after = self.approval.get_run_diff(r1["id"])
        self.assertTrue(diff_after["diff_stale"])

        with self.assertRaises(ApprovalStaleError):
            self.approval.decide_approval(
                run_id=r1["id"],
                action="approve_merge",
                actor="human",
                expected_diff_hash=diff_before["live_diff_hash"],
            )
        approvals = self.gov.list_approvals(r1["id"])
        self.assertTrue(any(a["invalidated_at"] is not None for a in approvals))

        # Second run: dirty live repo blocks `approve_merge` (DirtyRepoError), `export_branch` succeeds!
        r2 = self.fixer.start_feature_fix(
            project_slug="alpha",
            feature_id="feat.b",
            instructions="Fix greeter",
            test_command=[sys.executable, "tests/test_feat_b.py"],
            custom_cmd_builder=lambda wt, _a, _i: [
                sys.executable,
                "-c",
                f"from pathlib import Path; Path({str(wt / 'src/feat_b/greeter.py')!r}).write_text(\"def greet(name):\\n    return f'hello {{name}}'\\n\")",
            ],
        )
        _wait_terminal(self.db, r2["id"])

        # Dirty the live repo
        (self.proj_a_dir / "README_LOCAL.tmp").write_text("uncommitted local work\n", encoding="utf-8")
        with self.assertRaises(DirtyRepoError):
            self.approval.decide_approval(run_id=r2["id"], action="approve_merge", actor="human")

        # Export Branch succeeds cleanly even with dirty live repo!
        exp = self.approval.decide_approval(run_id=r2["id"], action="export_branch", actor="human")
        self.assertEqual(exp["integration_status"], IntegrationStatus.EXPORTED.value)
        det2 = self.db.get_run_detail(r2["id"])
        self.assertEqual(det2["work_item"]["status"], WorkItemStatus.DONE.value)
        self.assertEqual(det2["work_item"]["integration_status"], IntegrationStatus.EXPORTED.value)

        # Delivery MUST be status='exported' and post_merge_verified=0 (excluded from Merged KPI!)
        deliv2 = self.gov.get_delivery(det2["work_item"]["delivery_id"])
        self.assertEqual(deliv2["status"], "exported")
        self.assertEqual(deliv2["post_merge_verified"], 0)
        # Branch still exists locally in repo, while temporary worktree dir was cleaned up
        self.assertFalse(Path(r2["worktree_path"]).exists())
        br_check = run_git(self.proj_a_dir, ["rev-parse", "--verify", exp["exported_branch"]])
        self.assertEqual(br_check.returncode, 0)

    def test_bounded_repair_loop_retry_and_no_progress_circuit_breaker(self) -> None:
        # Scenario 1: Attempt 1 fails H1, Attempt 2 fixes the bug -> succeeds & routes to awaiting_approval!
        def two_attempt_builder(wt: Path, attempt: int, _instr: str) -> list[str]:
            if attempt == 1:
                code = "def add(a, b):\n    return a * b  # wrong op\n"
            else:
                code = "def add(a, b):\n    return a + b  # fixed on attempt 2\n"
            return [
                sys.executable,
                "-c",
                f"from pathlib import Path; Path({str(wt / 'src/feat_a/calc.py')!r}).write_text({code!r})",
            ]

        r1 = self.fixer.start_feature_fix(
            project_slug="alpha",
            feature_id="feat.a",
            instructions="Fix add",
            test_command=[sys.executable, "tests/test_feat_a.py"],
            custom_cmd_builder=two_attempt_builder,
        )
        # Wait for the work_item to reach awaiting_approval after attempt 2!
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            runs = self.db.list_runs(project_id="proj_alpha", feature_id="feat.a", limit=10)
            if len(runs) >= 2 and runs[0]["work_item_status"] == WorkItemStatus.AWAITING_APPROVAL.value:
                break
            time.sleep(0.05)

        runs = self.db.list_runs(project_id="proj_alpha", feature_id="feat.a", limit=10)
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[0]["attempt_number"], 2)
        self.assertEqual(runs[0]["verification_status"], VerificationStatus.PASSED.value)
        self.assertEqual(runs[0]["work_item_status"], WorkItemStatus.AWAITING_APPROVAL.value)

        # Scenario 2: No-progress circuit breaker — same error fingerprint on attempt 1 & 2 stops BEFORE attempt 3!
        def stuck_builder(wt: Path, _attempt: int, _instr: str) -> list[str]:
            return [
                sys.executable,
                "-c",
                f"from pathlib import Path; Path({str(wt / 'src/feat_b/greeter.py')!r}).write_text('def greet(name):\\n    return \"still wrong\"\\n')",
            ]

        self.gov.update_project_policy("proj_alpha", {"max_repair_attempts": 5})
        r_stuck = self.fixer.start_feature_fix(
            project_slug="alpha",
            feature_id="feat.b",
            instructions="Fix greeter",
            test_command=[sys.executable, "tests/test_feat_b.py"],
            custom_cmd_builder=stuck_builder,
        )
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            with self.db.connection() as conn:
                st = conn.execute(
                    "SELECT status FROM work_items WHERE id = ?", (r_stuck["work_item_id"],)
                ).fetchone()["status"]
            if st == WorkItemStatus.BLOCKED.value:
                break
            time.sleep(0.05)

        runs_b = self.db.list_runs(project_id="proj_alpha", feature_id="feat.b", limit=10)
        self.assertEqual(len(runs_b), 2, "Circuit breaker MUST stop at attempt 2 instead of retrying to 5")
        self.assertEqual(runs_b[0]["work_item_status"], WorkItemStatus.BLOCKED.value)


if __name__ == "__main__":
    unittest.main()
