#!/usr/bin/env python3
"""Checkpoint 1 Test Suite — Storage Guard, SQLite WAL, Migration 001 & Execution Locks.

Covers:
  - AC-01: WD_BLACK mount & 2-tier disk headroom (new_run vs finalize_or_cleanup, zero fallback)
  - AC-02: Idempotent Migration 001, WAL, foreign_keys=ON, synchronous=FULL, clean schema, online backup()
  - AC-05 + Condition #4: Multi-thread concurrent execution_locks (shared_read vs exclusive_write across
    multiple Work Items, mixed read/write storm, live vs dead lease reclamation)
  - AC-21: Stable projects_ref sync reusing scripts/factory_health.parse_factory_manifest (no duplication)
  - AC-23: Volume Identity Guard (UUID, Case-sensitive APFS, ismount, st_dev, symlink escape)
  - AC-24: Fail-closed DB path containment (refuses paths outside verified WD_BLACK volume)
"""

from __future__ import annotations

import os
import shutil
import subprocess
from functools import lru_cache
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import dataclass
from pathlib import Path

SF_ROOT = Path(__file__).resolve().parent.parent
if str(SF_ROOT / "dashboard") not in sys.path:
    sys.path.insert(0, str(SF_ROOT / "dashboard"))

from control_plane.contracts import (  # noqa: E402
    CompositeCursor,
    DiskHeadroomMode,
    DiskSpaceError,
    ExecutionStatus,
    InvalidStateTransitionError,
    LockConflictError,
    LockMode,
    VolumeIdentityError,
)
from control_plane.db import ControlPlaneDB  # noqa: E402
from control_plane.storage_guard import StorageGuard, StorageGuardConfig  # noqa: E402


@dataclass
class _FakeStat:
    st_dev: int


@dataclass
class _FakeUsage:
    total: int
    used: int
    free: int


@lru_cache(maxsize=1)
def _inside_benchmark_sandbox() -> bool:
    """macOS cannot start another Seatbelt profile inside a benchmark."""
    scratch = Path(os.environ.get("TMPDIR", "")).resolve()
    if not scratch.is_relative_to("/Volumes/WD_BLACK/System/Temp") or not scratch.name.startswith("sf_kb_sb_"):
        return False
    probe = subprocess.run(
        ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", "/usr/bin/true"],
        capture_output=True, timeout=5,
    )
    return probe.returncode != 0 and b"sandbox_apply: Operation not permitted" in probe.stderr


def _make_test_guard(
    root: Path,
    *,
    uuid: str = "TEST-UUID-1111",
    expected_uuid: str = "TEST-UUID-1111",
    fs_personality: str = "Case-sensitive APFS",
    mounted: bool = True,
    ismount: bool = True,
    vol_dev: int = 999999,
    root_dev: int = 111111,
    free_bytes: int = 500 * (1024 ** 3),
    read_only: bool = False,
    writable: bool = True,
) -> StorageGuard:
    vol_resolved = root.resolve()
    cfg = StorageGuardConfig(
        volume_root=vol_resolved,
        expected_volume_uuid=expected_uuid,
        state_dir=vol_resolved / "System" / "SoftwareFactory",
        runs_log_dir=vol_resolved / "System" / "Logs" / "sf-runs",
        review_snapshots_dir=vol_resolved / "System" / "Temp" / "sf-review-snapshots",
        worktrees_dir=vol_resolved / "System" / "Temp" / "sf-worktrees",
    )
    (vol_resolved / "System").mkdir(parents=True, exist_ok=True)

    def fake_diskutil(_p: Path) -> dict:
        return {
            "volume_name": "WD_BLACK",
            "volume_uuid": uuid,
            "filesystem_personality": fs_personality,
            "mount_point": str(vol_resolved),
            "mounted": mounted,
            "read_only": read_only,
        }

    def fake_ismount(p: Path) -> bool:
        return ismount and Path(p).resolve() == vol_resolved

    def fake_stat(p: Path) -> _FakeStat:
        pr = Path(p).resolve()
        if pr == Path("/"):
            return _FakeStat(st_dev=root_dev)
        try:
            pr.relative_to(vol_resolved)
            return _FakeStat(st_dev=vol_dev)
        except ValueError:
            return _FakeStat(st_dev=root_dev)

    def fake_usage(_p: Path) -> _FakeUsage:
        total = 2000 * (1024 ** 3)
        return _FakeUsage(total=total, used=total - free_bytes, free=free_bytes)

    def fake_access(_p: Path, _mode: int) -> bool:
        return writable

    return StorageGuard(
        cfg,
        diskutil_probe=fake_diskutil,
        ismount_fn=fake_ismount,
        stat_fn=fake_stat,
        disk_usage_fn=fake_usage,
        access_fn=fake_access,
    )


