#!/usr/bin/env python3
"""Standalone regression suite for atomic consensus checkpoint invalidation in `_resume_consensus_gate`.

Covers:
  - Case 1: Missing-evidence snapshot race — Worker B commits a valid checkpoint before Worker A invalidates.
  - Case 2: Fingerprint-mismatch race — Worker B replaces checkpoint with a new iteration OR same iteration
            with updated fingerprint/evidence before Worker A invalidates; verifies fingerprint computation
            stays outside the SQLite write transaction.
  - Case 3: Mission cancelled, completed (finalized), or lease lost before invalidation — never revived to running.
  - Case 4: Genuine missing evidence and genuine fingerprint mismatch without concurrent updates — exact legacy recovery.
  - Case 5: Error injected between mission_iterations and missions updates in mismatch branch — full atomic rollback.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SF_ROOT / "dashboard"))

from control_plane.contracts import new_id, utc_now_iso  # noqa: E402
from control_plane.db import ControlPlaneDB  # noqa: E402
from control_plane.mission_engine import MissionEngine  # noqa: E402
from control_plane.mission_playbooks import compute_delivery_fingerprint  # noqa: E402
from control_plane.resource_governor import ResourceGovernor  # noqa: E402
from control_plane.storage_guard import StorageGuard, StorageGuardConfig, wd_temp_root  # noqa: E402
from control_plane.worktree_manager import get_git_bin  # noqa: E402


def _make_test_guard(tmp_dir: Path) -> StorageGuard:
    cfg = StorageGuardConfig(
        volume_root=tmp_dir,
        expected_volume_uuid="TEST-UUID",
        state_dir=tmp_dir / "state",
        runs_log_dir=tmp_dir / "logs",
        review_snapshots_dir=tmp_dir / "snaps",
        worktrees_dir=tmp_dir / "worktrees",
        require_case_sensitive_apfs=False,
        require_distinct_st_dev=False,
    )
    return StorageGuard(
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


def _create_git_workspace(sf_root: Path, slug: str) -> Path:
    ws = sf_root / "projects" / "products" / slug
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "index.html").write_text(f"<h1>{slug}</h1>\n", encoding="utf-8")
    git_bin = get_git_bin()
    env = dict(os.environ)
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    subprocess.run([git_bin, "init", "-q"], cwd=str(ws), env=env, check=False)
    subprocess.run([git_bin, "config", "user.name", "Test"], cwd=str(ws), env=env, check=False)
    subprocess.run([git_bin, "config", "user.email", "test@local"], cwd=str(ws), env=env, check=False)
    subprocess.run([git_bin, "add", "-A"], cwd=str(ws), env=env, check=False)
    subprocess.run([git_bin, "commit", "-q", "-m", "init"], cwd=str(ws), env=env, check=False)
    return ws


class _NormalGovernor(ResourceGovernor):
    def evaluate(self, active_agent_runs: int = 0, *, persist: bool = True) -> dict[str, Any]:
        return {
            "ram_pressure_level": "normal",
            "ram_available_mb": 12000,
            "heavy_workloads": [],
            "max_concurrent_agents": 4,
            "can_spawn": True,
        }


class TestMissionConsensusRecoveryCheckpointRace(unittest.TestCase):
    _metrics: dict[str, Any] = {}

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._metrics:
            print(f"KAIZEN_METRICS {json.dumps(cls._metrics, sort_keys=True)}")

    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="sf_cons_race_", dir=str(wd_temp_root())))
        self.sf_root = self.tmp_dir / "sf"
        (self.sf_root / "projects" / "products").mkdir(parents=True, exist_ok=True)
        (self.sf_root / "factory.yaml").write_text("factory:\n  name: TestFactory\nprojects:\n", encoding="utf-8")
        self.guard = _make_test_guard(self.tmp_dir)
        self.db_a = ControlPlaneDB(self.guard)
        self.db_a.initialize()
        self.db_b = ControlPlaneDB(self.guard, db_path=self.db_a.db_path)
        self.gov = _NormalGovernor(self.db_a, self.guard)
        self.engine_a = MissionEngine(self.db_a, self.guard, self.gov, sf_root=self.sf_root, run_external_tools=False)
        self.engine_b = MissionEngine(self.db_b, self.guard, self.gov, sf_root=self.sf_root, run_external_tools=False)

    def tearDown(self) -> None:
        for db in (self.db_a, self.db_b):
            try:
                db.close_all_connections()
            except Exception:
                pass
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _seed_mission(
        self,
        slug: str,
        *,
        status: str = "consensus_review",
        phase: str = "consensus_gate",
        pending_consensus: dict[str, Any] | None = None,
        delivery_fp: dict[str, Any] | None = None,
        iter_id: str | None = None,
        iter_num: int = 1,
        iter_status: str = "voting",
    ) -> tuple[str, Path, str]:
        ws = _create_git_workspace(self.sf_root, slug)
        mid = new_id("mis")
        iid = iter_id or new_id("mit")
        now = utc_now_iso()
        with self.db_a.transaction() as conn:
            conn.execute(
                """
                INSERT INTO missions(
                    id, playbook_key, title, target_url, resolved_url, project_slug, workspace_path,
                    status, current_phase, iteration_count, pending_consensus_json,
                    delivery_fingerprint_json, created_at, updated_at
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
                    iter_num,
                    json.dumps(pending_consensus or {}, ensure_ascii=False),
                    json.dumps(delivery_fp or {}, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO mission_agents(
                    id, mission_id, role_key, display_name, department, model_gateway, model_name,
                    voting_weight, can_vote, status, created_at, updated_at
                ) VALUES (?, ?, 'ux_parity_critic', 'UX Critic', 'verification', 'codex_local', 'gpt-6.3-astra',
                          1.0, 1, 'idle', ?, ?)
                """,
                (new_id("mag"), mid, now, now),
            )
            if iter_id is not None:
                conn.execute(
                    """
                    INSERT INTO mission_iterations(
                        id, mission_id, iteration_number, phase, objective, status, started_at
                    ) VALUES (?, ?, ?, 'consensus_gate', ?, ?, ?)
                    """,
                    (iid, mid, iter_num, f"Iter {iter_num}", iter_status, now),
                )
        return mid, ws, iid

    def _insert_iteration(self, db: ControlPlaneDB, mid: str, iter_id: str, iter_num: int, status: str = "voting") -> None:
        now = utc_now_iso()
        with db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO mission_iterations(
                    id, mission_id, iteration_number, phase, objective, status, started_at
                ) VALUES (?, ?, ?, 'consensus_gate', ?, ?, ?)
                """,
                (iter_id, mid, iter_num, f"Iter {iter_num}", status, now),
            )

    def _fetch_mission(self, mid: str) -> dict[str, Any]:
        detail = self.engine_b.get_mission_detail(mid)
        assert detail is not None
        return detail["mission"]

    def _fetch_iter(self, iter_id: str) -> dict[str, Any]:
        with self.db_b.connection() as conn:
            row = conn.execute("SELECT * FROM mission_iterations WHERE id = ?", (iter_id,)).fetchone()
            assert row is not None
            return dict(row)

    def _invalidation_events(self, mid: str) -> list[dict[str, Any]]:
        with self.db_b.connection() as conn:
            rows = conn.execute(
                """
                SELECT event_type, message, payload_json
                  FROM mission_events
                 WHERE mission_id = ?
                   AND event_type IN ('consensus_recovery', 'delivery_version_mismatch')
                 ORDER BY seq ASC
                """,
                (mid,),
            ).fetchall()
        return [dict(r) for r in rows]

    def test_01_missing_checkpoint_race_preserves_worker_b_checkpoint(self) -> None:
        """Case 1: Worker A reads missing checkpoint; Worker B commits valid checkpoint on conn B before A invalidates."""
        mid, ws, _ = self._seed_mission("race-missing", pending_consensus={})
        fp_b = compute_delivery_fingerprint(ws)
        iter_b = new_id("mit")
        pending_b = {
            "iteration_id": iter_b,
            "iteration_number": 2,
            "proposal_type": "iteration_accept",
            "delivery_fingerprint": fp_b,
            "evidence_snapshot": {"overall_parity": 94.5},
        }

        snapshot_taken = threading.Event()
        b_committed = threading.Event()
        orig_get_detail = self.engine_a.get_mission_detail
        call_count = 0

        def synced_get_detail(mission_id: str) -> dict[str, Any] | None:
            nonlocal call_count
            res = orig_get_detail(mission_id)
            call_count += 1
            if call_count == 1:
                snapshot_taken.set()
                self.assertTrue(b_committed.wait(timeout=5.0), "Worker B did not commit in time")
            return res

        def worker_b() -> None:
            self.assertTrue(snapshot_taken.wait(timeout=5.0), "Worker A did not take snapshot in time")
            self._insert_iteration(self.db_b, mid, iter_b, 2, status="voting")
            self.engine_b._update_mission(
                mid,
                status="consensus_review",
                current_phase="consensus_gate",
                iteration_count=2,
                pending_consensus_json=pending_b,
                delivery_fingerprint_json=fp_b,
            )
            b_committed.set()

        t_b = threading.Thread(target=worker_b)
        t_b.start()
        try:
            with mock.patch.object(self.engine_a, "get_mission_detail", side_effect=synced_get_detail):
                res_a = self.engine_a._resume_consensus_gate(mid, threading.Event())
        finally:
            t_b.join(timeout=5.0)

        m_after = self._fetch_mission(mid)
        it_b_after = self._fetch_iter(iter_b)
        events = self._invalidation_events(mid)

        self.assertTrue(res_a.get("deferred"), f"Expected deferred stale result, got: {res_a}")
        self.assertNotEqual(res_a.get("reason"), "missing_pending_consensus_evidence")
        self.assertEqual(m_after["status"], "consensus_review")
        self.assertEqual(m_after["current_phase"], "consensus_gate")
        self.assertEqual(m_after["pending_consensus"], pending_b)
        self.assertEqual(m_after["delivery_fingerprint"], fp_b)
        self.assertEqual(it_b_after["status"], "voting")
        self.assertEqual(events, [])
        self._metrics["case1_stale_build_loop_transitions"] = 1 if m_after["current_phase"] == "build_loop" else 0
        self._metrics["case1_false_invalidation_events"] = len(events)

    def test_02_fingerprint_mismatch_race_new_iteration_and_same_iteration_evidence(self) -> None:
        """Case 2: Worker A detects mismatch; Worker B replaces checkpoint (new iter AND same iter w/ new evidence)."""
        stale_transitions = 0
        false_events = 0
        fp_outside_txn_ok = True

        for mode in ("new_iteration", "same_iteration_new_fp", "same_iteration_new_evidence"):
            with self.subTest(mode=mode):
                iter_old = new_id("mit")
                mid, ws, _ = self._seed_mission(
                    f"race-fp-{mode}",
                    iter_id=iter_old,
                    iter_num=1,
                    iter_status="voting",
                )
                fp_cur = compute_delivery_fingerprint(ws)
                fp_old = {**fp_cur, "working_tree_hash": "old_deadbeef_0001"}
                pending_old = {
                    "iteration_id": iter_old,
                    "iteration_number": 1,
                    "proposal_type": "iteration_accept",
                    "delivery_fingerprint": fp_old,
                    "evidence_snapshot": {"overall_parity": 80.0, "rev": 1},
                }
                self.engine_a._update_mission(
                    mid,
                    pending_consensus_json=pending_old,
                    delivery_fingerprint_json=fp_old,
                )

                if mode == "new_iteration":
                    iter_b = new_id("mit")
                    pending_b = {
                        "iteration_id": iter_b,
                        "iteration_number": 2,
                        "proposal_type": "iteration_accept",
                        "delivery_fingerprint": fp_cur,
                        "evidence_snapshot": {"overall_parity": 95.0, "rev": 2},
                    }
                    fp_b_col = fp_cur
                elif mode == "same_iteration_new_fp":
                    iter_b = iter_old
                    pending_b = {
                        "iteration_id": iter_old,
                        "iteration_number": 1,
                        "proposal_type": "iteration_accept",
                        "delivery_fingerprint": fp_cur,
                        "evidence_snapshot": {"overall_parity": 80.0, "rev": 1},
                    }
                    fp_b_col = fp_cur
                else:
                    iter_b = iter_old
                    pending_b = {
                        "iteration_id": iter_old,
                        "iteration_number": 1,
                        "proposal_type": "iteration_accept",
                        "delivery_fingerprint": fp_old,
                        "evidence_snapshot": {"overall_parity": 96.0, "rev": 2},
                    }
                    fp_b_col = fp_old

                fp_started = threading.Event()
                b_committed = threading.Event()

                def synced_compute_fp(path: Path) -> dict[str, Any]:
                    # Worker B writes on a second SQLite connection DURING compute_delivery_fingerprint.
                    # If Worker A held a SQLite write lock here, Worker B would hit SQLITE_BUSY / deadlock.
                    fp_started.set()
                    self.assertTrue(b_committed.wait(timeout=5.0), "Worker B blocked during fingerprint computation")
                    return compute_delivery_fingerprint(path)

                def worker_b() -> None:
                    self.assertTrue(fp_started.wait(timeout=5.0))
                    if mode == "new_iteration":
                        self._insert_iteration(self.db_b, mid, iter_b, 2, status="voting")
                    self.engine_b._update_mission(
                        mid,
                        status="consensus_review",
                        current_phase="consensus_gate",
                        pending_consensus_json=pending_b,
                        delivery_fingerprint_json=fp_b_col,
                    )
                    b_committed.set()

                t_b = threading.Thread(target=worker_b)
                t_b.start()
                try:
                    with mock.patch(
                        "control_plane.mission_engine.compute_delivery_fingerprint",
                        side_effect=synced_compute_fp,
                    ):
                        res_a = self.engine_a._resume_consensus_gate(mid, threading.Event())
                finally:
                    t_b.join(timeout=5.0)

                m_after = self._fetch_mission(mid)
                it_old_after = self._fetch_iter(iter_old)
                it_b_after = self._fetch_iter(iter_b)
                events = self._invalidation_events(mid)

                if not b_committed.is_set():
                    fp_outside_txn_ok = False
                if m_after["current_phase"] == "build_loop":
                    stale_transitions += 1
                false_events += len(events)

                self.assertTrue(res_a.get("deferred"), f"[{mode}] Expected deferred, got: {res_a}")
                self.assertNotEqual(res_a.get("reason"), "delivery_version_changed")
                self.assertEqual(m_after["status"], "consensus_review")
                self.assertEqual(m_after["current_phase"], "consensus_gate")
                self.assertEqual(m_after["pending_consensus"], pending_b)
                self.assertEqual(m_after["delivery_fingerprint"], fp_b_col)
                self.assertEqual(it_old_after["status"], "voting")
                self.assertIsNone(it_old_after["completed_at"])
                self.assertEqual(it_b_after["status"], "voting")
                self.assertEqual(events, [])

        self._metrics["case2_stale_build_loop_transitions"] = stale_transitions
        self._metrics["case2_false_invalidation_events"] = false_events
        self._metrics["fingerprint_outside_sqlite_txn"] = fp_outside_txn_ok

    def test_03_cancelled_finalized_or_lease_lost_never_revives_to_running(self) -> None:
        """Case 3: Mission cancelled, completed, or lease lost before invalidation must never revert to running/build_loop."""
        stale_transitions = 0
        false_events = 0

        for branch in ("missing", "mismatch"):
            for terminal_kind in ("cancelled", "completed", "lease_lost"):
                with self.subTest(branch=branch, terminal_kind=terminal_kind):
                    iter_id = new_id("mit")
                    mid, ws, _ = self._seed_mission(
                        f"race-{branch}-{terminal_kind}",
                        iter_id=iter_id,
                        iter_num=1,
                        iter_status="voting",
                    )
                    fp_cur = compute_delivery_fingerprint(ws)
                    fp_old = {**fp_cur, "working_tree_hash": "old_fp_case3"}
                    if branch == "mismatch":
                        pending = {
                            "iteration_id": iter_id,
                            "iteration_number": 1,
                            "proposal_type": "iteration_accept",
                            "delivery_fingerprint": fp_old,
                        }
                        self.engine_a._update_mission(
                            mid,
                            pending_consensus_json=pending,
                            delivery_fingerprint_json=fp_old,
                        )

                    lease_keys = self.engine_a._mission_lease_keys(self._fetch_mission(mid))
                    holder_a = new_id("holder_a")
                    holder_b = new_id("holder_b")
                    if terminal_kind == "lease_lost":
                        acq = self.db_a.acquire_execution_leases(
                            lease_keys, holder_id=holder_a, workload_kind="mission_cycle", ttl_seconds=60
                        )
                        self.assertTrue(acq["acquired"])

                    snapshot_taken = threading.Event()
                    b_done = threading.Event()
                    orig_get_detail = self.engine_a.get_mission_detail
                    calls = 0

                    def synced_get_detail(mission_id: str) -> dict[str, Any] | None:
                        nonlocal calls
                        res = orig_get_detail(mission_id)
                        calls += 1
                        if calls == 1:
                            snapshot_taken.set()
                            self.assertTrue(b_done.wait(timeout=5.0))
                        return res

                    def worker_b() -> None:
                        self.assertTrue(snapshot_taken.wait(timeout=5.0))
                        if terminal_kind == "cancelled":
                            self.engine_b.cancel_mission(mid)
                        elif terminal_kind == "completed":
                            self.engine_b._update_mission(
                                mid,
                                status="completed",
                                current_phase="release_ready",
                                completed_at=utc_now_iso(),
                                pending_consensus_json={},
                            )
                        else:
                            self.db_b.release_execution_leases(lease_keys, holder_a)
                            acq_b = self.db_b.acquire_execution_leases(
                                lease_keys, holder_id=holder_b, workload_kind="mission_cycle", ttl_seconds=60
                            )
                            self.assertTrue(acq_b["acquired"])
                        b_done.set()

                    t_b = threading.Thread(target=worker_b)
                    t_b.start()
                    try:
                        with mock.patch.object(self.engine_a, "get_mission_detail", side_effect=synced_get_detail):
                            res_a = self.engine_a._resume_consensus_gate(
                                mid,
                                threading.Event(),
                                lease_keys=lease_keys if terminal_kind == "lease_lost" else None,
                                lease_holder_id=holder_a if terminal_kind == "lease_lost" else None,
                            )
                    finally:
                        t_b.join(timeout=5.0)
                        if terminal_kind == "lease_lost":
                            self.db_b.release_execution_leases(lease_keys, holder_b)

                    m_after = self._fetch_mission(mid)
                    it_after = self._fetch_iter(iter_id)
                    events = self._invalidation_events(mid)

                    if m_after["current_phase"] == "build_loop":
                        stale_transitions += 1
                    false_events += len(events)

                    self.assertTrue(res_a.get("deferred"), f"Expected deferred, got: {res_a}")
                    if terminal_kind == "lease_lost":
                        self.assertEqual(res_a.get("reason"), "lease_lost")
                        self.assertEqual(m_after["status"], "consensus_review")
                        self.assertEqual(m_after["current_phase"], "consensus_gate")
                    elif terminal_kind == "cancelled":
                        self.assertEqual(m_after["status"], "cancelled")
                        self.assertNotEqual(m_after["current_phase"], "build_loop")
                    else:
                        self.assertEqual(m_after["status"], "completed")
                        self.assertEqual(m_after["current_phase"], "release_ready")
                    self.assertEqual(it_after["status"], "voting")
                    self.assertEqual(events, [])

        self._metrics["case3_stale_build_loop_transitions"] = stale_transitions
        self._metrics["case3_false_invalidation_events"] = false_events

    def test_04_valid_missing_and_mismatch_preserve_legacy_recovery_and_lock_duration(self) -> None:
        """Case 4: Without concurrent updates, missing evidence & mismatch preserve exact recovery semantics."""
        # 4a) Missing evidence
        mid_miss, _, _ = self._seed_mission("valid-missing", pending_consensus={})
        t0 = time.perf_counter()
        res_miss = self.engine_a._resume_consensus_gate(mid_miss, threading.Event())
        miss_ms = (time.perf_counter() - t0) * 1000.0
        m_miss = self._fetch_mission(mid_miss)
        ev_miss = self._invalidation_events(mid_miss)

        self.assertTrue(res_miss.get("ok"))
        self.assertFalse(res_miss.get("recovered"))
        self.assertFalse(bool(res_miss.get("deferred")))
        self.assertEqual(res_miss.get("reason"), "missing_pending_consensus_evidence")
        self.assertEqual(m_miss["status"], "running")
        self.assertEqual(m_miss["current_phase"], "build_loop")
        self.assertEqual(m_miss["pending_consensus"], {})
        self.assertEqual([e["event_type"] for e in ev_miss], ["consensus_recovery"])

        # 4b) Fingerprint mismatch (measure SQLite transaction hold duration separately from fingerprint computation)
        iter_id = new_id("mit")
        mid_fp, ws_fp, _ = self._seed_mission("valid-mismatch", iter_id=iter_id, iter_num=1, iter_status="voting")
        fp_cur = compute_delivery_fingerprint(ws_fp)
        fp_old = {**fp_cur, "working_tree_hash": "stale_hash_4b"}
        pending_fp = {
            "iteration_id": iter_id,
            "iteration_number": 1,
            "proposal_type": "iteration_accept",
            "delivery_fingerprint": fp_old,
        }
        self.engine_a._update_mission(
            mid_fp,
            pending_consensus_json=pending_fp,
            delivery_fingerprint_json=fp_old,
        )

        txn_durations_ms: list[float] = []
        orig_txn = self.db_a.transaction

        class _TimedTxn:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                self._cm = orig_txn(*args, **kwargs)
                self._t0 = 0.0

            def __enter__(self) -> sqlite3.Connection:
                self._t0 = time.perf_counter()
                return self._cm.__enter__()

            def __exit__(self, *exc: Any) -> Any:
                try:
                    return self._cm.__exit__(*exc)
                finally:
                    txn_durations_ms.append((time.perf_counter() - self._t0) * 1000.0)

        with mock.patch.object(self.db_a, "transaction", side_effect=lambda *a, **kw: _TimedTxn(*a, **kw)):
            res_fp = self.engine_a._resume_consensus_gate(mid_fp, threading.Event())

        m_fp = self._fetch_mission(mid_fp)
        it_fp = self._fetch_iter(iter_id)
        ev_fp = self._invalidation_events(mid_fp)

        self.assertTrue(res_fp.get("ok"))
        self.assertFalse(res_fp.get("recovered"))
        self.assertFalse(bool(res_fp.get("deferred")))
        self.assertEqual(res_fp.get("reason"), "delivery_version_changed")
        self.assertEqual(m_fp["status"], "running")
        self.assertEqual(m_fp["current_phase"], "build_loop")
        self.assertEqual(m_fp["pending_consensus"], {})
        self.assertEqual(m_fp["delivery_fingerprint"], {})
        self.assertEqual(it_fp["status"], "blocked")
        self.assertIsNotNone(it_fp["completed_at"])
        self.assertEqual([e["event_type"] for e in ev_fp], ["delivery_version_mismatch"])
        self.assertEqual(len(txn_durations_ms), 1, f"Expected single atomic write txn, saw {len(txn_durations_ms)}")

        self._metrics["case4_missing_total_ms"] = round(miss_ms, 3)
        self._metrics["case4_mismatch_txn_count"] = len(txn_durations_ms)
        self._metrics["case4_mismatch_sqlite_lock_ms"] = round(sum(txn_durations_ms), 3)

    def test_05_mismatch_injected_error_rolls_back_both_iteration_and_mission(self) -> None:
        """Case 5: Error between iteration update and mission update rolls back both tables and emits 0 events."""
        iter_id = new_id("mit")
        mid, ws, _ = self._seed_mission("race-rollback", iter_id=iter_id, iter_num=1, iter_status="voting")
        fp_cur = compute_delivery_fingerprint(ws)
        fp_old = {**fp_cur, "working_tree_hash": "stale_hash_case5"}
        pending = {
            "iteration_id": iter_id,
            "iteration_number": 1,
            "proposal_type": "iteration_accept",
            "delivery_fingerprint": fp_old,
        }
        self.engine_a._update_mission(
            mid,
            pending_consensus_json=pending,
            delivery_fingerprint_json=fp_old,
        )

        with mock.patch.object(
            self.engine_a,
            "_update_mission_on_conn",
            side_effect=sqlite3.OperationalError("injected mid-transaction failure"),
        ):
            with self.assertRaises(sqlite3.OperationalError):
                self.engine_a._resume_consensus_gate(mid, threading.Event())

        m_after = self._fetch_mission(mid)
        it_after = self._fetch_iter(iter_id)
        events = self._invalidation_events(mid)

        self.assertEqual(it_after["status"], "voting", "mission_iterations update was NOT rolled back!")
        self.assertIsNone(it_after["completed_at"])
        self.assertEqual(m_after["status"], "consensus_review")
        self.assertEqual(m_after["current_phase"], "consensus_gate")
        self.assertEqual(m_after["pending_consensus"], pending)
        self.assertEqual(m_after["delivery_fingerprint"], fp_old)
        self.assertEqual(events, [])
        self._metrics["case5_atomic_rollback_ok"] = (
            it_after["status"] == "voting"
            and m_after["current_phase"] == "consensus_gate"
            and len(events) == 0
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
