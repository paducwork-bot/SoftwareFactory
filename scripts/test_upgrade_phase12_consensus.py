#!/usr/bin/env python3
"""Phase 12 Verification Suite — Full 36-Scenario Matrix (L01–L11, M01–M10, W01–W10, V01–V05).

Verifies the Final Consensus Plan:
  Meta-Director -> Long-Horizon Mission -> Website 100% Standard
  using SQLite WAL on WD_BLACK with zero external daemon dependencies.
"""

from __future__ import annotations

import json
import multiprocessing
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path
from typing import Any

SF_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SF_ROOT / "dashboard"))

from control_plane.autonomous_director import FactoryMetaDirector  # noqa: E402
from control_plane.contracts import new_id, utc_now_iso  # noqa: E402
from control_plane.db import ControlPlaneDB, ExecutionLeaseHeartbeat, _add_seconds_iso  # noqa: E402
from control_plane.github_scout import GitHubScoutEngine  # noqa: E402
from control_plane.mission_engine import ACTIVE_MISSION_STATUSES, MissionEngine  # noqa: E402
from control_plane.mission_playbooks import (  # noqa: E402
    compute_delivery_fingerprint,
    evaluate_website_acceptance_gates,
    fingerprints_match,
)
from control_plane.resource_governor import ResourceGovernor  # noqa: E402
from control_plane.runtime import ControlPlaneRuntime  # noqa: E402
from control_plane.storage_guard import StorageGuard, StorageGuardConfig  # noqa: E402
from control_plane.worktree_manager import WorktreeManager, get_git_bin  # noqa: E402


def _make_test_guard(tmp_dir: Path) -> StorageGuard:
    """Create a WD_BLACK-safe StorageGuard pointing to a temp dir inside WD_BLACK/tmp."""
    vol_root = tmp_dir
    cfg = StorageGuardConfig(
        volume_root=vol_root,
        expected_volume_uuid="TEST-UUID",
        state_dir=tmp_dir / "state",
        runs_log_dir=tmp_dir / "logs",
        review_snapshots_dir=tmp_dir / "snaps",
        worktrees_dir=tmp_dir / "worktrees",
        require_case_sensitive_apfs=False,
        require_distinct_st_dev=False,
    )
    guard = StorageGuard(
        cfg,
        diskutil_probe=lambda _: {
            "mounted": True,
            "read_only": False,
            "volume_uuid": "TEST-UUID",
            "volume_name": "WD_BLACK",
            "filesystem_personality": "Case-sensitive APFS",
        },
        ismount_fn=lambda _: True,
        disk_usage_fn=lambda _: shutil._ntuple_diskusage(
            2000 * 1024**3, 400 * 1024**3, 1600 * 1024**3
        ),
    )
    return guard


def _create_mini_git_project(root: Path, slug: str, *, with_build_script: bool = False) -> Path:
    proj = root / "projects" / "products" / slug
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "src").mkdir(parents=True, exist_ok=True)
    (proj / "src" / "app.ts").write_text(
        "export function greet(name: string) { return `Hello ${name}`; }\n",
        encoding="utf-8",
    )
    if with_build_script:
        (proj / "package.json").write_text(
            json.dumps({
                "name": slug,
                "version": "1.0.0",
                "scripts": {"build": "echo ok", "test": "echo ok"},
            }),
            encoding="utf-8",
        )
    git_bin = get_git_bin()
    env = dict(os.environ)
    subprocess.run([git_bin, "init", "-q"], cwd=str(proj), env=env, check=False)
    subprocess.run([git_bin, "config", "user.name", "Test"], cwd=str(proj), env=env, check=False)
    subprocess.run([git_bin, "config", "user.email", "test@local"], cwd=str(proj), env=env, check=False)
    subprocess.run([git_bin, "add", "-A"], cwd=str(proj), env=env, check=False)
    subprocess.run([git_bin, "commit", "-q", "-m", "init"], cwd=str(proj), env=env, check=False)
    return proj


def _proc_lease_worker(db_path: str, barrier: Any, holder_id: str, out_q: Any) -> None:
    """Separate OS process worker for L01 cross-process SQLite lease race."""
    tmp_dir = Path(db_path).parent.parent
    guard = _make_test_guard(tmp_dir)
    db = ControlPlaneDB(guard, db_path=Path(db_path))
    barrier.wait(timeout=10)
    res = db.acquire_execution_leases(
        ["global:heavy_slot", "project:race-proj"],
        holder_id=holder_id,
        workload_kind="proc_race",
        project_slug="race-proj",
        ttl_seconds=60,
    )
    out_q.put((holder_id, bool(res.get("acquired")), res.get("reason")))
    db.close_all_connections()
    # Keep both PIDs alive until both attempts finish. Otherwise a slower
    # contender can legitimately reclaim the lease from an exited process.
    barrier.wait(timeout=10)


class _NormalGovernor(ResourceGovernor):
    """Deterministic normal-pressure ResourceGovernor for isolated tests."""

    def evaluate(self, active_agent_runs: int = 0, *, persist: bool = True) -> dict[str, Any]:
        return {
            "ram_pressure_level": "normal",
            "ram_available_mb": 12000,
            "heavy_workloads": [],
            "max_concurrent_agents": 4,
            "can_spawn": True,
        }