class TestStorageGuard(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_cp1_guard_")
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_ac23_volume_identity_happy_path_and_sentinel(self) -> None:
        guard = _make_test_guard(self.vol)
        ident = guard.ensure_runtime_dirs()
        self.assertEqual(ident.volume_uuid, "TEST-UUID-1111")
        self.assertEqual(ident.filesystem_personality, "Case-sensitive APFS")
        self.assertTrue(guard.config.sentinel_path.is_file())

    def test_ac23_rejects_unmounted_fake_directory(self) -> None:
        guard = _make_test_guard(self.vol, ismount=False)
        with self.assertRaises(VolumeIdentityError):
            guard.assert_volume_identity()

    def test_ac23_rejects_same_st_dev_as_root(self) -> None:
        guard = _make_test_guard(self.vol, vol_dev=111111, root_dev=111111)
        with self.assertRaises(VolumeIdentityError):
            guard.assert_volume_identity()

    def test_ac23_rejects_wrong_volume_uuid(self) -> None:
        guard = _make_test_guard(self.vol, uuid="WRONG-UUID", expected_uuid="TEST-UUID-1111")
        with self.assertRaises(VolumeIdentityError):
            guard.assert_volume_identity()

    def test_ac23_rejects_non_case_sensitive_apfs(self) -> None:
        guard = _make_test_guard(self.vol, fs_personality="APFS")
        with self.assertRaises(VolumeIdentityError):
            guard.assert_volume_identity()

    def test_ac23_rejects_symlink_escape_outside_volume(self) -> None:
        outside = Path(self._tmp.name) / "internal_ssd_leak"
        outside.mkdir()
        guard = _make_test_guard(self.vol)
        escape_link = self.vol / "System" / "escape"
        os.symlink(outside, escape_link)
        with self.assertRaises(VolumeIdentityError):
            guard.assert_volume_identity(escape_link / "factory.db")

    def test_ac01_two_tier_disk_headroom_and_no_fallback(self) -> None:
        # 2 GiB free: MUST block new_run (<10 GiB), MUST allow finalize_or_cleanup (>=256 MiB)
        guard_low = _make_test_guard(self.vol, free_bytes=2 * (1024 ** 3))
        with self.assertRaises(DiskSpaceError):
            guard_low.assert_disk_headroom(DiskHeadroomMode.NEW_RUN)
        res = guard_low.assert_disk_headroom(DiskHeadroomMode.FINALIZE_OR_CLEANUP)
        self.assertTrue(res["ok"])
        self.assertTrue(res["warning"])

        # 100 MiB free: MUST block even finalize_or_cleanup (<256 MiB)
        guard_crit = _make_test_guard(self.vol, free_bytes=100 * (1024 ** 2))
        with self.assertRaises(DiskSpaceError):
            guard_crit.assert_disk_headroom(DiskHeadroomMode.FINALIZE_OR_CLEANUP)

    def test_ac24_refuses_db_path_outside_verified_volume(self) -> None:
        outside_db = Path(self._tmp.name) / "forbidden_internal.db"
        guard = _make_test_guard(self.vol)
        db = ControlPlaneDB(guard, db_path=outside_db)
        with self.assertRaises(VolumeIdentityError):
            db.migrate()
        self.assertFalse(outside_db.exists())


class TestControlPlaneDBAndLocks(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_cp1_db_")
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self.db = ControlPlaneDB(self.guard)
        self.applied = self.db.initialize()
        # Seed a project and an adapter for tests
        self.db.upsert_adapter_capability(
            "codex_local",
            cli_version="0.1.0",
            binary_path="/opt/homebrew/bin/codex",
            supports_streaming=True,
            supports_cancellation=True,
            supports_readonly=True,
            supports_structured_out=True,
            supports_usage_metrics=True,
            verification_status="verified",
            production_enabled=True,
            record_history=True,
        )
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO projects_ref(project_id, slug, display_name, canonical_path, status, updated_at)
                VALUES ('proj_language_extension', 'language-extension', 'language-extension', ?, 'active', '2026-12-01T00:00:00Z')
                """,
                (str(self.vol / "projects/learning/language-extension"),),
            )

    def tearDown(self) -> None:
        self.db.close_all_connections()
        self._tmp.cleanup()

    def _spawn_work_item_and_run(
        self,
        *,
        feature_id: str = "chat.response",
        profile: str = "fix",
    ) -> tuple[dict, dict]:
        wi = self.db.create_work_item(
            project_id="proj_language_extension",
            feature_id=feature_id,
            execution_profile=profile,
            title=f"{profile} {feature_id}",
        )
        run = self.db.create_run(
            work_item_id=wi["id"],
            project_id="proj_language_extension",
            feature_id=feature_id,
            execution_profile=profile,
            adapter_id="codex_local",
            repo_root=str(self.vol / "projects/learning/language-extension"),
            execution_cwd=str(self.vol / "System/Temp/snap"),
            log_dir=str(self.vol / "System/Logs/sf-runs/test"),
        )
        return wi, run

    def test_run_activity_counts_distinguish_queued_active_and_finished(self) -> None:
        self.assertEqual(self.db.count_run_activity(), (0, 0))
        _, run = self._spawn_work_item_and_run()
        self.assertEqual(self.db.count_run_activity(), (0, 1))
        self.db.transition_run_execution(run["id"], "claimed")
        self._spawn_work_item_and_run(feature_id="other")
        self.assertEqual(self.db.count_run_activity(), (1, 1))
        self.db.transition_run_execution(run["id"], "starting")
        self.db.transition_run_execution(run["id"], "running")
        self.db.transition_run_execution(run["id"], "succeeded")
        self.assertEqual(self.db.count_run_activity(), (0, 1))

    def test_ac02_migrations_pragmas_clean_schema_and_online_backup(self) -> None:
        self.assertIn(1, self.applied)
        # Second migrate() must be strictly idempotent
        self.assertEqual(self.db.migrate(), [])

        # Verify Migration 001 IN ISOLATION has ZERO Phase 2/3 leaked columns (P1 #8)
        p1_only_db = ControlPlaneDB(
            self.guard, db_path=self.guard.config.state_dir / "phase1_only_check.db"
        )
        self.addCleanup(p1_only_db.close_all_connections)
        p1_applied = p1_only_db.initialize(max_version=1)
        self.assertEqual(p1_applied, [1])
        with p1_only_db.connection() as p1_conn:
            p1_cols = {r[1] for r in p1_conn.execute("PRAGMA table_info(work_items);").fetchall()}
            for forbidden in ("delivery_id", "finding_id", "conversation_id"):
                self.assertNotIn(forbidden, p1_cols)

        with self.db.connection() as conn:
            jm = conn.execute("PRAGMA journal_mode;").fetchone()[0]
            fk = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
            sync = conn.execute("PRAGMA synchronous;").fetchone()[0]
            self.assertEqual(jm.lower(), "wal")
            self.assertEqual(int(fk), 1)
            self.assertEqual(int(sync), 2)  # 2 == FULL

        # Online backup() while a concurrent writer inserts events
        _, run = self._spawn_work_item_and_run(profile="review")
        stop_evt = threading.Event()
        write_errors: list[Exception] = []

        def writer() -> None:
            i = 0
            while not stop_evt.is_set() and i < 30:
                try:
                    self.db.append_run_event(run["id"], "metric", {"tick": i})
                    i += 1
                    time.sleep(0.005)
                except Exception as exc:
                    write_errors.append(exc)
                    break

        t = threading.Thread(target=writer)
        t.start()
        time.sleep(0.02)
        backup_file = self.guard.config.backups_dir / "factory-backup.db"
        self.db.backup_to(backup_file)
        stop_evt.set()
        t.join(timeout=5)
        self.assertEqual(write_errors, [])
        self.assertTrue(backup_file.is_file())

        bconn = sqlite3.connect(str(backup_file))
        try:
            chk = bconn.execute("PRAGMA integrity_check;").fetchone()[0]
            self.assertEqual(chk, "ok")
            cnt = bconn.execute("SELECT COUNT(*) FROM runs WHERE id = ?", (run["id"],)).fetchone()[0]
            self.assertEqual(cnt, 1)
        finally:
            bconn.close()

    def test_ac05_cond4_concurrent_exclusive_write_across_multiple_work_items(self) -> None:
        """12 DIFFERENT Work Items racing for exclusive_write on the SAME feature -> exactly 1 wins."""
        n = 12
        runs = [self._spawn_work_item_and_run(feature_id="chat.response", profile="fix")[1] for _ in range(n)]
        barrier = threading.Barrier(n)
        winners: list[str] = []
        conflicts: list[str] = []
        unexpected: list[Exception] = []
        mu = threading.Lock()

        def worker(rid: str) -> None:
            barrier.wait()
            try:
                self.db.acquire_execution_lock(
                    project_id="proj_language_extension",
                    feature_id="chat.response",
                    lock_mode=LockMode.EXCLUSIVE_WRITE,
                    owner_run_id=rid,
                )
                with mu:
                    winners.append(rid)
            except LockConflictError:
                with mu:
                    conflicts.append(rid)
            except Exception as exc:
                with mu:
                    unexpected.append(exc)

        threads = [threading.Thread(target=worker, args=(r["id"],)) for r in runs]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        self.assertEqual(unexpected, [])
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(conflicts), n - 1)
        active = self.db.list_active_locks(project_id="proj_language_extension", feature_id="chat.response")
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["owner_run_id"], winners[0])

    def test_ac05_cond4_shared_read_allows_parallel_and_blocks_exclusive_write(self) -> None:
        """8 concurrent shared_read locks succeed; exclusive_write blocked until ALL 8 release."""
        n = 8
        read_runs = [self._spawn_work_item_and_run(feature_id="auth.session", profile="review")[1] for _ in range(n)]
        _, write_run = self._spawn_work_item_and_run(feature_id="auth.session", profile="fix")
        barrier = threading.Barrier(n)
        acquired: list[dict] = []
        errors: list[Exception] = []
        mu = threading.Lock()

        def reader(rid: str) -> None:
            barrier.wait()
            try:
                lk = self.db.acquire_execution_lock(
                    project_id="proj_language_extension",
                    feature_id="auth.session",
                    lock_mode=LockMode.SHARED_READ,
                    owner_run_id=rid,
                )
                with mu:
                    acquired.append(lk)
            except Exception as exc:
                with mu:
                    errors.append(exc)

        threads = [threading.Thread(target=reader, args=(r["id"],)) for r in read_runs]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(len(acquired), n)

        # Exclusive write MUST fail while ANY shared_read is still active
        with self.assertRaises(LockConflictError):
            self.db.acquire_execution_lock(
                project_id="proj_language_extension",
                feature_id="auth.session",
                lock_mode=LockMode.EXCLUSIVE_WRITE,
                owner_run_id=write_run["id"],
            )

        # Release 7 of 8 readers -> STILL blocked!
        for lk in acquired[:-1]:
            self.db.release_execution_lock(lock_id=lk["id"])
        with self.assertRaises(LockConflictError):
            self.db.acquire_execution_lock(
                project_id="proj_language_extension",
                feature_id="auth.session",
                lock_mode=LockMode.EXCLUSIVE_WRITE,
                owner_run_id=write_run["id"],
            )

        # Release final reader -> exclusive_write MUST succeed
        self.db.release_execution_lock(lock_id=acquired[-1]["id"])
        wlock = self.db.acquire_execution_lock(
            project_id="proj_language_extension",
            feature_id="auth.session",
            lock_mode=LockMode.EXCLUSIVE_WRITE,
            owner_run_id=write_run["id"],
        )
        self.assertEqual(wlock["lock_mode"], "exclusive_write")

        # While exclusive_write held, new shared_read MUST be blocked
        _, late_reader = self._spawn_work_item_and_run(feature_id="auth.session", profile="review")
        with self.assertRaises(LockConflictError):
            self.db.acquire_execution_lock(
                project_id="proj_language_extension",
                feature_id="auth.session",
                lock_mode=LockMode.SHARED_READ,
                owner_run_id=late_reader["id"],
            )

    def test_ac05_cond4_mixed_read_write_concurrency_storm(self) -> None:
        """Mixed concurrent readers & writers over multiple rounds never violate lock mutual exclusion."""
        readers = [self._spawn_work_item_and_run(feature_id="billing.entitlement", profile="review")[1] for _ in range(5)]
        writers = [self._spawn_work_item_and_run(feature_id="billing.entitlement", profile="fix")[1] for _ in range(5)]
        barrier = threading.Barrier(10)
        violations: list[str] = []
        errors: list[Exception] = []
        active_readers = 0
        active_writers = 0
        state_mu = threading.Lock()

        def run_worker(rid: str, mode: LockMode) -> None:
            nonlocal active_readers, active_writers
            barrier.wait()
            for _ in range(10):
                lk = None
                try:
                    lk = self.db.acquire_execution_lock(
                        project_id="proj_language_extension",
                        feature_id="billing.entitlement",
                        lock_mode=mode,
                        owner_run_id=rid,
                    )
                    with state_mu:
                        if mode == LockMode.EXCLUSIVE_WRITE:
                            active_writers += 1
                            if active_writers > 1 or active_readers > 0:
                                violations.append(f"write overlap: w={active_writers}, r={active_readers}")
                        else:
                            active_readers += 1
                            if active_writers > 0:
                                violations.append(f"read during write: w={active_writers}, r={active_readers}")
                    time.sleep(0.002)
                except LockConflictError:
                    time.sleep(0.001)
                except Exception as exc:
                    with state_mu:
                        errors.append(exc)
                finally:
                    if lk is not None:
                        with state_mu:
                            if mode == LockMode.EXCLUSIVE_WRITE:
                                active_writers -= 1
                            else:
                                active_readers -= 1
                        self.db.release_execution_lock(lock_id=lk["id"])

        threads = [
            *(threading.Thread(target=run_worker, args=(r["id"], LockMode.SHARED_READ)) for r in readers),
            *(threading.Thread(target=run_worker, args=(w["id"], LockMode.EXCLUSIVE_WRITE)) for w in writers),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)

        self.assertEqual(errors, [])
        self.assertEqual(violations, [])
        self.assertEqual(
            self.db.list_active_locks(project_id="proj_language_extension", feature_id="billing.entitlement"),
            [],
        )

    def test_ac05_different_features_lock_independently_and_lease_reclamation(self) -> None:
        _, r_a = self._spawn_work_item_and_run(feature_id="chat.response", profile="fix")
        _, r_b = self._spawn_work_item_and_run(feature_id="auth.session", profile="fix")
        lk_a = self.db.acquire_execution_lock(
            project_id="proj_language_extension",
            feature_id="chat.response",
            lock_mode=LockMode.EXCLUSIVE_WRITE,
            owner_run_id=r_a["id"],
            lease_seconds=-5,  # already expired
        )
        lk_b = self.db.acquire_execution_lock(
            project_id="proj_language_extension",
            feature_id="auth.session",
            lock_mode=LockMode.EXCLUSIVE_WRITE,
            owner_run_id=r_b["id"],
        )
        self.assertNotEqual(lk_a["id"], lk_b["id"])

        # Expired lease on LIVE owner must NOT be stolen
        _, r_c = self._spawn_work_item_and_run(feature_id="chat.response", profile="fix")
        with self.assertRaises(LockConflictError):
            self.db.acquire_execution_lock(
                project_id="proj_language_extension",
                feature_id="chat.response",
                lock_mode=LockMode.EXCLUSIVE_WRITE,
                owner_run_id=r_c["id"],
                owner_is_alive=lambda _rid: True,
            )

        # Expired lease on DEAD owner MUST be reclaimed cleanly
        lk_c = self.db.acquire_execution_lock(
            project_id="proj_language_extension",
            feature_id="chat.response",
            lock_mode=LockMode.EXCLUSIVE_WRITE,
            owner_run_id=r_c["id"],
            owner_is_alive=lambda _rid: False,
        )
        self.assertEqual(lk_c["owner_run_id"], r_c["id"])

    def test_state_transitions_and_auto_lock_release_on_terminal(self) -> None:
        _, run = self._spawn_work_item_and_run(feature_id="chat.response", profile="review")
        self.db.acquire_execution_lock(
            project_id="proj_language_extension",
            feature_id="chat.response",
            lock_mode=LockMode.SHARED_READ,
            owner_run_id=run["id"],
        )
        # Illegal jump queued -> succeeded must fail
        with self.assertRaises(InvalidStateTransitionError):
            self.db.transition_run_execution(run["id"], ExecutionStatus.SUCCEEDED.value)

        self.db.transition_run_execution(run["id"], ExecutionStatus.CLAIMED.value)
        self.db.transition_run_execution(run["id"], ExecutionStatus.STARTING.value)
        self.db.transition_run_execution(run["id"], ExecutionStatus.RUNNING.value)
        final = self.db.transition_run_execution(
            run["id"], ExecutionStatus.SUCCEEDED.value, fields={"exit_code": 0}
        )
        self.assertEqual(final["execution_status"], "succeeded")
        self.assertEqual(
            self.db.list_active_locks(project_id="proj_language_extension", feature_id="chat.response"),
            [],
        )

    def test_ac21_sync_projects_from_real_factory_manifest(self) -> None:
        rows = self.db.sync_projects_from_manifest(SF_ROOT)
        slugs = {r["slug"]: r for r in rows}
        self.assertIn("language-extension", slugs)
        self.assertEqual(slugs["language-extension"]["project_id"], "proj_language_extension")
        # Project lifecycle changes independently of sync. Compare every configured status.
        from factory_health import parse_factory_manifest
        projects = parse_factory_manifest(SF_ROOT)["projects"]
        self.assertIn("language-extension", projects)
        for slug, meta in projects.items():
            if slug != "factory" and meta.get("status"):
                self.assertEqual(slugs[slug]["status"], meta["status"], slug)
        # Sync again -> project_id remains identical
        rows2 = self.db.sync_projects_from_manifest(SF_ROOT)
        slugs2 = {r["slug"]: r for r in rows2}
        self.assertEqual(slugs2["language-extension"]["project_id"], "proj_language_extension")

    def test_p1_capability_history_daily_resource_rollup_and_cursor(self) -> None:
        hist = self.db.list_adapter_capability_history("codex_local")
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["cli_version"], "0.1.0")

        self.db.record_resource_snapshot(
            ram_available_mb=8192,
            ram_pressure_level="normal",
            swap_used_mb=512,
            cpu_load_1m=1.4,
            wd_black_free_gb=1900.0,
            active_agent_runs=1,
            heavy_workloads=[],
            admitted_concurrency=2,
        )
        self.db.record_resource_snapshot(
            ram_available_mb=4096,
            ram_pressure_level="warn",
            swap_used_mb=1024,
            cpu_load_1m=3.2,
            wd_black_free_gb=1899.5,
            active_agent_runs=2,
            heavy_workloads=["chrome-automation"],
            admitted_concurrency=1,
        )
        with self.db.connection() as conn:
            agg = conn.execute("SELECT * FROM resource_daily_aggregates").fetchone()
            self.assertIsNotNone(agg)
            self.assertEqual(agg["samples_count"], 2)
            self.assertEqual(agg["ram_available_min_mb"], 4096)
            self.assertEqual(agg["swap_peak_mb"], 1024)
            self.assertEqual(agg["peak_concurrent_runs"], 2)
            self.assertEqual(agg["warn_samples"], 1)

        cur = CompositeCursor(db=11, out=150, err=80)
        self.assertEqual(CompositeCursor.parse(cur.format()), cur)
        with self.assertRaises(ValueError):
            CompositeCursor.parse("e:11")


if __name__ == "__main__":
    unittest.main()
