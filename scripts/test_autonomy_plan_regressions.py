"""Comprehensive offline regression suite for SoftwareFactory Autonomy & Self-Improvement Plan.

Covers P0.2, P0.4, P0.5, P1 (Tests 1-3 + retention TTL/quota), P2 (Tests 4-5 + MissionInputAdapter
+ Learning->Kaizen + GitHub brief filtering + Kaizen/blueprint attribution), and agent-chat.js
plan-execution truncation fix. All temp state stays strictly on WD_BLACK.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

SF_ROOT = Path(__file__).resolve().parent.parent
DASHBOARD_DIR = SF_ROOT / "dashboard"
if str(DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(DASHBOARD_DIR))

from control_plane import resource_feedback as feedback
from control_plane.approval_service import ApprovalService
from control_plane.autonomous_director import (
    DEFAULT_MAX_PARALLEL_CYCLES,
    FactoryMetaDirector,
)
from control_plane.budget_reservation import (
    BudgetReservationStore,
    select_scoped_verify_tests,
)
from control_plane.contracts import (
    ExecutionProfile,
    ExecutionStatus,
    IntegrationStatus,
    MissionInputAdapter,
    VerificationStatus,
    WorkItemStatus,
    utc_now_iso,
)
from control_plane.db import ControlPlaneDB
from control_plane.github_scout import GitHubScoutEngine
from control_plane.governance_store import GovernanceStore
from control_plane.mission_engine import MissionEngine
from control_plane.proactive_observer import ProactiveObserver
from control_plane.resource_governor import ResourceGovernor
from control_plane.retention import RetentionManager
from control_plane.routines import LearningSignalExtractor
from control_plane.storage_guard import StorageGuard, StorageGuardConfig
from control_plane.worktree_manager import (
    WorktreeManager,
    compute_worktree_diff_manifest,
    run_git,
)

WD_BLACK_TEMP = Path("/Volumes/WD_BLACK/System/Temp")


def _git(repo: Path, *args: str) -> str:
    res = run_git(repo, list(args), timeout=20.0)
    if res.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed in {repo}: {res.stderr or res.stdout}")
    return (res.stdout or "").strip()


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@softwarefactory.local")
    (repo / "app.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "app.txt")
    _git(repo, "commit", "-m", "initial")
    return _git(repo, "rev-parse", "HEAD")


class _AutonomyBase(unittest.TestCase):
    def setUp(self) -> None:
        WD_BLACK_TEMP.mkdir(parents=True, exist_ok=True)
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="sf-autonomy-test-", dir=str(WD_BLACK_TEMP)))
        self.cfg = StorageGuardConfig(
            volume_root=Path("/Volumes/WD_BLACK"),
            state_dir=self.tmp_dir / "state",
            runs_log_dir=self.tmp_dir / "logs",
            review_snapshots_dir=self.tmp_dir / "snapshots",
            worktrees_dir=self.tmp_dir / "worktrees",
            require_distinct_st_dev=False,
        )
        self.guard = StorageGuard(self.cfg)
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()
        self.gov = GovernanceStore(self.db)
        self.wt = WorktreeManager(self.guard)
        self.governor = ResourceGovernor(self.db, self.guard)
        self.db.upsert_adapter_capability("fixture_cli")

    def tearDown(self) -> None:
        try:
            self.db.close_all_connections()
        finally:
            shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _seed_project(self, slug: str, *, status: str = "active", with_git: bool = False) -> tuple[dict, Path]:
        pdir = self.tmp_dir / "projects" / slug
        pdir.mkdir(parents=True, exist_ok=True)
        if with_git:
            _init_git_repo(pdir)
        pid = f"proj_{slug}"
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO projects_ref(project_id, slug, display_name, canonical_path, status, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (pid, slug, slug, str(pdir), status, now),
            )
        return self.db.get_project_by_slug(slug), pdir

    def _create_verified_run(
        self,
        *,
        proj: dict,
        repo: Path,
        filename: str = "feature.txt",
        content: str = "hello\n",
        test_command: str | None = None,
        auto_approve: bool = True,
    ) -> tuple[dict, dict, dict, dict]:
        pid = proj["project_id"]
        if auto_approve:
            self.gov.update_project_policy(
                pid,
                {
                    "approval_mode": "auto_approve_low_risk",
                    "autonomy_integrate": 1,
                    "max_auto_merge_files": 5,
                    "max_auto_merge_lines": 250,
                },
            )
        wi = self.db.create_work_item(
            project_id=pid,
            feature_id="feat.auto",
            execution_profile=ExecutionProfile.FIX.value,
            origin_surface="feature",
            title=f"Update {filename}",
        )
        run = self.db.create_run(
            project_id=pid,
            work_item_id=wi["id"],
            feature_id="feat.auto",
            execution_profile=ExecutionProfile.FIX.value,
            adapter_id="fixture_cli",
            repo_root=str(repo),
            execution_cwd=str(repo),
            log_dir=str(self.tmp_dir / "logs" / wi["id"]),
        )
        wt_info = self.wt.create_worktree(
            project_dir=repo,
            project_id=pid,
            feature_id="feat.auto",
            run_id=run["id"],
        )
        wt_path = Path(wt_info["worktree_path"])
        (wt_path / filename).write_text(content, encoding="utf-8")
        manifest = compute_worktree_diff_manifest(wt_path, base_commit=wt_info["base_git_commit"])
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE runs
                   SET worktree_path = ?, worktree_branch = ?, base_git_commit = ?,
                       execution_status = 'succeeded', finished_at = ?, updated_at = ?
                 WHERE id = ?
                """,
                (
                    str(wt_path),
                    wt_info["worktree_branch"],
                    wt_info["base_git_commit"],
                    now,
                    now,
                    run["id"],
                ),
            )
            conn.execute(
                "UPDATE work_items SET active_run_id = ?, updated_at = ? WHERE id = ?",
                (run["id"], now, wi["id"]),
            )
        cmd = test_command or f"{sys.executable} -c \"print('ok')\""
        verif = self.db.record_verification_result(
            run_id=run["id"],
            h1_deterministic=True,
            h2_security=True,
            h3_source_integrity=True,
            score=100.0,
            pillars={},
            violations=[],
            summary="PASS",
            findings=[],
            verification_status=VerificationStatus.PASSED.value,
            work_item_status=None,
            diff_hash=manifest["diff_hash"],
            test_command=cmd,
            test_exit_code=0,
        )
        return wi, self.db.get_run(run["id"]), verif, manifest


