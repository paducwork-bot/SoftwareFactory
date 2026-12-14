#!/usr/bin/env python3
"""Focused Regression Suite for Hướng B Production Fixes (B1, B2, B3).

Covers:
  - B1 (mission_engine.py): Preserving `voting` iteration state during `consensus_gate`
    quota/resource backoff, terminal-row update guards, legacy `'blocked'` self-heal,
    fingerprint-drift cleanup, terminal-row re-vote block, and cancellation deferral.
  - B2 (run_manager.py): `_spawn_monitor` cleanup on `Thread.start()` error, safe
    `shutdown()` join with unstarted threads, `_launch_run` slot release on monitor spawn
    failure, and `_monitor_loop` identity-guarded cleanup.
  - B3a (factory_self_optimizer.py): Partitioning timeouts by `(timeout_source, run_kind,
    execution_profile, adapter_id)`, excluding non-timeout diagnostics (`no such column:
    timeout_seconds`, validation errors), targeted timeout opportunities, and excluding
    already-partitioned timeouts from the generic reliability catch-all.
  - B3b (factory_self_optimizer.py): Scoping website telemetry to `website-reverse-engineer`,
    applying `cutoff_iso` to `mission_obligations`, preferring structured `payload_json` for
    failover hotspots, and redacting credentials/headers/URL userinfo/tokens across digest.
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(SF_ROOT / "dashboard"), str(SF_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from test_control_plane_cp1 import _make_test_guard  # noqa: E402
from control_plane.contracts import ExecutionStatus, utc_now_iso  # noqa: E402
from control_plane.db import ControlPlaneDB  # noqa: E402
from control_plane.factory_self_optimizer import (  # noqa: E402
    _classify_timeout_source,
    _extract_failover_hotspot_model,
    _normalize_run_error_family,
    _redact_sensitive_text,
    _sanitize_url_for_telemetry,
    collect_factory_self_signals,
    synthesize_factory_opportunities,
)
from control_plane.kaizen_benchmark import _fingerprint  # noqa: E402
from control_plane.mission_engine import MissionEngine  # noqa: E402
from control_plane.mission_playbooks import compute_delivery_fingerprint  # noqa: E402
from control_plane.resource_governor import ResourceGovernor  # noqa: E402
from control_plane.run_manager import RunManager  # noqa: E402


def _seed_adapters(db: ControlPlaneDB) -> None:
    for aid in ("agy_local", "codex_local", "custom_api_9router"):
        db.upsert_adapter_capability(
            aid,
            cli_version="1.0.0",
            binary_path=f"/usr/local/bin/{aid}",
            supports_streaming=True,
            supports_cancellation=True,
            supports_native_resume=True,
            supports_readonly=True,
            supports_structured_out=True,
            supports_usage_metrics=True,
            verification_status="verified",
            production_enabled=True,
        )


def _make_sandbox_tmp(prefix: str) -> tempfile.TemporaryDirectory:
    sandbox_root = SF_ROOT / "sandbox"
    sandbox_root.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(prefix=prefix, dir=str(sandbox_root))


class TestB1MissionConsensusBackoff(unittest.TestCase):
    """B1: MissionEngine consensus_gate backoff & resume hardening."""

    def setUp(self) -> None:
        self._tmp = _make_sandbox_tmp("sf_b1_")
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()
        _seed_adapters(self.db)
        self.gov = ResourceGovernor(
            self.db,
            self.guard,
            host_probe=lambda: {
                "ram_total_mb": 24576,
                "ram_available_mb": 16384,
                "ram_used_pct": 33.3,
                "ram_pressure_level": "normal",
                "cpu_load_1m": 1.0,
                "cpu_cores": 10,
                "disk_free_gb": 1200.0,
            },
        )
        self.engine = MissionEngine(self.db, self.guard, self.gov, sf_root=SF_ROOT)
        self.engine.notifier.notify_exception = lambda **kwargs: {"ok": True, "skipped": True}
        self.ws = Path(self._tmp.name) / "mission_ws"
        self.ws.mkdir()
        (self.ws / "index.html").write_text("<h1>Hello Parity</h1>\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.db.close_all_connections()
        self._tmp.cleanup()

    def _seed_mission_with_agent(
        self,
        mission_id: str,
        *,
        status: str = "consensus_review",
        phase: str = "consensus_gate",
        pending_consensus: dict | None = None,
    ) -> dict:
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO missions (
                    id, playbook_key, title, target_url, project_slug, workspace_path,
                    status, current_phase, iteration_count, pending_consensus_json,
                    created_at, updated_at
                )
                VALUES (?, 'website-reverse-engineer', 'Test Web Clone', 'https://example.com',
                        'web-clone', ?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    mission_id,
                    str(self.ws),
                    status,
                    phase,
                    json.dumps(pending_consensus or {}),
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO mission_agents (
                    id, mission_id, role_key, display_name, department, model_gateway, model_name,
                    voting_weight, can_vote, status, created_at, updated_at
                )
                VALUES (?, ?, 'ux_parity_critic', 'UX Critic', 'verification', 'codex_local', 'gpt-6.3-astra',
                        1.0, 1, 'idle', ?, ?)
                """,
                (f"mag_{mission_id}", mission_id, now, now),
            )
        detail = self.engine.get_mission_detail(mission_id)
        assert detail is not None
        return detail["mission"]

    def _insert_iteration(
        self,
        iter_id: str,
        mission_id: str,
        iter_num: int,
        *,
        status: str = "voting",
        work_summary: str = "Built parity pass",
        completed_at: str | None = None,
    ) -> None:
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO mission_iterations (
                    id, mission_id, iteration_number, phase, objective, status,
                    work_summary, started_at, completed_at
                )
                VALUES (?, ?, ?, 'consensus_gate', 'Reach 99%', ?, ?, ?, ?)
                """,
                (iter_id, mission_id, iter_num, status, work_summary, now, completed_at),
            )

    def _get_iter(self, iter_id: str) -> dict:
        with self.db.connection() as conn:
            row = conn.execute("SELECT * FROM mission_iterations WHERE id = ?", (iter_id,)).fetchone()
            assert row is not None
            return dict(row)

    def test_consensus_backoff_preserves_voting_and_guards_terminal_rows(self) -> None:
        m = self._seed_mission_with_agent("mis_b1_1")
        self._insert_iteration("iter_vote_1", "mis_b1_1", 1, status="voting", work_summary="Real build output")

        # Quota backoff at consensus_gate MUST keep iteration in 'voting' with completed_at NULL
        res_q = self.engine._defer_for_quota_backoff(
            mission_id="mis_b1_1",
            mission=m,
            agent_role="ceo",
            err_msg="All models cooled down",
            retry_in_seconds=120,
            iteration_id="iter_vote_1",
            iteration_number=1,
            phase_to_keep="consensus_gate",
        )
        self.assertTrue(res_q["deferred"])
        it1 = self._get_iter("iter_vote_1")
        self.assertEqual(it1["status"], "voting")
        self.assertIsNone(it1["completed_at"])
        self.assertEqual(it1["work_summary"], "Real build output")

        # Resource busy backoff at consensus_gate MUST also preserve 'voting'
        res_r = self.engine._defer_for_resource_busy(
            mission_id="mis_b1_1",
            mission=m,
            agent_role="ceo",
            err_msg="Slot busy",
            retry_in_seconds=45,
            iteration_id="iter_vote_1",
            iteration_number=1,
            phase_to_keep="consensus_gate",
            rollback_iteration=False,
        )
        self.assertTrue(res_r["deferred"])
        it2 = self._get_iter("iter_vote_1")
        self.assertEqual(it2["status"], "voting")
        self.assertIsNone(it2["completed_at"])
        self.assertEqual(it2["work_summary"], "Real build output")

        # Terminal rows ('approved', 'rejected') MUST NEVER be overwritten to 'blocked'
        done_ts = utc_now_iso()
        self._insert_iteration(
            "iter_done_2", "mis_b1_1", 2, status="approved", work_summary="Finalized win", completed_at=done_ts
        )
        self.engine._defer_for_quota_backoff(
            mission_id="mis_b1_1",
            mission=m,
            agent_role="builder",
            err_msg="Quota exhausted",
            iteration_id="iter_done_2",
            iteration_number=2,
            phase_to_keep="build_loop",
        )
        it_done = self._get_iter("iter_done_2")
        self.assertEqual(it_done["status"], "approved")
        self.assertEqual(it_done["work_summary"], "Finalized win")

        self.engine._defer_for_resource_busy(
            mission_id="mis_b1_1",
            mission=m,
            agent_role="builder",
            err_msg="RAM busy",
            iteration_id="iter_done_2",
            iteration_number=2,
            phase_to_keep="build_loop",
            rollback_iteration=False,
        )
        it_done2 = self._get_iter("iter_done_2")
        self.assertEqual(it_done2["status"], "approved")
        self.assertEqual(it_done2["work_summary"], "Finalized win")

    def test_resume_consensus_self_heal_cancel_drift_and_terminal_guard(self) -> None:
        fp = compute_delivery_fingerprint(self.ws)

        # 1) Legacy 'blocked' Quota backoff row self-heals to 'voting' and honours cancellation deferral
        pending_legacy = {
            "iteration_id": "iter_legacy_1",
            "iteration_number": 1,
            "proposal_type": "iteration_accept",
            "proposal_summary": "Round 1",
            "delivery_fingerprint": fp,
            "evidence_snapshot": {"overall_parity": 91.0},
        }
        self._seed_mission_with_agent("mis_b1_heal", pending_consensus=pending_legacy)
        self._insert_iteration(
            "iter_legacy_1",
            "mis_b1_heal",
            1,
            status="blocked",
            work_summary="Quota backoff (180s): all gateways cooling down",
            completed_at=utc_now_iso(),
        )
        cancel_ev = threading.Event()
        with mock.patch.object(
            self.engine,
            "_run_consensus_council",
            return_value={"ok": False, "cancelled": True, "votes": []},
        ), mock.patch.object(self.engine, "_finalize_consensus_outcome") as fin_mock:
            res_cancel = self.engine._resume_consensus_gate("mis_b1_heal", cancel_ev)

        self.assertTrue(res_cancel["deferred"])
        self.assertEqual(res_cancel["reason"], "cancelled_during_consensus")
        fin_mock.assert_not_called()
        healed = self._get_iter("iter_legacy_1")
        self.assertEqual(healed["status"], "voting")
        self.assertIsNone(healed["completed_at"])

        # 2) Delivery fingerprint drift closes orphaned 'voting' row and returns to build_loop
        drifted_fp = {**fp, "working_tree_hash": "stale_deadbeef_0000"}
        pending_drift = {
            "iteration_id": "iter_drift_1",
            "iteration_number": 1,
            "proposal_type": "iteration_accept",
            "delivery_fingerprint": drifted_fp,
        }
        self._seed_mission_with_agent("mis_b1_drift", pending_consensus=pending_drift)
        self._insert_iteration("iter_drift_1", "mis_b1_drift", 1, status="voting", work_summary="Pre-drift")
        res_drift = self.engine._resume_consensus_gate("mis_b1_drift", threading.Event())
        self.assertFalse(res_drift["recovered"])
        self.assertEqual(res_drift["reason"], "delivery_version_changed")
        drifted_it = self._get_iter("iter_drift_1")
        self.assertEqual(drifted_it["status"], "blocked")
        self.assertIsNotNone(drifted_it["completed_at"])

        # 3) Already-terminal iteration is NEVER reopened or re-voted
        pending_term = {
            "iteration_id": "iter_term_1",
            "iteration_number": 1,
            "proposal_type": "iteration_accept",
            "delivery_fingerprint": fp,
        }
        self._seed_mission_with_agent("mis_b1_term", pending_consensus=pending_term)
        self._insert_iteration(
            "iter_term_1", "mis_b1_term", 1, status="approved", work_summary="Already approved", completed_at=utc_now_iso()
        )
        with mock.patch.object(self.engine, "_run_consensus_council") as council_mock:
            res_term = self.engine._resume_consensus_gate("mis_b1_term", threading.Event())
        self.assertFalse(res_term["recovered"])
        self.assertEqual(res_term["reason"], "iteration_already_terminal:approved")
        council_mock.assert_not_called()
        self.assertEqual(self._get_iter("iter_term_1")["status"], "approved")


class TestB2RunManagerMonitorLifecycle(unittest.TestCase):
    """B2: RunManager monitor registration, cleanup, shutdown, and slot release."""

    def setUp(self) -> None:
        self._tmp = _make_sandbox_tmp("sf_b2_")
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()
        _seed_adapters(self.db)
        self.gov = ResourceGovernor(
            self.db,
            self.guard,
            host_probe=lambda: {
                "ram_total_mb": 24576,
                "ram_available_mb": 16384,
                "ram_used_pct": 33.3,
                "ram_pressure_level": "normal",
                "cpu_load_1m": 1.0,
                "cpu_cores": 10,
                "disk_free_gb": 1200.0,
            },
        )
        self.rm = RunManager(self.db, self.guard, self.gov)
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO projects_ref (project_id, slug, display_name, canonical_path, status, updated_at) "
                "VALUES ('proj_b2', 'factory', 'Factory', ?, 'active', ?)",
                (str(self.vol), now),
            )
            conn.execute(
                "INSERT INTO work_items (id, project_id, feature_id, execution_profile, origin_surface, "
                "title, status, integration_status, risk_level, created_at, updated_at) "
                "VALUES ('wi_b2', 'proj_b2', 'run.mgr', 'investigate', 'chat', 'Monitor test', "
                "'in_progress', 'not_applicable', 'low', ?, ?)",
                (now, now),
            )

    def tearDown(self) -> None:
        self.rm.shutdown()
        self.db.close_all_connections()
        self._tmp.cleanup()

    def test_spawn_monitor_start_failure_removes_entry_and_shutdown_handles_unstarted(self) -> None:
        with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
            with self.assertRaises(RuntimeError):
                self.rm._spawn_monitor("run_start_err", None)
        self.assertNotIn("run_start_err", self.rm._monitors)

        # Unstarted Thread left in _monitors must NOT crash shutdown() with RuntimeError
        unstarted = threading.Thread(target=lambda: None, daemon=True)
        self.assertIsNone(unstarted.ident)
        with self.rm._proc_lock:
            self.rm._monitors["run_unstarted"] = unstarted
        self.rm.shutdown()
        self.assertEqual(self.rm._monitors, {})

    def test_launch_run_monitor_spawn_failure_releases_slot_and_logs_event(self) -> None:
        now = utc_now_iso()
        log_dir = self.guard.config.runs_log_dir / "run_b2_slot"
        scratch_dir = log_dir / "scratch"
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "meta.json").write_text(
            json.dumps({
                "supervisor_pid": 999999,
                "supervisor_start_sig": "sig_test",
                "child_pid": 999998,
                "child_pgid": 999998,
                "child_start_sig": "sig_child",
                "host_boot_id": "boot_test",
            }),
            encoding="utf-8",
        )
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO runs (
                    id, work_item_id, project_id, execution_profile, attempt_number, adapter_id,
                    execution_status, verification_status, approval_status, repo_root, execution_cwd,
                    log_dir, created_at, updated_at
                )
                VALUES ('run_b2_slot', 'wi_b2', 'proj_b2', 'investigate', 1, 'agy_local',
                        'queued', 'not_run', 'not_required', ?, ?, ?, ?, ?)
                """,
                (str(self.vol), str(self.vol), str(log_dir), now, now),
            )

        # Acquire a slot as dispatch_queued() does before _start_claimed_run()
        lease = self.gov.try_acquire_slot("cp_run", "run_b2_slot")
        self.assertEqual(lease["lease_id"], "cp_run:run_b2_slot")
        self.assertIn("cp_run:run_b2_slot", [s["lease_id"] for s in self.gov.list_active_slots()])

        self.rm._launch_specs["run_b2_slot"] = {
            "log_dir": str(log_dir),
            "scratch_dir": str(scratch_dir),
            "adapter_id": "agy_local",
            "adapter_env_keys": [],
            "env_overrides": {},
            "cmd": ["echo", "hi"],
            "cwd": str(self.vol),
            "use_sandbox": False,
            "timeout_seconds": 30,
            "grace_seconds": 3,
        }

        fake_proc = mock.MagicMock()
        fake_proc.pid = 999999
        fake_proc.poll.return_value = None

        with mock.patch("control_plane.run_manager.subprocess.Popen", return_value=fake_proc), \
             mock.patch.object(self.rm, "_spawn_monitor", side_effect=RuntimeError("thread cap reached")):
            run = self.db.get_run("run_b2_slot")
            assert run is not None
            self.rm._start_claimed_run(run, "lock_b2_test")

        # Slot MUST be released when monitor spawn fails
        self.assertNotIn("cp_run:run_b2_slot", [s["lease_id"] for s in self.gov.list_active_slots()])
        events = self.db.list_run_events_after("run_b2_slot", 0)
        self.assertTrue(
            any(
                e["event_type"] == "lifecycle"
                and (e.get("payload") or {}).get("action") == "monitor_spawn_failed"
                for e in events
            ),
            f"Expected monitor_spawn_failed lifecycle event, got {events}",
        )

    def test_monitor_loop_identity_guarded_pop_preserves_replacement_thread(self) -> None:
        # If run is already missing from DB, _monitor_loop exits cleanly into finally;
        # a replacement thread registered in _monitors must NOT be evicted.
        replacement = threading.Thread(target=lambda: None, daemon=True)
        with self.rm._proc_lock:
            self.rm._monitors["run_identity_test"] = replacement
        self.rm._monitor_loop("run_identity_test", None)
        with self.rm._proc_lock:
            self.assertIs(self.rm._monitors.get("run_identity_test"), replacement)


