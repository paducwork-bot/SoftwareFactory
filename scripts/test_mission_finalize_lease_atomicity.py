#!/usr/bin/env python3
"""Standalone regression suite for atomic SQLite lease verification during mission finalization.

Covers:
  - Shared ControlPlaneDB.verify_execution_leases(..., conn=conn) equivalence & no nested connection
  - Atomic BEGIN IMMEDIATE lease & state verification in _finalize_release_ready and _finalize_consensus_outcome
  - Two independent SQLite connections on WD_BLACK with deterministic threading.Barrier races:
      * lease transfer after acceptance / during fingerprint
      * lease expiry (including expiry while waiting on SQLite writer lock contention)
      * missing one required key, wrong holder, wrong host_boot_id, and same-holder ABA reacquire
      * new owner already finalized (no overwrite / no duplicate finalization)
      * rollback atomicity when an error occurs between mission_iterations and missions updates
      * valid ExecutionLeaseHeartbeat renewal, happy paths, resume, retry, and non-leased calls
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
from control_plane.db import ControlPlaneDB, ExecutionLeaseHeartbeat, _add_seconds_iso  # noqa: E402
from control_plane.mission_engine import MissionEngine  # noqa: E402
from control_plane.mission_playbooks import (  # noqa: E402
    compute_delivery_fingerprint,
    evaluate_website_acceptance_gates,
)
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


class TestMissionFinalizeLeaseAtomicity(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="sf_lease_atom_", dir=str(wd_temp_root())))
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

    def _seed_consensus_mission(
        self,
        slug: str,
        *,
        is_release_candidate: bool = True,
        status: str = "consensus_review",
        phase: str = "consensus_gate",
    ) -> tuple[str, str, Path, dict[str, Any], dict[str, Any]]:
        ws = _create_git_workspace(self.sf_root, slug)
        fp = compute_delivery_fingerprint(ws)
        mid = new_id("mis")
        iter_id = new_id("mit")
        now = utc_now_iso()
        pending = {
            "iteration_id": iter_id,
            "iteration_number": 1,
            "proposal_type": "release_99_gate" if is_release_candidate else "iteration_accept",
            "proposal_summary": "Iter 1 candidate",
            "evidence_snapshot": {"clean_room_passed": True, "overall_parity_pct": 100.0 if is_release_candidate else 82.0},
            "delivery_fingerprint": fp,
            "critic_eval": {
                "functional_parity_pct": 100.0 if is_release_candidate else 82.0,
                "ux_parity_pct": 100.0 if is_release_candidate else 82.0,
                "overall_parity_pct": 100.0 if is_release_candidate else 82.0,
                "visual_diff_desktop": 100.0,
                "visual_diff_mobile": 100.0,
                "e2e_passed": 4,
                "e2e_total": 4,
                "blocking_defects": [],
                "residual_notes": [],
            },
            "ws_evidence": {
                "has_package_json": False,
                "has_node_modules": False,
                "build_status": "not_run",
                "typecheck_status": "not_run",
                "unit_test_status": "not_run",
            },
            "clean_room": {"passed": True, "violations": []},
            "reality_audit": {"passed": True, "missing_capabilities": [], "findings": []},
            "ob_stats": {"total": 0, "verified": 0, "verified_pct": 100.0},
            "func_pct": 100.0 if is_release_candidate else 82.0,
            "ux_pct": 100.0 if is_release_candidate else 82.0,
            "overall_pct": 100.0 if is_release_candidate else 82.0,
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
            "is_release_candidate": is_release_candidate,
            "commit_sha": fp.get("git_head", "") if is_release_candidate else "",
            "iter_tokens_before": 0,
            "prev_overall": 0.0,
            "target_parity": 99.0,
        }
        with self.db_a.transaction() as conn:
            conn.execute(
                """
                INSERT INTO missions(
                    id, playbook_key, title, target_url, resolved_url, project_slug, workspace_path,
                    status, current_phase, iteration_count, pending_consensus_json,
                    delivery_fingerprint_json, created_at, updated_at
                ) VALUES (?, 'website-reverse-engineer', ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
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
                    json.dumps(pending, ensure_ascii=False),
                    json.dumps(fp, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO mission_iterations(
                    id, mission_id, iteration_number, phase, objective, status, started_at
                ) VALUES (?, ?, 1, 'build_loop', 'Iter 1', 'voting', ?)
                """,
                (iter_id, mid, now),
            )
        council = {"tally": {"passed": True, "score_pct": 100.0}, "votes": []}
        return mid, iter_id, ws, pending, council

    def _seed_release_ready_mission(self, slug: str, *, with_git: bool = True) -> tuple[str, Path, dict[str, Any]]:
        if with_git:
            ws = _create_git_workspace(self.sf_root, slug)
        else:
            ws = self.sf_root / "projects" / "products" / slug
            ws.mkdir(parents=True, exist_ok=True)
            (ws / "index.html").write_text(f"<h1>{slug}</h1>\n", encoding="utf-8")
        fp = compute_delivery_fingerprint(ws)
        mid = new_id("mis")
        now = utc_now_iso()
        summary = {
            "latest_consensus": {"passed": True, "score_pct": 100.0},
            "acceptance_report": {
                "progress_pct": 100.0,
                "quality_score_pct": 100.0,
                "acceptance": {"completed_100": True, "passed": True},
            },
        }
        with self.db_a.transaction() as conn:
            conn.execute(
                """
                INSERT INTO missions(
                    id, playbook_key, title, target_url, resolved_url, project_slug, workspace_path,
                    status, current_phase, summary_json, delivery_fingerprint_json, created_at, updated_at
                ) VALUES (?, 'website-reverse-engineer', ?, ?, ?, ?, ?, 'running', 'release_ready', ?, ?, ?, ?)
                """,
                (
                    mid,
                    f"Mission {slug}",
                    f"https://{slug}.example/",
                    f"https://{slug}.example/",
                    slug,
                    str(ws),
                    json.dumps(summary, ensure_ascii=False),
                    json.dumps(fp, ensure_ascii=False),
                    now,
                    now,
                ),
            )
        return mid, ws, fp

    def test_stale_backend_proof_cannot_complete_release_ready(self):
        mid, _, _ = self._seed_release_ready_mission("stale-api")
        summary = self.engine_a.get_mission_detail(mid)["mission"]["summary"]
        summary["backend_flows"] = ["tracking"]
        self.engine_a._update_mission(mid, summary_json=summary)
        result = self.engine_a._finalize_release_ready(mid, threading.Event())
        self.assertFalse(result["delivery_verified"])
        self.assertEqual(result["reason"], "backend_evidence_stale")
        self.assertEqual(result["detail"]["mission"]["current_phase"],"build_loop")

    def test_01_verify_execution_leases_conn_equivalence_and_no_nested_connect(self) -> None:
        """Shared verifier on existing conn matches standalone call across all cases and opens no nested connection."""
        keys = ["global:heavy_slot", "project:eq-proj"]
        acq = self.db_a.acquire_execution_leases(
            keys,
            holder_id="holder_eq",
            workload_kind="mission_cycle",
            project_slug="eq-proj",
            ttl_seconds=60,
            host_boot_id="boot-alpha|pid=123",
        )
        self.assertTrue(acq["acquired"])
        acq_map: dict[str, str] = {}
        self.assertTrue(
            self.db_a.verify_execution_leases(
                keys, "holder_eq", host_boot_id="boot-alpha", out_acquired_at=acq_map
            )
        )
        self.assertEqual(set(acq_map.keys()), set(keys))

        cases = [
            ("valid", keys, "holder_eq", "boot-alpha", None, acq_map, True),
            ("missing_key", [*keys, "project:missing"], "holder_eq", "boot-alpha", None, None, False),
            ("wrong_holder", keys, "holder_other", "boot-alpha", None, None, False),
            ("wrong_boot", keys, "holder_eq", "boot-beta", None, None, False),
            ("expired", keys, "holder_eq", "boot-alpha", _add_seconds_iso(300), None, False),
            ("empty_keys", [], "holder_eq", "boot-alpha", None, None, False),
            ("empty_holder", keys, "", "boot-alpha", None, None, False),
            ("aba_mismatch", keys, "holder_eq", "boot-alpha", None, {k: "1999-01-01T00:00:00.000000Z" for k in keys}, False),
        ]
        for name, c_keys, c_holder, c_boot, c_now, c_exp_acq, expected in cases:
            with self.subTest(case=name):
                standalone = self.db_a.verify_execution_leases(
                    c_keys, c_holder, host_boot_id=c_boot, now_iso=c_now, expected_acquired_at=c_exp_acq
                )
                with self.db_a.transaction() as conn:
                    with mock.patch.object(self.db_a, "connection", side_effect=AssertionError("nested connection opened")):
                        on_conn = self.db_a.verify_execution_leases(
                            c_keys,
                            c_holder,
                            host_boot_id=c_boot,
                            now_iso=c_now,
                            conn=conn,
                            expected_acquired_at=c_exp_acq,
                        )
                self.assertEqual(standalone, expected)
                self.assertEqual(on_conn, expected)

    def test_02_release_ready_defers_on_lease_transfer_during_fingerprint(self) -> None:
        """Lease stolen on independent SQLite connection during fingerprint prevents completion and mismatch overwrites."""
        for mutate_ws in (False, True):
            with self.subTest(mutate_ws=mutate_ws):
                slug = f"rr-race-{int(mutate_ws)}"
                mid, ws, _ = self._seed_release_ready_mission(slug, with_git=False)
                keys = ["global:heavy_slot", f"project:{slug}"]
                self.assertTrue(
                    self.db_a.acquire_execution_leases(
                        keys, holder_id="worker_A", workload_kind="mission_cycle", project_slug=slug, ttl_seconds=60
                    )["acquired"]
                )
                barrier = threading.Barrier(2)

                def _steal_lease() -> None:
                    barrier.wait(timeout=5)
                    with self.db_b.transaction() as conn:
                        conn.execute(
                            "UPDATE factory_execution_leases SET expires_at = ? WHERE holder_id = ?",
                            (_add_seconds_iso(-5), "worker_A"),
                        )
                    r = self.db_b.acquire_execution_leases(
                        keys, holder_id="worker_B", workload_kind="mission_cycle", project_slug=slug, ttl_seconds=60
                    )
                    assert r["acquired"], r
                    barrier.wait(timeout=5)

                t = threading.Thread(target=_steal_lease, daemon=True)
                t.start()
                orig_fp = compute_delivery_fingerprint

                def _hooked_fp(path: Path) -> dict[str, Any]:
                    if mutate_ws:
                        (ws / "index.html").write_text("<h1>changed</h1>\n", encoding="utf-8")
                    res = orig_fp(path)
                    barrier.wait(timeout=5)
                    barrier.wait(timeout=5)
                    return res

                with (
                    mock.patch("control_plane.mission_engine.compute_delivery_fingerprint", side_effect=_hooked_fp),
                    mock.patch("control_plane.autonomous_director._ensure_project_git_repo") as git_init_mock,
                ):
                    out = self.engine_a._finalize_release_ready(
                        mid, threading.Event(), lease_keys=keys, lease_holder_id="worker_A"
                    )
                t.join(timeout=5)

                self.assertTrue(out.get("deferred"))
                self.assertEqual(out.get("reason"), "lease_lost")
                git_init_mock.assert_not_called()
                d = self.engine_a.get_mission_detail(mid)
                assert d is not None
                self.assertEqual(d["mission"]["status"], "running")
                self.assertEqual(d["mission"]["current_phase"], "release_ready")
                self.assertIsNone(d["mission"]["completed_at"])
                self.assertEqual(len(d["events"]), 0)
                self.db_b.release_execution_leases(keys, "worker_B")

    def test_03_release_ready_state_guard_rollback_and_happy_path(self) -> None:
        """_finalize_release_ready guards against stale mission state, rolls back atomically, and preserves happy/non-leased paths."""
        # 1) Owner B already completed -> Worker A defers without overwriting
        mid_done, _, _ = self._seed_release_ready_mission("rr-already-done")
        self.engine_b._update_mission(mid_done, status="completed", completed_at=utc_now_iso())
        out_done = self.engine_a._finalize_release_ready(mid_done, threading.Event())
        self.assertTrue(out_done.get("deferred"))
        self.assertEqual(out_done.get("reason"), "mission_state_changed")
        self.assertEqual(self.engine_a.get_mission_detail(mid_done)["mission"]["status"], "completed")

        # 2) Mid-transaction error in mismatch branch rolls back mission update too
        mid_err, ws_err, _ = self._seed_release_ready_mission("rr-rollback")
        (ws_err / "index.html").write_text("<h1>dirty</h1>\n", encoding="utf-8")
        with mock.patch.object(
            self.engine_a, "_insert_event_on_conn", side_effect=sqlite3.OperationalError("injected event fail")
        ):
            with self.assertRaisesRegex(sqlite3.OperationalError, "injected event fail"):
                self.engine_a._finalize_release_ready(mid_err, threading.Event())
        d_err = self.engine_a.get_mission_detail(mid_err)
        assert d_err is not None
        self.assertEqual(d_err["mission"]["status"], "running")
        self.assertEqual(d_err["mission"]["current_phase"], "release_ready")
        self.assertEqual(len(d_err["events"]), 0)

        # 3) Happy path with valid lease and non-leased direct call
        mid_ok, _, _ = self._seed_release_ready_mission("rr-ok")
        keys = ["global:heavy_slot", "project:rr-ok"]
        self.assertTrue(
            self.db_a.acquire_execution_leases(keys, holder_id="h_ok", workload_kind="mission_cycle", project_slug="rr-ok")["acquired"]
        )
        res_ok = self.engine_a._finalize_release_ready(mid_ok, threading.Event(), lease_keys=keys, lease_holder_id="h_ok")
        self.assertTrue(res_ok.get("delivery_verified"))
        self.assertEqual(res_ok["detail"]["mission"]["status"], "completed")
        self.db_a.release_execution_leases(keys, "h_ok")

        mid_nolease, _, _ = self._seed_release_ready_mission("rr-nolease")
        res_nl = self.engine_a._finalize_release_ready(mid_nolease, threading.Event())
        self.assertTrue(res_nl.get("delivery_verified"))
        self.assertEqual(res_nl["detail"]["mission"]["status"], "completed")

    def test_04_consensus_outcome_defers_on_lease_transfer_after_acceptance(self) -> None:
        """Transferring lease from Worker A to Worker B after acceptance produces 0 DB writes and 0 manifest/postmortem."""
        slug = "cons-transfer"
        mid, iter_id, ws, pending, council = self._seed_consensus_mission(slug, is_release_candidate=True)
        keys = ["global:heavy_slot", f"project:{slug}"]
        self.assertTrue(
            self.db_a.acquire_execution_leases(
                keys, holder_id="worker_A", workload_kind="mission_cycle", project_slug=slug, ttl_seconds=60
            )["acquired"]
        )
        barrier = threading.Barrier(2)

        def _worker_b_takeover() -> None:
            barrier.wait(timeout=5)
            with self.db_b.transaction() as conn:
                conn.execute(
                    "UPDATE factory_execution_leases SET expires_at = ? WHERE holder_id = ?",
                    (_add_seconds_iso(-5), "worker_A"),
                )
            acq = self.db_b.acquire_execution_leases(
                keys, holder_id="worker_B", workload_kind="mission_cycle", project_slug=slug, ttl_seconds=60
            )
            assert acq["acquired"], acq
            barrier.wait(timeout=5)

        t = threading.Thread(target=_worker_b_takeover, daemon=True)
        t.start()
        orig_eval = evaluate_website_acceptance_gates

        def _hooked_eval(*args: Any, **kwargs: Any) -> dict[str, Any]:
            rep = orig_eval(*args, **kwargs)
            barrier.wait(timeout=5)
            barrier.wait(timeout=5)
            return rep

        with (
            mock.patch("control_plane.mission_engine.evaluate_website_acceptance_gates", side_effect=_hooked_eval),
            mock.patch("control_plane.mission_engine._prune_mission_artifacts") as prune_mock,
            mock.patch.object(self.engine_a, "_auto_commit_milestone") as commit_mock,
        ):
            out = self.engine_a._finalize_consensus_outcome(
                mission_id=mid,
                pending_state=pending,
                council=council,
                round_duration_sec=1.2,
                lease_keys=keys,
                lease_holder_id="worker_A",
            )
        t.join(timeout=5)

        self.assertTrue(out.get("deferred"))
        self.assertEqual(out.get("reason"), "lease_lost")
        prune_mock.assert_not_called()
        commit_mock.assert_not_called()

        detail = self.engine_a.get_mission_detail(mid)
        assert detail is not None
        self.assertEqual(detail["mission"]["status"], "consensus_review")
        self.assertEqual(detail["mission"]["current_phase"], "consensus_gate")
        self.assertEqual(detail["iterations"][0]["id"], iter_id)
        self.assertEqual(detail["iterations"][0]["status"], "voting")
        self.assertIsNone(detail["iterations"][0]["completed_at"])
        self.assertEqual(len(detail["events"]), 0)
        self.assertFalse((self.sf_root / "releases" / slug / "manifest.json").exists())
        self.assertFalse((ws / ".mission-artifacts" / "efficiency-postmortem.md").exists())
        self.db_b.release_execution_leases(keys, "worker_B")

    def test_05_consensus_outcome_defers_on_expiry_missing_key_wrong_holder_boot_and_aba(self) -> None:
        """Lease expiry, missing key, wrong holder, wrong boot, or same-holder ABA reacquire after acceptance all defer."""
        scenarios = ("expired", "missing_key", "wrong_holder", "wrong_boot", "aba_reacquire_same_holder")
        for scen in scenarios:
            with self.subTest(scenario=scen):
                slug = f"cons-{scen[:12]}"
                mid, _, ws, pending, council = self._seed_consensus_mission(slug, is_release_candidate=True)
                keys = ["global:heavy_slot", f"project:{slug}"]
                holder = f"holder_{scen}"
                self.assertTrue(
                    self.db_a.acquire_execution_leases(
                        keys, holder_id=holder, workload_kind="mission_cycle", project_slug=slug, ttl_seconds=60
                    )["acquired"]
                )

                orig_eval = evaluate_website_acceptance_gates

                def _mutate_during_acceptance(*args: Any, _scen: str = scen, _keys: list[str] = keys, _holder: str = holder, _slug: str = slug, **kwargs: Any) -> dict[str, Any]:
                    rep = orig_eval(*args, **kwargs)
                    if _scen == "expired":
                        with self.db_b.transaction() as conn:
                            conn.execute(
                                "UPDATE factory_execution_leases SET expires_at = ? WHERE holder_id = ?",
                                (_add_seconds_iso(-1), _holder),
                            )
                    elif _scen == "missing_key":
                        with self.db_b.transaction() as conn:
                            conn.execute("DELETE FROM factory_execution_leases WHERE lease_key = ?", (_keys[1],))
                    elif _scen == "wrong_holder":
                        with self.db_b.transaction() as conn:
                            conn.execute(
                                "UPDATE factory_execution_leases SET holder_id = 'other_owner' WHERE lease_key = ?",
                                (_keys[0],),
                            )
                    elif _scen == "wrong_boot":
                        with self.db_b.transaction() as conn:
                            conn.execute(
                                "UPDATE factory_execution_leases SET host_boot_id = 'different-boot-id|pid=99999' WHERE lease_key = ?",
                                (_keys[0],),
                            )
                    elif _scen == "aba_reacquire_same_holder":
                        # Release and re-acquire with the exact same holder_id on the same boot (new acquired_at epoch!)
                        self.db_b.release_execution_leases(_keys, _holder)
                        time.sleep(0.005)
                        reacq = self.db_b.acquire_execution_leases(
                            _keys, holder_id=_holder, workload_kind="mission_cycle", project_slug=_slug, ttl_seconds=60
                        )
                        assert reacq["acquired"], reacq
                    return rep

                with mock.patch("control_plane.mission_engine.evaluate_website_acceptance_gates", side_effect=_mutate_during_acceptance):
                    out = self.engine_a._finalize_consensus_outcome(
                        mission_id=mid,
                        pending_state=pending,
                        council=council,
                        round_duration_sec=1.0,
                        lease_keys=keys,
                        lease_holder_id=holder,
                    )

                self.assertTrue(out.get("deferred"), f"{scen} should defer, got {out}")
                self.assertEqual(out.get("reason"), "lease_lost")
                detail = self.engine_a.get_mission_detail(mid)
                assert detail is not None
                self.assertEqual(detail["mission"]["status"], "consensus_review")
                self.assertEqual(detail["iterations"][0]["status"], "voting")
                self.assertEqual(len(detail["events"]), 0)
                self.assertFalse((self.sf_root / "releases" / slug / "manifest.json").exists())
                self.assertFalse((ws / ".mission-artifacts" / "efficiency-postmortem.md").exists())
                with self.db_b.transaction() as conn:
                    conn.execute("DELETE FROM factory_execution_leases")

    def test_06_lock_contention_and_post_lock_timestamp_expiry(self) -> None:
        """While Worker A waits on BEGIN IMMEDIATE writer lock, Worker B steals/expires lease; A sees it after acquiring lock."""
        for mode in ("stolen_under_lock", "expired_while_waiting_for_lock"):
            with self.subTest(mode=mode):
                slug = f"cons-lock-{mode[:6]}"
                mid, _, ws, pending, council = self._seed_consensus_mission(slug, is_release_candidate=True)
                keys = ["global:heavy_slot", f"project:{slug}"]
                ttl = 60.0 if mode == "stolen_under_lock" else 0.25
                self.assertTrue(
                    self.db_a.acquire_execution_leases(
                        keys, holder_id="worker_A", workload_kind="mission_cycle", project_slug=slug, ttl_seconds=ttl
                    )["acquired"]
                )

                lock_acquired = threading.Event()
                a_approaching_txn = threading.Event()

                def _holder_b_writer() -> None:
                    with self.db_b.transaction() as conn:
                        lock_acquired.set()
                        a_approaching_txn.wait(timeout=5)
                        if mode == "stolen_under_lock":
                            conn.execute(
                                "UPDATE factory_execution_leases SET holder_id = 'worker_B' WHERE lease_key IN (?, ?)",
                                tuple(keys),
                            )
                            time.sleep(0.15)
                        else:
                            # Hold writer lock past Worker A's 0.25s TTL so A's post-lock timestamp sees expiry!
                            time.sleep(0.40)

                t = threading.Thread(target=_holder_b_writer, daemon=True)
                t.start()
                self.assertTrue(lock_acquired.wait(timeout=5))

                orig_prune = __import__(
                    "control_plane.mission_engine", fromlist=["_prune_mission_artifacts"]
                )._prune_mission_artifacts

                def _signal_after_prune(*args: Any, **kwargs: Any) -> dict[str, Any]:
                    res = orig_prune(*args, **kwargs)
                    a_approaching_txn.set()
                    return res

                with mock.patch("control_plane.mission_engine._prune_mission_artifacts", side_effect=_signal_after_prune):
                    out = self.engine_a._finalize_consensus_outcome(
                        mission_id=mid,
                        pending_state=pending,
                        council=council,
                        round_duration_sec=0.5,
                        lease_keys=keys,
                        lease_holder_id="worker_A",
                    )
                t.join(timeout=5)

                self.assertTrue(out.get("deferred"), f"{mode} should defer, got {out}")
                self.assertEqual(out.get("reason"), "lease_lost")
                detail = self.engine_a.get_mission_detail(mid)
                assert detail is not None
                self.assertEqual(detail["mission"]["status"], "consensus_review")
                self.assertEqual(detail["iterations"][0]["status"], "voting")
                self.assertEqual(len(detail["events"]), 0)
                self.assertFalse((self.sf_root / "releases" / slug / "manifest.json").exists())
                with self.db_b.transaction() as conn:
                    conn.execute("DELETE FROM factory_execution_leases")

    def test_07_consensus_outcome_atomic_rollback_on_mid_transaction_error(self) -> None:
        """Failure between mission_iterations update and missions update rolls back both tables with 0 partial state."""
        slug = "cons-rollback"
        mid, _, ws, pending, council = self._seed_consensus_mission(slug, is_release_candidate=True)
        keys = ["global:heavy_slot", f"project:{slug}"]
        self.assertTrue(
            self.db_a.acquire_execution_leases(
                keys, holder_id="worker_A", workload_kind="mission_cycle", project_slug=slug, ttl_seconds=60
            )["acquired"]
        )

        with mock.patch.object(
            self.engine_a, "_update_mission_on_conn", side_effect=sqlite3.OperationalError("simulated mid-txn failure")
        ):
            with self.assertRaisesRegex(sqlite3.OperationalError, "simulated mid-txn failure"):
                self.engine_a._finalize_consensus_outcome(
                    mission_id=mid,
                    pending_state=pending,
                    council=council,
                    round_duration_sec=1.0,
                    lease_keys=keys,
                    lease_holder_id="worker_A",
                )

        detail = self.engine_a.get_mission_detail(mid)
        assert detail is not None
        self.assertEqual(detail["iterations"][0]["status"], "voting")
        self.assertIsNone(detail["iterations"][0]["completed_at"])
        self.assertEqual(detail["mission"]["status"], "consensus_review")
        self.assertEqual(len(detail["events"]), 0)
        self.assertFalse((self.sf_root / "releases" / slug / "manifest.json").exists())
        self.assertFalse((ws / ".mission-artifacts" / "efficiency-postmortem.md").exists())
        self.db_a.release_execution_leases(keys, "worker_A")

    def test_08_owner_b_already_finalized_prevents_stale_overwrite(self) -> None:
        """If new owner B already finalized the mission or iteration, Worker A defers without overwriting B's commit."""
        # Case A: Owner B completed the mission
        slug_a = "cons-ownerb-done"
        mid_a, _, _, pending_a, council_a = self._seed_consensus_mission(slug_a, is_release_candidate=True)
        res_b = self.engine_b._finalize_consensus_outcome(
            mission_id=mid_a, pending_state=pending_a, council=council_a, round_duration_sec=1.0
        )
        self.assertEqual(res_b["detail"]["mission"]["status"], "completed")
        events_after_b = len(res_b["detail"]["events"])

        # Stale worker A tries to finalize the same pending_state as non-completed/rejected
        stale_council = {"tally": {"passed": False, "score_pct": 10.0}, "votes": []}
        res_a = self.engine_a._finalize_consensus_outcome(
            mission_id=mid_a, pending_state=pending_a, council=stale_council, round_duration_sec=2.0
        )
        self.assertTrue(res_a.get("deferred"))
        self.assertEqual(res_a.get("reason"), "mission_state_changed")
        d_a = self.engine_a.get_mission_detail(mid_a)
        assert d_a is not None
        self.assertEqual(d_a["mission"]["status"], "completed")
        self.assertEqual(d_a["iterations"][0]["status"], "approved")
        self.assertEqual(len(d_a["events"]), events_after_b)

        # Case B: Owner B finalized intermediate iteration -> running/build_loop, iter_1='approved'
        slug_b = "cons-ownerb-iter"
        mid_b, _, _, pending_b, council_b = self._seed_consensus_mission(slug_b, is_release_candidate=False)
        res_b2 = self.engine_b._finalize_consensus_outcome(
            mission_id=mid_b, pending_state=pending_b, council=council_b, round_duration_sec=1.0
        )
        self.assertEqual(res_b2["detail"]["mission"]["status"], "running")
        self.assertEqual(res_b2["detail"]["iterations"][0]["status"], "approved")
        events_b2 = len(res_b2["detail"]["events"])

        res_a2 = self.engine_a._finalize_consensus_outcome(
            mission_id=mid_b, pending_state=pending_b, council=stale_council, round_duration_sec=2.0
        )
        self.assertTrue(res_a2.get("deferred"))
        self.assertEqual(res_a2.get("reason"), "iteration_already_finalized")
        d_b = self.engine_a.get_mission_detail(mid_b)
        assert d_b is not None
        self.assertEqual(d_b["iterations"][0]["status"], "approved")
        self.assertEqual(len(d_b["events"]), events_b2)

    def test_09_heartbeat_renewal_happy_paths_resume_and_retry(self) -> None:
        """Valid heartbeat renewal preserves acquired_at and succeeds; resume + retry complete cleanly with 0 duplicates."""
        # 1) Valid heartbeat renewal across slow acceptance
        slug = "cons-hb-ok"
        mid, _, ws, pending, council = self._seed_consensus_mission(slug, is_release_candidate=True)
        keys = ["global:heavy_slot", f"project:{slug}"]
        holder = new_id("lease_hb")
        self.assertTrue(
            self.db_a.acquire_execution_leases(
                keys, holder_id=holder, workload_kind="mission_cycle", project_slug=slug, ttl_seconds=0.4
            )["acquired"]
        )
        hb = ExecutionLeaseHeartbeat(
            self.db_a, keys=keys, holder_id=holder, ttl_seconds=0.4, interval_seconds=0.10
        ).start()
        orig_eval = evaluate_website_acceptance_gates

        def _slow_eval(*args: Any, **kwargs: Any) -> dict[str, Any]:
            time.sleep(0.55)
            return orig_eval(*args, **kwargs)

        try:
            with mock.patch("control_plane.mission_engine.evaluate_website_acceptance_gates", side_effect=_slow_eval):
                res = self.engine_a._finalize_consensus_outcome(
                    mission_id=mid,
                    pending_state=pending,
                    council=council,
                    round_duration_sec=0.6,
                    lease_hb=hb,
                    lease_keys=keys,
                    lease_holder_id=holder,
                )
            self.assertFalse(res.get("deferred", False))
            self.assertGreaterEqual(hb.renew_count, 2)
            self.assertEqual(res["detail"]["mission"]["status"], "completed")
            self.assertEqual(res["detail"]["iterations"][0]["status"], "approved")
            self.assertTrue((self.sf_root / "releases" / slug / "manifest.json").is_file())
            self.assertTrue((ws / ".mission-artifacts" / "efficiency-postmortem.md").is_file())
        finally:
            hb.stop()
            self.db_a.release_execution_leases(keys, holder)

        # 2) Resume consensus gate: first attempt loses lease during acceptance -> defers; retry completes with 1 iteration
        slug_r = "cons-resume-retry"
        mid_r, iter_r, _, _, _ = self._seed_consensus_mission(slug_r, is_release_candidate=True)
        now = utc_now_iso()
        with self.db_a.transaction() as conn:
            conn.execute(
                """
                INSERT INTO mission_agents(
                    id, mission_id, role_key, display_name, department, model_gateway,
                    voting_weight, can_vote, status, created_at, updated_at
                ) VALUES (?, ?, 'ceo', 'CEO', 'executive', 'agy_local', 1.0, 1, 'active', ?, ?)
                """,
                (new_id("mag"), mid_r, now, now),
            )

        def _fake_gw(*_a: Any, **_kw: Any) -> dict[str, Any]:
            return {
                "ok": True,
                "reply": '```json\n{"vote": "approve", "confidence_pct": 95, "rationale": "ok"}\n```',
                "usage": {"total_tokens": 10},
            }

        eng_resume = MissionEngine(
            self.db_a, self.guard, self.gov, sf_root=self.sf_root, gateway_executor=_fake_gw, run_external_tools=False
        )
        keys_r = ["global:heavy_slot", f"project:{slug_r}"]
        self.assertTrue(
            self.db_a.acquire_execution_leases(
                keys_r, holder_id="worker_first", workload_kind="mission_cycle", project_slug=slug_r, ttl_seconds=60
            )["acquired"]
        )

        def _expire_once(*args: Any, **kwargs: Any) -> dict[str, Any]:
            rep = orig_eval(*args, **kwargs)
            self.db_b.release_execution_leases(keys_r, "worker_first")
            return rep

        with mock.patch("control_plane.mission_engine.evaluate_website_acceptance_gates", side_effect=_expire_once):
            first_try = eng_resume.execute_cycle(
                mid_r, force_resource=True, lease_holder_id="worker_first", release_lease=True
            )
        self.assertTrue(first_try.get("deferred"))
        self.assertEqual(first_try.get("reason"), "lease_lost")
        d_mid = eng_resume.get_mission_detail(mid_r)
        assert d_mid is not None
        self.assertEqual(d_mid["mission"]["status"], "consensus_review")
        self.assertEqual(d_mid["iterations"][0]["id"], iter_r)
        self.assertEqual(d_mid["iterations"][0]["status"], "voting")

        # Retry with fresh worker lease via execute_cycle -> completes cleanly with no duplicate iteration or deferred loop
        second_try = eng_resume.execute_cycle(mid_r, force_resource=True)
        self.assertFalse(second_try.get("deferred", False))
        self.assertTrue(second_try.get("resumed_consensus"))
        self.assertEqual(second_try["detail"]["mission"]["status"], "completed")
        self.assertEqual(len(second_try["detail"]["iterations"]), 1)
        self.assertEqual(second_try["detail"]["iterations"][0]["status"], "approved")
        self.assertEqual(self.db_a.list_execution_leases(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