class TestP0AutonomyGuards(_AutonomyBase):
    def test_p02_active_allowlist_and_eligibility_before_limit(self) -> None:
        act, _ = self._seed_project("alpha", status="active")
        self._seed_project("beta", status="paused")
        self._seed_project("gamma", status="archived")
        self._seed_project("delta", status="draft")

        obs = ProactiveObserver(self.db, self.gov, sf_root=self.tmp_dir)
        for slug in ("beta", "gamma", "delta"):
            res = obs.observe_project(slug)
            self.assertTrue(res["skipped"], slug)

        # Seed 5 ineligible findings (non-repair category) with higher severity, plus 1 eligible finding
        for i in range(5):
            self.gov.upsert_finding(
                project_id=act["project_id"],
                feature_id=f"feat.inelig.{i}",
                trigger_source="schedule",
                category="doc_stale",
                severity="critical",
                evidence={"i": i},
                fingerprint=f"fp_inelig_{i}",
            )
        elig = self.gov.upsert_finding(
            project_id=act["project_id"],
            feature_id="feat.elig",
            trigger_source="schedule",
            category="review_needs_fix",
            severity="medium",
            evidence={"ok": True},
            fingerprint="fp_elig_1",
        )["finding"]
        picked = self.gov.list_eligible_repair_findings(project_id=act["project_id"], limit=1)
        self.assertEqual([f["id"] for f in picked], [elig["id"]])

    def test_p02_advisory_count_not_truncated_at_five(self) -> None:
        import server as dash_server

        act, _ = self._seed_project("onlydict", status="active")
        fake_cp = type("CP", (), {"db": self.db, "gov": self.gov, "ensure_initialized": lambda self: None})()
        advs = [{"ghsa_id": f"GHSA-0000-0000-000{i}", "severity": "high"} for i in range(7)]
        alert = {
            "resource_id": "nextjs",
            "name": "Next.js",
            "kind": "security_advisory",
            "severity": "high",
            "latest_version": "15.2.0",
            "message": "7 advisories",
            "affected_projects": [{"project": "onlydict", "version": "15.0.0", "patched": "15.2.0"}],
            "advisories": advs,
        }
        with patch.object(dash_server, "_collect_resource_drift_alerts", return_value=[alert]):
            dash_server.sync_resource_drift_findings(fake_cp, trigger_source="schedule", registry_data={"resources": []})
        rows = self.gov.list_findings(project_id=act["project_id"], status="open")
        self.assertEqual(len(rows), 1)
        ev = rows[0]["evidence"]
        self.assertEqual(ev["unique_advisory_count"], 7)
        self.assertEqual(len(ev["advisories"]), 5)
        sig1 = ev["content_signature"]
        # Re-sync identical 7 advisories -> occurrence_count stays 1
        with patch.object(dash_server, "_collect_resource_drift_alerts", return_value=[alert]):
            dash_server.sync_resource_drift_findings(fake_cp, trigger_source="schedule", registry_data={"resources": []})
        rows2 = self.gov.list_findings(project_id=act["project_id"], status="open")
        self.assertEqual(rows2[0]["occurrence_count"], 1)
        # Change 7th advisory -> signature changes and occurrence_count increments
        alert2 = {**alert, "advisories": advs[:6] + [{"ghsa_id": "GHSA-9999-9999-9999", "severity": "high"}]}
        with patch.object(dash_server, "_collect_resource_drift_alerts", return_value=[alert2]):
            dash_server.sync_resource_drift_findings(fake_cp, trigger_source="schedule", registry_data={"resources": []})
        rows3 = self.gov.list_findings(project_id=act["project_id"], status="open")
        self.assertNotEqual(rows3[0]["evidence"]["content_signature"], sig1)
        self.assertEqual(rows3[0]["occurrence_count"], 2)

    def test_p04_atomic_budget_reservation_concurrency_and_reconcile(self) -> None:
        self.assertEqual(DEFAULT_MAX_PARALLEL_CYCLES, 1)
        director = FactoryMetaDirector(self.db, self.guard, self.governor, self.wt, None, sf_root=SF_ROOT)
        st0 = director._ensure_director_row()
        self.assertEqual(st0["max_parallel_cycles"], 1)

        store = BudgetReservationStore(self.db)
        director.set_director_config(enabled=True, daily_token_cap=10_000, max_cycles_per_day=10)

        # Idempotent reserve for same cycle_id
        r_a = store.reserve("cyc_same", 4_000)
        r_b = store.reserve("cyc_same", 4_000)
        self.assertTrue(r_a["ok"] and not r_a["idempotent"])
        self.assertTrue(r_b["ok"] and r_b["idempotent"])
        self.assertEqual(store.active_reserved_total(), 4_000)
        store.release("cyc_same", reason="test_reset")
        self.assertEqual(store.active_reserved_total(), 0)

        # 6 threads racing to reserve 3,000 tokens each against cap=10,000 -> at most 3 succeed (9,000 <= 10,000)
        barrier = threading.Barrier(6)
        results: list[dict] = []
        lock = threading.Lock()

        def _worker(idx: int) -> None:
            barrier.wait()
            res = store.reserve(f"cyc_race_{idx}", 3_000)
            with lock:
                results.append(res)

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        ok_ids = [r["reservation"]["cycle_id"] for r in results if r["ok"]]
        self.assertEqual(len(ok_ids), 3)
        self.assertEqual(store.active_reserved_total(), 9_000)

        # Commit returns unused delta and removes from active reserved pool
        cm = store.commit(ok_ids[0], 1_800)
        self.assertTrue(cm["ok"])
        self.assertEqual(cm["refunded"], 1_200)
        self.assertEqual(store.active_reserved_total(), 6_000)

        # Restart reconciliation releases orphaned reservations not in active_cycle_ids
        store2 = BudgetReservationStore(self.db)
        rec = store2.reconcile_orphaned(active_cycle_ids={ok_ids[1]})
        self.assertEqual(rec["released_count"], 1)
        self.assertIn(ok_ids[2], rec["released_ids"])
        self.assertEqual(store2.active_reserved_total(), 3_000)

    def test_p05_scoped_verify_tests_selection_and_enforcement(self) -> None:
        selected = select_scoped_verify_tests(
            SF_ROOT,
            ["dashboard/control_plane/approval_service.py", "dashboard/control_plane/resource_feedback.py"],
            base_verify_command="python3 -m unittest scripts/test_control_plane_phase2.py",
        )
        self.assertNotIn("scripts/test_control_plane_phase2.py", selected)
        self.assertIn("scripts/test_resource_intelligence_v3.py", selected)
        self.assertIn("scripts/test_autonomy_plan_regressions.py", selected)

        # Kaizen cannot bypass scoped verification via narrow verify_command on factory
        director = object.__new__(FactoryMetaDirector)
        with patch("control_plane.autonomous_director._run_added_standalone_python_tests",
                   return_value={"ok": False, "returncode": 1, "elapsed_ms": 5.0, "output_tail": "scoped fail"}) as mock_run:
            res = director._run_post_merge_h1_checks(
                SF_ROOT,
                "factory",
                {"verify_command": f"{sys.executable} -c \"print('narrow ok')\""},
                ["dashboard/control_plane/resource_feedback.py"],
            )
            self.assertFalse(res["ok"])
            mock_run.assert_called_once()


