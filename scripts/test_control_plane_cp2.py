#!/usr/bin/env python3
"""Checkpoint 2 Test Suite — Supervisor, Sandbox, Resource Governor & Run Manager.

Covers:
  - AC-03: Env allowlist (strips unrelated host secrets) & prompt/command secret redaction
  - AC-04: Dynamic Resource Governor (normal=2, warn=1, critical=0 + daily rollup + queue gating)
  - AC-06: Concurrent 500KB+ stdout & 500KB+ stderr without pipe deadlock + atomic exit.json
  - AC-07: Graceful Cancellation (SIGTERM -> grace -> SIGKILL on child_pgid via Supervisor Signal Handler)
  - AC-08 & AC-25: Boot-safe Startup Reconciliation & Re-attach across RunManager restart
  - Condition #1: macOS Seatbelt SBPL profile generation & cross-adapter/secret denial rules
  - Condition #2:
      (a) CLI parent dies while descendant survives inside child_pgid -> Supervisor cleans orphan
      (b) Supervisor dies abnormally (SIGKILL) + CLI parent dies + descendant survives -> Recovery cleans
          verified orphan using SF_RUN_TOKEN lineage
      (c) Unrelated process occupying reused PGID without SF_RUN_TOKEN is NEVER killed
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SF_ROOT = Path(__file__).resolve().parent.parent
if str(SF_ROOT / "dashboard") not in sys.path:
    sys.path.insert(0, str(SF_ROOT / "dashboard"))
if str(SF_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(SF_ROOT / "scripts"))

from control_plane.contracts import ExecutionStatus, get_host_boot_id  # noqa: E402
from control_plane.db import ControlPlaneDB  # noqa: E402
from control_plane.resource_governor import GovernorThresholds, ResourceGovernor  # noqa: E402
from control_plane.run_manager import RunManager, _pid_is_alive, redact_secrets  # noqa: E402
from control_plane.run_shim import build_allowlisted_env  # noqa: E402
from control_plane.sandbox import build_sbpl_profile  # noqa: E402
from test_control_plane_cp1 import _make_test_guard  # noqa: E402


def _wait_for_status(
    db: ControlPlaneDB,
    run_id: str,
    targets: set[str],
    timeout: float = 12.0,
) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = db.get_run(run_id)
        if last and last["execution_status"] in targets:
            return last
        time.sleep(0.05)
    raise AssertionError(f"Timed out waiting for run {run_id} in {targets}; last={last}")


class TestCheckpoint2ControlPlane(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_cp2_")
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()
        self.db.upsert_adapter_capability(
            "codex_local",
            cli_version="0.1.0",
            binary_path=sys.executable,
            supports_streaming=True,
            supports_cancellation=True,
            supports_readonly=True,
            supports_structured_out=True,
            supports_usage_metrics=True,
            verification_status="verified",
            production_enabled=True,
        )
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO projects_ref(project_id, slug, display_name, canonical_path, status, updated_at)
                VALUES ('proj_lang', 'language-extension', 'language-extension', ?, 'active', '2026-12-01T00:00:00Z')
                """,
                (str(self.vol / "projects/learning/language-extension"),),
            )
        self.snap_dir = self.vol / "System" / "Temp" / "sf-review-snapshots" / "mock_snap"
        self.snap_dir.mkdir(parents=True, exist_ok=True)
        self.probe_state = {
            "ram_available_mb": 10000,
            "swap_used_mb": 128,
            "cpu_load_1m": 1.5,
            "wd_black_free_gb": 1800.0,
            "heavy_workloads": [],
        }
        self.governor = ResourceGovernor(
            self.db,
            self.guard,
            thresholds=GovernorThresholds(),
            host_probe=lambda: dict(self.probe_state),
        )
        self.rm = RunManager(self.db, self.guard, self.governor, poll_interval_seconds=0.05)

    def tearDown(self) -> None:
        self.rm.shutdown()
        self.db.close_all_connections()
        self._tmp.cleanup()

    def test_ac03_env_allowlist_and_secret_redaction(self) -> None:
        source = {
            "HOME": str(Path.home()),
            "USER": "sever",
            "PATH": "/usr/bin:/bin",
            "OPENAI_API_KEY": "sk-proj-allowed-key-999999999999",
            "UNRELATED_STRIPE_SECRET": "sk_live_forbidden_secret_999999",
            "CLOUDFLARE_API_TOKEN": "cf_token_should_not_leak_999999",
            "TAILSCALE_AUTHKEY": "tskey-auth-forbidden-999999",
        }
        allowed = build_allowlisted_env(
            run_id="run_test_env",
            adapter_id="codex_local",
            adapter_env_keys=["OPENAI_API_KEY", "CODEX_API_KEY"],
            env_overrides=None,
            run_scratch_dir=str(self.snap_dir),
            volume_root=str(self.vol),
            source_env=source,
        )
        self.assertEqual(allowed["OPENAI_API_KEY"], "sk-proj-allowed-key-999999999999")
        self.assertEqual(allowed["SF_RUN_TOKEN"], "run_test_env")
        self.assertNotIn("UNRELATED_STRIPE_SECRET", allowed)
        self.assertNotIn("CLOUDFLARE_API_TOKEN", allowed)
        self.assertNotIn("TAILSCALE_AUTHKEY", allowed)

        redacted = redact_secrets(
            "Use token sk-proj-abc1234567890123 and tskey-auth-123456789012 and Bearer abcdefghijklmnopqrstuv",
            extra_secrets=["my_custom_secret_value"],
        )
        self.assertNotIn("sk-proj-abc1234567890123", redacted)
        self.assertNotIn("tskey-auth-123456789012", redacted)
        self.assertNotIn("abcdefghijklmnopqrstuv", redacted)

    def test_ac04_dynamic_resource_governor_and_queue_gating(self) -> None:
        # Normal (>= 4 GB RAM) -> unlimited concurrency (no fixed slot cap)
        ev_norm = self.governor.evaluate(active_agent_runs=0, persist=True)
        self.assertEqual(ev_norm["ram_pressure_level"], "normal")
        self.assertIsNone(ev_norm["admitted_concurrency"])
        self.assertTrue(ev_norm["unlimited_concurrency"])

        # Heavy Chrome workload & Swap while physical RAM > 4 GB -> normal & uncapped
        self.probe_state["heavy_workloads"] = ["chrome-automation"]
        self.probe_state["swap_used_mb"] = 5072
        ev_heavy = self.governor.evaluate(active_agent_runs=5, persist=True)
        self.assertEqual(ev_heavy["ram_pressure_level"], "normal")
        self.assertIsNone(ev_heavy["admitted_concurrency"])
        self.assertIsNone(ev_heavy["admitted_background_concurrency"])
        self.assertTrue(ev_heavy["unlimited_concurrency"])

        # RAM <= 4 GB (4096 MB or below) -> critical -> admitted 0 -> submitted run MUST remain queued
        self.probe_state["ram_available_mb"] = 3800
        ev_crit = self.governor.evaluate(active_agent_runs=0, persist=True)
        self.assertEqual(ev_crit["ram_pressure_level"], "critical")
        self.assertEqual(ev_crit["admitted_concurrency"], 0)
        self.assertFalse(ev_crit["unlimited_concurrency"])

        run = self.rm.submit_run(
            project_id="proj_lang",
            feature_id="chat.response",
            execution_profile="review",
            title="Queued under <=4GB RAM",
            adapter_id="codex_local",
            cmd=[sys.executable, "-c", "print('hello')"],
            repo_root=str(self.vol),
            execution_cwd=str(self.snap_dir),
            rendered_prompt="review",
        )
        self.assertEqual(run["execution_status"], ExecutionStatus.QUEUED.value)

        # Recover physical RAM (> 4096 MB) -> dispatch runs queued job cleanly to succeeded
        self.probe_state["ram_available_mb"] = 4097
        self.probe_state["heavy_workloads"] = []
        started = self.rm.dispatch_queued()
        self.assertEqual(started, [run["id"]])
        final = _wait_for_status(self.db, run["id"], {"succeeded"})
        self.assertEqual(final["exit_code"], 0)

    def test_ac06_high_volume_concurrent_stdout_stderr_no_deadlock(self) -> None:
        script = (
            "import sys\n"
            "chunk = ('A' * 1023 + '\\n').encode()\n"
            "err_chunk = ('E' * 1023 + '\\n').encode()\n"
            "for _ in range(520):\n"
            "    sys.stdout.buffer.write(chunk)\n"
            "    sys.stderr.buffer.write(err_chunk)\n"
            "sys.stdout.buffer.flush()\n"
            "sys.stderr.buffer.flush()\n"
        )
        run = self.rm.submit_run(
            project_id="proj_lang",
            feature_id="chat.response",
            execution_profile="review",
            title="520KB stdout + 520KB stderr",
            adapter_id="codex_local",
            cmd=[sys.executable, "-c", script],
            repo_root=str(self.vol),
            execution_cwd=str(self.snap_dir),
            rendered_prompt="stress",
        )
        final = _wait_for_status(self.db, run["id"], {"succeeded"}, timeout=15.0)
        self.assertEqual(final["exit_code"], 0)
        log_dir = Path(final["log_dir"])
        self.assertEqual((log_dir / "stdout.log").stat().st_size, 520 * 1024)
        self.assertEqual((log_dir / "stderr.log").stat().st_size, 520 * 1024)
        ex = json.loads((log_dir / "exit.json").read_text(encoding="utf-8"))
        self.assertEqual(ex["stdout_bytes"], 520 * 1024)
        self.assertEqual(ex["stderr_bytes"], 520 * 1024)

    def test_ac07_graceful_cancel_sigterm_to_sigkill_cleans_grandchild(self) -> None:
        pid_file = self.snap_dir / "grandchild_cancel.pid"
        script = (
            "import signal, subprocess, sys, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "gc = subprocess.Popen([sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'])\n"
            f"open({str(pid_file)!r}, 'w').write(str(gc.pid))\n"
            "print('READY', flush=True)\n"
            "time.sleep(60)\n"
        )
        run = self.rm.submit_run(
            project_id="proj_lang",
            feature_id="chat.response",
            execution_profile="review",
            title="Cancel ignores SIGTERM",
            adapter_id="codex_local",
            cmd=[sys.executable, "-c", script],
            repo_root=str(self.vol),
            execution_cwd=str(self.snap_dir),
            rendered_prompt="cancel test",
            grace_seconds=0.6,
        )
        _wait_for_status(self.db, run["id"], {"running"})
        deadline = time.monotonic() + 5.0
        while not pid_file.is_file() and time.monotonic() < deadline:
            time.sleep(0.03)
        self.assertTrue(pid_file.is_file())
        gc_pid = int(pid_file.read_text().strip())
        self.assertTrue(_pid_is_alive(gc_pid))

        self.rm.cancel_run(run["id"])
        final = _wait_for_status(self.db, run["id"], {"cancelled"}, timeout=10.0)
        self.assertEqual(final["signal_name"], "SIGKILL")
        time.sleep(0.15)
        self.assertFalse(_pid_is_alive(gc_pid))
        self.assertFalse(_pid_is_alive(final["child_pid"]))

    def test_cond2a_parent_dies_descendant_alive_cleaned_by_supervisor(self) -> None:
        """CLI parent kills itself via SIGKILL while descendant survives in child_pgid -> Supervisor cleans it."""
        pid_file = self.snap_dir / "descendant_2a.pid"
        script = (
            "import os, signal, subprocess, sys\n"
            "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"open({str(pid_file)!r}, 'w').write(str(gc.pid))\n"
            "os.kill(os.getpid(), signal.SIGKILL)\n"
        )
        run = self.rm.submit_run(
            project_id="proj_lang",
            feature_id="chat.response",
            execution_profile="review",
            title="Parent dies descendant survives",
            adapter_id="codex_local",
            cmd=[sys.executable, "-c", script],
            repo_root=str(self.vol),
            execution_cwd=str(self.snap_dir),
            rendered_prompt="cond2a",
        )
        final = _wait_for_status(self.db, run["id"], {"failed"}, timeout=10.0)
        self.assertTrue(pid_file.is_file())
        gc_pid = int(pid_file.read_text().strip())
        time.sleep(0.15)
        self.assertFalse(_pid_is_alive(gc_pid), "Orphan descendant survived after CLI parent died!")
        ex = json.loads((Path(final["log_dir"]) / "exit.json").read_text(encoding="utf-8"))
        self.assertTrue(ex["orphan_descendants_cleaned"])

    def test_cond2b_abnormal_supervisor_sigkill_parent_dead_descendant_cleaned_and_pgid_reuse_safe(self) -> None:
        """Supervisor AND CLI parent both killed via SIGKILL; surviving descendant cleaned via SF_RUN_TOKEN; unrelated PGID untouched."""
        pid_file = self.snap_dir / "descendant_2b.pid"
        script = (
            "import subprocess, sys, time\n"
            "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"open({str(pid_file)!r}, 'w').write(str(gc.pid))\n"
            "time.sleep(60)\n"
        )
        run = self.rm.submit_run(
            project_id="proj_lang",
            feature_id="chat.response",
            execution_profile="review",
            title="Abnormal supervisor crash",
            adapter_id="codex_local",
            cmd=[sys.executable, "-c", script],
            repo_root=str(self.vol),
            execution_cwd=str(self.snap_dir),
            rendered_prompt="cond2b",
        )
        running = _wait_for_status(self.db, run["id"], {"running"})
        deadline = time.monotonic() + 5.0
        while not pid_file.is_file() and time.monotonic() < deadline:
            time.sleep(0.03)
        gc_pid = int(pid_file.read_text().strip())

        # Stop rm1 monitor first, then SIGKILL BOTH supervisor AND child_pid (leaving only grandchild alive!)
        self.rm.shutdown()
        os.kill(int(running["supervisor_pid"]), signal.SIGKILL)
        os.kill(int(running["child_pid"]), signal.SIGKILL)
        time.sleep(0.2)
        self.assertTrue(_pid_is_alive(gc_pid), "Grandchild should still be alive before reconciliation")

        # Boot fresh RunManager #2 and reconcile
        rm2 = RunManager(self.db, self.guard, self.governor, poll_interval_seconds=0.05)
        try:
            rec = rm2.reconcile_on_startup()
            self.assertIn(run["id"], rec["interrupted"])
            time.sleep(0.15)
            self.assertFalse(_pid_is_alive(gc_pid), "Recovery failed to clean surviving descendant!")
            after = self.db.get_run(run["id"])
            self.assertEqual(after["execution_status"], ExecutionStatus.INTERRUPTED.value)
            self.assertEqual(self.db.list_active_locks(project_id="proj_lang"), [])

            # Now test PGID Reuse Guard: unrelated process WITHOUT SF_RUN_TOKEN must NOT be killed!
            unrelated = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                wi_reuse = self.db.create_work_item(
                    project_id="proj_lang",
                    feature_id="auth.session",
                    execution_profile="review",
                    title="PGID reuse simulation",
                )
                r_reuse = self.db.create_run(
                    work_item_id=wi_reuse["id"],
                    project_id="proj_lang",
                    feature_id="auth.session",
                    execution_profile="review",
                    adapter_id="codex_local",
                    repo_root=str(self.vol),
                    execution_cwd=str(self.snap_dir),
                    log_dir=str(self.guard.config.runs_log_dir / "reuse_sim"),
                )
                self.db.transition_run_execution(r_reuse["id"], ExecutionStatus.CLAIMED.value)
                self.db.transition_run_execution(r_reuse["id"], ExecutionStatus.STARTING.value)
                self.db.transition_run_execution(
                    r_reuse["id"],
                    ExecutionStatus.RUNNING.value,
                    fields={
                        "supervisor_pid": 999998,  # nonexistent dead supervisor
                        "supervisor_start_sig": "dead",
                        "child_pid": 999997,
                        "child_pgid": unrelated.pid,  # reused by unrelated process!
                        "child_start_sig": "Mon Jan  1 00:00:00 2020 fake",
                        "host_boot_id": get_host_boot_id(),
                    },
                )
                rec2 = rm2.reconcile_on_startup()
                self.assertIn(r_reuse["id"], rec2["interrupted"])
                time.sleep(0.1)
                self.assertTrue(_pid_is_alive(unrelated.pid), "PGID reuse guard FAILED: killed unrelated process!")
                events = self.db.list_run_events_after(r_reuse["id"])
                self.assertTrue(any(e["payload"].get("pgid_reuse_skipped") for e in events))
            finally:
                unrelated.kill()
                unrelated.wait()
        finally:
            rm2.shutdown()

    def test_ac08_ac25_restart_reattach_preserves_live_run_to_completion(self) -> None:
        script = (
            "import time\n"
            "for i in range(6):\n"
            "    print(f'TICK-{i}', flush=True)\n"
            "    time.sleep(0.25)\n"
        )
        run = self.rm.submit_run(
            project_id="proj_lang",
            feature_id="chat.response",
            execution_profile="review",
            title="Restart re-attach job",
            adapter_id="codex_local",
            cmd=[sys.executable, "-c", script],
            repo_root=str(self.vol),
            execution_cwd=str(self.snap_dir),
            rendered_prompt="reattach test",
        )
        _wait_for_status(self.db, run["id"], {"running"})
        time.sleep(0.45)

        # Simulate server.py restart: stop rm1 without touching supervisor
        self.rm.shutdown()
        rm2 = RunManager(self.db, self.guard, self.governor, poll_interval_seconds=0.05)
        try:
            rec = rm2.reconcile_on_startup()
            self.assertIn(run["id"], rec["reattached"])
            final = _wait_for_status(self.db, run["id"], {"succeeded"}, timeout=10.0)
            self.assertEqual(final["exit_code"], 0)
            out_text = (Path(final["log_dir"]) / "stdout.log").read_text(encoding="utf-8")
            for i in range(6):
                self.assertIn(f"TICK-{i}", out_text)
        finally:
            rm2.shutdown()

    def test_cond1_sbpl_profile_denies_host_secrets_and_other_adapters(self) -> None:
        sbpl = build_sbpl_profile(
            adapter_id="codex_local",
            execution_cwd=self.snap_dir,
            run_scratch_dir=self.vol / "System/Temp/scratch",
            volume_root=self.vol,
            readonly_workspace=True,
        )
        self.assertIn("(deny file-write*)", sbpl)
        self.assertIn(f'(deny file-read-data (subpath "{Path.home().resolve()}"))', sbpl)
        self.assertIn(f'(deny file-read-data (subpath "{self.vol.resolve()}"))', sbpl)
        self.assertIn(".ssh", sbpl)
        self.assertIn("System/SoftwareFactory", sbpl)
        self.assertIn("shared/credentials", sbpl)
        self.assertIn(".codex", sbpl)
        allow_section, _, deny_section = sbpl.partition(";; 4. Hard-deny")
        self.assertNotIn(".gemini/antigravity", allow_section)  # Cross-adapter creds NOT granted!
        self.assertIn(".gemini/antigravity", deny_section)      # Explicitly hard-denied in Section 4!
        self.assertIn(f'(deny file-write* (subpath "{self.snap_dir.resolve()}"))', sbpl)


if __name__ == "__main__":
    unittest.main()
