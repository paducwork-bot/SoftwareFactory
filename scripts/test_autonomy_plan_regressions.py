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
from control_plane.routines import LearningSignalExtractor, RoutineRunner
from control_plane.sandbox import SandboxGate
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

    def test_p02_fingerprint_dedup_skips_second_open_finding(self) -> None:
        act, _ = self._seed_project("alpha_fp", status="active")
        f1 = self.gov.upsert_finding(
            project_id=act["project_id"],
            feature_id="feat.a",
            trigger_source="schedule",
            category="review_needs_fix",
            severity="high",
            evidence={"run": 1},
            fingerprint="fp_shared_dup",
        )["finding"]
        # Same (project_id, fingerprint) while open deduplicates at upsert time via uq_findings_active_fp
        f1_again = self.gov.upsert_finding(
            project_id=act["project_id"],
            feature_id="feat.b",
            trigger_source="schedule",
            category="review_needs_fix",
            severity="high",
            evidence={"run": 2},
            fingerprint="fp_shared_dup",
        )["finding"]
        self.assertEqual(f1_again["id"], f1["id"])

        # Even if f1 is later resolved/dismissed while its active work_item is still open,
        # a newly opened finding sharing (project_id, fingerprint) must be skipped by list_eligible_repair_findings.
        wi = self.db.create_work_item(
            project_id=act["project_id"],
            feature_id="feat.a",
            execution_profile="fix",
            title="Fix f1",
            finding_id=f1["id"],
        )
        self.assertIsNotNone(wi["id"])
        with self.db.transaction() as conn:
            conn.execute("UPDATE findings SET status = 'dismissed' WHERE id = ?", (f1["id"],))
        f2 = self.gov.upsert_finding(
            project_id=act["project_id"],
            feature_id="feat.b",
            trigger_source="schedule",
            category="review_needs_fix",
            severity="high",
            evidence={"run": 3},
            fingerprint="fp_shared_dup",
        )["finding"]
        self.assertNotEqual(f2["id"], f1["id"])
        picked = self.gov.list_eligible_repair_findings(project_id=act["project_id"], limit=10)
        self.assertEqual(picked, [])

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

    def test_p04_per_project_budget_and_reconcile_prefixes(self) -> None:
        act, repo = self._seed_project("p04proj", status="active")
        store = BudgetReservationStore(self.db)
        now = utc_now_iso()
        # Record 20,000 finished tokens today for p04proj
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO kaizen_cycles(
                    id, project_slug, axis, playbook_key, status, outcome_class,
                    tokens_used, started_at, finished_at, created_at
                ) VALUES ('kc_used_1', 'p04proj', 'energy', 'energy-architecture-hardener',
                          'merged', 'MERGED', 20000, ?, ?, ?)
                """,
                (now, now, now),
            )
            conn.execute(
                """
                INSERT INTO kaizen_cycles(
                    id, project_slug, axis, playbook_key, status, outcome_class,
                    tokens_used, started_at, finished_at, created_at
                ) VALUES ('kc_running_1', 'p04proj', 'energy', 'energy-architecture-hardener',
                          'running', 'RUNNING', 5000, ?, NULL, ?)
                """,
                (now, now),
            )
        # Running cycle partial usage must NOT be double-counted in project_used_today
        self.assertEqual(store.project_used_today("p04proj"), 20_000)

        # Even with 100k global cap, project cap 25k rejects 10k request (20k + 10k > 25k)
        g_res = store.reserve("cyc_over", 10_000, scope="global", daily_cap=100_000, used_today=0)
        self.assertTrue(g_res["ok"])
        p_res = store.reserve(
            "cyc_over::proj:p04proj",
            10_000,
            scope="project:p04proj",
            project_slug="p04proj",
            daily_cap=25_000,
        )
        self.assertFalse(p_res["ok"])
        self.assertIn("daily_token_budget_insufficient", p_res["reason"])
        store.release("cyc_over", reason="project_budget_insufficient")
        self.assertEqual(store.active_reserved_total(scope="global"), 0)

        # reconcile_orphaned handles ::proj: and repair: prefixes accurately
        self.assertTrue(store.reserve("cyc_live", 1_000, daily_cap=100_000, used_today=0)["ok"])
        self.assertTrue(store.reserve("cyc_live::proj:plive", 1_000, scope="project:plive", daily_cap=50_000, used_today=0)["ok"])
        self.assertTrue(store.reserve("cyc_dead::proj:pdead", 1_000, scope="project:pdead", daily_cap=50_000, used_today=0)["ok"])
        fnd_live = self.gov.upsert_finding(
            project_id=act["project_id"],
            feature_id="feat.live",
            trigger_source="schedule",
            category="review_needs_fix",
            severity="medium",
            evidence={},
            fingerprint="fp_repair_live",
        )["finding"]
        wi_live = self.db.create_work_item(
            project_id=act["project_id"],
            feature_id="feat.live",
            execution_profile="fix",
            title="Active repair",
            finding_id=fnd_live["id"],
        )
        self.db.create_run(
            project_id=act["project_id"],
            work_item_id=wi_live["id"],
            feature_id="feat.live",
            execution_profile="fix",
            adapter_id="fixture_cli",
            repo_root=str(repo),
            execution_cwd=str(repo),
            log_dir=str(self.tmp_dir),
        )
        self.assertTrue(store.reserve(f"repair:{fnd_live['id']}", 2_000, daily_cap=100_000, used_today=0)["ok"])
        self.assertTrue(store.reserve("repair:fnd_orphan_none", 2_000, daily_cap=100_000, used_today=0)["ok"])

        rec = store.reconcile_orphaned(active_cycle_ids={"cyc_live"})
        released = set(rec["released_ids"])
        self.assertEqual(released, {"cyc_dead::proj:pdead", "repair:fnd_orphan_none"})
        self.assertEqual(store.active_reserved_total(scope="project:plive"), 1_000)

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

    def test_retention_quota_overflow_exports_oldest(self) -> None:
        proj, repo = self._seed_project("p1q", with_git=True)
        appr = ApprovalService(self.db, self.guard, self.gov, self.wt)
        items: list[tuple[str, Path]] = []
        for idx, ts in enumerate(("2026-12-16T01:00:00Z", "2026-12-16T02:00:00Z", "2026-12-16T03:00:00Z"), start=1):
            wi, run, verif, manifest = self._create_verified_run(
                proj=proj, repo=repo, filename=f"q_{idx}.txt", content=f"item {idx}\n",
            )
            (repo / "wip.txt").write_text("dirty\n", encoding="utf-8")
            routed = appr.route_after_verification(run["id"], verif, manifest)
            self.assertEqual(routed["routed"], "deferred_clean_merge")
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE work_items SET deferred_at = ?, updated_at = ? WHERE id = ?",
                    (ts, ts, wi["id"]),
                )
            items.append((wi["id"], Path(run["worktree_path"])))

        ret = RetentionManager(
            self.db, self.guard, self.gov, self.wt,
            deferred_exporter=appr.expire_or_export_deferred,
            deferred_quota_per_project=2,
        )
        # Exercise the quota while all three fixture timestamps are still inside the TTL.
        rep = ret.run_retention(now_iso="2026-12-16T03:01:00Z", min_worktree_age_seconds=0)
        self.assertEqual(len(rep["exported_deferred"]), 1)
        self.assertEqual(rep["exported_deferred"][0]["work_item_id"], items[0][0])
        self.assertFalse(items[0][1].exists())
        self.assertTrue(items[1][1].is_dir())
        self.assertTrue(items[2][1].is_dir())

    def test_detached_head_without_known_target_branch_escalates(self) -> None:
        proj, repo = self._seed_project("p1det", with_git=False)
        _git(repo, "init", "-b", "custom-dev")
        _git(repo, "config", "user.name", "Test User")
        _git(repo, "config", "user.email", "test@softwarefactory.local")
        (repo / "app.txt").write_text("base\n", encoding="utf-8")
        _git(repo, "add", "app.txt")
        _git(repo, "commit", "-m", "initial")

        wi, run, verif, manifest = self._create_verified_run(proj=proj, repo=repo)
        _git(repo, "checkout", "--detach", "HEAD")

        appr = ApprovalService(self.db, self.guard, self.gov, self.wt)
        routed = appr.route_after_verification(run["id"], verif, manifest)
        self.assertEqual(routed["routed"], "deferred_clean_merge")
        self.assertEqual(routed["reason"], "detached_head")
        self.assertEqual(routed["target_branch"], "")

        # Checkout custom-dev -> retry must NOT blindly merge into unknown target branch
        _git(repo, "checkout", "custom-dev")
        retried = appr.retry_deferred_merge(wi["id"])
        self.assertFalse(retried["merged"])
        self.assertEqual(retried["status"], "awaiting_approval")
        self.assertEqual(retried["reason"], "unknown_target_branch")
        self.assertFalse((repo / "feature.txt").exists())

        # When `main` DOES exist locally, detached HEAD records `main` as target branch
        proj_m, repo_m = self._seed_project("p1detm", with_git=True)
        _, run_m, verif_m, man_m = self._create_verified_run(proj=proj_m, repo=repo_m)
        _git(repo_m, "checkout", "--detach", "HEAD")
        routed_m = appr.route_after_verification(run_m["id"], verif_m, man_m)
        self.assertEqual(routed_m["routed"], "deferred_clean_merge")
        self.assertEqual(routed_m["target_branch"], "main")

    @patch.dict("os.environ", {"SF_FINDING_BRIDGE": "0"})  # pre-bridge budget contract
    def test_p15_proactive_repair_reserves_defers_and_releases(self) -> None:
        act, _ = self._seed_project("p1rep", status="active")
        fnd = self.gov.upsert_finding(
            project_id=act["project_id"],
            feature_id="feat.rep",
            trigger_source="schedule",
            category="review_needs_fix",
            severity="high",
            evidence={"msg": "broken"},
            fingerprint="fp_p15_rep",
        )["finding"]
        self.assertIsNotNone(fnd["id"])

        director = FactoryMetaDirector(self.db, self.guard, self.governor, self.wt, None, sf_root=SF_ROOT)
        calls: list[dict] = []
        mode = {"behavior": "ok"}

        class _FakeFixRunner:
            def start_feature_fix(self, **kwargs):
                calls.append(kwargs)
                if mode["behavior"] == "fail":
                    raise RuntimeError("dispatch boom")
                return {"id": "run_rep_1"}

        obs = ProactiveObserver(self.db, self.gov, sf_root=self.tmp_dir)
        ret = RetentionManager(self.db, self.guard, self.gov, self.wt)
        runner = RoutineRunner(
            self.db, self.gov, self.governor, obs, ret, SandboxGate(),
            fix_runner=_FakeFixRunner(),
            director=director,
        )

        # Case A: global cap (10k) < default repair estimate (20k) -> budget_deferred
        director._ensure_director_row()
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE kaizen_director_state SET enabled = 1, daily_token_cap = 10000, max_cycles_per_day = 10 WHERE id = 'global'"
            )
        with patch.object(runner.sandbox_gate, "assert_unattended_repair_allowed", return_value=None), \
             patch.object(obs, "observe_project", return_value={"ok": True}):
            rep_a = runner.run_maintenance_cycle(
                project_slug="p1rep", include_retention=False, attempt_proactive_repair=True, force=True,
            )
            pr_a = rep_a["projects"][0]
            self.assertTrue(pr_a["proactive_repair_gate"].startswith("budget_deferred:"), pr_a)
            self.assertEqual(calls, [])
            self.assertEqual(director.budget.active_reserved_total(), 0)

            # Case B: sufficient cap, but dispatch raises -> reservation released
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE kaizen_director_state SET daily_token_cap = 100000 WHERE id = 'global'"
                )
            mode["behavior"] = "fail"
            rep_b = runner.run_maintenance_cycle(
                project_slug="p1rep", include_retention=False, attempt_proactive_repair=True, force=True,
            )
            self.assertEqual(len(calls), 1)
            self.assertEqual(rep_b["projects"][0]["dispatched_repairs"], [])
            self.assertEqual(director.budget.active_reserved_total(), 0)

            # Case C: dispatch succeeds -> 20,000 tokens stay reserved until run finishes
            mode["behavior"] = "ok"
            rep_c = runner.run_maintenance_cycle(
                project_slug="p1rep", include_retention=False, attempt_proactive_repair=True, force=True,
            )
            self.assertEqual(rep_c["projects"][0]["dispatched_repairs"], ["run_rep_1"])
            self.assertEqual(director.budget.active_reserved_total(), 20_000)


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
        self.assertEqual(m1["mission"]["current_phase"], "org_bootstrap")
        m1_dup = me.create_mission_from_input(f_input)
        self.assertTrue(m1_dup["deduplicated"])
        self.assertEqual(m1_dup["mission_id"], m1["mission_id"])

        pf = me._run_preflight_phase(m1["mission_id"])
        self.assertTrue(pf["skipped_url_crawl"])
        self.assertEqual(me.get_mission_detail(m1["mission_id"])["mission"]["current_phase"], "org_bootstrap")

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

    def test_p21_internal_mission_org_bootstrap_and_http_route(self) -> None:
        from routes.control_plane import handle_control_plane_post
        import server as dash_server

        act, _ = self._seed_project("p2http", status="active")
        me = MissionEngine(self.db, self.guard, self.governor, sf_root=self.tmp_dir)
        f_in = MissionInputAdapter.from_finding(
            {"id": "fnd_boot_1", "project_id": act["project_id"], "category": "review_needs_fix", "severity": "high"},
            project_slug="p2http",
        )
        created = me.create_mission_from_input(f_in)
        mid = created["mission_id"]
        me.resume_mission(mid, auto_step=False)

        seen_prompts: list[str] = []

        def _fake_invoke(**kwargs):
            seen_prompts.append(str(kwargs.get("prompt") or ""))
            return {"ok": True, "parsed": {"backend_terms": [], "ceo_brief": "Internal plan", "custom_roles": []}}

        with patch.object(me, "_invoke_agent_role", side_effect=_fake_invoke):
            boot = me._step_org_bootstrap(mid, threading.Event())
        self.assertTrue(boot["ok"])
        self.assertIn("KHÔNG crawl URL", seen_prompts[0])
        self.assertIn("fnd_boot_1", seen_prompts[0])
        det = me.get_mission_detail(mid)
        roles = {a["role_key"] for a in det["agents"]}
        self.assertIn("ceo", roles)
        self.assertIn("team_lead", roles)
        self.assertEqual(det["mission"]["current_phase"], "architecture_spec")
        lead = next(a for a in det["agents"] if a["role_key"] == "team_lead")
        self.assertIsNone(me._plan_backend(det, lead, threading.Event()))

        # HTTP POST /api/missions accepts source_type without target_url and deduplicates (201 -> 200)
        responses: list[tuple[int, dict]] = []
        fake_cp = type("CP", (), {"missions": me, "ensure_initialized": lambda self: None})()

        class _FakeHandler:
            def _cp(self):
                return fake_cp

            def _json_response(self, payload, status=200):
                responses.append((status, payload))

        body = {
            "source_type": "finding",
            "source_id": "fnd_http_1",
            "project_slug": "p2http",
            "objective": "Fix bug without URL",
        }
        handled1 = handle_control_plane_post(_FakeHandler(), "/api/missions", body, dash_server)
        handled2 = handle_control_plane_post(_FakeHandler(), "/api/missions", body, dash_server)
        self.assertTrue(handled1 and handled2)
        self.assertEqual(responses[0][0], 201)
        self.assertFalse(responses[0][1]["deduplicated"])
        self.assertEqual(responses[0][1]["mission"]["current_phase"], "org_bootstrap")
        self.assertEqual(responses[1][0], 200)
        self.assertTrue(responses[1][1]["deduplicated"])
        self.assertEqual(responses[1][1]["mission_id"], responses[0][1]["mission_id"])

    def test_p25_parsing_collector_and_strict_kaizen_h1(self) -> None:
        from adapters.parsing import _extract_progress_event
        import cli_adapters
        import server as dash_server

        # agy_local run_command completed vs errored
        agy_ok = json.dumps({
            "event": "step_update",
            "step_update": {
                "step_index": 3,
                "step_type": "tool",
                "state": "DONE",
                "tool_name": "run_command",
                "tool_info": {"name": "run_command", "parameters": {"CommandLine": "python3 -m unittest scripts/test_a.py"}},
            },
        })
        ev_ok = _extract_progress_event("agy_local", agy_ok)
        self.assertEqual((ev_ok or {}).get("tool_event", {}).get("resource_id"), "softwarefactory/stdlib-test-runners")

        agy_err = json.dumps({
            "event": "step_update",
            "step_update": {
                "step_index": 4,
                "step_type": "tool",
                "state": "ERROR",
                "tool_name": "run_command",
                "tool_info": {"name": "run_command", "parameters": {"CommandLine": "python3 -m unittest scripts/test_a.py"}},
            },
        })
        ev_err = _extract_progress_event("agy_local", agy_err)
        self.assertNotIn("resource_id", (ev_err or {}).get("tool_event", {}))

        # codex_local command_execution completed vs failed exit_code
        cx_ok = json.dumps({
            "type": "item.completed",
            "item": {"id": "c1", "type": "command_execution", "command": '/bin/zsh -lc "npx vitest run"', "exit_code": 0},
        })
        cx_ev_ok = _extract_progress_event("codex_local", cx_ok)
        self.assertEqual(cx_ev_ok["tool_event"]["state"], "done")
        self.assertEqual(cx_ev_ok["tool_event"]["resource_id"], "vitest")

        cx_fail = json.dumps({
            "type": "item.completed",
            "item": {"id": "c2", "type": "command_execution", "command": '/bin/zsh -lc "npx vitest run"', "exit_code": 1},
        })
        cx_ev_fail = _extract_progress_event("codex_local", cx_fail)
        self.assertEqual(cx_ev_fail["tool_event"]["state"], "error")
        self.assertNotIn("resource_id", cx_ev_fail["tool_event"])

        # _make_tool_step_collector preserves resource_id on done and drops on error
        wrapped, finalize = dash_server._make_tool_step_collector(None)
        wrapped(cx_ev_ok)
        wrapped(cx_ev_fail)
        steps = finalize()
        self.assertEqual(steps[0].get("resource_id"), "vitest")
        self.assertNotIn("resource_id", steps[1])

        # _trim_cli_tool_events retains earlier attributed event beyond 30-event tail
        buf: list[dict[str, str]] = []
        idx: dict[str, int] = {}
        cli_adapters._record_cli_tool_event(buf, idx, {"id": "s0", "name": "run_command", "state": "done", "resource_id": "biomejs"})
        for i in range(1, 40):
            cli_adapters._record_cli_tool_event(buf, idx, {"id": f"s{i}", "name": "view_file", "state": "done"})
        trimmed = cli_adapters._trim_cli_tool_events(buf)
        self.assertIn("biomejs", {e.get("resource_id") for e in trimmed})

        # observe() accepts command_execution
        feedback.observe(self.db, "t_cmd_exec", "factory", "chat", [], events=[cx_ev_ok["tool_event"]])
        with self.db.connection() as conn:
            used_raw = conn.execute("SELECT used_json FROM resource_tasks WHERE task_id='t_cmd_exec'").fetchone()[0]
        self.assertEqual(json.loads(used_raw), ["vitest"])

        # Kaizen merged without post_merge_h1_json.ok stays unknown even if pareto_verdict_json has passed/ok/accepted
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO kaizen_cycles(
                    id, project_slug, axis, playbook_key, status, outcome_class,
                    post_merge_h1_json, pareto_verdict_json, started_at, finished_at, created_at
                ) VALUES ('kc_pareto_only', 'factory', 'energy', 'energy-architecture-hardener',
                          'merged', 'MERGED', '{}', '{"accepted": true, "passed": true, "ok": true}', ?, ?, ?)
                """,
                (now, now, now),
            )
        feedback.observe(self.db, "kc_pareto_only", "factory", "director", ["r_po"],
                         events=[{"name": "run_command", "state": "done", "resource_id": "r_po"}], required=True)
        feedback.reconcile(self.db)
        self.assertEqual(feedback.weights(self.db, "factory", "director").get("r_po", 0), 0)

    def test_p26_feedback_shadow_mode_toggle(self) -> None:
        now = utc_now_iso()
        for i in range(2):
            cid = f"kc_sh_{i}"
            with self.db.transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO kaizen_cycles(
                        id, project_slug, axis, playbook_key, status, outcome_class,
                        post_merge_h1_json, started_at, finished_at, created_at
                    ) VALUES (?, 'factory', 'energy', 'energy-architecture-hardener',
                              'merged', 'MERGED', '{"ok": true}', ?, ?, ?)
                    """,
                    (cid, now, now, now),
                )
            feedback.observe(self.db, cid, "factory", "director", ["gstack"],
                             events=[{"name": "run_command", "state": "done", "resource_id": "gstack"}], required=True)
        feedback.reconcile(self.db)
        self.assertGreater(feedback.weights(self.db, "factory", "director")["gstack"], 0)

        scout = GitHubScoutEngine(self.db, self.guard, sf_root=SF_ROOT)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SF_RESOURCE_FEEDBACK_SHADOW_MODE", None)
            sel_shadow = scout.select_relevant_resources(
                project_slug="factory", query="control plane approval", surface="director", limit=5,
            )
        self.assertTrue(sel_shadow["feedback_shadow_mode"])
        gs_shadow = next(r for r in sel_shadow["selected_resources"] if r["id"] == "gstack")
        self.assertGreater(gs_shadow.get("feedback_shadow", 0), 0)
        self.assertNotIn("feedback:", gs_shadow["reason"])

        with patch.dict(os.environ, {"SF_RESOURCE_FEEDBACK_SHADOW_MODE": "0"}, clear=False):
            sel_live = scout.select_relevant_resources(
                project_slug="factory", query="control plane approval", surface="director", limit=5,
            )
        self.assertFalse(sel_live["feedback_shadow_mode"])
        gs_live = next(r for r in sel_live["selected_resources"] if r["id"] == "gstack")
        self.assertGreater(gs_live["score"], gs_shadow["score"])
        self.assertIn("feedback:", gs_live["reason"])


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