class TestP1DeferredCleanMerge(_AutonomyBase):
    def test_1_restart_recovery(self) -> None:
        proj, repo = self._seed_project("p1a", with_git=True)
        wi, run, verif, manifest = self._create_verified_run(proj=proj, repo=repo)
        # Dirty live repo
        (repo / "user_wip.txt").write_text("do not stash\n", encoding="utf-8")

        appr1 = ApprovalService(self.db, self.guard, self.gov, self.wt)
        routed = appr1.route_after_verification(run["id"], verif, manifest)
        self.assertEqual(routed["routed"], WorkItemStatus.DEFERRED_CLEAN_MERGE.value)
        self.assertEqual(routed["reason"], "dirty_repo")
        # User WIP file untouched, worktree preserved, no approval recorded
        self.assertEqual((repo / "user_wip.txt").read_text(), "do not stash\n")
        self.assertTrue(Path(run["worktree_path"]).is_dir())
        with self.db.connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0], 0)
            row = conn.execute("SELECT status, integration_status, deferred_target_branch, deferred_diff_hash FROM work_items WHERE id=?", (wi["id"],)).fetchone()
            self.assertEqual(row["status"], "deferred_clean_merge")
            self.assertEqual(row["integration_status"], "not_started")
            self.assertEqual(row["deferred_target_branch"], "main")
            self.assertEqual(row["deferred_diff_hash"], verif["diff_hash"])

        # Simulate Control Plane restart: brand-new ApprovalService on same SQLite DB
        appr2 = ApprovalService(self.db, self.guard, self.gov, self.wt)
        self.assertTrue(Path(run["worktree_path"]).is_dir())
        # User cleans repo
        (repo / "user_wip.txt").unlink()

        retried = appr2.retry_deferred_merge(wi["id"])
        self.assertTrue(retried["ok"] and retried["merged"])
        self.assertEqual((repo / "feature.txt").read_text(), "hello\n")
        self.assertFalse(Path(run["worktree_path"]).exists())
        # Second retry is a no-op
        again = appr2.retry_deferred_merge(wi["id"])
        self.assertTrue(again.get("skipped"))
        with self.db.connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0], 1)

    def test_2_concurrent_retry_merges_once(self) -> None:
        proj, repo = self._seed_project("p1b", with_git=True)
        wi, run, verif, manifest = self._create_verified_run(proj=proj, repo=repo)
        (repo / "wip.txt").write_text("dirty\n", encoding="utf-8")

        appr = ApprovalService(self.db, self.guard, self.gov, self.wt)
        appr.route_after_verification(run["id"], verif, manifest)
        (repo / "wip.txt").unlink()

        barrier = threading.Barrier(2)
        out: list[dict] = []
        lock = threading.Lock()

        def _retry() -> None:
            barrier.wait()
            r = appr.retry_deferred_merge(wi["id"])
            with lock:
                out.append(r)

        t1 = threading.Thread(target=_retry)
        t2 = threading.Thread(target=_retry)
        t1.start(); t2.start(); t1.join(); t2.join()

        merged = [r for r in out if r.get("merged")]
        skipped = [r for r in out if r.get("skipped")]
        self.assertEqual(len(merged), 1, out)
        self.assertEqual(len(skipped), 1, out)
        with self.db.connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0], 1)

    def test_3_branch_change_detached_head_and_reverify(self) -> None:
        proj, repo = self._seed_project("p1c", with_git=True)
        wi, run, verif, manifest = self._create_verified_run(proj=proj, repo=repo)
        (repo / "wip.txt").write_text("dirty\n", encoding="utf-8")

        appr = ApprovalService(self.db, self.guard, self.gov, self.wt)
        appr.route_after_verification(run["id"], verif, manifest)
        (repo / "wip.txt").unlink()

        # Switch to different branch -> must NOT merge
        _git(repo, "checkout", "-b", "other-branch")
        r_branch = appr.retry_deferred_merge(wi["id"])
        self.assertEqual(r_branch["status"], "deferred_clean_merge")
        self.assertEqual(r_branch["reason"], "branch_mismatch")
        self.assertFalse((repo / "feature.txt").exists())

        # Detached HEAD -> must NOT merge
        _git(repo, "checkout", "--detach", "main")
        r_det = appr.retry_deferred_merge(wi["id"])
        self.assertEqual(r_det["status"], "deferred_clean_merge")
        self.assertEqual(r_det["reason"], "detached_head")

        # Return to main and advance HEAD -> H1 must be re-run before merging
        _git(repo, "checkout", "main")
        (repo / "unrelated.txt").write_text("new commit on main\n", encoding="utf-8")
        _git(repo, "add", "unrelated.txt")
        _git(repo, "commit", "-m", "advance main")

        called: list[str] = []

        def _fake_reverify(wt_path: Path, cmd: str) -> dict:
            called.append(str(wt_path))
            return {"passed": True, "exit_code": 0, "output_tail": "reverified ok"}

        r_ok = appr.retry_deferred_merge(wi["id"], reverify_fn=_fake_reverify)
        self.assertTrue(r_ok["merged"] and r_ok["reverified"])
        self.assertEqual(len(called), 1)
        self.assertEqual((repo / "feature.txt").read_text(), "hello\n")

    def test_merge_conflict_is_not_deferred_and_retention_protects_deferred(self) -> None:
        # 1) Real merge conflict routes to awaiting_approval (NOT deferred_clean_merge)
        proj, repo = self._seed_project("p1d", with_git=True)
        wi_c, run_c, verif_c, man_c = self._create_verified_run(proj=proj, repo=repo, filename="app.txt", content="from worktree\n")
        (repo / "app.txt").write_text("from main conflicting\n", encoding="utf-8")
        _git(repo, "add", "app.txt")
        _git(repo, "commit", "-m", "conflict commit")
        appr = ApprovalService(self.db, self.guard, self.gov, self.wt)
        rc = appr.route_after_verification(run_c["id"], verif_c, man_c)
        self.assertEqual(rc["routed"], "awaiting_approval")

        # 2) Retention protects deferred worktree older than 600s
        wi_d, run_d, verif_d, man_d = self._create_verified_run(proj=proj, repo=repo, filename="safe.txt", content="keep me\n")
        (repo / "wip.txt").write_text("dirty\n", encoding="utf-8")
        rd = appr.route_after_verification(run_d["id"], verif_d, man_d)
        self.assertEqual(rd["routed"], "deferred_clean_merge")
        wt_d = Path(run_d["worktree_path"])
        os.utime(wt_d, (1000, 1000))  # way older than 600s

        # Failing export MUST preserve worktree
        ret_fail = RetentionManager(
            self.db, self.guard, self.gov, self.wt,
            deferred_exporter=lambda wid, reason="": {"ok": False, "exported": False, "reason": "boom"},
        )
        ret_fail.run_retention(now_iso="2030-01-01T00:00:00Z", min_worktree_age_seconds=0)
        self.assertTrue(wt_d.is_dir())

        # Valid deferred worktree (within TTL) stays protected
        ret_ok = RetentionManager(self.db, self.guard, self.gov, self.wt, deferred_exporter=appr.expire_or_export_deferred)
        ret_ok.run_retention(min_worktree_age_seconds=0)
        self.assertTrue(wt_d.is_dir())

        # TTL expired -> exports verified branch then removes worktree
        rep = ret_ok.run_retention(now_iso="2030-01-01T00:00:00Z", min_worktree_age_seconds=0)
        self.assertEqual(len(rep["exported_deferred"]), 1)
        self.assertFalse(wt_d.exists())
        branch = rep["exported_deferred"][0]["exported_branch"]
        self.assertTrue(_git(repo, "rev-parse", "--verify", f"refs/heads/{branch}"))
        with self.db.connection() as conn:
            self.assertEqual(conn.execute("SELECT integration_status FROM work_items WHERE id=?", (wi_d["id"],)).fetchone()[0], "exported")