class TestB3FactorySelfOptimizer(unittest.TestCase):
    """B3a (Timeout Partitioning) & B3b (Website Flow Telemetry Hygiene & Redaction)."""

    def setUp(self) -> None:
        self._tmp = _make_sandbox_tmp("sf_b3_")
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()
        _seed_adapters(self.db)
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO projects_ref (project_id, slug, display_name, canonical_path, status, updated_at) "
                "VALUES ('proj_factory', 'factory', 'SoftwareFactory', ?, 'active', ?)",
                (str(SF_ROOT), now),
            )
            conn.execute(
                "INSERT INTO work_items (id, project_id, feature_id, execution_profile, origin_surface, "
                "title, status, integration_status, risk_level, created_at, updated_at) "
                "VALUES ('wi_b3', 'proj_factory', 'timeout.test', 'build', 'chat', 'Timeout suite', "
                "'blocked', 'not_applicable', 'low', ?, ?)",
                (now, now),
            )
            conn.execute(
                "INSERT INTO conversations (id, project_id, title, active_adapter, status, created_at, updated_at, session_mode, planning_config_json) "
                "VALUES ('conv_b3', 'proj_factory', 'Planning session', 'agy_local', 'active', ?, ?, 'planning', '{}')",
                (now, now),
            )

    def tearDown(self) -> None:
        self.db.close_all_connections()
        self._tmp.cleanup()

    def test_b3a_timeout_source_classification_and_partitioned_opportunities(self) -> None:
        # Unit checks on _classify_timeout_source and _normalize_run_error_family
        self.assertEqual(
            _classify_timeout_source("timed_out", "timeout", "Timed out after 180s", adapter_id="agy_local", run_kind="run"),
            "run_manager_deadline",
        )
        self.assertEqual(
            _classify_timeout_source("failed", "", "CLI timed out after 90s without output (total 240s)", adapter_id="codex_local"),
            "cli_watchdog",
        )
        self.assertEqual(
            _classify_timeout_source("failed", "", "CLI timed out after 720s (max runtime limit)", adapter_id="agy_local"),
            "cli_watchdog",
        )
        self.assertEqual(
            _classify_timeout_source("failed", "", "Hết thời gian chờ phản hồi API (90s)", adapter_id="custom_api_9router"),
            "http_provider_timeout",
        )
        # Non-timeout SQL/config diagnostics MUST NOT be classified as timeouts
        self.assertEqual(
            _classify_timeout_source("failed", "schema_error", "sqlite3.OperationalError: no such column: timeout_seconds"),
            "",
        )
        self.assertEqual(
            _classify_timeout_source("failed", "", "timeout_seconds must be an integer (10–3600)"),
            "",
        )
        self.assertEqual(
            _normalize_run_error_family("schema_error", "sqlite3.OperationalError: no such column: timeout_seconds"),
            "schema_error",
        )

        # Seed distinct timeout groups + non-timeout runs + timed-out chat_jobs
        now = utc_now_iso()
        runs_seed = [
            ("run_rm_1", "build", "agy_local", "timed_out", "timeout", "Timed out after 180s"),
            ("run_rm_2", "build", "agy_local", "timed_out", "timeout", "Timed out after 180s"),
            ("run_wd_1", "review", "codex_local", "failed", "", "CLI timed out after 90s without output (total 240s)"),
            ("run_wd_2", "review", "codex_local", "failed", "", "CLI timed out after 120s (max runtime limit)"),
            ("run_http_1", "investigate", "custom_api_9router", "failed", "", "Hết thời gian chờ phản hồi API (90s)"),
            ("run_http_2", "investigate", "custom_api_9router", "failed", "", "Hết thời gian chờ kết nối API (90s)"),
            ("run_sql_1", "fix", "agy_local", "failed", "schema_error", "no such column: timeout_seconds"),
            ("run_sql_2", "fix", "agy_local", "failed", "schema_error", "no such column: timeout_seconds"),
        ]
        with self.db.transaction() as conn:
            for idx, (rid, prof, aid, st, efam, emsg) in enumerate(runs_seed, start=1):
                conn.execute(
                    """
                    INSERT INTO runs (
                        id, work_item_id, project_id, execution_profile, attempt_number, adapter_id,
                        execution_status, verification_status, approval_status, repo_root, execution_cwd,
                        log_dir, error_family, error_message, created_at, updated_at
                    )
                    VALUES (?, 'wi_b3', 'proj_factory', ?, ?, ?, ?, 'not_run', 'not_required', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (rid, prof, idx, aid, st, str(SF_ROOT), str(SF_ROOT), str(self.vol), efam, emsg, now, now),
                )
            for idx in range(2):
                conn.execute(
                    """
                    INSERT INTO chat_jobs (job_id, conversation_id, status, mode, started_at, interrupted_reason, updated_at)
                    VALUES (?, 'conv_b3', 'interrupted', 'planning', ?, 'CLI timed out after 120s', ?)
                    """,
                    (f"cjob_to_{idx}", now, now),
                )

        digest = collect_factory_self_signals(self.db, SF_ROOT, lookback_days=14)
        tgroups = digest["errors"]["timeout_groups"]
        group_keys = {
            (g["timeout_source"], g["run_kind"], g["execution_profile"], g["adapter_id"]): g["count"]
            for g in tgroups
        }
        self.assertEqual(group_keys[("run_manager_deadline", "run", "build", "agy_local")], 2)
        self.assertEqual(group_keys[("cli_watchdog", "run", "review", "codex_local")], 2)
        self.assertEqual(group_keys[("http_provider_timeout", "run", "investigate", "custom_api_9router")], 2)
        self.assertEqual(group_keys[("cli_watchdog", "chat_job", "planning", "chat_job_worker")], 2)
        self.assertFalse(any("schema_error" in str(g) for g in tgroups))

        opps = synthesize_factory_opportunities(digest, sf_root=SF_ROOT)
        timeout_opps = [o for o in opps if "[Factory Timeout" in o["title"]]
        self.assertEqual(len(timeout_opps), 3)  # capped at top 3 groups
        by_src = {o["evidence"]["timeout_source"]: o for o in timeout_opps}
        if "run_manager_deadline" in by_src:
            self.assertIn("dashboard/control_plane/run_manager.py", by_src["run_manager_deadline"]["target_paths"])
            self.assertNotIn("dashboard/adapters/http_provider.py", by_src["run_manager_deadline"]["target_paths"])
        if "http_provider_timeout" in by_src:
            self.assertIn("dashboard/adapters/http_provider.py", by_src["http_provider_timeout"]["target_paths"])

        # Generic catch-all reliability opportunity must focus on uncovered non-timeout errors (schema_error)
        generic_rel = [o for o in opps if "[Factory Reliability]" in o["title"]]
        self.assertEqual(len(generic_rel), 1)
        self.assertIn("schema_error", generic_rel[0]["title"])

    def test_b3b_website_telemetry_scope_cutoff_structured_failover_and_redaction(self) -> None:
        # Direct redaction unit checks (including Digest auth header, JSON headers, // userinfo, query tokens)
        red_digest = _redact_sensitive_text(
            'HTTP 401 Authorization: Digest username="alice", realm="internal", nonce="abcdef", response="0123456789"'
        )
        self.assertNotIn("alice", red_digest)
        self.assertNotIn("abcdef", red_digest)
        self.assertNotIn("0123456789", red_digest)
        self.assertIn("Authorization: [REDACTED]", red_digest)

        red_json = _redact_sensitive_text('{"Authorization": "Bearer secret_tok_999", "code": 401}')
        self.assertNotIn("secret_tok_999", red_json)
        self.assertIn('"Authorization": "[REDACTED]"', red_json)

        self.assertEqual(
            _sanitize_url_for_telemetry("https://alice:hunter2@app.example.com:8443/login?token=secret123#frag"),
            "https://app.example.com:8443/login",
        )
        self.assertEqual(
            _sanitize_url_for_telemetry("//bob:p@ss@cdn.example.com/app?code=xyz"),
            "//cdn.example.com/app",
        )

        # Structured failover payload wins over message backticks, and unstructured skips target model
        self.assertEqual(
            _extract_failover_hotspot_model(
                '{"from": "codex_local/gpt-6.3-astra", "to": "agy_local/gemini-4-neon", "reason": "quota_exhausted"}',
                "Failover `ux_parity_critic`: `codex_local/gpt-6.3-astra` -> `agy_local/gemini-4-neon`",
                "ux_parity_critic",
            ),
            ("codex_local/gpt-6.3-astra", "quota_exhausted"),
        )
        self.assertEqual(
            _extract_failover_hotspot_model(
                "{}",
                "Failover ux_parity_critic: `codex_local/bad-model` -> `agy_local/good-model`",
                "ux_parity_critic",
            ),
            ("codex_local/bad-model", ""),
        )

        now = utc_now_iso()
        old_iso = "2024-01-01T00:00:00.000000Z"
        with self.db.transaction() as conn:
            # 1) Website mission with secrets in target_url & last_error
            conn.execute(
                """
                INSERT INTO missions (
                    id, playbook_key, title, target_url, project_slug, workspace_path,
                    status, current_phase, iteration_count, last_error, created_at, updated_at
                )
                VALUES (
                    'mis_web_clean', 'website-reverse-engineer', 'Web Clone',
                    'https://alice:hunter2@app.example.com:8443/login?token=secret_tok#sec',
                    'web-clone', ?, 'running', 'verify_compare', 4,
                    'Cookie: session=supersecret_cookie\nAuthorization: Digest username="alice", response="0123456789"',
                    ?, ?
                )
                """,
                (str(self.vol), now, now),
            )
            # 2) Non-website mission that MUST be excluded from website_missions telemetry
            conn.execute(
                """
                INSERT INTO missions (
                    id, playbook_key, title, target_url, project_slug, workspace_path,
                    status, current_phase, iteration_count, created_at, updated_at
                )
                VALUES (
                    'mis_custom_other', 'custom-long-horizon-loop', 'Backend Loop',
                    '', 'backend-svc', ?, 'running', 'build_loop', 2, ?, ?
                )
                """,
                (str(self.vol), now, now),
            )
            # Website failovers (3 structured + 1 unstructured) + 5 non-website failovers (must be excluded)
            for idx in range(3):
                conn.execute(
                    """
                    INSERT INTO mission_events (mission_id, iteration_number, agent_role, event_type, severity, message, payload_json, created_at)
                    VALUES ('mis_web_clean', ?, 'ux_parity_critic', 'model_failover', 'warn',
                            'Failover ux_parity_critic: `codex_local/gpt-6.3-astra` -> `agy_local/gemini-4-neon`',
                            '{"from": "codex_local/gpt-6.3-astra", "to": "agy_local/gemini-4-neon", "reason": "quota_exhausted"}', ?)
                    """,
                    (idx + 1, now),
                )
            conn.execute(
                """
                INSERT INTO mission_events (mission_id, iteration_number, agent_role, event_type, severity, message, payload_json, created_at)
                VALUES ('mis_web_clean', 4, 'builder', 'model_failover', 'warn',
                        'Failover builder: `codex_local/bad-legacy` -> `agy_local/good-fallback`', '{}', ?)
                """,
                (now,),
            )
            for idx in range(5):
                conn.execute(
                    """
                    INSERT INTO mission_events (mission_id, iteration_number, agent_role, event_type, severity, message, payload_json, created_at)
                    VALUES ('mis_custom_other', ?, 'builder', 'model_failover', 'warn',
                            'Failover `builder`: `other/non-web`', '{"from": "other/non-web"}', ?)
                    """,
                    (idx + 1, now),
                )
            # Iteration with sensitive gap text
            conn.execute(
                """
                INSERT INTO mission_iterations (id, mission_id, iteration_number, phase, status, gaps_json, started_at)
                VALUES ('iter_web_1', 'mis_web_clean', 1, 'verify_compare', 'rejected', ?, ?)
                """,
                (
                    json.dumps([
                        "Failed fetching //bob:p@ss@api.internal/v1?api_key=sk-test-1234567890abcdef during auth check"
                    ]),
                    now,
                ),
            )
            # Obligations: 1 recent website, 1 ancient website (outside cutoff), 1 recent non-website
            conn.execute(
                """
                INSERT INTO mission_obligations (id, mission_id, obligation_key, category, title, status, updated_at)
                VALUES ('ob_recent', 'mis_web_clean', 'route:/login', 'route', 'Login page', 'gap', ?),
                       ('ob_ancient', 'mis_web_clean', 'route:/old', 'ux_visual', 'Ancient gap', 'gap', ?),
                       ('ob_other', 'mis_custom_other', 'api:/health', 'api_contract', 'Other mission', 'gap', ?)
                """,
                (now, old_iso, now),
            )

        digest = collect_factory_self_signals(self.db, SF_ROOT, lookback_days=14)
        wm = digest["website_missions"]
        self.assertEqual(wm["missions_count"], 1)
        self.assertEqual(wm["missions"][0]["id"], "mis_web_clean")
        self.assertEqual(wm["missions"][0]["target_url"], "https://app.example.com:8443/login")
        self.assertEqual(wm["model_failover_total"], 4)  # 5 non-website events excluded!
        self.assertEqual(wm["model_failover_hotspots"][0]["failing_model"], "codex_local/gpt-6.3-astra")
        self.assertEqual(wm["model_failover_hotspots"][0]["top_reason"], "quota_exhausted")
        self.assertFalse(any(h["failing_model"] == "agy_local/good-fallback" for h in wm["model_failover_hotspots"]))

        # Only the recent website obligation is counted (ancient & non-website excluded)
        self.assertEqual(wm["unverified_obligations_by_category"], [{"category": "route", "cnt": 1}])

        opps = synthesize_factory_opportunities(digest, sf_root=SF_ROOT)
        web_opps = [o for o in opps if o["category"] == "factory_website_flow_hardening"]
        self.assertEqual(len(web_opps), 1)
        self.assertEqual(
            web_opps[0]["fingerprint"],
            _fingerprint("factory", "time", "factory_website_flow_hardening", "website_flow_failover_and_consensus"),
        )

        # Ensure ZERO sensitive tokens/credentials survive anywhere in digest or synthesized opportunities
        dumped = json.dumps({"digest": digest, "opps": opps}, ensure_ascii=False)
        for secret in (
            "hunter2",
            "secret_tok",
            "supersecret_cookie",
            "0123456789",
            "sk-test-1234567890abcdef",
            "bob:p@ss",
        ):
            self.assertNotIn(secret, dumped, f"Secret leaked into telemetry: {secret}")


class TestLongHorizonFallbackHardening(unittest.TestCase):
    """Regression coverage for Long-Horizon Mission fallback/failover hardening (6 fixes + SQLite cooldowns)."""

    def setUp(self) -> None:
        self._tmp = _make_sandbox_tmp("sf_lh_fb_")
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()
        _seed_adapters(self.db)
        self.gov = ResourceGovernor(
            self.db,
            self.guard,
            host_probe=lambda: {
                "ram_total_mb": 24576,
                "ram_available_mb": 16384,
                "ram_used_pct": 33.3,
                "ram_pressure_level": "normal",
                "cpu_load_1m": 1.0,
                "cpu_cores": 10,
                "disk_free_gb": 1200.0,
            },
        )
        self.ws = Path(self._tmp.name) / "mission_ws"
        self.ws.mkdir()
        (self.ws / "index.html").write_text("<h1>Fallback Test</h1>\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.db.close_all_connections()
        self._tmp.cleanup()

    def _make_engine(self, gateway_executor=None) -> MissionEngine:
        eng = MissionEngine(
            self.db,
            self.guard,
            self.gov,
            sf_root=SF_ROOT,
            gateway_executor=gateway_executor,
            run_external_tools=False,
        )
        eng.notifier.notify_exception = lambda **kwargs: {"ok": True, "skipped": True}
        return eng

    def _seed_mission_and_agents(self, engine: MissionEngine, mission_id: str) -> tuple[dict, list[dict]]:
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO missions (
                    id, playbook_key, title, target_url, resolved_url, project_slug, workspace_path,
                    status, current_phase, iteration_count, created_at, updated_at
                )
                VALUES (?, 'website-reverse-engineer', 'Fallback Clone', 'https://example.com',
                        'https://example.com', 'fb-clone', ?, 'running', 'build_loop', 0, ?, ?)
                """,
                (mission_id, str(self.ws), now, now),
            )
            roles = [
                ("ceo", "CEO", "executive", "codex_local", "gpt-6.3-astra", 1),
                ("backend_architect", "Backend Builder", "engineering", "agy_local", "gemini-4-neon-high", 0),
                ("ux_parity_critic", "UX Critic", "verification", "agy_local", "gemini-4-carbon-high", 1),
            ]
            for rk, dn, dept, gw, mdl, can_vote in roles:
                conn.execute(
                    """
                    INSERT INTO mission_agents (
                        id, mission_id, role_key, display_name, department, model_gateway, model_name,
                        voting_weight, can_vote, status, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, 1.0, ?, 'idle', ?, ?)
                    """,
                    (f"mag_{mission_id}_{rk}", mission_id, rk, dn, dept, gw, mdl, can_vote, now, now),
                )
        detail = engine.get_mission_detail(mission_id)
        assert detail is not None
        return detail["mission"], detail["agents"]

    def test_cancel_short_circuits_without_failover_or_cooldown_poisoning(self) -> None:
        calls: list[tuple[str, str]] = []

        def fake_gw(**kwargs) -> dict:
            calls.append((kwargs["adapter_id"], kwargs["model"]))
            return {"ok": False, "cancelled": True, "reply": "", "error": "Đã dừng theo yêu cầu người dùng"}

        engine = self._make_engine(gateway_executor=fake_gw)
        engine._adapter_models_override = {
            "agy_local": ["gemini-4-carbon-high", "gemini-4-neon-high"],
            "codex_local": ["gpt-6.3-astra"],
        }
        m, agents = self._seed_mission_and_agents(engine, "mis_cancel_1")
        critic = next(a for a in agents if a["role_key"] == "ux_parity_critic")

        res = engine._invoke_agent_role(
            mission=m,
            agent=critic,
            prompt="Verify",
            stage="Verify",
            readonly=True,
            iteration_number=1,
        )
        self.assertTrue(res["cancelled"])
        self.assertEqual(res["failure_kind"], "cancelled")
        self.assertFalse(res["quota_exhausted_all"])
        self.assertEqual(len(calls), 1)
        self.assertTrue(engine.gateway_quota_status()["healthy"])
        with self.db.connection() as conn:
            fo_cnt = conn.execute(
                "SELECT COUNT(*) AS c FROM mission_events WHERE mission_id = 'mis_cancel_1' AND event_type = 'model_failover'"
            ).fetchone()["c"]
            ag_st = conn.execute("SELECT status FROM mission_agents WHERE id = ?", (critic["id"],)).fetchone()["status"]
        self.assertEqual(fo_cnt, 0)
        self.assertEqual(ag_st, "idle")

    def test_wall_cap_cascade_cap_readonly_cooldown_and_total_budget_clamp(self) -> None:
        calls: list[tuple[str, str]] = []

        def fake_gw(**kwargs) -> dict:
            calls.append((kwargs["adapter_id"], kwargs["model"]))
            return {"ok": False, "reply": "", "error": "CLI timed out after 540s (max runtime limit)"}

        engine = self._make_engine(gateway_executor=fake_gw)
        engine._adapter_models_override = {
            "agy_local": ["gemini-4-carbon-high", "gemini-4-neon-high", "gemini-4-hydrogen-high"],
            "codex_local": ["gpt-6.3-astra"],
        }
        m, agents = self._seed_mission_and_agents(engine, "mis_wc_1")
        critic = next(a for a in agents if a["role_key"] == "ux_parity_critic")

        # 1) Consecutive wall_cap hits MUST stop after 2 attempts (never 6 cascading 9-minute timeouts!)
        res = engine._invoke_agent_role(
            mission=m,
            agent=critic,
            prompt="Verify",
            stage="Verify",
            readonly=True,
            requires_local_tools=True,
            max_wall_seconds=540,
            max_failover_attempts=6,
            iteration_number=1,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(len(calls), 2)
        # First readonly wall_cap immediately cools model for 15m (900s) and persists to SQLite
        qst = engine.gateway_quota_status()
        self.assertTrue(any(c["model"] == "gemini-4-carbon-high" and c["retry_in_seconds"] >= 800 for c in qst["cooled_models"]))
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT reason, expires_at FROM gateway_cooldowns WHERE scope = 'model' AND adapter_id = 'agy_local' AND model_id = 'gemini-4-carbon-high'"
            ).fetchone()
        self.assertIsNotNone(row)

        # 2) Unified total wall-clock budget prevents launching another attempt when <30s remain
        calls.clear()
        engine._model_cooldown_until.clear()
        engine._gw_cooldown_until.clear()
        clock = {"now": 1000.0}

        def fake_mono() -> float:
            return clock["now"]

        def slow_once(**kwargs) -> dict:
            calls.append((kwargs["adapter_id"], kwargs["model"]))
            clock["now"] += 115.0
            return {"ok": False, "reply": "", "error": "CLI timed out after 115s without output"}

        engine._gateway_executor = slow_once
        with mock.patch("control_plane.mission_engine.time.monotonic", side_effect=fake_mono):
            res_b = engine._invoke_agent_role(
                mission=m,
                agent=critic,
                prompt="Verify",
                stage="Verify",
                readonly=True,
                max_wall_seconds=120,
                max_total_wall_seconds=140,
                iteration_number=2,
            )
        self.assertFalse(res_b["ok"])
        self.assertEqual(len(calls), 1)  # 140 - 115 = 25s < 30s -> must NOT launch attempt #2

    def test_sqlite_cooldown_persistence_and_exponential_credit_backoff(self) -> None:
        eng1 = self._make_engine()
        eng1._adapter_models_override = {
            "codex_local": ["gpt-6.3-astra"],
            "agy_local": ["gemini-4-carbon-high"],
        }
        eng1._record_gateway_outcome(
            "codex_local",
            "gpt-6.3-astra",
            ok=False,
            failure_kind="quota_exhausted",
            error_text="Your workspace is out of credits.",
        )

        # Brand-new engine instance (simulating dashboard restart!) MUST hydrate cooldown from SQLite
        eng2 = self._make_engine()
        eng2._adapter_models_override = {
            "codex_local": ["gpt-6.3-astra"],
            "agy_local": ["gemini-4-carbon-high"],
        }
        q2 = eng2.gateway_quota_status()
        gw_entry = next((g for g in q2["cooled_gateways"] if g["adapter_id"] == "codex_local"), None)
        self.assertIsNotNone(gw_entry)
        assert gw_entry is not None
        self.assertGreaterEqual(gw_entry["retry_in_seconds"], 1700)
        self.assertLessEqual(gw_entry["retry_in_seconds"], 1805)
        cands, _ = eng2._build_gateway_fallback_chain("codex_local", "gpt-6.3-astra", readonly=True)
        self.assertFalse(any(aid == "codex_local" for aid, _ in cands))

        # Second credit exhaustion trips exponential backoff: 1800s -> 3600s!
        eng2._record_gateway_outcome(
            "codex_local",
            "gpt-6.3-astra",
            ok=False,
            failure_kind="quota_exhausted",
            error_text="Your workspace is out of credits.",
        )
        eng3 = self._make_engine()
        q3 = eng3.gateway_quota_status()
        gw3 = next((g for g in q3["cooled_gateways"] if g["adapter_id"] == "codex_local"), None)
        self.assertIsNotNone(gw3)
        assert gw3 is not None
        self.assertGreaterEqual(gw3["retry_in_seconds"], 3500)

        # Success clears both memory and SQLite cooldown
        eng3._record_gateway_outcome("codex_local", "gpt-6.3-astra", ok=True)
        eng4 = self._make_engine()
        self.assertTrue(eng4.gateway_quota_status()["healthy"])

    def test_model_unsupported_fails_over_even_with_nonempty_reply(self) -> None:
        calls: list[tuple[str, str]] = []

        def fake_gw(**kwargs) -> dict:
            calls.append((kwargs["adapter_id"], kwargs["model"]))
            if kwargs["model"] == "cx/legacy-bad":
                return {
                    "ok": False,
                    "reply": '{"error": "model is not supported when using Codex"}',
                    "error": "model is not supported when using Codex",
                }
            return {"ok": True, "reply": '{"ok": true}', "usage": {"total_tokens": 50}}

        engine = self._make_engine(gateway_executor=fake_gw)
        engine._adapter_models_override = {
            "codex_local": ["cx/legacy-bad", "gpt-6.3-astra"],
            "agy_local": ["gemini-4-carbon-high"],
        }
        m, agents = self._seed_mission_and_agents(engine, "mis_unsup_1")
        ceo = next(a for a in agents if a["role_key"] == "ceo")
        ceo["model_name"] = "cx/legacy-bad"

        res = engine._invoke_agent_role(
            mission=m,
            agent=ceo,
            prompt="Plan",
            stage="Plan",
            readonly=True,
            iteration_number=1,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["model"], "gpt-6.3-astra")
        self.assertEqual(len(calls), 2)
        with self.db.connection() as conn:
            ev = conn.execute(
                "SELECT payload_json FROM mission_events WHERE mission_id = 'mis_unsup_1' AND event_type = 'model_failover'"
            ).fetchone()
        self.assertIsNotNone(ev)
        assert ev is not None
        self.assertEqual(json.loads(ev["payload_json"])["reason"], "model_unsupported")

    def test_critic_failure_aborts_before_consensus_and_prose_retry_honours_quota(self) -> None:
        engine = self._make_engine()
        m, _agents = self._seed_mission_and_agents(engine, "mis_critic_guard")

        # Part A: Builder succeeds, Critic returns ok=False (not quota/busy) -> MUST NOT enter Consensus!
        seq_results = iter([
            {"ok": True, "reply": '{"work_summary": "Built", "implemented_obligations": []}', "parsed": {"work_summary": "Built"}, "gateway": "agy_local", "model": "gemini-4-neon-high", "tokens": 100},
            {"ok": False, "reply": "", "parsed": None, "error": "CLI timed out after 540s (max runtime limit)", "failure_kind": "wall_cap", "quota_exhausted_all": False, "resource_busy": False},
        ])
        with mock.patch.object(engine, "_invoke_agent_role", side_effect=lambda **kw: next(seq_results)), \
             mock.patch.object(engine, "_run_consensus_council") as council_mock:
            res_a = engine._step_improvement_iteration("mis_critic_guard", threading.Event())
        self.assertFalse(res_a["ok"])
        self.assertEqual(res_a["phase"], "verify_compare")
        council_mock.assert_not_called()

        # Part B: Critic returns prose without JSON, retry hits quota_exhausted_all -> MUST defer cleanly!
        seq_b = iter([
            {"ok": True, "reply": '{"work_summary": "Built 2", "implemented_obligations": []}', "parsed": {"work_summary": "Built 2"}, "gateway": "agy_local", "model": "gemini-4-neon-high", "tokens": 100},
            {"ok": True, "reply": "Looks good in plain prose", "parsed": None, "gateway": "agy_local", "model": "gemini-4-carbon-high", "tokens": 80},
            {"ok": False, "reply": "", "parsed": None, "error": "All models cooling down", "quota_exhausted_all": True, "next_retry_in_seconds": 600},
        ])
        with mock.patch.object(engine, "_invoke_agent_role", side_effect=lambda **kw: next(seq_b)), \
             mock.patch.object(engine, "_run_consensus_council") as council_mock:
            res_b = engine._step_improvement_iteration("mis_critic_guard", threading.Event())
        self.assertTrue(res_b["deferred"])
        self.assertEqual(res_b["reason"], "quota_exhausted_all")
        self.assertEqual(res_b["retry_in_seconds"], 600)  # no longer truncated at 300s!
        council_mock.assert_not_called()

    def test_consensus_cancel_none_guard_transient_voter_defer_and_agy_review_mode(self) -> None:
        engine = self._make_engine()
        m, agents = self._seed_mission_and_agents(engine, "mis_cons_guard")
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO mission_iterations (id, mission_id, iteration_number, phase, status, started_at) "
                "VALUES ('iter_cg_1', 'mis_cons_guard', 1, 'consensus_gate', 'voting', ?)",
                (now,),
            )

        # 1) cancel_event=None must not crash, and a transient non-ok voter must NOT persist a fake 'revise' vote!
        def fake_vote_invoke(**kwargs) -> dict:
            rk = kwargs["agent"]["role_key"]
            if rk == "ceo":
                return {
                    "ok": True,
                    "reply": '{"vote": "approve", "confidence_pct": 92, "rationale": "Clean"}',
                    "parsed": {"vote": "approve", "confidence_pct": 92, "rationale": "Clean"},
                    "gateway": "codex_local",
                    "model": "gpt-6.3-astra",
                }
            return {
                "ok": False,
                "reply": "",
                "parsed": None,
                "error": "Unexpected CLI exit 1",
                "quota_exhausted_all": False,
                "resource_busy": False,
                "cancelled": False,
            }

        with mock.patch.object(engine, "_invoke_agent_role", side_effect=fake_vote_invoke):
            c_res = engine._run_consensus_council(
                mission=m,
                agents=agents,
                iteration_id="iter_cg_1",
                iteration_number=1,
                proposal_type="org_plan",
                proposal_summary="Spec gate",
                evidence_snapshot={"clean_room_passed": True},
                cancel_event=None,
                resume_existing=True,
            )
        self.assertTrue(c_res.get("transient_failure"))
        self.assertEqual(c_res.get("next_retry_in_seconds"), 60)
        with self.db.connection() as conn:
            saved_votes = [
                dict(r)
                for r in conn.execute(
                    "SELECT agent_role, vote FROM mission_consensus_votes WHERE iteration_id = 'iter_cg_1'"
                ).fetchall()
            ]
        self.assertEqual(saved_votes, [{"agent_role": "ceo", "vote": "approve"}])

        # 2) agy_local pure read-only (requires_local_tools=False) uses real `review` mode;
        #    agy_local with requires_local_tools=True keeps `turbo` mode for Playwright commands.
        captured_payloads: list[dict] = []

        def fake_cli_exec(payload: dict, **kwargs) -> dict:
            captured_payloads.append(dict(payload))
            return {"ok": True, "reply": '{"ok": true}', "usage": {"total_tokens": 20}}

        eng_cli = self._make_engine(gateway_executor=None)
        eng_cli._adapter_models_override = {"agy_local": ["gemini-4-carbon-high"]}
        critic = next(a for a in agents if a["role_key"] == "ux_parity_critic")
        import cli_adapters  # noqa: E402

        with mock.patch.object(cli_adapters, "execute_prompt", side_effect=fake_cli_exec):
            eng_cli._invoke_agent_role(
                mission=m, agent=critic, prompt="Vote", stage="Vote", readonly=True, requires_local_tools=False
            )
            eng_cli._invoke_agent_role(
                mission=m, agent=critic, prompt="Playwright", stage="Playwright", readonly=True, requires_local_tools=True
            )
        self.assertEqual(len(captured_payloads), 2)
        self.assertTrue(captured_payloads[0]["readonly"])
        self.assertEqual(captured_payloads[0]["execution_mode"], "review")
        self.assertFalse(captured_payloads[1]["readonly"])
        self.assertEqual(captured_payloads[1]["execution_mode"], "turbo")

    def test_critic_substantive_prose_uses_fast_zero_tool_json_extraction(self) -> None:
        engine = self._make_engine()
        self._seed_mission_and_agents(engine, "mis_prose_ext")
        invoked: list[dict] = []
        long_prose = (
            "Playwright desktop 1440x900 and mobile 390x844 checks completed with 24/25 E2E passing. "
            "Functional parity is 97.5% and UX parity is 96.8% with one minor spacing gap on footer."
        )
        responses = iter([
            {"ok": True, "reply": '{"work_summary": "Polished UI", "implemented_obligations": []}', "parsed": {"work_summary": "Polished UI"}, "gateway": "agy_local", "model": "gemini-4-neon-high", "tokens": 50},
            {"ok": True, "reply": long_prose, "parsed": None, "gateway": "agy_local", "model": "gemini-4-carbon-high", "tokens": 120},
            {
                "ok": True,
                "reply": '{"functional_parity_pct": 97.5, "ux_parity_pct": 96.8, "e2e_passed": 24, "e2e_total": 25, "gaps": ["Footer spacing"]}',
                "parsed": {"functional_parity_pct": 97.5, "ux_parity_pct": 96.8, "e2e_passed": 24, "e2e_total": 25, "gaps": ["Footer spacing"]},
                "gateway": "custom_api_9router",
                "model": "cx/gpt-6.3-astra",
                "tokens": 30,
            },
        ])

        def capture_invoke(**kw):
            invoked.append(dict(kw))
            return next(responses)

        with mock.patch.object(engine, "_invoke_agent_role", side_effect=capture_invoke), \
             mock.patch.object(engine, "_run_consensus_council", return_value={"cancelled": True, "votes": []}):
            res = engine._step_improvement_iteration("mis_prose_ext", threading.Event())

        self.assertTrue(res["deferred"])
        self.assertEqual(res["reason"], "cancelled_during_consensus")
        self.assertEqual(len(invoked), 3)
        ext_call = invoked[2]
        self.assertFalse(ext_call["requires_local_tools"])
        self.assertEqual(ext_call["max_wall_seconds"], 60)
        self.assertEqual(ext_call["agent"]["model_gateway"], "custom_api_9router")
        self.assertIn("ZERO-TOOL JSON EXTRACTION", ext_call["prompt"])


if __name__ == "__main__":
    unittest.main()
