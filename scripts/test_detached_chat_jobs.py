#!/usr/bin/env python3
"""Integration & contract tests for Phase 11 Detached Chat Jobs + Tab-Switch Resilience.

Verifies:
  1. Detached chat worker (`chat_job_worker.py`) survives `server.py` graceful shutdown,
     keeps executing in its own session, and seamlessly reattaches live SSE/state on reboot.
  2. Detached chat worker finishing while dashboard server is offline persists messages and
     reconciles cleanly to `completed` (never `interrupted`, zero replays).
  3. Post-restart follow-up queueing delivers follow-up turns across process boundaries
     via OS-locked `queue_state.json` without TOCTOU drops.
  4. Post-restart user Cancel sends SIGTERM to the verified surviving worker PID and cleanly
     records `cancelled` (`cancelled_by_user`) while refusing new follow-ups.
  5. In-process fallback jobs stopped during server shutdown are labeled `interrupted`
     (never `cancelled_by_user` / `"Đã dừng xử lý theo yêu cầu."`).
  6. Frontend `agent-chat.js` preserves streaming across `document.hidden`, reconnects on
     `visibilitychange`, handles `interrupted` state, and renders sidebar running indicators.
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
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(SF_ROOT / "dashboard"), str(SF_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import server as dash_server  # noqa: E402
from control_plane.resource_governor import GovernorThresholds, ResourceGovernor  # noqa: E402
from control_plane.run_manager import _pid_is_alive  # noqa: E402
from control_plane.runtime import ControlPlaneRuntime  # noqa: E402
from test_control_plane_cp1 import _make_test_guard  # noqa: E402
from test_control_plane_phase4 import _dispatch_handler  # noqa: E402


def _worker_is_dead(pid: int) -> bool:
    """Reap test-owned child zombies (from same-process simulated restarts) before checking liveness."""
    try:
        reaped_pid, _ = os.waitpid(pid, os.WNOHANG)
        if reaped_pid == pid:
            return True
    except ChildProcessError:
        pass
    return not _pid_is_alive(pid)


def _wait_for_condition(pred, *, timeout: float = 10.0, interval: float = 0.03, desc: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(interval)
    raise TimeoutError(f"Timed out waiting for {desc} after {timeout}s")


def _wait_chat_job_terminal(conv_id: str, job_id: str, timeout: float = 12.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with dash_server._CHAT_JOBS_LOCK:
            raw = dash_server._CHAT_JOBS.get(job_id)
            done_ev = raw.get("_done_event") if raw else None
        j = dash_server._get_chat_job(conv_id, job_id)
        if j and j["status"] not in ("running", "cancelling"):
            if done_ev is not None:
                done_ev.wait(timeout=max(0.1, deadline - time.monotonic()))
            return dash_server._get_chat_job(conv_id, job_id) or j
        time.sleep(0.03)
    raise TimeoutError(f"Chat job {job_id} did not reach terminal status within {timeout}s")


class TestDetachedChatJobs(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_detached_chat_")
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self._prev_allow_test = os.environ.get("SF_CHAT_WORKER_ALLOW_TEST_MODE")
        os.environ["SF_CHAT_WORKER_ALLOW_TEST_MODE"] = "1"
        self.cp = self._make_runtime()
        self.cp.ensure_initialized()
        for aid in ("codex_local", "agy_local"):
            self.cp.db.upsert_adapter_capability(
                aid,
                cli_version="1.0.0",
                binary_path=f"/opt/homebrew/bin/{aid}",
                supports_streaming=True,
                supports_cancellation=True,
                supports_native_resume=True,
                supports_readonly=True,
                supports_structured_out=True,
                supports_usage_metrics=True,
                verification_status="verified",
                production_enabled=True,
            )
        self._saved_jobs = dict(dash_server._CHAT_JOBS)
        with dash_server._CHAT_JOBS_LOCK:
            dash_server._CHAT_JOBS.clear()
        dash_server._reset_chat_job_durability_metrics()
        self._spawned_pids: list[int] = []

    def _make_runtime(self) -> ControlPlaneRuntime:
        cp = ControlPlaneRuntime(sf_root=SF_ROOT, storage_guard=self.guard, use_sandbox=False)
        cp.governor = ResourceGovernor(
            cp.db,
            self.guard,
            thresholds=GovernorThresholds(normal_max_runs=4, warn_max_runs=2, critical_max_runs=0),
            host_probe=lambda: {
                "ram_available_mb": 12000,
                "swap_used_mb": 256,
                "cpu_load_1m": 1.0,
                "wd_black_free_gb": 500.0,
                "heavy_workloads": [],
            },
        )
        cp.run_manager.governor = cp.governor
        cp.chat.governor = cp.governor
        return cp

    def tearDown(self) -> None:
        # Clean up any still-running test worker processes
        for pid in self._spawned_pids:
            if _pid_is_alive(pid):
                try:
                    os.kill(pid, 9)
                except OSError:
                    pass
        try:
            self.cp.shutdown()
        except Exception:
            pass
        with dash_server._CHAT_JOBS_LOCK:
            dash_server._CHAT_JOBS.clear()
            dash_server._CHAT_JOBS.update(self._saved_jobs)
        dash_server._reset_chat_job_durability_metrics()
        if self._prev_allow_test is None:
            os.environ.pop("SF_CHAT_WORKER_ALLOW_TEST_MODE", None)
        else:
            os.environ["SF_CHAT_WORKER_ALLOW_TEST_MODE"] = self._prev_allow_test
        self._tmp.cleanup()

    def _start_blocking_detached_job(self, cid: str, prompt: str = "Analyze Rub performance") -> tuple[dict, Path, int]:
        job = dash_server._start_async_chat_job(
            self.cp,
            conversation_id=cid,
            content=prompt,
            mode="auto",
            adapter_override="codex_local",
            model="",
            execution_profile=None,
            feature_id=None,
            use_real_cli=True,
            force_detached=True,
            test_relaxed_guard=True,
            test_responder_cfg={
                "wait_for_file": "release.go",
                "wait_timeout_seconds": 15.0,
                "delay_seconds": 0.1,
            },
        )
        self.assertTrue(job["detached"])
        jid = job["job_id"]
        with dash_server._CHAT_JOBS_LOCK:
            raw = dash_server._CHAT_JOBS[jid]
            work_dir = Path(str(raw["work_dir"]))
            wpid = int(raw["worker_pid"])
        self._spawned_pids.append(wpid)

        # Wait until live streaming text from the detached worker arrives in server RAM
        _wait_for_condition(
            lambda: "Working on:" in (dash_server._get_chat_job(cid, jid) or {}).get("stream_text", ""),
            timeout=8.0,
            desc="detached worker live stream_text",
        )
        return job, work_dir, wpid

    def test_01_detached_worker_survives_server_restart_and_reattaches_live(self) -> None:
        conv = self.cp.chat.create_conversation(project_id="proj_factory", title="Detached Survival Test")
        cid = conv["id"]

        job, work_dir, wpid = self._start_blocking_detached_job(cid, "Optimize website speed")
        jid = job["job_id"]

        # Verify SQLite persisted worker identity
        db_row = self.cp.db.get_chat_job(jid)
        self.assertIsNotNone(db_row)
        self.assertEqual(db_row["status"], "running")
        self.assertEqual(db_row["worker_pid"], wpid)
        self.assertEqual(db_row["work_dir"], str(work_dir))

        # Simulate dashboard server graceful shutdown (SIGTERM)
        dash_server._graceful_shutdown_active_jobs(timeout=1.5)
        self.assertTrue(_pid_is_alive(wpid), "Detached chat worker MUST stay alive across server shutdown!")

        # Simulate fresh server boot: wipe in-RAM _CHAT_JOBS and create new ControlPlaneRuntime
        with dash_server._CHAT_JOBS_LOCK:
            dash_server._CHAT_JOBS.clear()
        self.cp.shutdown()

        cp2 = self._make_runtime()
        self.cp = cp2
        init_res = cp2.ensure_initialized()
        rec = init_res["reconciliation"]
        self.assertIn(jid, rec["reattached_chat_jobs"])
        self.assertNotIn(jid, rec["interrupted_chat_jobs"])

        reattached = dash_server._reattach_detached_chat_jobs(cp2)
        self.assertEqual(reattached, [jid])

        # Verify HTTP conversation detail + list expose reattached live job with warm stream_text
        prev_override = dash_server.DashboardHandler._control_plane_override
        dash_server.DashboardHandler._control_plane_override = cp2
        try:
            with mock.patch.object(dash_server, "_load_auth_config", return_value=("", "")):
                _wait_for_condition(
                    lambda: "Working on:" in (dash_server._get_chat_job(cid, jid) or {}).get("stream_text", ""),
                    timeout=5.0,
                    desc="reattached stream_text replay",
                )
                st_c, _, raw_c = _dispatch_handler(dash_server.DashboardHandler, "GET", f"/api/conversations/{cid}")
                self.assertEqual(st_c, 200)
                cdata = json.loads(raw_c.decode("utf-8"))
                self.assertIsNotNone(cdata["active_job"])
                self.assertEqual(cdata["active_job"]["job_id"], jid)
                self.assertTrue(cdata["active_job"]["detached"])
                self.assertIn("Working on: Optimize website speed", cdata["active_job"]["stream_text"])

                st_l, _, raw_l = _dispatch_handler(dash_server.DashboardHandler, "GET", "/api/conversations?limit=50")
                self.assertEqual(st_l, 200)
                ldata = json.loads(raw_l.decode("utf-8"))
                self.assertIn(cid, ldata.get("active_jobs_by_conv", {}))
                self.assertEqual(ldata["active_jobs_by_conv"][cid]["job_id"], jid)
        finally:
            dash_server.DashboardHandler._control_plane_override = prev_override

        # Allow detached worker to complete after reattachment
        (work_dir / "release.go").write_text("go\n", encoding="utf-8")
        final = _wait_chat_job_terminal(cid, jid, timeout=10.0)
        self.assertEqual(final["status"], "completed")

        det = cp2.chat.get_conversation_detail(cid)
        assert det is not None
        agent_msgs = [m for m in det["messages"] if m["sender"] == "agent"]
        self.assertEqual(len(agent_msgs), 1)
        self.assertIn("Detached worker reply for: Optimize website speed", agent_msgs[0]["content"])

    def test_02_detached_worker_finishes_while_server_offline_and_finalizes_on_boot(self) -> None:
        conv = self.cp.chat.create_conversation(project_id="proj_factory", title="Offline Finish Test")
        cid = conv["id"]

        job, work_dir, wpid = self._start_blocking_detached_job(cid, "Finish while server down")
        jid = job["job_id"]

        # Shut down server completely while worker is still running
        dash_server._graceful_shutdown_active_jobs(timeout=1.5)
        with dash_server._CHAT_JOBS_LOCK:
            dash_server._CHAT_JOBS.clear()
        self.cp.shutdown()

        # Worker finishes while server is completely offline
        (work_dir / "release.go").write_text("go\n", encoding="utf-8")
        _wait_for_condition(lambda: (work_dir / "exit.json").is_file(), timeout=10.0, desc="offline exit.json")
        _wait_for_condition(lambda: _worker_is_dead(wpid), timeout=5.0, desc="worker exit")

        # Boot fresh server runtime
        cp2 = self._make_runtime()
        self.cp = cp2
        init_res = cp2.ensure_initialized()
        rec = init_res["reconciliation"]
        self.assertNotIn(jid, rec["interrupted_chat_jobs"])

        row = cp2.db.get_chat_job(jid)
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "completed")

        det = cp2.chat.get_conversation_detail(cid)
        assert det is not None
        agent_msgs = [m for m in det["messages"] if m["sender"] == "agent"]
        self.assertEqual(len(agent_msgs), 1)
        self.assertIn("Detached worker reply for: Finish while server down", agent_msgs[0]["content"])

    def test_03_post_restart_followup_queue_delivers_second_turn(self) -> None:
        conv = self.cp.chat.create_conversation(project_id="proj_factory", title="Post-Restart Queue Test")
        cid = conv["id"]

        job, work_dir, _wpid = self._start_blocking_detached_job(cid, "First turn before restart")
        jid = job["job_id"]

        # Restart & reattach
        dash_server._graceful_shutdown_active_jobs(timeout=1.5)
        with dash_server._CHAT_JOBS_LOCK:
            dash_server._CHAT_JOBS.clear()
        self.cp.shutdown()

        cp2 = self._make_runtime()
        self.cp = cp2
        cp2.ensure_initialized()
        self.assertEqual(dash_server._reattach_detached_chat_jobs(cp2), [jid])

        # Enqueue follow-up AFTER server restart
        queued = dash_server._queue_followup_on_active_job(
            cid,
            {"content": "Second turn queued after restart", "mode": "auto"},
        )
        self.assertIsNotNone(queued)
        self.assertEqual(queued["queued_count"], 1)

        # Release Turn 1 -> worker must drain Turn 2 automatically
        (work_dir / "release.go").write_text("go\n", encoding="utf-8")
        final = _wait_chat_job_terminal(cid, jid, timeout=12.0)
        self.assertEqual(final["status"], "completed")
        self.assertEqual(final["queued_count"], 0)

        det = cp2.chat.get_conversation_detail(cid)
        assert det is not None
        agent_replies = [m["content"] for m in det["messages"] if m["sender"] == "agent"]
        self.assertEqual(len(agent_replies), 2)
        self.assertIn("First turn before restart", agent_replies[0])
        self.assertIn("Second turn queued after restart", agent_replies[1])

    def test_04_post_restart_user_cancel_terminates_surviving_worker_cleanly(self) -> None:
        conv = self.cp.chat.create_conversation(project_id="proj_factory", title="Post-Restart Cancel Test")
        cid = conv["id"]

        job, _work_dir, wpid = self._start_blocking_detached_job(cid, "Long running task")
        jid = job["job_id"]

        # Restart & reattach
        dash_server._graceful_shutdown_active_jobs(timeout=1.5)
        with dash_server._CHAT_JOBS_LOCK:
            dash_server._CHAT_JOBS.clear()
        self.cp.shutdown()

        cp2 = self._make_runtime()
        self.cp = cp2
        cp2.ensure_initialized()
        self.assertEqual(dash_server._reattach_detached_chat_jobs(cp2), [jid])

        # Queue 1 follow-up, then explicitly cancel after restart
        q = dash_server._queue_followup_on_active_job(cid, {"content": "Will be dropped on cancel", "mode": "auto"})
        self.assertEqual(q["queued_count"], 1)

        cancelling = dash_server._cancel_chat_job(cid, jid)
        self.assertIsNotNone(cancelling)
        self.assertEqual(cancelling["status"], "cancelling")

        # Enqueue while cancelling MUST be refused
        with self.assertRaises(RuntimeError):
            dash_server._queue_followup_on_active_job(cid, {"content": "Must fail", "mode": "auto"})

        final = _wait_chat_job_terminal(cid, jid, timeout=10.0)
        self.assertEqual(final["status"], "cancelled")
        self.assertEqual(final["interrupted_reason"], "cancelled_by_user")
        self.assertEqual(final["dropped_queued_count"], 1)
        _wait_for_condition(lambda: _worker_is_dead(wpid), timeout=5.0, desc="cancelled worker exit")

        det = cp2.chat.get_conversation_detail(cid)
        assert det is not None
        agent_msgs = [m for m in det["messages"] if m["sender"] == "agent"]
        self.assertEqual(len(agent_msgs), 1)
        self.assertEqual(agent_msgs[0]["content"], "⏹️ Đã dừng xử lý theo yêu cầu.")

    def test_05_inprocess_server_shutdown_marks_interrupted_not_cancelled_by_user(self) -> None:
        conv = self.cp.chat.create_conversation(project_id="proj_factory", title="Inprocess Shutdown Label Test")
        cid = conv["id"]

        in_turn = threading.Event()
        release_turn = threading.Event()

        def _blocking_send(**kwargs):
            in_turn.set()
            release_turn.wait(timeout=4.0)
            return {"ok": False, "cancelled": True, "route_mode": "auto"}

        with mock.patch.object(self.cp.chat, "send_message", side_effect=_blocking_send):
            job = dash_server._start_async_chat_job(
                self.cp,
                conversation_id=cid,
                content="Inprocess task",
                mode="auto",
                adapter_override="codex_local",
                model="",
                execution_profile=None,
                feature_id=None,
                use_real_cli=False,
            )
            jid = job["job_id"]
            self.assertFalse(job["detached"])
            self.assertTrue(in_turn.wait(timeout=3.0))

            # Release turn shortly after shutdown initiates
            def _release_soon():
                time.sleep(0.08)
                release_turn.set()

            threading.Thread(target=_release_soon, daemon=True).start()
            dash_server._graceful_shutdown_active_jobs(timeout=3.0)

            final = _wait_chat_job_terminal(cid, jid, timeout=5.0)
            self.assertEqual(final["status"], "interrupted")
            self.assertNotEqual(final["interrupted_reason"], "cancelled_by_user")
            self.assertIn("restarted", final["interrupted_reason"].lower())

        # Also verify QA responder shutdown reply never blames the user
        sh_ev = threading.Event()
        sh_ev.set()
        qa = dash_server._make_chat_qa_responder(cp=None, cancel_event=threading.Event(), shutdown_event=sh_ev)
        with mock.patch.object(
            dash_server.cli_adapters,
            "execute_prompt",
            return_value={"ok": False, "cancelled": True, "model": "codex", "session_id": ""},
        ):
            res = qa({
                "adapter_id": "codex_local",
                "project": {"slug": "factory", "canonical_path": str(SF_ROOT)},
                "content": "hello",
                "compiled_context": {},
            })
            self.assertTrue(res["interrupted"])
            self.assertFalse(res["cancelled"])
            self.assertNotIn("theo yêu cầu", res["reply"])
            self.assertIn("khởi động lại", res["reply"])

    def test_06_frontend_tab_visibility_and_sidebar_running_contracts(self) -> None:
        js_path = SF_ROOT / "dashboard" / "static" / "agent-chat.js"
        css_path = SF_ROOT / "dashboard" / "static" / "agent-chat.css"
        js_src = js_path.read_text(encoding="utf-8")
        css_src = css_path.read_text(encoding="utf-8")

        # Must NOT kill SSE/polling on document.hidden
        self.assertIn("function isContainerMounted()", js_src)
        self.assertIn("document.addEventListener('visibilitychange'", js_src)
        self.assertIn("document.removeEventListener('visibilitychange'", js_src)
        self.assertIn("window.addEventListener('online'", js_src)
        self.assertIn("window.removeEventListener('online'", js_src)
        self.assertIn("st === 'interrupted'", js_src)
        self.assertIn("ag-thread-running-dot", js_src)
        self.assertIn("ag-interrupted-banner", js_src)
        self.assertIn("active_jobs_by_conv", js_src)
        self.assertIn(".ag-thread-running-dot", css_src)
        self.assertIn(".ag-interrupted-banner", css_src)

        # Syntax check via node --check
        chk = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True, timeout=10)
        self.assertEqual(chk.returncode, 0, chk.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