class TestPhase12ConsensusUpgrade(unittest.TestCase):
    def setUp(self) -> None:
        base_tmp = Path("/Volumes/WD_BLACK/System/Temp")
        if not (base_tmp.exists() and os.access(str(base_tmp), os.W_OK)):
            base_tmp = Path(tempfile.gettempdir())
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="sf_phase12_", dir=str(base_tmp)))
        self.sf_root = self.tmp_dir / "sf"
        (self.sf_root / "projects" / "products").mkdir(parents=True, exist_ok=True)
        (self.sf_root / "factory.yaml").write_text(
            "factory:\n  name: TestFactory\nprojects:\n",
            encoding="utf-8",
        )
        self.guard = _make_test_guard(self.tmp_dir)
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()
        self.gov = _NormalGovernor(self.db, self.guard)
        self.wt = WorktreeManager(self.guard)

    def tearDown(self) -> None:
        try:
            self.db.close_all_connections()
        except Exception:
            pass
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    # ── A. Execution Lease & Director (L01–L11) ───────────────────────────────

    def test_L01_cross_process_heavy_slot_exclusivity(self) -> None:
        """L01: Two OS processes racing for global:heavy_slot -> strictly one wins."""
        ctx = multiprocessing.get_context("spawn")
        q = ctx.Queue()
        barrier = ctx.Barrier(2)
        p1 = ctx.Process(target=_proc_lease_worker, args=(str(self.db.db_path), barrier, "proc_A", q))
        p2 = ctx.Process(target=_proc_lease_worker, args=(str(self.db.db_path), barrier, "proc_B", q))
        p1.start()
        p2.start()
        p1.join(timeout=15)
        p2.join(timeout=15)
        self.assertEqual((p1.exitcode, p2.exitcode), (0, 0))
        results = [q.get(timeout=5), q.get(timeout=5)]
        winners = [r for r in results if r[1] is True]
        losers = [r for r in results if r[1] is False]
        self.assertEqual(len(winners), 1, f"Expected strictly 1 winner, got {results}")
        self.assertEqual(len(losers), 1)
        self.assertEqual(losers[0][2], "lease_busy")

    def test_L02_atomic_all_or_nothing_no_partial_global_lease(self) -> None:
        """L02: Project lock already held -> requesting (global:heavy_slot + project:alpha) leaves NO partial global lease."""
        r_proj = self.db.acquire_execution_leases(
            ["project:alpha"],
            holder_id="holder_existing",
            workload_kind="mission_cycle",
            project_slug="alpha",
            ttl_seconds=120,
        )
        self.assertTrue(r_proj["acquired"])

        r_bundle = self.db.acquire_execution_leases(
            ["global:heavy_slot", "project:alpha"],
            holder_id="holder_contender",
            workload_kind="director_cycle",
            project_slug="alpha",
            ttl_seconds=120,
        )
        self.assertFalse(r_bundle["acquired"])
        self.assertEqual(r_bundle["reason"], "lease_busy")

        # Verify global:heavy_slot was NOT partially acquired
        active = {x["lease_key"]: x["holder_id"] for x in self.db.list_execution_leases()}
        self.assertNotIn("global:heavy_slot", active)
        self.assertEqual(active.get("project:alpha"), "holder_existing")

    def test_L03_director_defers_observe_when_mission_holds_lease(self) -> None:
        """L03: Mission holds heavy_slot -> Director defers BEFORE observe_project heavy checks run."""
        _create_mini_git_project(self.sf_root, "alpha")
        self.db.acquire_execution_leases(
            ["global:heavy_slot", "project:alpha"],
            holder_id="mission_holder",
            workload_kind="mission_cycle",
            project_slug="alpha",
            ttl_seconds=300,
        )
        missions = MissionEngine(self.db, self.guard, self.gov, sf_root=self.sf_root, run_external_tools=False)
        director = FactoryMetaDirector(
            self.db, self.guard, self.gov, self.wt, missions, sf_root=self.sf_root
        )
        director.get_or_create_profile("alpha")
        director.set_director_config(enabled=True)

        obs_res = director.observe_project("alpha", run_checks=True)
        self.assertTrue(obs_res.get("deferred"))
        self.assertEqual(obs_res.get("reason"), "lease_busy")

        tick_res = director.tick_once(force_resource=True)
        self.assertTrue(tick_res["ok"])
        self.assertTrue(tick_res["results"])
        self.assertTrue(tick_res["results"][0]["deferred"])
        self.assertEqual(tick_res["results"][0]["reason"], "lease_busy")

    def test_L04_run_cycle_calls_observe_without_self_deadlock_or_early_release(self) -> None:
        """L04: run_cycle() calling observe_project() reuses lease_holder_id without self-deadlock or early release."""
        _create_mini_git_project(self.sf_root, "beta")
        missions = MissionEngine(self.db, self.guard, self.gov, sf_root=self.sf_root, run_external_tools=False)
        director = FactoryMetaDirector(
            self.db, self.guard, self.gov, self.wt, missions, sf_root=self.sf_root
        )
        director.get_or_create_profile("beta")
        director.set_director_config(enabled=True)

        # Acquire outer lease (simulating tick_once) and pass holder_id into run_cycle
        outer_holder = new_id("lease_outer")
        acq = self.db.acquire_execution_leases(
            ["global:heavy_slot", "project:beta"],
            holder_id=outer_holder,
            workload_kind="director_tick",
            project_slug="beta",
            ttl_seconds=300,
        )
        self.assertTrue(acq["acquired"])

        # Frontier is None -> run_cycle internally calls observe_project(lease_holder_id=outer_holder)
        res = director.run_cycle("beta", dry_run=True, force_resource=True, lease_holder_id=outer_holder)
        self.assertNotEqual(res.get("reason"), "lease_busy")
        # Outer lease MUST still be held (inner observe_project and run_cycle MUST NOT release caller's lease!)
        self.assertTrue(
            self.db.verify_execution_leases(["global:heavy_slot", "project:beta"], outer_holder)
        )
        self.db.release_execution_leases(["global:heavy_slot", "project:beta"], outer_holder)

    def test_L05_dual_daily_scout_paths_share_singleton_and_heavy_slot_lease(self) -> None:
        """L05: Concurrent Daily Scout calls via Director and Maintenance -> strictly one runs."""
        cp = ControlPlaneRuntime(sf_root=self.sf_root, storage_guard=self.guard, db=self.db, use_sandbox=False)
        cp.governor = self.gov
        cp.kaizen.governor = self.gov

        cp.scout.load_profiles_config = lambda: {  # type: ignore[method-assign]
            "policy": {},
            "profiles": [{"id": "p1", "slot_key": "web-perf-benchmark", "track": "direct_code", "queries": ["perf"]}],
        }
        entered = threading.Event()
        release_blocker = threading.Event()

        def slow_fetcher(_url: str) -> Any:
            entered.set()
            release_blocker.wait(timeout=5.0)
            return {"items": []}

        res_dir: dict[str, Any] = {}

        def _run_director_scout() -> None:
            res_dir["out"] = cp.scout.run_daily_scout(
                trigger_source="director_daily",
                dry_run=True,
                fetcher_fn=slow_fetcher,
            )

        t = threading.Thread(target=_run_director_scout, daemon=True)
        t.start()
        self.assertTrue(entered.wait(timeout=5.0), "First scout did not enter body")

        # Maintenance path attempts daily scout while Director path holds lease
        maint_res = cp.run_scheduled_daily_scout(
            trigger_source="scheduled_daily",
            force_resource=True,
            dry_run=True,
        )
        self.assertTrue(maint_res.get("deferred"))
        self.assertEqual(maint_res.get("reason"), "lease_busy")

        release_blocker.set()
        t.join(timeout=5.0)
        self.assertFalse(res_dir["out"].get("deferred", False))

    def test_L06_force_resource_never_bypasses_sqlite_lease(self) -> None:
        """L06: force_resource=True still respects busy SQLite execution lease."""
        _create_mini_git_project(self.sf_root, "gamma")
        self.db.acquire_execution_leases(
            ["global:heavy_slot", "project:gamma"],
            holder_id="holder_other",
            workload_kind="mission_cycle",
            project_slug="gamma",
            ttl_seconds=300,
        )
        missions = MissionEngine(self.db, self.guard, self.gov, sf_root=self.sf_root, run_external_tools=False)
        director = FactoryMetaDirector(self.db, self.guard, self.gov, self.wt, missions, sf_root=self.sf_root)
        director.get_or_create_profile("gamma")
        director.set_director_config(enabled=True)

        dir_res = director.run_cycle("gamma", force_resource=True, bypass_kill_switch=True)
        self.assertTrue(dir_res.get("deferred"))
        self.assertEqual(dir_res.get("reason"), "lease_busy")

        created = missions.create_mission(
            target_url="https://gamma-force.example/",
            auto_start=False,
        )
        mid = created["mission"]["id"]
        missions._update_mission(mid, status="running", current_phase="discovery_rea")
        m_res = missions.execute_cycle(mid, force_resource=True)
        self.assertTrue(m_res.get("deferred"))
        self.assertEqual(m_res.get("reason"), "lease_busy")

    def test_L07_L08_L09_L10_lease_ttl_boot_release_guard_and_heartbeat(self) -> None:
        """L07 (TTL reclaim), L08 (stale boot reclaim), L09 (holder_id release guard), L10 (heartbeat renewal)."""
        # L07: TTL expiry reclaim
        t_past = _add_seconds_iso(-10)
        self.db.acquire_execution_leases(
            ["global:heavy_slot"],
            holder_id="dead_worker",
            workload_kind="mission_cycle",
            ttl_seconds=2,
            now_iso=t_past,
        )
        r_reclaim = self.db.acquire_execution_leases(
            ["global:heavy_slot"],
            holder_id="new_worker",
            workload_kind="mission_cycle",
            ttl_seconds=60,
        )
        self.assertTrue(r_reclaim["acquired"])
        self.assertEqual(r_reclaim["reclaimed"][0]["reason"], "ttl_expired")

        # L09: Old worker tries to release lease now owned by new_worker -> 0 rows deleted
        deleted = self.db.release_execution_leases(["global:heavy_slot"], "dead_worker")
        self.assertEqual(deleted, 0)
        self.assertTrue(self.db.verify_execution_leases(["global:heavy_slot"], "new_worker"))

        # L08: Host restart (host_boot_id changed) -> old boot lease reclaimed immediately
        r_boot = self.db.acquire_execution_leases(
            ["global:heavy_slot"],
            holder_id="post_reboot_worker",
            workload_kind="mission_cycle",
            ttl_seconds=60,
            host_boot_id="new-boot-session-999",
        )
        self.assertTrue(r_boot["acquired"])
        self.assertEqual(r_boot["reclaimed"][0]["reason"], "stale_boot")
        self.db.release_execution_leases(["global:heavy_slot"], "post_reboot_worker")

        # L10: Long-running worker past TTL with active heartbeat -> NOT stolen!
        hb_holder = "hb_worker"
        self.assertTrue(
            self.db.acquire_execution_leases(
                ["global:heavy_slot"],
                holder_id=hb_holder,
                workload_kind="mission_cycle",
                ttl_seconds=0.45,
            )["acquired"]
        )
        hb = ExecutionLeaseHeartbeat(
            self.db,
            keys=["global:heavy_slot"],
            holder_id=hb_holder,
            ttl_seconds=0.45,
            interval_seconds=0.12,
        ).start()
        try:
            time.sleep(0.75)  # Longer than original 0.45s TTL
            self.assertGreaterEqual(hb.renew_count, 2)
            self.assertTrue(hb.is_valid())
            steal = self.db.acquire_execution_leases(
                ["global:heavy_slot"],
                holder_id="thief",
                workload_kind="director_cycle",
                ttl_seconds=30,
            )
            self.assertFalse(steal["acquired"])
            self.assertEqual(steal["reason"], "lease_busy")
        finally:
            hb.stop()
            self.db.release_execution_leases(["global:heavy_slot"], hb_holder)

    def test_L11_sqlite_error_fails_closed(self) -> None:
        """L11: SQLite error on lease acquisition -> fails closed, heavy workload does NOT run."""
        _create_mini_git_project(self.sf_root, "errproj")
        missions = MissionEngine(self.db, self.guard, self.gov, sf_root=self.sf_root, run_external_tools=False)
        director = FactoryMetaDirector(self.db, self.guard, self.gov, self.wt, missions, sf_root=self.sf_root)
        director.get_or_create_profile("errproj")
        director.set_director_config(enabled=True)

        orig_acq = self.db.acquire_execution_leases

        def boom(*_a: Any, **_kw: Any) -> dict[str, Any]:
            raise sqlite3.OperationalError("simulated disk/sqlite lock failure")

        self.db.acquire_execution_leases = boom  # type: ignore[method-assign]
        try:
            res_obs = director.observe_project("errproj", run_checks=True)
            self.assertTrue(res_obs.get("deferred"))
            self.assertEqual(res_obs.get("reason"), "lease_error")

            res_cyc = director.run_cycle("errproj", force_resource=True, bypass_kill_switch=True)
            self.assertTrue(res_cyc.get("deferred"))
            self.assertEqual(res_cyc.get("reason"), "lease_error")

            scout = GitHubScoutEngine(self.db, self.guard, sf_root=self.sf_root)
            res_sc = scout.run_daily_scout(dry_run=True)
            self.assertTrue(res_sc.get("deferred"))
            self.assertEqual(res_sc.get("reason"), "lease_error")
        finally:
            self.db.acquire_execution_leases = orig_acq  # type: ignore[method-assign]

    # ── B. Long-Horizon Mission (M01–M10) ─────────────────────────────────────

    def _seed_mission_row(
        self,
        engine: MissionEngine,
        slug: str,
        *,
        status: str = "running",
        phase: str = "build_loop",
        deadline_at: str | None = None,
        next_eligible_at: str | None = None,
        last_dispatched_at: str | None = None,
    ) -> str:
        ws = _create_mini_git_project(self.sf_root, slug)
        mid = new_id("mis")
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO missions(
                    id, playbook_key, title, target_url, resolved_url, project_slug, workspace_path,
                    status, current_phase, deadline_at, last_dispatched_at, next_eligible_at,
                    created_at, updated_at
                ) VALUES (?, 'website-reverse-engineer', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    mid,
                    f"Mission {slug}",
                    f"https://{slug}.example/",
                    f"https://{slug}.example/",
                    slug,
                    str(ws),
                    status,
                    phase,
                    deadline_at,
                    last_dispatched_at,
                    next_eligible_at,
                    now,
                    now,
                ),
            )
        return mid

    def test_M01_M02_fairness_12_missions_and_restart_order(self) -> None:
        """M01: 12 continuously eligible missions all get turn 1 before #1 gets turn 2; M02: order survives restart."""
        engine = MissionEngine(self.db, self.guard, self.gov, sf_root=self.sf_root, run_external_tools=False)
        mids = [self._seed_mission_row(engine, f"fair-{i:02d}") for i in range(12)]

        dispatched: list[str] = []
        orig_exec = engine.execute_cycle

        def fake_exec(mid: str, **kw: Any) -> dict[str, Any]:
            dispatched.append(mid)
            # Release lease if handed off
            if kw.get("release_lease") and kw.get("lease_holder_id"):
                d = engine.get_mission_detail(mid)
                assert d is not None
                self.db.release_execution_leases(engine._mission_lease_keys(d["mission"]), kw["lease_holder_id"])
            return {"ok": True, "phase": "build_loop"}

        engine.execute_cycle = fake_exec  # type: ignore[method-assign]

        # First 6 ticks before simulated Control Plane restart
        base_t = 100
        for idx in range(6):
            t_iso = _add_seconds_iso(base_t + idx * 5)
            r = engine.scheduler_tick(now_iso=t_iso, async_dispatch=False, force_resource=True)
            self.assertTrue(r["dispatched"])

        # Simulate Control Plane restart: brand new MissionEngine instance over same SQLite DB
        engine2 = MissionEngine(self.db, self.guard, self.gov, sf_root=self.sf_root, run_external_tools=False)

        def fake_exec2(mid: str, **kw: Any) -> dict[str, Any]:
            dispatched.append(mid)
            if kw.get("release_lease") and kw.get("lease_holder_id"):
                d = engine2.get_mission_detail(mid)
                assert d is not None
                self.db.release_execution_leases(engine2._mission_lease_keys(d["mission"]), kw["lease_holder_id"])
            return {"ok": True, "phase": "build_loop"}

        engine2.execute_cycle = fake_exec2  # type: ignore[method-assign]

        for idx in range(6, 13):
            t_iso = _add_seconds_iso(base_t + idx * 5)
            r = engine2.scheduler_tick(now_iso=t_iso, async_dispatch=False, force_resource=True)
            self.assertTrue(r["dispatched"])

        # M01 + M02: First 12 dispatches MUST cover all 12 distinct missions; 13th wraps back to first!
        self.assertEqual(len(set(dispatched[:12])), 12, f"Starvation detected: {dispatched[:12]}")
        self.assertEqual(dispatched[12], dispatched[0])
        engine.execute_cycle = orig_exec  # type: ignore[method-assign]

    def test_M03_M04_M05_M09_backoff_deadline_lease_busy_and_paused_skip(self) -> None:
        """M03 (persistent backoff across restart), M04 (deadline beats backoff), M05 (no last_dispatched_at on busy), M09 (paused/cancelled never run)."""
        engine = MissionEngine(self.db, self.guard, self.gov, sf_root=self.sf_root, run_external_tools=False)
        future_backoff = _add_seconds_iso(300)
        past_deadline = _add_seconds_iso(-60)

        m_backoff = self._seed_mission_row(engine, "m-backoff", next_eligible_at=future_backoff)
        m_expired_in_backoff = self._seed_mission_row(
            engine, "m-expired", deadline_at=past_deadline, next_eligible_at=future_backoff
        )
        m_paused = self._seed_mission_row(engine, "m-paused", status="paused")
        m_cancelled = self._seed_mission_row(engine, "m-cancelled", status="cancelled")

        # Restart into fresh MissionEngine instance with only SQLite state
        engine2 = MissionEngine(self.db, self.guard, self.gov, sf_root=self.sf_root, run_external_tools=False)
        tick1 = engine2.scheduler_tick(async_dispatch=False, force_resource=True)
        # M04: m_expired_in_backoff MUST be paused for deadline even though it was in backoff!
        self.assertIn(m_expired_in_backoff, tick1["expired_ids"])
        self.assertEqual(engine2.get_mission_detail(m_expired_in_backoff)["mission"]["status"], "paused")
        # M03 & M09: m_backoff is still in backoff, paused/cancelled are skipped -> nothing dispatched
        self.assertFalse(tick1["dispatched"])
        self.assertEqual(engine2.get_mission_detail(m_paused)["mission"]["status"], "paused")
        self.assertEqual(engine2.get_mission_detail(m_cancelled)["mission"]["status"], "cancelled")

        # M05: Ready mission when global:heavy_slot is busy -> last_dispatched_at MUST remain NULL
        m_ready = self._seed_mission_row(engine2, "m-ready")
        self.db.acquire_execution_leases(["global:heavy_slot"], holder_id="busy_other", workload_kind="director_cycle", ttl_seconds=120)
        tick2 = engine2.scheduler_tick(async_dispatch=False, force_resource=True)
        self.assertFalse(tick2["dispatched"])
        self.assertEqual(tick2["reason"], "lease_busy")
        self.assertIsNone(engine2.get_mission_detail(m_ready)["mission"]["last_dispatched_at"])
        self.db.release_execution_leases(["global:heavy_slot"], "busy_other")

    def test_M06_M07_M08_consensus_review_scheduler_and_partial_vote_recovery(self) -> None:
        """M06 (scheduler picks consensus_review), M07 (restart at consensus_gate allocates 0 new iterations & 0 builds), M08 (preserves partial votes)."""
        vote_calls: list[str] = []
        build_calls: list[str] = []

        def fake_gw(adapter_id: str, prompt: str, **kw: Any) -> dict[str, Any]:
            if "biểu quyết" in prompt:
                vote_calls.append(prompt[:40])
                return {"ok": True, "reply": '```json\n{"vote": "approve", "confidence_pct": 95, "rationale": "Verified"}\n```', "usage": {"total_tokens": 20}}
            build_calls.append("build")
            return {"ok": True, "reply": '```json\n{"work_summary": "built"}\n```', "usage": {"total_tokens": 20}}

        engine = MissionEngine(
            self.db, self.guard, self.gov, sf_root=self.sf_root,
            gateway_executor=fake_gw, run_external_tools=False,
        )
        mid = self._seed_mission_row(engine, "cons-rec", status="consensus_review", phase="consensus_gate")
        detail0 = engine.get_mission_detail(mid)
        assert detail0 is not None
        ws = Path(detail0["mission"]["workspace_path"])
        locked_fp = compute_delivery_fingerprint(ws)

        # Seed agents & iteration #1 & 2 partial votes already saved before restart
        now = utc_now_iso()
        iter_id = new_id("mit")
        with self.db.transaction() as conn:
            for rk, dn, dept, wt in [
                ("ceo", "CEO", "executive", 1.0),
                ("team_lead", "Lead", "leadership", 1.0),
                ("ux_parity_critic", "UX Critic", "verification", 1.5),
                ("qa_e2e_engineer", "QA", "verification", 1.5),
            ]:
                aid = new_id("mag")
                conn.execute(
                    """
                    INSERT INTO mission_agents(id, mission_id, role_key, display_name, department, model_gateway, voting_weight, can_vote, status, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, 'agy_local', ?, 1, 'active', ?, ?)
                    """,
                    (aid, mid, rk, dn, dept, wt, now, now),
                )
            conn.execute(
                """
                INSERT INTO mission_iterations(id, mission_id, iteration_number, phase, objective, status, started_at)
                VALUES (?, ?, 1, 'build_loop', 'Iter 1', 'voting', ?)
                """,
                (iter_id, mid, now),
            )
            # Pre-seed 2 partial votes (ceo + team_lead) from before crash
            ceo_id = conn.execute("SELECT id FROM mission_agents WHERE mission_id=? AND role_key='ceo'", (mid,)).fetchone()["id"]
            lead_id = conn.execute("SELECT id FROM mission_agents WHERE mission_id=? AND role_key='team_lead'", (mid,)).fetchone()["id"]
            for aid, rk in [(ceo_id, "ceo"), (lead_id, "team_lead")]:
                conn.execute(
                    """
                    INSERT INTO mission_consensus_votes(
                        id, mission_id, iteration_id, proposal_type, proposal_summary,
                        agent_id, agent_role, model_gateway, vote, confidence_pct, weight, rationale, findings_json, created_at
                    ) VALUES (?, ?, ?, 'release_99_gate', 'Iter 1', ?, ?, 'agy_local', 'approve', 95.0, 1.0, 'Saved pre-crash', '[]', ?)
                    """,
                    (new_id("mvote"), mid, iter_id, aid, rk, now),
                )

        pending_state = {
            "iteration_id": iter_id,
            "iteration_number": 1,
            "proposal_type": "release_99_gate",
            "proposal_summary": "Iter 1 release candidate",
            "evidence_snapshot": {"clean_room_passed": True, "overall_parity_pct": 100.0},
            "delivery_fingerprint": locked_fp,
            "critic_eval": {
                "functional_parity_pct": 100.0,
                "ux_parity_pct": 100.0,
                "overall_parity_pct": 100.0,
                "visual_diff_desktop": 100.0,
                "visual_diff_mobile": 100.0,
                "e2e_passed": 4,
                "e2e_total": 4,
                "blocking_defects": [],
                "residual_notes": [],
            },
            "ws_evidence": {"has_package_json": False, "has_node_modules": False, "build_status": "not_run", "typecheck_status": "not_run", "unit_test_status": "not_run"},
            "clean_room": {"passed": True, "violations": []},
            "reality_audit": {"passed": True, "missing_capabilities": [], "findings": []},
            "ob_stats": {"total": 0, "verified": 0, "verified_pct": 100.0},
            "func_pct": 100.0,
            "ux_pct": 100.0,
            "overall_pct": 100.0,
            "rea_cov": 100.0,
            "vis_desk": 100.0,
            "vis_mob": 100.0,
            "e2e_passed": 4,
            "e2e_total": 4,
            "clean_ok": True,
            "reality_ok": True,
            "blocking_defects": [],
            "residual_notes": [],
            "gaps": [],
            "is_release_candidate": True,
            "commit_sha": locked_fp["git_head"],
            "iter_tokens_before": 0,
            "prev_overall": 0.0,
            "target_parity": 99.0,
        }
        engine._update_mission(
            mid,
            iteration_count=1,
            status="consensus_review",
            current_phase="consensus_gate",
            pending_consensus_json=pending_state,
            delivery_fingerprint_json=locked_fp,
        )

        # Restart into brand-new engine -> scheduler_tick MUST pick consensus_review (M06)
        engine_restarted = MissionEngine(
            self.db, self.guard, self.gov, sf_root=self.sf_root,
            gateway_executor=fake_gw, run_external_tools=False,
        )
        tick = engine_restarted.scheduler_tick(async_dispatch=False, force_resource=True)
        self.assertTrue(tick["dispatched"], f"Scheduler missed consensus_review: {tick}")
        self.assertEqual(tick["mission_id"], mid)
        cyc = tick["cycle_result"]
        self.assertTrue(cyc.get("resumed_consensus"))
        # M07: NO new iteration created, NO builder invoked!
        self.assertEqual(len(build_calls), 0)
        final_detail = engine_restarted.get_mission_detail(mid)
        assert final_detail is not None
        self.assertEqual(final_detail["mission"]["iteration_count"], 1)
        self.assertEqual(len(final_detail["iterations"]), 1)
        # M08: Only the 2 remaining voters were called (2 saved pre-crash votes preserved!)
        self.assertEqual(len(vote_calls), 2, f"Expected only 2 remaining votes, got {len(vote_calls)}")
        self.assertEqual(final_detail["mission"]["status"], "completed")

    def test_M10_director_yields_to_active_mission_on_same_project(self) -> None:
        """M10: Active mission exists on project -> Director defers without competing."""
        missions = MissionEngine(self.db, self.guard, self.gov, sf_root=self.sf_root, run_external_tools=False)
        self._seed_mission_row(missions, "shared-proj", status="running", phase="build_loop")
        director = FactoryMetaDirector(self.db, self.guard, self.gov, self.wt, missions, sf_root=self.sf_root)
        director.get_or_create_profile("shared-proj")
        director.set_director_config(enabled=True)

        rc = director.run_cycle("shared-proj", force_resource=True, bypass_kill_switch=True)
        self.assertTrue(rc.get("deferred"))
        self.assertEqual(rc.get("reason"), "active_mission_in_progress")

        tk = director.tick_once(force_resource=True)
        self.assertEqual(tk["results"][0]["reason"], "active_mission_in_progress")

    def test_flow_parallel_slots_exclude_only_conflicting_projects(self) -> None:
        engine = MissionEngine(self.db, self.guard, self.gov, sf_root=self.sf_root, run_external_tools=False)
        director = FactoryMetaDirector(self.db, self.guard, self.gov, self.wt, engine, sf_root=self.sf_root)
        claim = director._acquire_or_verify_director_cycle_lease
        holder, _, keys, _ = claim("alpha", max_parallel_cycles=2)
        self.assertTrue(holder)
        self.assertTrue(director._verify_director_lease_held("alpha", holder))
        self.assertFalse(director._verify_director_lease_held("beta", holder))
        second, _, other_keys, _ = claim("alpha", max_parallel_cycles=2)
        self.assertTrue(second)
        self.assertNotEqual(keys, other_keys)
        self.assertFalse(director._acquire_or_verify_director_lease("alpha", workload_kind="director_observe")[0])
        self._seed_mission_row(engine, "alpha")
        beta = self._seed_mission_row(engine, "beta")
        with mock.patch.object(engine, "_step_improvement_iteration", return_value={"ok": True}):
            result = engine.scheduler_tick(async_dispatch=False, force_resource=True)
        self.assertEqual(result["mission_id"], beta)
        self.assertEqual({r["holder_id"] for r in self.db.list_execution_leases()}, {holder, second})

    def test_flow_pause_during_dispatch_releases_both_leases(self) -> None:
        engine = MissionEngine(self.db, self.guard, self.gov, sf_root=self.sf_root, run_external_tools=False)
        mid = self._seed_mission_row(engine, "race")
        original = engine.execute_cycle

        def pause_before_start(mid, **kwargs):
            engine.pause_mission(mid)
            return original(mid, **kwargs)

        with mock.patch.object(engine, "execute_cycle", side_effect=pause_before_start):
            result = engine.scheduler_tick(async_dispatch=False, force_resource=True)
        self.assertTrue(result["cycle_result"]["skipped"])
        self.assertEqual(self.db.list_execution_leases(), [])

    def test_flow_failed_worker_launch_does_not_consume_turn(self) -> None:
        engine = MissionEngine(self.db, self.guard, self.gov, sf_root=self.sf_root, run_external_tools=False)
        mid = self._seed_mission_row(engine, "launch")
        with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("no threads")):
            with self.assertRaisesRegex(RuntimeError, "no threads"):
                engine.scheduler_tick(force_resource=True)
        self.assertEqual(self.db.list_execution_leases(), [])
        self.assertNotIn(mid, engine._active_workers)
        self.assertIsNone(engine.get_mission_detail(mid)["mission"]["last_dispatched_at"])

    def test_flow_heartbeat_start_failure_releases_owned_leases(self) -> None:
        engine = MissionEngine(self.db, self.guard, self.gov, sf_root=self.sf_root, run_external_tools=False)
        mid = self._seed_mission_row(engine, "heartbeat")
        director = FactoryMetaDirector(self.db, self.guard, self.gov, self.wt, engine, sf_root=self.sf_root)
        with mock.patch.object(ExecutionLeaseHeartbeat, "start", side_effect=RuntimeError("no heartbeat")):
            self.assertEqual(engine.execute_cycle(mid, force_resource=True)["reason"], "lease_error")
            self.assertEqual(self.db.list_execution_leases(), [])
            scout = GitHubScoutEngine(self.db, self.guard, sf_root=self.sf_root)
            self.assertEqual(scout.run_daily_scout(dry_run=True)["reason"], "lease_error")
            self.assertEqual(self.db.list_execution_leases(), [])
            engine.pause_mission(mid)
            for method in (director.observe_project, director.run_cycle):
                kwargs = {} if method == director.observe_project else {"bypass_kill_switch": True, "force_resource": True}
                with self.assertRaisesRegex(RuntimeError, "no heartbeat"):
                    method("heartbeat", **kwargs)
                self.assertEqual(self.db.list_execution_leases(), [])

    def test_flow_stale_candidate_cannot_erase_new_backoff(self) -> None:
        engine = MissionEngine(self.db, self.guard, self.gov, sf_root=self.sf_root, run_external_tools=False)
        mid = self._seed_mission_row(engine, "stale")
        later = _add_seconds_iso(900)
        acquire = self.db.acquire_execution_leases

        def delayed_claim(*args, **kwargs):
            engine._update_mission(mid, next_eligible_at=later)
            return acquire(*args, **kwargs)

        with mock.patch.object(self.db, "acquire_execution_leases", side_effect=delayed_claim), \
                mock.patch.object(engine, "_step_improvement_iteration") as step:
            self.assertFalse(engine.scheduler_tick(async_dispatch=False, force_resource=True)["dispatched"])
            step.assert_not_called()
        mission = engine.get_mission_detail(mid)["mission"]
        self.assertEqual(mission["next_eligible_at"], later)
        self.assertIsNone(mission["last_dispatched_at"])
        self.assertEqual(self.db.list_execution_leases(), [])

    def test_flow_resume_and_reopen_expired_mission(self) -> None:
        engine = MissionEngine(self.db, self.guard, self.gov, sf_root=self.sf_root, run_external_tools=False)
        mid = self._seed_mission_row(engine, "expired", status="paused", deadline_at=_add_seconds_iso(-60))
        resumed = engine.resume_mission(mid, auto_step=False)["mission"]
        self.assertGreater(resumed["deadline_at"], utc_now_iso())
        engine._update_mission(mid, status="completed", deadline_at=_add_seconds_iso(-10),
                               iteration_count=120, max_iterations=120, next_eligible_at=_add_seconds_iso(900))
        reopened = engine.reopen_for_feedback(mid, auto_step=False)["mission"]
        self.assertGreater(reopened["deadline_at"], utc_now_iso())
        self.assertEqual(reopened["max_iterations"], 160)
        self.assertIsNone(reopened["next_eligible_at"])
        with mock.patch.object(engine, "_step_improvement_iteration", return_value={"ok": True}):
            self.assertTrue(engine.scheduler_tick(async_dispatch=False, force_resource=True)["dispatched"])

    def test_flow_deploy_waits_for_sync_mission_and_blocks_new_work(self) -> None:
        engine = MissionEngine(self.db, self.guard, self.gov, sf_root=self.sf_root, run_external_tools=False)
        director = FactoryMetaDirector(self.db, self.guard, self.gov, self.wt, engine, sf_root=self.sf_root)
        engine.deploy_coord = director.deploy_coord
        mid = self._seed_mission_row(engine, "sync")
        self._seed_mission_row(engine, "other", status="paused")
        director._deploy_fn = mock.Mock(return_value={"ok": True})

        def sync_phase(*args, **kwargs):
            self.assertEqual(director._collect_active_deploy_parties()["mission_engine"], 1)
            director._queue_factory_auto_deploy(merged_sha="abc", cycle_id="one", title="Test")
            self.assertFalse(director._maybe_trigger_factory_auto_deploy()["triggered"])
            self.assertFalse(director.trigger_async_cycle("other"))
            self.assertFalse(engine.trigger_async_cycle(mid))
            self.assertEqual(director.run_cycle("other", bypass_kill_switch=True, force_resource=True)["reason"],
                             "draining_for_coordinated_deploy")
            return {"ok": True}

        with mock.patch.object(engine, "_step_improvement_iteration", side_effect=sync_phase):
            self.assertTrue(engine.execute_cycle(mid, force_resource=True)["ok"])
        director._deploy_fn.assert_called_once()
        self.assertFalse(engine.deploy_coord.is_draining())

    def test_flow_only_completed_websites_are_auto_enrolled(self) -> None:
        engine = MissionEngine(self.db, self.guard, self.gov, sf_root=self.sf_root, run_external_tools=False)
        director = FactoryMetaDirector(self.db, self.guard, self.gov, self.wt, engine, sf_root=self.sf_root)
        for status in ("running", "paused", "awaiting_resources", "failed", "cancelled", "completed"):
            self._seed_mission_row(engine, f"web-{status}", status=status)
        with mock.patch("control_plane.autonomous_director._ensure_project_git_repo") as init_git:
            self.assertEqual(director._enroll_long_term_website_projects(), ["web-completed"])
            init_git.assert_not_called()
        self.assertEqual(director.get_or_create_profile("web-completed")["reference_urls"],
                         ["https://web-completed.example/"])

    def test_flow_terminal_mission_cannot_restart_via_preflight(self) -> None:
        engine = MissionEngine(self.db, self.guard, self.gov, sf_root=self.sf_root, run_external_tools=False)
        mid = self._seed_mission_row(engine, "terminal", status="completed")
        with mock.patch("control_plane.mission_engine.run_website_preflight") as probe:
            with self.assertRaisesRegex(ValueError, "completed"):
                engine._run_preflight_phase(mid)
            probe.assert_not_called()
        self.assertFalse(engine.trigger_async_cycle(mid))

    def test_flow_feedback_cannot_bypass_preflight_or_restart_cancelled_work(self) -> None:
        engine = MissionEngine(self.db, self.guard, self.gov, sf_root=self.sf_root, run_external_tools=False)
        for status in ("cancelled", "running", "awaiting_resources", "paused"):
            with self.subTest(status=status):
                mid = self._seed_mission_row(engine, "early-" + status, status=status, phase="preflight")
                with self.assertRaises(ValueError):
                    engine.reopen_for_feedback(mid, auto_step=False)
                self.assertEqual(engine.get_mission_detail(mid)["mission"]["status"], status)
        self.assertEqual(self.db.list_execution_leases(), [])

    def test_flow_operator_actions_cannot_overlap_a_director_slot(self) -> None:
        engine = MissionEngine(self.db, self.guard, self.gov, sf_root=self.sf_root, run_external_tools=False)
        mid = self._seed_mission_row(engine, "occupied")
        director = FactoryMetaDirector(self.db, self.guard, self.gov, self.wt, engine, sf_root=self.sf_root)
        holder, _, keys, _ = director._acquire_or_verify_director_cycle_lease("occupied", max_parallel_cycles=2)
        self.assertTrue(holder)
        with self.assertRaisesRegex(ValueError, "busy"):
            engine.run_blackbox_login(mid)
        engine._update_mission(mid, status="completed")
        with self.assertRaisesRegex(ValueError, "busy"):
            engine.reopen_for_feedback(mid, auto_step=False)
        self.assertEqual(engine.get_mission_detail(mid)["mission"]["status"], "completed")
        self.db.release_execution_leases(keys, holder)

    def test_flow_failed_ceo_turn_retries_before_architecture(self) -> None:
        engine = MissionEngine(self.db, self.guard, self.gov, sf_root=self.sf_root, run_external_tools=False)
        mid = self._seed_mission_row(engine, "ceo-retry", phase="org_bootstrap")
        with mock.patch.object(engine, "_invoke_agent_role", side_effect=[
            {"ok": False, "error": "timeout"},
            {"ok": True, "parsed": {"ceo_brief": "Recovered", "custom_roles": []}},
        ]):
            attempt = engine.execute_cycle(mid, force_resource=True)
            self.assertEqual(attempt.get("reason"), "transient_failure")
            row = engine.get_mission_detail(mid)["mission"]
            self.assertEqual(row["current_phase"], "org_bootstrap")
            self.assertGreater(row["next_eligible_at"], utc_now_iso())
            self.assertEqual(row["iteration_count"], 0)
            self.assertNotIn("ceo_brief", row["summary"])
            result = engine.execute_cycle(mid, force_resource=True)
        row = result["detail"]["mission"]
        self.assertEqual(row["current_phase"], "architecture_spec")
        self.assertEqual(row["summary"]["ceo_brief"], "Recovered")
        self.assertFalse(row["last_error"])
        self.assertIsNone(row["next_eligible_at"])
        self.assertEqual(self.db.list_execution_leases(), [])

    def test_flow_failed_spec_invocation_cannot_advance_to_build(self) -> None:
        engine = MissionEngine(self.db, self.guard, self.gov, sf_root=self.sf_root, run_external_tools=False)
        mid = self._seed_mission_row(engine, "spec-failure", phase="architecture_spec")
        engine.spawn_agent_role(mid, {"role_key": "team_lead", "model_name": "test"})
        with (mock.patch.object(engine, "_invoke_agent_role", return_value={"ok": False, "error": "timeout"}),
              mock.patch.object(engine, "_run_consensus_council") as council):
            result = engine.execute_cycle(mid, force_resource=True)
            council.assert_not_called()
        self.assertTrue(result["deferred"])
        row = engine.get_mission_detail(mid)["mission"]
        self.assertEqual(row["current_phase"], "architecture_spec")
        self.assertGreater(row["next_eligible_at"], utc_now_iso())

    def test_flow_initial_preflight_is_not_a_schedulable_second_turn(self) -> None:
        observed = []
        engine = MissionEngine(self.db, self.guard, self.gov, sf_root=self.sf_root, run_external_tools=False)

        def probe(url):
            with mock.patch.object(engine, "execute_cycle", return_value={"ok": True}):
                observed.append(engine.scheduler_tick(async_dispatch=False, force_resource=True)["dispatched"])
            return {"ok": True, "status_code": 200, "final_url": url, "html": "<html>Example</html>", "error": ""}

        engine._http_probe = probe
        detail = engine.create_mission(target_url="https://offline.example/", auto_start=False)
        self.assertTrue(observed)
        self.assertFalse(any(observed))
        self.assertEqual(detail["mission"]["status"], "running")
        self.assertEqual(self.db.list_execution_leases(), [])

    def test_flow_factory_tick_mines_signals_once(self) -> None:
        director = FactoryMetaDirector(self.db, self.guard, self.gov, self.wt, sf_root=self.sf_root)
        (self.sf_root / ".git").mkdir()
        director.set_director_config(enabled=True, focus_mode="factory_only")
        with (mock.patch.object(director, "_list_verified_gateways", return_value=[{"adapter_id": "fake"}]),
              mock.patch.object(director, "get_factory_signal_digest", return_value={}) as digest,
              mock.patch("control_plane.autonomous_director.run_factory_multi_agent_self_audit",
                         return_value={"ok": True}) as audit,
              mock.patch("control_plane.autonomous_director.synthesize_factory_opportunities", return_value=[]) as synth,
              mock.patch("control_plane.autonomous_director.run_3d_benchmark",
                         return_value={"metrics": {}, "details": {}}),
              mock.patch("control_plane.autonomous_director.discover_opportunities", return_value=[])):
            result = director.tick_once(force_resource=True, spawn_parallel=True)
            self.assertTrue(result["factory_self_audit"]["ok"])
            self.assertFalse(any("error" in entry for entry in result["results"]))
            audit.assert_called_once()
            digest.assert_called_once()
            synth.assert_called_once()

    def test_flow_deploy_counts_leases_from_other_processes(self) -> None:
        director = FactoryMetaDirector(self.db, self.guard, self.gov, self.wt, sf_root=self.sf_root)
        self.db.acquire_execution_leases(["global:heavy_slot", "project:alpha"], "m", "mission_scheduler", "alpha")
        director._acquire_or_verify_director_cycle_lease("beta", max_parallel_cycles=2)
        counts = director._collect_active_deploy_parties()
        self.assertEqual(counts["mission_engine"], 1)
        self.assertEqual(counts["kaizen_director"], 1)

    def test_flow_concurrent_self_audit_is_skipped_and_releases_on_error(self) -> None:
        director = FactoryMetaDirector(self.db, self.guard, self.gov, self.wt, sf_root=self.sf_root)
        key = "singleton:factory_self_audit"
        self.db.acquire_execution_leases([key], "other", "factory_self_audit", "factory")
        with mock.patch("control_plane.autonomous_director.run_factory_multi_agent_self_audit",
                        side_effect=RuntimeError("audit interrupted")) as audit:
            self.assertTrue(director.run_factory_self_audit(force=True)["skipped"])
            audit.assert_not_called()
            self.db.release_execution_leases([key], "other")
            with self.assertRaisesRegex(RuntimeError, "audit interrupted"):
                director.run_factory_self_audit(force=True)
            self.assertEqual(self.db.list_execution_leases(), [])

    def test_flow_runtime_waits_for_initialization_before_reading_cooldowns(self) -> None:
        with mock.patch.object(self.db, "connection", wraps=self.db.connection) as connect:
            cp = ControlPlaneRuntime(sf_root=self.sf_root, storage_guard=self.guard, db=self.db, use_sandbox=False)
            connect.assert_not_called()
        with self.db.transaction() as conn:
            conn.execute("""INSERT INTO gateway_cooldowns(scope, adapter_id, expires_at, updated_at)
                            VALUES ('gateway', 'codex_local', ?, ?)""", (_add_seconds_iso(900), utc_now_iso()))
        try:
            cp.ensure_initialized()
            self.assertFalse(cp.missions.gateway_quota_status()["healthy"])
        finally:
            cp.shutdown()

    def test_flow_critic_type_error_is_not_retried(self) -> None:
        director = FactoryMetaDirector(self.db, self.guard, self.gov, self.wt, sf_root=self.sf_root)
        invoker = mock.Mock(side_effect=TypeError("internal error after the request"))
        args = {"critic_agent": {"model_gateway": "codex_local"},
                "invoke_kwargs": {"revision_round": 2, "verification_receipt": {}, "debate_history": []}}
        with self.assertRaisesRegex(TypeError, "internal error"):
            director._invoke_critic_with_quota_failover(invoker=invoker, **args)
        invoker.assert_called_once()

        def legacy(*, critic_agent, revision_round):
            return {"ok": True, "parsed": {"vote": "approve", "round": revision_round}}

        result = director._invoke_critic_with_quota_failover(invoker=legacy, **args)
        self.assertEqual(result["parsed"]["round"], 2)

    def test_flow_critic_does_not_call_a_cooled_gateway(self) -> None:
        director = FactoryMetaDirector(self.db, self.guard, self.gov, self.wt, sf_root=self.sf_root)
        director._record_critic_gateway_cooldown("codex_local", "out of credits")
        invoker = mock.Mock(return_value={"ok": False})
        result = director._invoke_critic_with_quota_failover(
            invoker=invoker, critic_agent={"model_gateway": "codex_local"}, invoke_kwargs={},
        )
        invoker.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertEqual(result["tokens_used"], 0)

    def test_flow_malformed_mission_votes_are_not_saved_as_approval(self) -> None:
        engine = MissionEngine(self.db, self.guard, self.gov, sf_root=self.sf_root, run_external_tools=False)
        mid = self._seed_mission_row(engine, "malformed")
        mission = engine.get_mission_detail(mid)["mission"]
        engine.spawn_agent_role(mid, {"role_key": "reviewer", "can_vote": True, "model_name": "test"})
        voter = engine.get_mission_detail(mid)["agents"][0]
        with (mock.patch.object(engine, "_select_council_voters", return_value=([voter], False)),
              mock.patch.object(engine, "_invoke_agent_role", return_value={"ok": True, "parsed": {"vote": "maybe"}})):
            result = engine._run_consensus_council(
                mission=mission, agents=[voter], iteration_id=None, iteration_number=0,
                proposal_type="org_plan", proposal_summary="plan", evidence_snapshot={},
            )
        self.assertTrue(result.get("transient_failure"))
        self.assertEqual(engine.get_mission_detail(mid)["consensus_votes"], [])

    def test_flow_cancelled_voter_cannot_leave_an_approved_partial_tally(self) -> None:
        engine = MissionEngine(self.db, self.guard, self.gov, sf_root=self.sf_root, run_external_tools=False)
        mid = self._seed_mission_row(engine, "cancelled-voter")
        for role in ("reviewer", "reviewer_two"):
            engine.spawn_agent_role(mid, {"role_key": role, "can_vote": True, "model_name": "test"})
        detail = engine.get_mission_detail(mid)
        def cast(**kwargs):
            if kwargs["agent"]["role_key"] == "reviewer":
                return {"ok": True, "parsed": {"vote": "approve"}}
            return {"ok": False, "cancelled": True}

        with (mock.patch.object(engine, "_select_council_voters", return_value=(detail["agents"], False)),
              mock.patch.object(engine, "_invoke_agent_role", side_effect=cast)):
            result = engine._run_consensus_council(
                mission=detail["mission"], agents=detail["agents"], iteration_id=None, iteration_number=0,
                proposal_type="org_plan", proposal_summary="plan", evidence_snapshot={},
            )
        self.assertTrue(result.get("cancelled"))
        self.assertFalse(result["tally"]["passed"])
        self.assertEqual(len(result["votes"]), 1)

    def test_flow_mandatory_critic_requires_explicit_approval(self) -> None:
        director = FactoryMetaDirector(self.db, self.guard, self.gov, self.wt, sf_root=self.sf_root)
        mandatory = {"role_key": "astra_adversarial_analyst", "display_name": "Review", "can_vote": True,
                     "mandatory_for_major": True, "model_gateway": "codex_local", "voting_weight": 1}
        local = {"role_key": "pareto_critic", "display_name": "Local", "can_vote": True,
                 "model_gateway": "deterministic_local", "voting_weight": 10}
        for choice in (None, "unknown", "abstain", "reject", "approve"):
            with self.subTest(choice=choice):
                result = director._default_council_vote(
                    spawned_agents=[mandatory, local], immutable_guard={"ok": True},
                    pareto_verdict={"accepted": True}, diff_manifest={"files_changed_count": 1},
                    worktree_path=self.sf_root, opportunity={"project_slug": "factory"},
                    decision_impact={"is_major": True},
                    critic_invoke_fn=lambda **kwargs: {"ok": True, "parsed": {"vote": choice}},
                )
                self.assertEqual(result["approved"], choice == "approve")
                self.assertEqual(result["passed"], choice == "approve")

    # ── C. Website Quality Gate (W01–W10) ─────────────────────────────────────

    def _base_website_inputs(self, ws: Path) -> dict[str, Any]:
        art = ws / ".mission-artifacts"
        art.mkdir(parents=True, exist_ok=True)
        (art / "e2e-report.json").write_text('{"passed": true}', encoding="utf-8")
        fp = compute_delivery_fingerprint(ws)
        return {
            "mission": {
                "id": "mis_web",
                "target_parity_pct": 99.0,
                "resolved_url": "https://example.com/",
                "config": {
                    "strict_website_gates": True,
                    "acceptance_spec": {
                        "required_routes": ["/", "/pricing"],
                        "required_modals": ["CreateAlertModal"],
                        "required_interactions": ["open_create_alert_modal", "submit_cta"],
                        "required_viewports": ["desktop", "mobile"],
                        "required_artifacts": [".mission-artifacts/e2e-report.json"],
                        "requires_build": True,
                    },
                },
            },
            "workspace_path": ws,
            "obligations": [
                {"obligation_key": "route:/", "category": "route", "status": "verified"},
                {"obligation_key": "route:/pricing", "category": "route", "status": "verified"},
            ],
            "ws_evidence": {
                "has_package_json": True,
                "has_node_modules": True,
                "build_status": "pass",
                "typecheck_status": "pass",
                "unit_test_status": "pass",
                "is_web_frontend": True,
                "has_favicon_asset": True,
            },
            "clean_room": {"passed": True, "violations": []},
            "reality_audit": {"passed": True, "missing_capabilities": [], "findings": []},
            "critic_eval": {
                "functional_parity_pct": 100.0,
                "ux_parity_pct": 100.0,
                "overall_parity_pct": 100.0,
                "visual_diff_desktop": 99.5,
                "visual_diff_mobile": 99.2,
                "e2e_passed": 5,
                "e2e_total": 5,
                "blocking_defects": [],
                "route_results": {"/": "passed", "/pricing": "passed"},
                "interaction_results": {"open_create_alert_modal": "passed", "submit_cta": "passed"},
                "runtime_ok": True,
            },
            "consensus_passed": True,
            "delivery_fingerprint": fp,
            "verified_fingerprint": fp,
            "run_external_tools": True,
        }

    def test_W01_to_W10_website_acceptance_gates(self) -> None:
        """W01–W10: Every fake-100% failure case blocked; valid full-evidence case completes 100%."""
        ws = _create_mini_git_project(self.sf_root, "web-gates", with_build_script=True)
        (ws / "src" / "CreateAlertModal.tsx").write_text(
            "export function CreateAlertModal({ onSubmit }: any) { return <button onClick={() => onSubmit()}>Save</button>; }\n",
            encoding="utf-8",
        )

        # W10: Clean baseline -> completed_100 == True!
        base = self._base_website_inputs(ws)
        r10 = evaluate_website_acceptance_gates(**base)
        self.assertTrue(r10["acceptance"]["completed_100"], f"W10 failed: {r10['acceptance']['blocking_reasons']}")

        # W01: Missing required route
        w01 = self._base_website_inputs(ws)
        w01["critic_eval"]["route_results"]["/pricing"] = "404"
        r01 = evaluate_website_acceptance_gates(**w01)
        self.assertFalse(r01["acceptance"]["completed_100"])
        self.assertEqual(r01["acceptance"]["gates"]["G1_coverage"]["status"], "failed")

        # W02: CTA button with empty stub onClick={() => {}}
        (ws / "src" / "CtaStub.tsx").write_text(
            "export function Cta() { return <button onClick={() => {}}>Start</button>; }\n",
            encoding="utf-8",
        )
        r02 = evaluate_website_acceptance_gates(**self._base_website_inputs(ws))
        self.assertFalse(r02["acceptance"]["completed_100"])
        self.assertEqual(r02["acceptance"]["gates"]["G2_implementation"]["status"], "failed")
        (ws / "src" / "CtaStub.tsx").unlink()

        # W03: Required modal not implemented
        w03 = self._base_website_inputs(ws)
        w03["mission"]["config"]["acceptance_spec"]["required_modals"].append("ChartSettingsModal")
        r03 = evaluate_website_acceptance_gates(**w03)
        self.assertFalse(r03["acceptance"]["completed_100"])
        self.assertEqual(r03["acceptance"]["gates"]["G2_implementation"]["status"], "failed")

        # W04: Required build skipped
        w04 = self._base_website_inputs(ws)
        w04["ws_evidence"]["build_status"] = "skipped"
        r04 = evaluate_website_acceptance_gates(**w04)
        self.assertFalse(r04["acceptance"]["completed_100"])
        self.assertEqual(r04["acceptance"]["gates"]["G3_build"]["status"], "failed")

        # W05: Build failed even though AI scores 100%
        w05 = self._base_website_inputs(ws)
        w05["ws_evidence"]["build_status"] = "fail(1)"
        r05 = evaluate_website_acceptance_gates(**w05)
        self.assertFalse(r05["acceptance"]["completed_100"])
        self.assertEqual(r05["acceptance"]["gates"]["G3_build"]["status"], "failed")

        # W06: Visual 100% passed while interaction failed
        w06 = self._base_website_inputs(ws)
        w06["critic_eval"]["interaction_results"]["open_create_alert_modal"] = "failed"
        r06 = evaluate_website_acceptance_gates(**w06)
        self.assertFalse(r06["acceptance"]["completed_100"])
        self.assertEqual(r06["acceptance"]["gates"]["G5_interaction"]["status"], "failed")

        # W07: Desktop passed while required mobile broken
        w07 = self._base_website_inputs(ws)
        w07["critic_eval"]["visual_diff_mobile"] = 62.0
        r07 = evaluate_website_acceptance_gates(**w07)
        self.assertFalse(r07["acceptance"]["completed_100"])
        self.assertEqual(r07["acceptance"]["gates"]["G6_visual"]["status"], "failed")

        # W08: Missing required evidence artifact
        w08 = self._base_website_inputs(ws)
        w08["mission"]["config"]["acceptance_spec"]["required_artifacts"].append(".mission-artifacts/missing-shot.png")
        r08 = evaluate_website_acceptance_gates(**w08)
        self.assertFalse(r08["acceptance"]["completed_100"])
        self.assertEqual(r08["acceptance"]["gates"]["G7_evidence"]["status"], "failed")

        # W09: Council approves 100%, but stub remains in scope -> still NOT completed!
        w09 = self._base_website_inputs(ws)
        w09["consensus_passed"] = True
        w09["reality_audit"] = {"passed": False, "missing_capabilities": [{"key": "alert_modal"}], "findings": ["stub"]}
        r09 = evaluate_website_acceptance_gates(**w09)
        self.assertFalse(r09["acceptance"]["completed_100"])
        self.assertEqual(r09["acceptance"]["gates"]["G8_consensus"]["status"], "passed")
        self.assertEqual(r09["acceptance"]["gates"]["G2_implementation"]["status"], "failed")

        # W11: Legacy diff-scale visual_diff_* (4.76% / 3.2% diff) passes G6; large diff (0.0938 ratio or 7.5%) still FAILS!
        w11_pass = self._base_website_inputs(ws)
        w11_pass["critic_eval"]["visual_diff_desktop"] = 4.76
        w11_pass["critic_eval"]["visual_diff_mobile"] = 3.2
        r11_pass = evaluate_website_acceptance_gates(**w11_pass)
        self.assertTrue(r11_pass["acceptance"]["completed_100"], f"W11_pass failed: {r11_pass['acceptance']['blocking_reasons']}")
        self.assertEqual(r11_pass["acceptance"]["gates"]["G6_visual"]["status"], "passed")

        w11_fail = self._base_website_inputs(ws)
        w11_fail["critic_eval"]["visual_diff_desktop"] = 0.0938
        w11_fail["critic_eval"]["visual_diff_mobile"] = 7.5
        r11_fail = evaluate_website_acceptance_gates(**w11_fail)
        self.assertFalse(r11_fail["acceptance"]["completed_100"])
        self.assertEqual(r11_fail["acceptance"]["gates"]["G6_visual"]["status"], "failed")

    # ── D. Delivery Version Integrity (V01–V05) ───────────────────────────────

    def test_V01_to_V05_delivery_version_guard(self) -> None:
        """V01 (post-vote commit), V02 (uncommitted edit w/ same HEAD), V03 (restart at release_ready), V04 (governance drift), V05 (intact completes)."""
        ws = _create_mini_git_project(self.sf_root, "ver-guard")
        fp1 = compute_delivery_fingerprint(ws)
        fp1_again = compute_delivery_fingerprint(ws)
        self.assertTrue(fingerprints_match(fp1, fp1_again))

        # V02: Edit source file without committing (HEAD unchanged -> working_tree_hash changes!)
        (ws / "src" / "app.ts").write_text("export const x = 2;\n", encoding="utf-8")
        fp_dirty = compute_delivery_fingerprint(ws)
        self.assertEqual(fp1["git_head"], fp_dirty["git_head"])
        self.assertFalse(fingerprints_match(fp1, fp_dirty))

        # V01: Auto-commit changes git HEAD -> mismatch against fp1!
        git_bin = get_git_bin()
        env = dict(os.environ)
        subprocess.run([git_bin, "add", "-A"], cwd=str(ws), env=env, check=False)
        subprocess.run([git_bin, "commit", "-q", "-m", "post-vote commit"], cwd=str(ws), env=env, check=False)
        fp_committed = compute_delivery_fingerprint(ws)
        self.assertNotEqual(fp1["git_head"], fp_committed["git_head"])
        self.assertFalse(fingerprints_match(fp1, fp_committed))

        # V03 + V04 + V05 via MissionEngine._finalize_release_ready & _finalize_consensus_outcome
        engine = MissionEngine(self.db, self.guard, self.gov, sf_root=self.sf_root, run_external_tools=False)
        mid = self._seed_mission_row(engine, "ver-mission", status="running", phase="release_ready")
        m_ws = Path(engine.get_mission_detail(mid)["mission"]["workspace_path"])
        fp_ok = compute_delivery_fingerprint(m_ws)
        acc_ok = {
            "progress_pct": 100.0,
            "quality_score_pct": 100.0,
            "acceptance": {"completed_100": True, "passed": True},
        }
        engine._update_mission(
            mid,
            status="running",
            current_phase="release_ready",
            delivery_fingerprint_json=fp_ok,
            summary_json={"latest_consensus": {"passed": True, "score_pct": 100.0}, "acceptance_report": acc_ok},
        )

        # V04: Mutate governance file inside workspace before release_ready finalizes -> BLOCKED!
        (m_ws / "project-os").mkdir(parents=True, exist_ok=True)
        (m_ws / "project-os" / "current-state.md").write_text("# Mutated after vote\n", encoding="utf-8")
        res_v04 = engine.execute_cycle(mid, force_resource=True)
        self.assertFalse(res_v04.get("delivery_verified"))
        self.assertEqual(res_v04.get("reason"), "delivery_version_changed")
        self.assertEqual(engine.get_mission_detail(mid)["mission"]["status"], "running")
        self.assertEqual(engine.get_mission_detail(mid)["mission"]["current_phase"], "build_loop")

        # V03 + V05: Lock current clean fingerprint at release_ready -> completes cleanly without extra loop!
        fp_fresh = compute_delivery_fingerprint(m_ws)
        engine._update_mission(
            mid,
            status="running",
            current_phase="release_ready",
            delivery_fingerprint_json=fp_fresh,
            summary_json={"latest_consensus": {"passed": True, "score_pct": 100.0}, "acceptance_report": acc_ok},
        )
        res_v05 = engine.execute_cycle(mid, force_resource=True)
        self.assertTrue(res_v05.get("delivery_verified"))
        self.assertEqual(engine.get_mission_detail(mid)["mission"]["status"], "completed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