class TestP2MissionLearningFeedback(_AutonomyBase):
    def test_4_retry_changing_resource_per_run_attribution(self) -> None:
        proj, repo = self._seed_project("p2a")
        wi = self.db.create_work_item(
            project_id=proj["project_id"],
            feature_id="f1",
            execution_profile="fix",
            title="Retry resource test",
        )["id"]
        r1 = self.db.create_run(project_id=proj["project_id"], work_item_id=wi, feature_id="f1",
                                execution_profile="fix", adapter_id="fixture_cli",
                                repo_root=str(repo), execution_cwd=str(repo), log_dir=str(self.tmp_dir))["id"]
        feedback.observe(self.db, wi, "p2a", "fix", ["resA"],
                         events=[{"name": "run_command", "state": "done", "resource_id": "resA"}], run_id=r1)
        with self.db.transaction() as conn:
            conn.execute("UPDATE runs SET finished_at=?, execution_status='failed', verification_status='failed' WHERE id=?",
                         ("2026-12-16T08:00:00.000000Z", r1))
            conn.execute("UPDATE work_items SET active_run_id=NULL WHERE id=?", (wi,))

        r2 = self.db.create_run(project_id=proj["project_id"], work_item_id=wi, feature_id="f1",
                                execution_profile="fix", adapter_id="fixture_cli",
                                repo_root=str(repo), execution_cwd=str(repo), log_dir=str(self.tmp_dir))["id"]
        feedback.observe(self.db, wi, "p2a", "fix", ["resB", "bpUnused"],
                         events=[{"name": "run_command", "state": "done", "resource_id": "resB"}], run_id=r2)
        # Legacy ambiguous evidence without run_id -> must stay unknown
        feedback.observe(self.db, wi, "p2a", "fix", [],
                         events=[{"name": "run_command", "state": "done", "resource_id": "resLegacy"}], run_id="")

        with self.db.transaction() as conn:
            conn.execute("UPDATE runs SET finished_at=?, execution_status='succeeded', verification_status='passed' WHERE id=?",
                         ("2026-12-16T08:01:00.000000Z", r2))
        self.db.record_verification_result(run_id=r1, h1_deterministic=False, h2_security=True, h3_source_integrity=True,
                                           score=0, pillars={}, violations=[], summary="fail", findings=[],
                                           verification_status="failed", test_command="pytest", test_exit_code=1)
        self.db.record_verification_result(run_id=r2, h1_deterministic=True, h2_security=True, h3_source_integrity=True,
                                           score=100, pillars={}, violations=[], summary="ok", findings=[],
                                           verification_status="passed", test_command="pytest", test_exit_code=0)

        feedback.reconcile(self.db)
        w1 = feedback.weights(self.db, "p2a", "fix")
        self.assertGreater(w1["resb"], 0)
        self.assertLess(w1["resa"], 0)
        self.assertEqual(w1.get("reslegacy", 0), 0)
        self.assertNotIn("bpunused", w1)  # suggested-only blueprint NOT penalized

        # Idempotent re-reconcile
        feedback.reconcile(self.db)
        self.assertEqual(feedback.weights(self.db, "p2a", "fix"), w1)
        with self.db.connection() as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM resource_outcome_records WHERE task_id=?", (wi,)).fetchone()[0]
            self.assertEqual(cnt, 3)

    def test_5_mission_integrated_and_fallback_per_backend(self) -> None:
        now = utc_now_iso()
        summary = {
            "backend_reuse": {
                "archetype": "web",
                "terms": ["auth"],
                "selected": [
                    {"repo": "org/repoA", "sha": "aaa", "integrated": 1, "fallback": 0},
                    {"repo": "org/repoB", "sha": "bbb", "integrated": 0, "fallback": 1},
                ],
            }
        }
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO missions(
                    id, title, project_slug, status, clean_room_verified,
                    obligations_total, obligations_verified, summary_json,
                    completed_at, created_at, updated_at
                ) VALUES ('mis_1', 'Test Mission', 'p2b', 'completed', 1, 2, 2, ?, ?, ?, ?)
                """,
                (json.dumps(summary), now, now, now),
            )
        feedback.observe(self.db, "mis_1", "p2b", "mission", ["org/repoA", "org/repoB"], required=True)
        feedback.reconcile(self.db)

        w = feedback.weights(self.db, "p2b", "mission")
        self.assertGreater(w["org/repoa"], 0)
        self.assertLess(w["org/repob"], 0)
        with self.db.connection() as conn:
            overall = conn.execute("SELECT outcome FROM resource_tasks WHERE task_id='mis_1'").fetchone()[0]
            self.assertEqual(overall, "fallback")

    def test_kaizen_verification_required_for_verified_outcome(self) -> None:
        now = utc_now_iso()
        with self.db.transaction() as conn:
            rows = [
                ("kc_ok", "merged", "MERGED", "", json.dumps({"ok": True})),
                ("kc_noproof", "merged", "MERGED", "", "{}"),
                ("kc_rb", "rolled_back", "ROLLED_BACK", "h1_failed", json.dumps({"ok": True})),
                ("kc_def", "deferred", "DEFERRED", "", "{}"),
            ]
            for cid, st, oc, rb, pm in rows:
                conn.execute(
                    """
                    INSERT INTO kaizen_cycles(
                        id, project_slug, axis, playbook_key, status, outcome_class,
                        rollback_reason, post_merge_h1_json, started_at, finished_at, created_at
                    ) VALUES (?, 'factory', 'energy', 'energy-architecture-hardener', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (cid, st, oc, rb, pm, now, now, now),
                )
        for cid, res in (("kc_ok", "r_ok"), ("kc_noproof", "r_np"), ("kc_rb", "r_rb"), ("kc_def", "r_def")):
            feedback.observe(self.db, cid, "factory", "director", [res],
                             events=[{"name": "run_command", "state": "done", "resource_id": res}], required=True)
        feedback.reconcile(self.db)
        w = feedback.weights(self.db, "factory", "director")
        self.assertGreater(w["r_ok"], 0)
        self.assertEqual(w["r_np"], 0)
        self.assertLess(w["r_rb"], 0)
        self.assertEqual(w["r_def"], 0)

    def test_mission_input_adapter_and_learning_ticket_dispatch(self) -> None:
        act, repo = self._seed_project("p2c", status="active")
        paused, prepo = self._seed_project("p2p", status="paused")

        # MissionInputAdapter (P2.1) — finding & kaizen without URL, dedup, inactive rejected
        me = MissionEngine(self.db, self.guard, self.governor, sf_root=self.tmp_dir)
        f_input = MissionInputAdapter.from_finding(
            {"id": "fnd_1", "project_id": act["project_id"], "category": "review_needs_fix", "severity": "high", "feature_id": "auth"},
            project_slug="p2c",
        )
        m1 = me.create_mission_from_input(f_input)
        self.assertTrue(m1["ok"] and not m1["deduplicated"] and m1["skip_url_crawl"])
        self.assertEqual(m1["mission"]["target_url"], "")
        m1_dup = me.create_mission_from_input(f_input)
        self.assertTrue(m1_dup["deduplicated"])
        self.assertEqual(m1_dup["mission_id"], m1["mission_id"])

        pf = me._run_preflight_phase(m1["mission_id"])
        self.assertTrue(pf["skipped_url_crawl"])

        k_input = MissionInputAdapter.from_kaizen(
            {"id": "kopp_1", "project_slug": "p2c", "title": "Fix recurring bug"},
            project_id=act["project_id"],
        )
        mk = me.create_mission_from_input(k_input)
        self.assertTrue(mk["ok"] and mk["skip_url_crawl"])

        bad_input = MissionInputAdapter.from_finding(
            {"id": "fnd_p", "project_id": paused["project_id"], "category": "review_needs_fix"},
            project_slug="p2p",
        )
        with self.assertRaises(ValueError):
            me.create_mission_from_input(bad_input)

        # Learning -> Kaizen (P2.2)
        director = FactoryMetaDirector(self.db, self.guard, self.governor, self.wt, me, sf_root=SF_ROOT)
        wi_a = self.db.create_work_item(project_id=act["project_id"], feature_id="auth", execution_profile="fix", title="a")["id"]
        wi_p = self.db.create_work_item(project_id=paused["project_id"], feature_id="auth", execution_profile="fix", title="p")["id"]
        def _fail_run(pid: str, wid: str, rdir: Path, efam: str, efp: str) -> None:
            r = self.db.create_run(project_id=pid, work_item_id=wid, feature_id="auth",
                                   execution_profile="fix", adapter_id="fixture_cli",
                                   repo_root=str(rdir), execution_cwd=str(rdir), log_dir=str(self.tmp_dir))["id"]
            self.db.transition_run_execution(
                r, ExecutionStatus.FAILED.value,
                fields={"error_family": efam, "error_fingerprint": efp},
            )
            with self.db.transaction() as conn:
                conn.execute("UPDATE work_items SET active_run_id=NULL WHERE id=?", (wid,))

        for _ in range(2):
            _fail_run(act["project_id"], wi_a, repo, "verification_failed", "fp_real_1")
            _fail_run(paused["project_id"], wi_p, prepo, "verification_failed", "fp_paused_1")
            _fail_run(act["project_id"], wi_a, repo, "infra_error", "fp_infra_1")

        # Exhausted budget blocks ticket dispatch
        director.set_director_config(enabled=True, daily_token_cap=10_000, max_cycles_per_day=5)
        director._record_director_usage(tokens_delta=10_000)
        extractor = LearningSignalExtractor(self.db, sf_root=SF_ROOT)
        blocked_res = extractor.dispatch_recurring_failure_tickets(director)
        self.assertEqual(blocked_res["created"], 0)
        self.assertIn("daily_token_cap_reached", blocked_res.get("skipped_reason", ""))

        # Restore budget -> creates exactly 1 ticket for active fp_real_1 (excludes paused & infra_error)
        director.set_director_config(enabled=True, daily_token_cap=100000, max_cycles_per_day=10)
        with self.db.transaction() as conn:
            conn.execute("UPDATE projects_ref SET status='active' WHERE slug='p2c'")
            conn.execute("UPDATE projects_ref SET status='paused' WHERE slug='p2p'")
        res1 = extractor.dispatch_recurring_failure_tickets(director)
        self.assertEqual(res1["created"], 1)
        self.assertEqual(res1["tickets"][0]["project_slug"], "p2c")
        self.assertEqual(res1["tickets"][0]["category"], "recurring_failure")
        # Second call deduplicates
        res2 = extractor.dispatch_recurring_failure_tickets(director)
        self.assertEqual(res2["created"], 0)

    def test_p24_github_brief_excludes_noisy_references_and_decays_unused(self) -> None:
        scout = GitHubScoutEngine(self.db, self.guard, sf_root=SF_ROOT)
        sel = scout.select_relevant_resources(
            project_slug="factory",
            query="đánh giá toàn bộ dự án tối ưu tự cải tiến control plane approval budget mission api",
            limit=5,
        )
        ids = {r["id"] for r in sel["selected_resources"]}
        self.assertNotIn("ref-douyin-tiktok-download-api", ids)
        self.assertNotIn("ref-ext-saladict", ids)

        # Explicit query still surfaces the reference
        sel_douyin = scout.select_relevant_resources(project_slug="factory", query="douyin tiktok", limit=5)
        self.assertIn("ref-douyin-tiktok-download-api", {r["id"] for r in sel_douyin["selected_resources"]})

        # Repeated unused suggestions trigger frequency decay without penalizing weights()
        for i in range(4):
            feedback.observe(self.db, f"t_decay_{i}", "factory", "chat", ["gstack"])
        self.assertEqual(feedback.weights(self.db, "factory", "chat"), {})
        sel_after = scout.select_relevant_resources(
            project_slug="factory", query="control plane approval", surface="chat", limit=5,
        )
        gstack_row = next((r for r in sel_after["selected_resources"] if r["id"] == "gstack"), None)
        self.assertIsNotNone(gstack_row)
        self.assertIn("freq_decay:", gstack_row["reason"])


class TestAgentChatTruncationFix(unittest.TestCase):
    def test_no_16k_slice_and_valid_js_syntax(self) -> None:
        js_path = DASHBOARD_DIR / "static" / "agent-chat.js"
        text = js_path.read_text(encoding="utf-8")
        self.assertNotIn("msg.content || '').trim().slice(0, 16000)", text)
        node = shutil.which("node")
        if node:
            res = subprocess.run([node, "--check", str(js_path)], capture_output=True, text=True, timeout=15)
            self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == "__main__":
    unittest.main()
