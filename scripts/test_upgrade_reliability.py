#!/usr/bin/env python3
"""Acceptance & reliability tests for SoftwareFactory Upgrade Phases 1–2.

Covers:
  1. Follow-up TOCTOU race condition closure (`threading.Barrier`/`Event` + contention storm)
  2. Cancel-with-queued edge case (`dropped_queued_count`, `dropped_queued_previews`, refuse while cancelling)
  3. Minimal durability & restart reconciliation (`reconcile_on_startup` -> `interrupted`, 0 replays)
  4. Unified concurrency admission control across Chat, Planning (incl. parallel_opening),
     direct AI CLI, and Control Plane RunManager (`429`/`503` backpressure + slot release wake-up)
  5. Storage Guard telemetry separation (`passed` vs `unverified` vs `missing` vs `leaks`) &
     SandboxGate fail-closed verification contract.
"""

from __future__ import annotations

import json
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
from control_plane.contracts import ConcurrencyLimitError, ExecutionStatus, SandboxGateError  # noqa: E402
from control_plane.resource_governor import GovernorThresholds, ResourceGovernor  # noqa: E402
from control_plane.runtime import ControlPlaneRuntime  # noqa: E402
from control_plane.sandbox import SandboxGate  # noqa: E402
from test_control_plane_cp1 import _make_test_guard  # noqa: E402
from test_control_plane_phase4 import _dispatch_handler  # noqa: E402


def _wait_chat_job_terminal(conv_id: str, job_id: str, timeout: float = 8.0) -> dict:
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
        time.sleep(0.02)
    raise TimeoutError(f"Chat job {job_id} did not reach terminal status within {timeout}s")


class TestUpgradeReliabilityPhases1And2(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_upgrade_rel_")
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self.probe_state = {
            "ram_available_mb": 10000,
            "swap_used_mb": 512,
            "cpu_load_1m": 1.2,
            "wd_black_free_gb": 500.0,
            "heavy_workloads": [],
        }
        self.cp = ControlPlaneRuntime(sf_root=SF_ROOT, storage_guard=self.guard, use_sandbox=False)
        self.cp.governor = ResourceGovernor(
            self.cp.db,
            self.guard,
            thresholds=GovernorThresholds(normal_max_runs=2, warn_max_runs=1, critical_max_runs=0),
            host_probe=lambda: dict(self.probe_state),
        )
        self.cp.run_manager.governor = self.cp.governor
        self.cp.chat.governor = self.cp.governor
        self.cp.governor.set_external_active_provider(
            lambda: {r["id"] for r in self.cp.run_manager._list_non_terminal_active_runs()}
        )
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
        # Isolate global in-memory chat jobs registry & durability counters per test
        self._saved_jobs = dict(dash_server._CHAT_JOBS)
        with dash_server._CHAT_JOBS_LOCK:
            dash_server._CHAT_JOBS.clear()
        dash_server._reset_chat_job_durability_metrics()

    def tearDown(self) -> None:
        self.cp.shutdown()
        with dash_server._CHAT_JOBS_LOCK:
            dash_server._CHAT_JOBS.clear()
            dash_server._CHAT_JOBS.update(self._saved_jobs)
        dash_server._reset_chat_job_durability_metrics()
        self._tmp.cleanup()

    # ── 1. Race condition closure ────────────────────────────────────────────

    def test_01_followup_race_condition_zero_silent_drops(self) -> None:
        """Deterministically race _queue_followup_on_active_job against turn completion."""
        conv = self.cp.chat.create_conversation(project_id="proj_factory", title="Race Test")
        cid = conv["id"]

        # Part A: Barrier-synchronized enqueue right before worker finishes Turn 1
        turn_entered = threading.Event()
        allow_turn1_exit = threading.Event()
        processed_contents: list[str] = []

        orig_send = self.cp.chat.send_message

        def _controlled_send(**kwargs):
            content = kwargs["content"]
            processed_contents.append(content)
            if content == "Turn 1":
                turn_entered.set()
                allow_turn1_exit.wait(timeout=3.0)
            return {
                "ok": True,
                "route_mode": "auto",
                "execution_mode": "auto",
                "model": "gpt-test",
                "reply": f"Ack: {content}",
            }

        with mock.patch.object(self.cp.chat, "send_message", side_effect=_controlled_send):
            job = dash_server._start_async_chat_job(
                self.cp,
                conversation_id=cid,
                content="Turn 1",
                mode="auto",
                adapter_override="codex_local",
                model="",
                execution_profile=None,
                feature_id=None,
                use_real_cli=False,
            )
            self.assertTrue(turn_entered.wait(timeout=3.0))
            queued = dash_server._queue_followup_on_active_job(cid, {"content": "Followup 1", "mode": "auto"})
            self.assertIsNotNone(queued)
            self.assertEqual(queued["queued_count"], 1)
            allow_turn1_exit.set()

            final = _wait_chat_job_terminal(cid, job["job_id"])
            self.assertEqual(final["status"], "completed")
            self.assertEqual(processed_contents, ["Turn 1", "Followup 1"])

            # Enqueueing after completion MUST be refused (returns None), NEVER silently appended
            after_done = dash_server._queue_followup_on_active_job(
                cid, {"content": "Late msg", "mode": "auto"}, job_id=job["job_id"]
            )
            self.assertIsNone(after_done)

        # Part B: High-contention TOCTOU storm across 25 rounds with Barrier at exact boundary
        accepted_total = 0
        executed_followups: list[str] = []
        for idx in range(25):
            barrier = threading.Barrier(2)
            tag = f"StormFollowup-{idx}"

            def _fast_send(**kwargs):
                c = kwargs["content"]
                if c.startswith("StormBase-"):
                    try:
                        barrier.wait(timeout=2.0)
                    except threading.BrokenBarrierError:
                        pass
                else:
                    executed_followups.append(c)
                return {"ok": True, "route_mode": "auto", "execution_mode": "auto", "model": "gpt-test"}

            accepted_here = False
            err_box: list[Exception] = []

            def _racer():
                nonlocal accepted_here
                try:
                    barrier.wait(timeout=2.0)
                    res_q = dash_server._queue_followup_on_active_job(cid, {"content": tag, "mode": "auto"})
                    if res_q is not None:
                        accepted_here = True
                except Exception as exc:
                    err_box.append(exc)

            with mock.patch.object(self.cp.chat, "send_message", side_effect=_fast_send):
                racer_t = threading.Thread(target=_racer)
                racer_t.start()
                j = dash_server._start_async_chat_job(
                    self.cp,
                    conversation_id=cid,
                    content=f"StormBase-{idx}",
                    mode="auto",
                    adapter_override="codex_local",
                    model="",
                    execution_profile=None,
                    feature_id=None,
                    use_real_cli=False,
                )
                racer_t.join(timeout=3.0)
                fin = _wait_chat_job_terminal(cid, j["job_id"])
                self.assertEqual(fin["status"], "completed")
                self.assertEqual(err_box, [])
                if accepted_here:
                    accepted_total += 1
                    self.assertIn(tag, executed_followups, f"Accepted follow-up {tag} was SILENTLY DROPPED!")
                else:
                    self.assertNotIn(tag, executed_followups)

        self.assertEqual(len(executed_followups), accepted_total)
        # Verify persisted DB row reached completed with queued_count=0
        rows = self.cp.db.list_chat_jobs(conversation_id=cid, limit=50)
        self.assertTrue(len(rows) >= 26)
        self.assertTrue(all(r["status"] == "completed" and r["queued_count"] == 0 for r in rows))
        _ = orig_send

    # ── 2. Cancel + queued follow-ups edge case ──────────────────────────────

    def test_02_cancel_with_queued_followups_reports_dropped_and_refuses_new(self) -> None:
        conv = self.cp.chat.create_conversation(project_id="proj_factory", title="Cancel Queue Test")
        cid = conv["id"]

        in_turn = threading.Event()
        release_turn = threading.Event()
        turns_ran: list[str] = []

        def _blocking_send(**kwargs):
            turns_ran.append(kwargs["content"])
            in_turn.set()
            release_turn.wait(timeout=3.0)
            return {"ok": False, "cancelled": True, "route_mode": "auto"}

        with mock.patch.object(self.cp.chat, "send_message", side_effect=_blocking_send):
            job = dash_server._start_async_chat_job(
                self.cp,
                conversation_id=cid,
                content="Main task",
                mode="auto",
                adapter_override="codex_local",
                model="",
                execution_profile=None,
                feature_id=None,
                use_real_cli=False,
            )
            self.assertTrue(in_turn.wait(timeout=3.0))

            # Queue 2 follow-ups while running
            q1 = dash_server._queue_followup_on_active_job(cid, {"content": "Queued follow-up A", "mode": "auto"})
            q2 = dash_server._queue_followup_on_active_job(cid, {"content": "Queued follow-up B", "mode": "auto"})
            self.assertEqual(q1["queued_count"], 1)
            self.assertEqual(q2["queued_count"], 2)

            # Cancel job -> status becomes cancelling
            cancelled_mid = dash_server._cancel_chat_job(cid, job["job_id"])
            self.assertEqual(cancelled_mid["status"], "cancelling")

            # While cancelling, new follow-up MUST be explicitly rejected!
            with self.assertRaises(RuntimeError):
                dash_server._queue_followup_on_active_job(cid, {"content": "Should be refused", "mode": "auto"})

            release_turn.set()
            final = _wait_chat_job_terminal(cid, job["job_id"])
            self.assertEqual(final["status"], "cancelled")
            self.assertEqual(final["queued_count"], 0)
            self.assertEqual(final["dropped_queued_count"], 2)
            self.assertEqual(final["dropped_queued_previews"], ["Queued follow-up A", "Queued follow-up B"])
            self.assertIn("2", final["stage"])
            self.assertEqual(turns_ran, ["Main task"])

            # Verify SSE `done` event payload carries dropped_queued_count == 2
            with dash_server._CHAT_JOBS_LOCK:
                raw_events = list(dash_server._CHAT_JOBS[job["job_id"]]["events"])
            done_events = [e for e in raw_events if e["event"] == "done"]
            self.assertEqual(len(done_events), 1)
            self.assertEqual(done_events[0]["data"]["status"], "cancelled")
            self.assertEqual(done_events[0]["data"]["dropped_queued_count"], 2)
            self.assertEqual(done_events[0]["data"]["dropped_queued_previews"], ["Queued follow-up A", "Queued follow-up B"])

            # Persisted DB record updated to cancelled with queued_count=0
            db_row = self.cp.db.get_chat_job(job["job_id"])
            self.assertIsNotNone(db_row)
            self.assertEqual(db_row["status"], "cancelled")
            self.assertEqual(db_row["queued_count"], 0)
            self.assertIsNotNone(db_row["finished_at"])

    # ── 3. Restart reconciliation (Minimal Durability, 0 replays) ────────────

    def test_03_restart_reconciliation_marks_interrupted_without_replay(self) -> None:
        conv = self.cp.chat.create_conversation(project_id="proj_factory", title="Restart Recovery Test")
        cid = conv["id"]

        # Seed simulated persisted chat jobs as if server died mid-flight
        self.cp.db.create_chat_job(
            job_id="chatjob-inflight-run",
            conversation_id=cid,
            status="running",
            mode="standard",
            queued_count=2,
        )
        self.cp.db.create_chat_job(
            job_id="chatjob-inflight-cancel",
            conversation_id=cid,
            status="cancelling",
            mode="planning",
            queued_count=0,
        )
        self.cp.db.create_chat_job(
            job_id="chatjob-already-done",
            conversation_id=cid,
            status="completed",
            mode="standard",
            queued_count=0,
        )

        # Boot a brand-new ControlPlaneRuntime sharing the same SQLite DB
        cp2 = ControlPlaneRuntime(sf_root=SF_ROOT, storage_guard=self.guard, use_sandbox=False)
        try:
            with (
                mock.patch.object(cp2.chat, "send_message", side_effect=AssertionError("MUST NOT replay chat!")),
                mock.patch.object(cp2.chat, "send_planning_message", side_effect=AssertionError("MUST NOT replay planning!")),
                mock.patch.object(dash_server.cli_adapters, "execute_prompt", side_effect=AssertionError("MUST NOT replay CLI!")),
            ):
                init_res = cp2.ensure_initialized()

            rec = init_res["reconciliation"]
            self.assertIn("chatjob-inflight-run", rec["interrupted_chat_jobs"])
            self.assertIn("chatjob-inflight-cancel", rec["interrupted_chat_jobs"])
            self.assertNotIn("chatjob-already-done", rec["interrupted_chat_jobs"])

            row_run = cp2.db.get_chat_job("chatjob-inflight-run")
            row_can = cp2.db.get_chat_job("chatjob-inflight-cancel")
            row_done = cp2.db.get_chat_job("chatjob-already-done")
            self.assertEqual(row_run["status"], "interrupted")
            self.assertIsNotNone(row_run["finished_at"])
            self.assertIn("restarted", row_run["interrupted_reason"].lower())
            self.assertIn("2 queued", row_run["interrupted_reason"])
            self.assertEqual(row_can["status"], "interrupted")
            self.assertIsNotNone(row_can["finished_at"])
            self.assertEqual(row_done["status"], "completed")

            # Verify HTTP GET /jobs/<id>, GET /conversations/<id>, and SSE /stream expose interrupted state cleanly
            prev_override = dash_server.DashboardHandler._control_plane_override
            dash_server.DashboardHandler._control_plane_override = cp2
            try:
                with mock.patch.object(dash_server, "_load_auth_config", return_value=("", "")):
                    st_j, _, raw_j = _dispatch_handler(
                        dash_server.DashboardHandler, "GET", f"/api/conversations/{cid}/jobs/chatjob-inflight-run"
                    )
                    self.assertEqual(st_j, 200)
                    jdata = json.loads(raw_j.decode("utf-8"))
                    self.assertEqual(jdata["job"]["status"], "interrupted")
                    self.assertTrue(jdata["job"]["persisted_only"])
                    self.assertIn("restarted", jdata["job"]["interrupted_reason"].lower())

                    st_c, _, raw_c = _dispatch_handler(
                        dash_server.DashboardHandler, "GET", f"/api/conversations/{cid}"
                    )
                    self.assertEqual(st_c, 200)
                    cdata = json.loads(raw_c.decode("utf-8"))
                    self.assertIsNone(cdata["active_job"])
                    self.assertIsNotNone(cdata["last_interrupted_job"])
                    self.assertEqual(cdata["last_interrupted_job"]["status"], "interrupted")

                    st_sse, _, raw_sse = _dispatch_handler(
                        dash_server.DashboardHandler, "GET", f"/api/conversations/{cid}/jobs/chatjob-inflight-run/stream"
                    )
                    self.assertEqual(st_sse, 200)
                    sse_text = raw_sse.decode("utf-8")
                    self.assertIn("event: snapshot", sse_text)
                    self.assertIn("event: done", sse_text)
                    self.assertIn('"status": "interrupted"', sse_text)
            finally:
                dash_server.DashboardHandler._control_plane_override = prev_override
        finally:
            cp2.shutdown()

    # ── 4. Unified Concurrency Admission Control ─────────────────────────────

    def test_04_unified_concurrency_cap_across_chat_planning_cli_and_run_manager(self) -> None:
        c1 = self.cp.chat.create_conversation(project_id="proj_factory", title="Slot Conv 1")["id"]
        c2 = self.cp.chat.create_conversation(project_id="proj_factory", title="Slot Conv 2")["id"]
        c3 = self.cp.chat.create_conversation(project_id="proj_factory", title="Slot Conv 3")["id"]

        in_c1 = threading.Event()
        in_c2 = threading.Event()
        release_c1 = threading.Event()
        release_c2 = threading.Event()
        active_counter = {"cur": 0, "peak": 0}
        cnt_lock = threading.Lock()

        def _slow_send(**kwargs):
            cid = kwargs["conversation_id"]
            with cnt_lock:
                active_counter["cur"] += 1
                active_counter["peak"] = max(active_counter["peak"], active_counter["cur"])
            try:
                if cid == c1:
                    in_c1.set()
                    release_c1.wait(timeout=5.0)
                elif cid == c2:
                    in_c2.set()
                    release_c2.wait(timeout=5.0)
                return {"ok": True, "route_mode": "auto", "execution_mode": "auto", "model": "gpt-test"}
            finally:
                with cnt_lock:
                    active_counter["cur"] -= 1

        prev_override = dash_server.DashboardHandler._control_plane_override
        dash_server.DashboardHandler._control_plane_override = self.cp
        csrf = {"X-SF-Requested-With": "SoftwareFactory", "Content-Type": "application/json"}
        try:
            with (
                mock.patch.object(dash_server, "_load_auth_config", return_value=("", "")),
                mock.patch.object(self.cp.chat, "send_message", side_effect=_slow_send),
            ):
                # 1) Start Job 1 & Job 2 -> consume all 2 normal slots
                st1, _, b1 = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    f"/api/conversations/{c1}/messages",
                    headers=csrf,
                    body=json.dumps({"content": "Job 1", "mode": "auto", "async": True, "live_cli": False}).encode(),
                )
                self.assertEqual(st1, 202, b1)
                j1_id = json.loads(b1)["job"]["job_id"]
                self.assertTrue(in_c1.wait(timeout=3.0))

                st2, _, b2 = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    f"/api/conversations/{c2}/messages",
                    headers=csrf,
                    body=json.dumps({"content": "Job 2", "mode": "auto", "async": True, "live_cli": False}).encode(),
                )
                self.assertEqual(st2, 202, b2)
                j2_id = json.loads(b2)["job"]["job_id"]
                self.assertTrue(in_c2.wait(timeout=3.0))
                self.assertEqual(self.cp.governor.active_slot_count(), 2)

                # 2) 3rd async chat job MUST be rejected with HTTP 429 + Retry-After!
                st3, h3, b3 = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    f"/api/conversations/{c3}/messages",
                    headers=csrf,
                    body=json.dumps({"content": "Job 3 overflow", "mode": "auto", "async": True, "live_cli": False}).encode(),
                )
                self.assertEqual(st3, 429, b3)
                p3 = json.loads(b3)
                self.assertTrue(p3["backpressure"])
                self.assertEqual(p3["admitted_slots"], 2)
                self.assertEqual(p3["active_slots"], 2)
                self.assertIn("retry-after", {k.lower() for k in h3.keys()})

                # 3) Direct /api/ai-cli/run MUST also be rejected with HTTP 429!
                st_cli, _, b_cli = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    "/api/ai-cli/run",
                    headers=csrf,
                    body=json.dumps({"adapter_id": "codex_local", "prompt": "hi"}).encode(),
                )
                self.assertEqual(st_cli, 429, b_cli)
                self.assertTrue(json.loads(b_cli)["backpressure"])

                # 4) RunManager submit_run MUST remain QUEUED while chat holds both slots!
                snap_dir = self.vol / "System" / "Temp" / "snap_slot"
                snap_dir.mkdir(parents=True, exist_ok=True)
                cp_run = self.cp.run_manager.submit_run(
                    project_id="proj_factory",
                    feature_id="slot.test",
                    execution_profile="review",
                    title="Queued behind chat slots",
                    adapter_id="codex_local",
                    cmd=[sys.executable, "-c", "print('SLOT_RUN_OK')"],
                    repo_root=str(self.vol),
                    execution_cwd=str(snap_dir),
                    rendered_prompt="slot check",
                )
                self.assertEqual(cp_run["execution_status"], ExecutionStatus.QUEUED.value)

                # 5) Release Job 1 -> frees slot -> automatically dispatches queued RunManager run!
                release_c1.set()
                fin1 = _wait_chat_job_terminal(c1, j1_id)
                self.assertEqual(fin1["status"], "completed")

                deadline = time.monotonic() + 8.0
                final_cp_run = cp_run
                while time.monotonic() < deadline:
                    final_cp_run = self.cp.db.get_run(cp_run["id"])
                    if final_cp_run and final_cp_run["execution_status"] == ExecutionStatus.SUCCEEDED.value:
                        break
                    time.sleep(0.05)
                self.assertEqual(final_cp_run["execution_status"], ExecutionStatus.SUCCEEDED.value)

                # Release Job 2 -> all slots return to 0
                release_c2.set()
                fin2 = _wait_chat_job_terminal(c2, j2_id)
                self.assertEqual(fin2["status"], "completed")
                self.assertEqual(self.cp.governor.active_slot_count(), 0)
                self.assertLessEqual(active_counter["peak"], 2)

                # 6) Critical RAM pressure (0 slots) -> HTTP 503 backpressure!
                self.probe_state["ram_available_mb"] = 1024
                st_crit, _, b_crit = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    f"/api/conversations/{c3}/messages",
                    headers=csrf,
                    body=json.dumps({"content": "During critical RAM", "mode": "auto", "async": True, "live_cli": False}).encode(),
                )
                self.assertEqual(st_crit, 503, b_crit)
                pcrit = json.loads(b_crit)
                self.assertEqual(pcrit["pressure_level"], "critical")
                self.assertEqual(pcrit["admitted_slots"], 0)
        finally:
            dash_server.DashboardHandler._control_plane_override = prev_override

    def test_05_planning_parallel_opening_respects_governor_slots(self) -> None:
        """Planning parallel_opening with 3 agents must never exceed ResourceGovernor's admitted slots."""
        conv = self.cp.chat.create_conversation(project_id="proj_factory", title="Parallel Opening Cap")
        cid = conv["id"]

        plan_cfg = {
            "execution_mode": "parallel_opening",
            "max_rounds": 2,
            "participants": [
                {"id": "a1", "name": "Arch", "role": "architect", "adapter_id": "agy_local", "model": "m1", "is_lead": True},
                {"id": "a2", "name": "Crit", "role": "critic", "adapter_id": "codex_local", "model": "m2", "is_lead": False},
                {"id": "a3", "name": "Prag", "role": "pragmatist", "adapter_id": "codex_local", "model": "m3", "is_lead": False},
            ],
        }

        # Heavy workloads are telemetry-only unless throttling is explicitly enabled.
        self.cp.governor.thresholds.throttle_on_heavy_workloads = True
        # Under warn pressure -> admitted_concurrency = 1 -> peak concurrent turns MUST be 1
        self.probe_state["heavy_workloads"] = ["chrome-automation"]
        in_flight = {"cur": 0, "peak": 0}
        lk = threading.Lock()

        def _responder(ctx: dict) -> dict:
            with lk:
                in_flight["cur"] += 1
                in_flight["peak"] = max(in_flight["peak"], in_flight["cur"])
            try:
                time.sleep(0.08)
                return {"ok": True, "reply": "Done.\n[VERDICT: AGREE]", "model": ctx["model"]}
            finally:
                with lk:
                    in_flight["cur"] -= 1

        # Hold the parent job's 1 slot just like _start_async_chat_job does
        with self.cp.governor.slot_context("planning", "plan_parent_1"):
            res = self.cp.chat.send_planning_message(
                conversation_id=cid,
                content="Plan under warn pressure",
                planning_config=plan_cfg,
                agent_responder=_responder,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(in_flight["peak"], 1, "Warn mode (1 slot) must never run >1 parallel planning agent")

        # Under normal pressure -> admitted_concurrency = 2 -> peak concurrent turns MUST be <= 2 (not 3!)
        self.probe_state["heavy_workloads"] = []
        in_flight2 = {"cur": 0, "peak": 0}

        def _responder2(ctx: dict) -> dict:
            with lk:
                in_flight2["cur"] += 1
                in_flight2["peak"] = max(in_flight2["peak"], in_flight2["cur"])
            try:
                time.sleep(0.12)
                return {"ok": True, "reply": "Done.\n[VERDICT: AGREE]", "model": ctx["model"]}
            finally:
                with lk:
                    in_flight2["cur"] -= 1

        with self.cp.governor.slot_context("planning", "plan_parent_2"):
            res2 = self.cp.chat.send_planning_message(
                conversation_id=cid,
                content="Plan under normal pressure",
                planning_config=plan_cfg,
                agent_responder=_responder2,
            )
        self.assertTrue(res2["ok"])
        self.assertLessEqual(in_flight2["peak"], 2, "Normal mode (2 slots) must never run 3 parallel agents simultaneously")
        self.assertEqual(self.cp.governor.active_slot_count(), 0)

    def test_05b_default_ram_gate_allows_10_concurrent_sessions_above_4gb_and_blocks_below_4gb(self) -> None:
        """Default ResourceGovernor policy: uncapped sessions when RAM > 4 GB (even with chrome-automation), hard block <= 4 GB."""
        prev_gov = self.cp.governor
        default_gov = ResourceGovernor(
            self.cp.db,
            self.guard,
            thresholds=GovernorThresholds(),
            host_probe=lambda: dict(self.probe_state),
        )
        self.cp.governor = default_gov
        self.cp.run_manager.governor = default_gov
        self.cp.chat.governor = default_gov
        default_gov.set_external_active_provider(
            lambda: {r["id"] for r in self.cp.run_manager._list_non_terminal_active_runs()}
        )

        # Even with chrome-automation active, RAM = 8 GB (> 4 GB) MUST allow 10+ concurrent chat sessions!
        self.probe_state["ram_available_mb"] = 8192
        self.probe_state["heavy_workloads"] = ["chrome-automation"]
        convs = [
            self.cp.chat.create_conversation(project_id="proj_factory", title=f"RAM Gate Conv {i}")["id"]
            for i in range(11)
        ]

        entered_events = {cid: threading.Event() for cid in convs[:10]}
        release_all = threading.Event()
        active_counter = {"cur": 0, "peak": 0}
        cnt_lock = threading.Lock()

        def _slow_send(**kwargs):
            cid = kwargs["conversation_id"]
            with cnt_lock:
                active_counter["cur"] += 1
                active_counter["peak"] = max(active_counter["peak"], active_counter["cur"])
            try:
                if cid in entered_events:
                    entered_events[cid].set()
                    release_all.wait(timeout=5.0)
                return {"ok": True, "route_mode": "auto", "execution_mode": "auto", "model": "gpt-test"}
            finally:
                with cnt_lock:
                    active_counter["cur"] -= 1

        prev_override = dash_server.DashboardHandler._control_plane_override
        dash_server.DashboardHandler._control_plane_override = self.cp
        csrf = {"X-SF-Requested-With": "SoftwareFactory", "Content-Type": "application/json"}
        job_ids: list[tuple[str, str]] = []
        try:
            with (
                mock.patch.object(dash_server, "_load_auth_config", return_value=("", "")),
                mock.patch.object(self.cp.chat, "send_message", side_effect=_slow_send),
            ):
                for idx, cid in enumerate(convs[:10]):
                    st, _, body = _dispatch_handler(
                        dash_server.DashboardHandler,
                        "POST",
                        f"/api/conversations/{cid}/messages",
                        headers=csrf,
                        body=json.dumps({"content": f"Session {idx}", "mode": "auto", "async": True, "live_cli": False}).encode(),
                    )
                    self.assertEqual(st, 202, f"Session {idx} should be admitted when RAM > 4 GB: {body}")
                    job_ids.append((cid, json.loads(body)["job"]["job_id"]))

                for cid, ev in entered_events.items():
                    self.assertTrue(ev.wait(timeout=3.0), f"Session {cid} did not start concurrently")
                self.assertEqual(default_gov.active_slot_count(), 10)
                self.assertEqual(active_counter["peak"], 10)

                # Drop RAM below 4 GB -> 11th session MUST be blocked (503) while existing 10 stay running!
                self.probe_state["ram_available_mb"] = 3900
                st_low, _, b_low = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    f"/api/conversations/{convs[10]}/messages",
                    headers=csrf,
                    body=json.dumps({"content": "Blocked under 4GB", "mode": "auto", "async": True, "live_cli": False}).encode(),
                )
                self.assertEqual(st_low, 503, b_low)
                plow = json.loads(b_low)
                self.assertTrue(plow["backpressure"])
                self.assertEqual(plow["pressure_level"], "critical")
                self.assertEqual(plow["admitted_slots"], 0)
                self.assertIn("4.0 GB", plow["error"])
                self.assertEqual(default_gov.active_slot_count(), 10)

                # The default gate is strict. Existing sessions survive at the boundary.
                self.probe_state["ram_available_mb"] = 4096
                st_boundary, _, b_boundary = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    f"/api/conversations/{convs[10]}/messages",
                    headers=csrf,
                    body=json.dumps({"content": "At 4GB", "mode": "auto", "async": True, "live_cli": False}).encode(),
                )
                self.assertEqual(st_boundary, 503, b_boundary)
                self.assertEqual(json.loads(b_boundary)["pressure_level"], "critical")
                self.assertEqual(default_gov.active_slot_count(), 10)

                # Just above 4 GB the 11th session must succeed immediately.
                self.probe_state["ram_available_mb"] = 4097
                st_ok, _, b_ok = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    f"/api/conversations/{convs[10]}/messages",
                    headers=csrf,
                    body=json.dumps({"content": "Admitted above 4GB", "mode": "auto", "async": True, "live_cli": False}).encode(),
                )
                self.assertEqual(st_ok, 202, b_ok)
                j11_id = json.loads(b_ok)["job"]["job_id"]

                release_all.set()
                for cid, jid in job_ids:
                    fin = _wait_chat_job_terminal(cid, jid)
                    self.assertEqual(fin["status"], "completed")
                fin11 = _wait_chat_job_terminal(convs[10], j11_id)
                self.assertEqual(fin11["status"], "completed")
                self.assertEqual(default_gov.active_slot_count(), 0)
        finally:
            release_all.set()
            dash_server.DashboardHandler._control_plane_override = prev_override
            self.cp.governor = prev_gov
            self.cp.run_manager.governor = prev_gov
            self.cp.chat.governor = prev_gov

    # ── 5. Storage Guard Telemetry & SandboxGate Fail-Closed Verification ────

    def test_06_storage_guard_telemetry_distinguishes_unverified_and_warnings(self) -> None:
        fake_tools = [
            {"name": "npm cache", "value": "/Volumes/WD_BLACK/System/Caches/npm_cache", "ok": True, "verified": True, "status": "ok", "source": "~/.npmrc", "note": "Verified on WD_BLACK"},
            {"name": "Docker DataFolder", "value": "/Volumes/WD_BLACK/DockerData", "ok": False, "verified": False, "status": "unverified", "source": "Docker settings", "note": "macOS TCC blocked"},
        ]
        fake_symlinks = [
            {"name": "npm Cache", "path": "/Users/sever/.npm", "target": "/Volumes/WD_BLACK/System/Caches/npm_cache", "category": "cache", "verified": True, "status": "ok", "note": "Protected symlink"},
            {"name": "Downloads Folder", "path": "/Users/sever/Downloads", "target": "/Volumes/WD_Black/Downloads", "category": "user", "verified": True, "status": "warn", "note": "Mounted on WD_BLACK (legacy casing)"},
        ]
        with (
            mock.patch.object(dash_server, "_load_storage_exceptions", return_value={}),
            mock.patch.object(dash_server, "_check_storage_tools", return_value=fake_tools),
            mock.patch.object(dash_server, "_check_guarded_symlinks", return_value=fake_symlinks),
        ):
            payload = dash_server._build_guard_payload()
        summary = payload["summary"]
        self.assertEqual(summary["total"], 4)
        self.assertEqual(summary["passed"], 2)
        self.assertEqual(summary["unverified"], 1)
        self.assertEqual(summary["warnings"], 1)
        self.assertEqual(summary["leaks_count"], 0)
        self.assertEqual(summary["overall_status"], "warning")
        np_by_id = {x["id"]: x for x in summary["non_passing_checks"]}
        self.assertIn("tool:Docker DataFolder", np_by_id)
        self.assertEqual(np_by_id["tool:Docker DataFolder"]["status"], "unverified")
        self.assertFalse(np_by_id["tool:Docker DataFolder"]["verified"])
        self.assertIn("symlink:/Users/sever/Downloads", np_by_id)
        self.assertEqual(np_by_id["symlink:/Users/sever/Downloads"]["status"], "warn")

    def test_07_sandbox_gate_boot_attestation_fail_closed(self) -> None:
        att_path = self.vol / "System" / "SoftwareFactory" / ".sandbox-gate-verified.json"
        ok_rep = {
            "ok": True,
            "nested_sandbox": False,
            "checks": [
                {"name": "snapshot_read_allowed", "pass": True, "rc": 0},
                {"name": "outside_volume_write_denied", "pass": True, "rc": 1},
            ],
        }
        gate1 = SandboxGate(
            enabled=True,
            volume_root=self.vol,
            verifier_fn=lambda **_kw: ok_rep,
            attestation_path=att_path,
        )
        # Starts unverified -> AC-26 blocks unattended repair
        self.assertFalse(gate1.verified)
        with self.assertRaises(SandboxGateError):
            gate1.assert_unattended_repair_allowed({"autonomy_repair": 1})

        # Verify succeeds -> writes boot attestation & opens gate
        rep = gate1.verify(base_dir=self.vol)
        self.assertTrue(rep["ok"])
        self.assertTrue(gate1.verified)
        self.assertTrue(att_path.is_file())
        gate1.assert_unattended_repair_allowed({"autonomy_repair": 1})

        # Fresh gate on same boot loads attestation cleanly
        gate2 = SandboxGate(enabled=True, volume_root=self.vol, attestation_path=att_path)
        self.assertTrue(gate2.load_boot_attestation())
        self.assertTrue(gate2.verified)

        # Tampered boot ID -> fail-closed (must NOT trust stale attestation!)
        raw = json.loads(att_path.read_text(encoding="utf-8"))
        raw["host_boot_id"] = "stale_boot_999"
        att_path.write_text(json.dumps(raw), encoding="utf-8")
        gate3 = SandboxGate(enabled=True, volume_root=self.vol, attestation_path=att_path)
        self.assertFalse(gate3.load_boot_attestation())
        self.assertFalse(gate3.verified)

    # ── 6. Worker thread startup rollback, monotonic full-snapshot & durability observability ──

    def test_08_worker_thread_start_failure_rolls_back_ram_db_and_releases_slot_once(self) -> None:
        """If Thread creation or Thread.start() fails, roll back RAM+DB to failed, wake waiters,
        release governor slot strictly once, and allow subsequent sends on the same conversation.
        """
        conv = self.cp.chat.create_conversation(project_id="proj_factory", title="Thread Start Rollback")
        cid = conv["id"]

        orig_release = self.cp.governor.release_slot
        orig_dispatch = self.cp.run_manager.dispatch_queued
        release_calls: list[str] = []
        dispatch_calls: list[int] = []

        def _spy_release(lease_id: str) -> None:
            release_calls.append(lease_id)
            orig_release(lease_id)

        def _spy_dispatch() -> list[dict]:
            dispatch_calls.append(1)
            return orig_dispatch()

        with (
            mock.patch.object(self.cp.governor, "release_slot", side_effect=_spy_release),
            mock.patch.object(self.cp.run_manager, "dispatch_queued", side_effect=_spy_dispatch),
        ):
            # Case A: Thread.start() raises
            with mock.patch.object(
                dash_server.threading.Thread,
                "start",
                side_effect=RuntimeError("can't start new thread"),
            ):
                with self.assertRaisesRegex(RuntimeError, "can't start new thread"):
                    dash_server._start_async_chat_job(
                        self.cp,
                        conversation_id=cid,
                        content="Failing start turn",
                        mode="auto",
                        adapter_override="codex_local",
                        model="",
                        execution_profile=None,
                        feature_id=None,
                        use_real_cli=False,
                    )

            self.assertEqual(self.cp.governor.active_slot_count(), 0)
            self.assertEqual(len(release_calls), 1, "Governor slot must be released strictly once")
            self.assertGreaterEqual(len(dispatch_calls), 1)
            self.assertIsNone(dash_server._get_active_chat_job_for_conv(cid))

            with dash_server._CHAT_JOBS_LOCK:
                self.assertEqual(len(dash_server._CHAT_JOBS), 1)
                failed_jid, raw_job = next(iter(dash_server._CHAT_JOBS.items()))
                self.assertEqual(raw_job["status"], "failed")
                self.assertIn("can't start new thread", raw_job["error"])
                self.assertIsNotNone(raw_job["finished_at"])
                self.assertIsNotNone(raw_job["finished_mono"])
                self.assertGreaterEqual(raw_job["state_rev"], 1)
                self.assertTrue(raw_job["_done_event"].is_set())
                done_events = [e for e in raw_job["events"] if e["event"] == "done"]
                self.assertEqual(len(done_events), 1)
                self.assertEqual(done_events[0]["data"]["status"], "failed")

            db_row = self.cp.db.get_chat_job(failed_jid)
            self.assertIsNotNone(db_row)
            self.assertEqual(db_row["status"], "failed")
            self.assertIsNotNone(db_row["finished_at"])
            self.assertGreaterEqual(db_row["state_rev"], 1)
            self.assertIn("can't start new thread", db_row["interrupted_reason"])

            # Case B: threading.Thread(...) constructor itself raises
            release_calls.clear()
            with mock.patch.object(
                dash_server.threading,
                "Thread",
                side_effect=RuntimeError("thread object allocation failed"),
            ):
                with self.assertRaisesRegex(RuntimeError, "thread object allocation failed"):
                    dash_server._start_async_chat_job(
                        self.cp,
                        conversation_id=cid,
                        content="Failing ctor turn",
                        mode="auto",
                        adapter_override="codex_local",
                        model="",
                        execution_profile=None,
                        feature_id=None,
                        use_real_cli=False,
                    )
            self.assertEqual(self.cp.governor.active_slot_count(), 0)
            self.assertEqual(len(release_calls), 1, "Governor slot must be released strictly once on ctor error")
            self.assertIsNone(dash_server._get_active_chat_job_for_conv(cid))

        # Subsequent send on the SAME conversation MUST succeed cleanly (not stuck in busy state)
        with mock.patch.object(
            self.cp.chat,
            "send_message",
            return_value={"ok": True, "route_mode": "auto", "execution_mode": "auto", "model": "gpt-ok"},
        ):
            next_job = dash_server._start_async_chat_job(
                self.cp,
                conversation_id=cid,
                content="Recovered follow-up turn",
                mode="auto",
                adapter_override="codex_local",
                model="",
                execution_profile=None,
                feature_id=None,
                use_real_cli=False,
            )
            fin = _wait_chat_job_terminal(cid, next_job["job_id"])
            self.assertEqual(fin["status"], "completed")
            self.assertEqual(self.cp.governor.active_slot_count(), 0)

    def test_09_out_of_order_db_writes_preserve_cancelling_and_queued_count(self) -> None:
        """Deterministically force out-of-order DB writes for:
        A) enqueue (rev=1, running, queued=1) vs cancel (rev=2, cancelling, queued=1)
        B) enqueue (rev=1, running, queued=1) vs worker pop (rev=2, running, queued=0)
        and verify migration 008 upgrades cleanly from version 7 idempotently.
        """
        # First verify migration 008 upgrades idempotently from version 7 -> 8
        mig_vol = Path(self._tmp.name) / "WD_BLACK_MIG"
        mig_vol.mkdir()
        mig_guard = _make_test_guard(mig_vol)
        mig_cp = ControlPlaneRuntime(sf_root=SF_ROOT, storage_guard=mig_guard, use_sandbox=False)
        try:
            applied_v7 = mig_cp.db.initialize(max_version=7)
            self.assertIn(7, applied_v7)
            applied_v8 = mig_cp.db.migrate(max_version=8)
            self.assertEqual(applied_v8, [8])
            # Re-running migrate(max_version=8) must be a clean no-op
            self.assertEqual(mig_cp.db.migrate(max_version=8), [])
            # And advancing to latest applies any newer migrations idempotently
            mig_cp.db.migrate()
            self.assertEqual(mig_cp.db.migrate(), [])
        finally:
            mig_cp.shutdown()

        # Subtest A: enqueue (rev=1) delayed until AFTER cancel (rev=2) commits to SQLite
        conv_a = self.cp.chat.create_conversation(project_id="proj_factory", title="OutOfOrder Enqueue vs Cancel")
        cid_a = conv_a["id"]
        in_turn_a = threading.Event()
        release_turn_a = threading.Event()
        enq_db_entered_a = threading.Event()
        allow_enq_db_a = threading.Event()
        cancel_db_done_a = threading.Event()

        def _send_a(**_kwargs):
            in_turn_a.set()
            release_turn_a.wait(timeout=5.0)
            return {"ok": False, "cancelled": True, "route_mode": "auto"}

        orig_update = self.cp.db.update_chat_job

        def _reorder_enqueue_cancel(job_id: str, **kwargs):
            rev = kwargs.get("state_rev")
            if rev == 1:
                enq_db_entered_a.set()
                allow_enq_db_a.wait(timeout=5.0)
            res = orig_update(job_id, **kwargs)
            if rev == 2:
                cancel_db_done_a.set()
            return res

        with (
            mock.patch.object(self.cp.chat, "send_message", side_effect=_send_a),
            mock.patch.object(self.cp.db, "update_chat_job", side_effect=_reorder_enqueue_cancel),
        ):
            job_a = dash_server._start_async_chat_job(
                self.cp,
                conversation_id=cid_a,
                content="Turn A",
                mode="auto",
                adapter_override="codex_local",
                model="",
                execution_profile=None,
                feature_id=None,
                use_real_cli=False,
            )
            jid_a = job_a["job_id"]
            self.assertTrue(in_turn_a.wait(timeout=3.0))

            enq_thread_a = threading.Thread(
                target=dash_server._queue_followup_on_active_job,
                args=(cid_a, {"content": "Queued A", "mode": "auto"}),
            )
            enq_thread_a.start()
            self.assertTrue(enq_db_entered_a.wait(timeout=3.0))

            # Cancel commits rev=2 (status='cancelling', queued_count=1) BEFORE enqueue's rev=1 hits DB
            cancel_snap = dash_server._cancel_chat_job(cid_a, jid_a)
            self.assertEqual(cancel_snap["status"], "cancelling")
            self.assertTrue(cancel_db_done_a.wait(timeout=3.0))

            row_mid = self.cp.db.get_chat_job(jid_a)
            self.assertEqual(row_mid["status"], "cancelling")
            self.assertEqual(row_mid["queued_count"], 1)
            self.assertEqual(row_mid["state_rev"], 2)

            # Now let stale rev=1 (status='running', queued_count=1) execute against SQLite
            allow_enq_db_a.set()
            enq_thread_a.join(timeout=3.0)

            row_after_stale = self.cp.db.get_chat_job(jid_a)
            self.assertEqual(row_after_stale["status"], "cancelling", "Stale rev=1 must NOT overwrite cancelling!")
            self.assertEqual(row_after_stale["queued_count"], 1, "Full snapshot rev=2 must preserve queued_count=1!")
            self.assertEqual(row_after_stale["state_rev"], 2)

            release_turn_a.set()
            fin_a = _wait_chat_job_terminal(cid_a, jid_a)
            self.assertEqual(fin_a["status"], "cancelled")
            row_fin_a = self.cp.db.get_chat_job(jid_a)
            self.assertEqual(row_fin_a["status"], "cancelled")
            self.assertEqual(row_fin_a["queued_count"], 0)
            self.assertEqual(row_fin_a["state_rev"], 3)

        # Subtest B: enqueue (rev=1, queued=1) delayed until AFTER worker pop (rev=2, queued=0) commits to SQLite
        conv_b = self.cp.chat.create_conversation(project_id="proj_factory", title="OutOfOrder Enqueue vs Pop")
        cid_b = conv_b["id"]
        in_turn1_b = threading.Event()
        release_turn1_b = threading.Event()
        in_turn2_b = threading.Event()
        release_turn2_b = threading.Event()
        enq_db_entered_b = threading.Event()
        allow_enq_db_b = threading.Event()
        pop_db_done_b = threading.Event()

        def _send_b(**kwargs):
            if kwargs["content"] == "Turn 1B":
                in_turn1_b.set()
                release_turn1_b.wait(timeout=5.0)
            else:
                in_turn2_b.set()
                release_turn2_b.wait(timeout=5.0)
            return {"ok": True, "route_mode": "auto", "execution_mode": "auto", "model": "gpt-b"}

        def _reorder_enqueue_pop(job_id: str, **kwargs):
            rev = kwargs.get("state_rev")
            if rev == 1:
                enq_db_entered_b.set()
                allow_enq_db_b.wait(timeout=5.0)
            res = orig_update(job_id, **kwargs)
            if rev == 2:
                pop_db_done_b.set()
            return res

        with (
            mock.patch.object(self.cp.chat, "send_message", side_effect=_send_b),
            mock.patch.object(self.cp.db, "update_chat_job", side_effect=_reorder_enqueue_pop),
        ):
            job_b = dash_server._start_async_chat_job(
                self.cp,
                conversation_id=cid_b,
                content="Turn 1B",
                mode="auto",
                adapter_override="codex_local",
                model="",
                execution_profile=None,
                feature_id=None,
                use_real_cli=False,
            )
            jid_b = job_b["job_id"]
            self.assertTrue(in_turn1_b.wait(timeout=3.0))

            enq_thread_b = threading.Thread(
                target=dash_server._queue_followup_on_active_job,
                args=(cid_b, {"content": "Followup 2B", "mode": "auto"}),
            )
            enq_thread_b.start()
            self.assertTrue(enq_db_entered_b.wait(timeout=3.0))

            # Release Turn 1B so worker pops Followup 2B (queued_count=0, state_rev=2) and commits FIRST
            release_turn1_b.set()
            self.assertTrue(pop_db_done_b.wait(timeout=3.0))
            self.assertTrue(in_turn2_b.wait(timeout=3.0))

            row_pop = self.cp.db.get_chat_job(jid_b)
            self.assertEqual(row_pop["status"], "running")
            self.assertEqual(row_pop["queued_count"], 0)
            self.assertEqual(row_pop["state_rev"], 2)

            # Now let stale rev=1 (queued_count=1) attempt its DB write AFTER rev=2
            allow_enq_db_b.set()
            enq_thread_b.join(timeout=3.0)

            row_after_stale_b = self.cp.db.get_chat_job(jid_b)
            self.assertEqual(row_after_stale_b["queued_count"], 0, "Stale rev=1 must NOT regress queued_count back to 1!")
            self.assertEqual(row_after_stale_b["state_rev"], 2)

            release_turn2_b.set()
            fin_b = _wait_chat_job_terminal(cid_b, jid_b)
            self.assertEqual(fin_b["status"], "completed")
            row_fin_b = self.cp.db.get_chat_job(jid_b)
            self.assertEqual(row_fin_b["status"], "completed")
            self.assertEqual(row_fin_b["queued_count"], 0)
            self.assertEqual(row_fin_b["state_rev"], 3)

    def test_10_persist_error_on_create_marks_durability_degraded_and_never_replays(self) -> None:
        """Scenario 1 (create DB error): job still runs in RAM with durability_degraded=True,
        logs structured warning, increments persist error counter in status/health endpoints,
        and never replays on restart.
        """
        conv = self.cp.chat.create_conversation(project_id="proj_factory", title="Persist Create Failure")
        cid = conv["id"]

        prev_override = dash_server.DashboardHandler._control_plane_override
        dash_server.DashboardHandler._control_plane_override = self.cp
        try:
            with (
                mock.patch.object(dash_server, "_load_auth_config", return_value=("", "")),
                mock.patch.object(
                    self.cp.db,
                    "create_chat_job",
                    side_effect=RuntimeError("simulated sqlite create failure"),
                ),
                mock.patch.object(
                    self.cp.chat,
                    "send_message",
                    return_value={"ok": True, "route_mode": "auto", "execution_mode": "auto", "model": "gpt-create-err"},
                ),
                self.assertLogs("sf.dashboard", level="WARNING") as log_ctx,
            ):
                job = dash_server._start_async_chat_job(
                    self.cp,
                    conversation_id=cid,
                    content="Turn with create DB error",
                    mode="auto",
                    adapter_override="codex_local",
                    model="",
                    execution_profile=None,
                    feature_id=None,
                    use_real_cli=False,
                )
                jid = job["job_id"]
                fin = _wait_chat_job_terminal(cid, jid)

            self.assertEqual(fin["status"], "completed")
            self.assertTrue(fin["durability_degraded"])
            self.assertIn("simulated sqlite create failure", fin["durability_error"])
            # Structured warning emitted with job_id, op='create', state_rev=0, error
            joined_logs = "\n".join(log_ctx.output)
            self.assertIn("chat_job_persist_error", joined_logs)
            self.assertIn(jid, joined_logs)
            self.assertIn('"op": "create"', joined_logs)
            self.assertIn('"state_rev": 0', joined_logs)
            # Row absent from SQLite because create failed
            self.assertIsNone(self.cp.db.get_chat_job(jid))

            # Verify SSE done event carries durability_degraded=True
            with dash_server._CHAT_JOBS_LOCK:
                done_evs = [e for e in dash_server._CHAT_JOBS[jid]["events"] if e["event"] == "done"]
            self.assertEqual(len(done_evs), 1)
            self.assertTrue(done_evs[0]["data"]["durability_degraded"])

            # Verify /api/control-plane/status & /api/health expose chat_job_durability
            with mock.patch.object(dash_server, "_load_auth_config", return_value=("", "")):
                st_cp, _, raw_cp = _dispatch_handler(dash_server.DashboardHandler, "GET", "/api/control-plane/status")
                self.assertEqual(st_cp, 200)
                cp_dur = json.loads(raw_cp)["chat_job_durability"]
                self.assertTrue(cp_dur["degraded"])
                self.assertEqual(cp_dur["chat_job_persist_errors"], 1)
                self.assertEqual(cp_dur["last_error"]["op"], "create")
                self.assertEqual(cp_dur["last_error"]["job_id"], jid)

                st_h, _, raw_h = _dispatch_handler(dash_server.DashboardHandler, "GET", "/api/health")
                self.assertEqual(st_h, 200)
                h_dur = json.loads(raw_h)["chat_job_durability"]
                self.assertTrue(h_dur["degraded"])
                self.assertEqual(h_dur["chat_job_persist_errors"], 1)

            # Restart against same DB must NEVER replay
            cp2 = ControlPlaneRuntime(sf_root=SF_ROOT, storage_guard=self.guard, use_sandbox=False)
            try:
                with (
                    mock.patch.object(cp2.chat, "send_message", side_effect=AssertionError("MUST NOT replay!")),
                    mock.patch.object(cp2.chat, "send_planning_message", side_effect=AssertionError("MUST NOT replay!")),
                    mock.patch.object(dash_server.cli_adapters, "execute_prompt", side_effect=AssertionError("MUST NOT replay!")),
                ):
                    init_res = cp2.ensure_initialized()
                self.assertNotIn(jid, init_res["reconciliation"]["interrupted_chat_jobs"])
            finally:
                cp2.shutdown()
        finally:
            dash_server.DashboardHandler._control_plane_override = prev_override

    def test_11_persist_error_on_terminal_update_degrades_and_reconciles_safely_on_restart(self) -> None:
        """Scenario 2 (terminal update DB error): job completes in RAM with durability_degraded=True,
        logs structured warning + increments counter; after restart, reconcile_on_startup marks the
        orphaned DB record `interrupted` without replaying any CLI/chat side effects.
        """
        conv = self.cp.chat.create_conversation(project_id="proj_factory", title="Persist Terminal Failure")
        cid = conv["id"]

        orig_update = self.cp.db.update_chat_job

        def _fail_terminal(job_id: str, **kwargs):
            if kwargs.get("status") in ("completed", "cancelled", "failed"):
                raise RuntimeError("simulated sqlite terminal write failure")
            return orig_update(job_id, **kwargs)

        prev_override = dash_server.DashboardHandler._control_plane_override
        dash_server.DashboardHandler._control_plane_override = self.cp
        try:
            with (
                mock.patch.object(self.cp.db, "update_chat_job", side_effect=_fail_terminal),
                mock.patch.object(
                    self.cp.chat,
                    "send_message",
                    return_value={"ok": True, "route_mode": "auto", "execution_mode": "auto", "model": "gpt-term-err"},
                ),
                self.assertLogs("sf.dashboard", level="WARNING") as log_ctx,
            ):
                job = dash_server._start_async_chat_job(
                    self.cp,
                    conversation_id=cid,
                    content="Turn with terminal DB error",
                    mode="auto",
                    adapter_override="codex_local",
                    model="",
                    execution_profile=None,
                    feature_id=None,
                    use_real_cli=False,
                )
                jid = job["job_id"]
                fin = _wait_chat_job_terminal(cid, jid)

            self.assertEqual(fin["status"], "completed")
            self.assertTrue(fin["durability_degraded"])
            self.assertIn("simulated sqlite terminal write failure", fin["durability_error"])
            self.assertEqual(self.cp.governor.active_slot_count(), 0)

            # Verify structured warning and SSE done payload
            joined_logs = "\n".join(log_ctx.output)
            self.assertIn("chat_job_persist_error", joined_logs)
            self.assertIn(jid, joined_logs)
            self.assertIn('"op": "terminal_update"', joined_logs)
            self.assertIn('"state_rev": 1', joined_logs)
            with dash_server._CHAT_JOBS_LOCK:
                done_evs = [e for e in dash_server._CHAT_JOBS[jid]["events"] if e["event"] == "done"]
            self.assertEqual(len(done_evs), 1)
            self.assertTrue(done_evs[0]["data"]["durability_degraded"])

            # Verify /api/control-plane/status exposes degraded counter
            with mock.patch.object(dash_server, "_load_auth_config", return_value=("", "")):
                st_cp, _, raw_cp = _dispatch_handler(dash_server.DashboardHandler, "GET", "/api/control-plane/status")
                self.assertEqual(st_cp, 200)
                cp_dur = json.loads(raw_cp)["chat_job_durability"]
                self.assertTrue(cp_dur["degraded"])
                self.assertEqual(cp_dur["chat_job_persist_errors"], 1)
                self.assertEqual(cp_dur["last_error"]["op"], "terminal_update")

            # Before restart: orphaned DB row is still `running`
            row_before = self.cp.db.get_chat_job(jid)
            self.assertIsNotNone(row_before)
            self.assertEqual(row_before["status"], "running")

            # Simulate restart: reconcile_on_startup marks orphaned row `interrupted` safely, 0 replays!
            cp2 = ControlPlaneRuntime(sf_root=SF_ROOT, storage_guard=self.guard, use_sandbox=False)
            try:
                with (
                    mock.patch.object(cp2.chat, "send_message", side_effect=AssertionError("MUST NOT replay chat!")),
                    mock.patch.object(cp2.chat, "send_planning_message", side_effect=AssertionError("MUST NOT replay planning!")),
                    mock.patch.object(dash_server.cli_adapters, "execute_prompt", side_effect=AssertionError("MUST NOT replay CLI!")),
                ):
                    init_res = cp2.ensure_initialized()
                self.assertIn(jid, init_res["reconciliation"]["interrupted_chat_jobs"])
                row_after = cp2.db.get_chat_job(jid)
                self.assertEqual(row_after["status"], "interrupted")
                self.assertIsNotNone(row_after["finished_at"])
                self.assertGreaterEqual(row_after["state_rev"], 1)
                self.assertIn("not replayed", row_after["interrupted_reason"].lower())
            finally:
                cp2.shutdown()
        finally:
            dash_server.DashboardHandler._control_plane_override = prev_override


if __name__ == "__main__":
    unittest.main()
