#!/usr/bin/env python3
"""P0 Verification Matrix: Tiered Resource Governor (G01–G15) & Slot/Lock/Lease Lifecycle (L01–L10).

Uses isolated temporary WD_BLACK directories and mocked host telemetry so zero production
state is mutated and zero host RAM pressure is induced.
"""

from __future__ import annotations

import json
import sqlite3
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

from test_control_plane_cp1 import _make_test_guard  # noqa: E402
from control_plane.chat_service import ChatService  # noqa: E402
from control_plane.context_compiler import ContextCompiler  # noqa: E402
from control_plane.contracts import (  # noqa: E402
    ConcurrencyLimitError,
    ExecutionStatus,
    LockConflictError,
    LockMode,
)
from control_plane.db import ControlPlaneDB  # noqa: E402
from control_plane.governance_store import GovernanceStore  # noqa: E402
from control_plane.orchestrator import DAGOrchestrator  # noqa: E402
from control_plane.resource_governor import (  # noqa: E402
    GovernorThresholds,
    ResourceGovernor,
    classify_slot_kind,
)
from control_plane.run_manager import RunManager  # noqa: E402


def _seed_adapters(db: ControlPlaneDB) -> None:
    for aid in ("codex_local", "agy_local"):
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


def _wait_for_run_status(db: ControlPlaneDB, run_id: str, statuses: set[str], timeout: float = 8.0) -> dict:
    deadline = time.monotonic() + timeout
    last = {}
    while time.monotonic() < deadline:
        r = db.get_run(run_id)
        if r:
            last = r
            if r["execution_status"] in statuses:
                return r
        time.sleep(0.03)
    return last


class TestP0ResourceGovernorMatrix(unittest.TestCase):
    """Covers G01–G15 from Final Consensus Plan Section 4.1."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_p0_gov_", dir="/Volumes/WD_BLACK/System/Temp")
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()
        _seed_adapters(self.db)
        self.gov_store = GovernanceStore(self.db)
        self.snap_dir = self.vol / "System" / "Temp" / "snap"
        self.snap_dir.mkdir(parents=True, exist_ok=True)
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO projects_ref(project_id, slug, display_name, canonical_path, status, updated_at)
                VALUES ('proj_alpha', 'alpha', 'Alpha', ?, 'active', '2026-12-12T00:00:00Z')
                """,
                (str(self.vol),),
            )
        self.probe_state = {
            "ram_available_mb": 8192,
            "swap_used_mb": 0,
            "cpu_load_1m": 1.0,
            "wd_black_free_gb": 500.0,
            "internal_ssd_free_gb": 60.0,
            "heavy_workloads": [],
        }
        self.governor = ResourceGovernor(
            self.db,
            self.guard,
            thresholds=GovernorThresholds(),
            host_probe=lambda: dict(self.probe_state),
        )
        self.rm = RunManager(self.db, self.guard, self.governor, poll_interval_seconds=0.04)
        self.orch = DAGOrchestrator(self.db, self.governor)

    def tearDown(self) -> None:
        self.rm.shutdown()
        self.db.close_all_connections()
        self._tmp.cleanup()

    def test_g01_normal_ram_above_4gb_runs_all_uncapped(self) -> None:
        self.probe_state["ram_available_mb"] = 8192
        self.probe_state["swap_used_mb"] = 5072
        self.probe_state["heavy_workloads"] = ["chrome-automation"]
        ev = self.governor.evaluate(persist=False)
        self.assertEqual(ev["ram_pressure_level"], "normal")
        self.assertIsNone(ev["admitted_background_concurrency"])
        self.assertIsNone(ev["admitted_concurrency"])
        self.assertTrue(ev["unlimited_concurrency"])
        self.assertTrue(ev["background_admission_allowed"])

        leases = [
            self.governor.try_acquire_slot("cp_run", "bg1"),
            self.governor.try_acquire_slot("cli_run", "bg2"),
            self.governor.try_acquire_slot("kaizen", "bg3"),
            self.governor.try_acquire_slot("worker", "bg4"),
            self.governor.try_acquire_slot("cli_adapter", "bg5"),
        ]
        self.assertEqual(self.governor.active_background_slot_count(), 5)
        free_bg, _ = self.governor.available_slots(kind="cp_run", persist=False)
        self.assertGreater(free_bg, 0)
        for l in leases:
            self.governor.release_slot(l["lease_id"])

    def test_g02_ram_5gb_runs_uncapped_and_custom_warn_cap_enforced(self) -> None:
        # Default policy: 5120 MB (> 4096 MB) runs all tasks uncapped
        self.probe_state["ram_available_mb"] = 5120
        ev = self.governor.evaluate(persist=False)
        self.assertEqual(ev["ram_pressure_level"], "normal")
        self.assertIsNone(ev["admitted_background_concurrency"])
        self.assertTrue(ev["background_admission_allowed"])

        # Explicit custom warn cap still enforced when configured
        capped_gov = ResourceGovernor(
            self.db,
            self.guard,
            thresholds=GovernorThresholds(
                warn_available_ram_mb=6144,
                background_warn_max_runs=1,
            ),
            host_probe=lambda: dict(self.probe_state),
        )
        ev_cap = capped_gov.evaluate(persist=False)
        self.assertEqual(ev_cap["ram_pressure_level"], "warn")
        self.assertEqual(ev_cap["admitted_background_concurrency"], 1)

        l1 = capped_gov.try_acquire_slot("cp_run", "bg_warn_1")
        with self.assertRaises(ConcurrencyLimitError) as ctx:
            capped_gov.try_acquire_slot("cp_run", "bg_warn_2")
        self.assertEqual(ctx.exception.admitted_slots, 1)
        self.assertEqual(ctx.exception.active_slots, 1)
        capped_gov.release_slot(l1["lease_id"])

    def test_g03_critical_ram_below_4096_blocks_all(self) -> None:
        self.probe_state["ram_available_mb"] = 3800
        ev = self.governor.evaluate(persist=False)
        self.assertEqual(ev["ram_pressure_level"], "critical")
        self.assertEqual(ev["admitted_concurrency"], 0)
        self.assertEqual(ev["admitted_background_concurrency"], 0)
        for kind in ("chat", "planning", "planning_turn", "cp_run", "cli_run", "worker", "kaizen"):
            with self.assertRaises(ConcurrencyLimitError) as ctx:
                self.governor.try_acquire_slot(kind, f"owner_{kind}")
            self.assertEqual(ctx.exception.http_status, 503)

    def test_g04_missing_ram_telemetry_caps_background_to_1(self) -> None:
        self.probe_state["ram_available_mb"] = None
        ev = self.governor.evaluate(persist=False)
        self.assertEqual(ev["ram_pressure_level"], "warn")
        self.assertFalse(ev["ram_telemetry_available"])
        self.assertEqual(ev["admitted_background_concurrency"], 1)

        l1 = self.governor.try_acquire_slot("cp_run", "bg_noram_1")
        with self.assertRaises(ConcurrencyLimitError):
            self.governor.try_acquire_slot("worker", "bg_noram_2")
        self.governor.release_slot(l1["lease_id"])

    def test_g05_missing_ram_plus_disk_critical_blocks_all(self) -> None:
        self.probe_state["ram_available_mb"] = None
        self.probe_state["wd_black_free_gb"] = 5.0
        ev = self.governor.evaluate(persist=False)
        self.assertEqual(ev["ram_pressure_level"], "critical")
        self.assertEqual(ev["admitted_concurrency"], 0)
        self.assertEqual(ev["admitted_background_concurrency"], 0)
        with self.assertRaises(ConcurrencyLimitError):
            self.governor.try_acquire_slot("cp_run", "bg_crit")
        with self.assertRaises(ConcurrencyLimitError):
            self.governor.try_acquire_slot("chat", "chat_crit")

    def test_g06_chrome_automation_and_swap_at_8gb_allows_all_tiers(self) -> None:
        self.probe_state["ram_available_mb"] = 8192
        self.probe_state["swap_used_mb"] = 5500
        self.probe_state["heavy_workloads"] = ["chrome-automation"]
        ev = self.governor.evaluate(persist=False)
        self.assertEqual(ev["ram_pressure_level"], "normal")
        self.assertTrue(ev["planning_extra_allowed"])
        self.assertTrue(ev["background_admission_allowed"])

        leases = [
            self.governor.try_acquire_slot("chat", "c1"),
            self.governor.try_acquire_slot("chat", "c2"),
            self.governor.try_acquire_slot("planning", "p1"),
            self.governor.try_acquire_slot("kaizen", "k1"),
            self.governor.try_acquire_slot("cp_run", "r1"),
        ]
        self.assertEqual(self.governor.active_slot_counts()["interactive"], 3)
        self.assertEqual(self.governor.active_background_slot_count(), 2)
        for l in leases:
            self.governor.release_slot(l["lease_id"])

    def test_g07_g08_custom_warn_cap_two_chats_still_allow_one_cp_run_and_queue_second(self) -> None:
        self.probe_state["ram_available_mb"] = 8192
        self.probe_state["heavy_workloads"] = ["chrome-automation"]
        capped_gov = ResourceGovernor(
            self.db,
            self.guard,
            thresholds=GovernorThresholds(
                throttle_on_heavy_workloads=True,
                background_warn_max_runs=1,
            ),
            host_probe=lambda: dict(self.probe_state),
        )
        capped_rm = RunManager(self.db, self.guard, capped_gov, poll_interval_seconds=0.04)

        c1 = capped_gov.try_acquire_slot("chat", "chat_1")
        c2 = capped_gov.try_acquire_slot("chat", "chat_2")
        try:
            free_bg, ev = capped_gov.available_slots(kind="cp_run", persist=False)
            self.assertEqual(ev["active_interactive_slots"], 2)
            self.assertEqual(ev["active_background_slots"], 0)
            self.assertEqual(ev["admitted_background_concurrency"], 1)
            self.assertEqual(free_bg, 1)

            # G07: 1st cp_run starts immediately even with 2 active chats in custom warn cap!
            r1 = capped_rm.submit_run(
                project_id="proj_alpha",
                feature_id="feat.one",
                execution_profile="review",
                title="Run 1 under warn with 2 chats",
                adapter_id="codex_local",
                cmd=[sys.executable, "-c", "import time; time.sleep(0.5); print('R1')"],
                repo_root=str(self.vol),
                execution_cwd=str(self.snap_dir),
                rendered_prompt="p1",
            )
            self.assertIn(r1["execution_status"], ("claimed", "starting", "running"))

            # G08: 2nd cp_run MUST wait in QUEUED while 1st cp_run occupies the single warn background slot!
            r2 = capped_rm.submit_run(
                project_id="proj_alpha",
                feature_id="feat.two",
                execution_profile="review",
                title="Run 2 queued behind warn cap",
                adapter_id="codex_local",
                cmd=[sys.executable, "-c", "print('R2')"],
                repo_root=str(self.vol),
                execution_cwd=str(self.snap_dir),
                rendered_prompt="p2",
            )
            self.assertEqual(r2["execution_status"], ExecutionStatus.QUEUED.value)

            # Once Run 1 completes, Run 2 is automatically dispatched and succeeds!
            fin1 = _wait_for_run_status(self.db, r1["id"], {"succeeded"})
            self.assertEqual(fin1["execution_status"], "succeeded")
            fin2 = _wait_for_run_status(self.db, r2["id"], {"succeeded"})
            self.assertEqual(fin2["execution_status"], "succeeded")
        finally:
            capped_gov.release_slot(c1["lease_id"])
            capped_gov.release_slot(c2["lease_id"])
            capped_rm.shutdown()

    def test_g09_custom_warn_multi_agent_planning_runs_sequentially(self) -> None:
        self.probe_state["ram_available_mb"] = 8192
        self.probe_state["heavy_workloads"] = ["chrome-automation"]
        capped_gov = ResourceGovernor(
            self.db,
            self.guard,
            thresholds=GovernorThresholds(
                throttle_on_heavy_workloads=True,
                background_warn_max_runs=1,
            ),
            host_probe=lambda: dict(self.probe_state),
        )
        chat = ChatService(self.db, self.gov_store, ContextCompiler(), governor=capped_gov)
        conv = chat.create_conversation(project_id="proj_alpha", title="Warn Planning Seq")
        plan_cfg = {
            "execution_mode": "parallel_opening",
            "max_rounds": 2,
            "participants": [
                {"id": "a1", "name": "Arch", "role": "architect", "adapter_id": "agy_local", "model": "m1", "is_lead": True},
                {"id": "a2", "name": "Crit", "role": "critic", "adapter_id": "codex_local", "model": "m2", "is_lead": False},
                {"id": "a3", "name": "Prag", "role": "pragmatist", "adapter_id": "codex_local", "model": "m3", "is_lead": False},
            ],
        }
        # planning_turn MUST be denied in capped warn
        free_pt, _ = capped_gov.available_slots(kind="planning_turn", persist=False)
        self.assertEqual(free_pt, 0)
        with self.assertRaises(ConcurrencyLimitError):
            capped_gov.try_acquire_slot("planning_turn", "pt_warn")

        in_flight = {"cur": 0, "peak": 0}
        lk = threading.Lock()

        def _responder(ctx: dict) -> dict:
            with lk:
                in_flight["cur"] += 1
                in_flight["peak"] = max(in_flight["peak"], in_flight["cur"])
            try:
                time.sleep(0.05)
                return {"ok": True, "reply": "Agreed.\n[VERDICT: AGREE]", "model": ctx["model"]}
            finally:
                with lk:
                    in_flight["cur"] -= 1

        with capped_gov.slot_context("planning", "plan_parent_warn"):
            res = chat.send_planning_message(
                conversation_id=conv["id"],
                content="Plan under warn",
                planning_config=plan_cfg,
                agent_responder=_responder,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(in_flight["peak"], 1)

    def test_g10_critical_denies_new_chat(self) -> None:
        self.probe_state["ram_available_mb"] = 3000
        with self.assertRaises(ConcurrencyLimitError) as ctx:
            self.governor.try_acquire_slot("chat", "chat_blocked")
        self.assertEqual(ctx.exception.http_status, 503)
        self.assertEqual(ctx.exception.admitted_slots, 0)

    def test_g11_concurrent_slot_requests_never_exceed_quota(self) -> None:
        capped_gov = ResourceGovernor(
            self.db,
            self.guard,
            thresholds=GovernorThresholds(
                warn_available_ram_mb=6144,
                background_normal_max_runs=3,
                background_warn_max_runs=1,
            ),
            host_probe=lambda: dict(self.probe_state),
        )
        for mode_ram, expected_cap in ((8192, 3), (5120, 1)):
            self.probe_state["ram_available_mb"] = mode_ram
            acquired: list[dict] = []
            errors: list[Exception] = []
            lk = threading.Lock()
            barrier = threading.Barrier(16)

            def _worker(idx: int) -> None:
                barrier.wait()
                try:
                    lease = capped_gov.try_acquire_slot("cp_run", f"race_{mode_ram}_{idx}")
                    with lk:
                        acquired.append(lease)
                except ConcurrencyLimitError as exc:
                    with lk:
                        errors.append(exc)

            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(16)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(len(acquired), expected_cap)
            self.assertEqual(len(errors), 16 - expected_cap)
            self.assertEqual(capped_gov.active_background_slot_count(), expected_cap)
            for l in acquired:
                capped_gov.release_slot(l["lease_id"])
            self.assertEqual(capped_gov.active_background_slot_count(), 0)

    def test_g12_orchestrator_minimal_legacy_and_zero_preservation(self) -> None:
        wi1 = self.db.create_work_item(project_id="proj_alpha", feature_id="f1", execution_profile="review", title="W1")
        wi2 = self.db.create_work_item(project_id="proj_alpha", feature_id="f2", execution_profile="review", title="W2")

        # Minimal legacy resource_eval without new background fields
        plan_legacy = self.orch.plan_parallel_dispatch(
            project_id="proj_alpha",
            resource_eval={"ram_pressure_level": "normal", "admitted_concurrency": 2, "active_slots": 1},
        )
        self.assertEqual(plan_legacy["admitted_concurrency"], 2)
        self.assertEqual(len(plan_legacy["dispatchable"]), 1)

        # Explicit 0 in admitted_background_concurrency MUST NOT fall back via truthiness
        plan_zero = self.orch.plan_parallel_dispatch(
            project_id="proj_alpha",
            resource_eval={
                "ram_pressure_level": "normal",
                "admitted_concurrency": None,
                "unlimited_concurrency": True,
                "admitted_background_concurrency": 0,
                "active_background_slots": 0,
            },
        )
        self.assertEqual(plan_zero["admitted_background_concurrency"], 0)
        self.assertEqual(plan_zero["dispatchable"], [])
        self.assertEqual(len(plan_zero["deferred_resource"]), 2)

        # Critical with 0 preserved
        plan_crit = self.orch.plan_parallel_dispatch(
            project_id="proj_alpha",
            resource_eval={"ram_pressure_level": "critical", "admitted_concurrency": 0, "active_slots": 0},
        )
        self.assertEqual(plan_crit["admitted_concurrency"], 0)
        self.assertEqual(plan_crit["dispatchable"], [])
        self.assertIn(wi1["id"], {x["work_item_id"] for x in plan_crit["deferred_resource"]})
        self.assertIn(wi2["id"], {x["work_item_id"] for x in plan_crit["deferred_resource"]})

    def test_g13_explicit_threshold_overrides_respected(self) -> None:
        custom_gov = ResourceGovernor(
            self.db,
            self.guard,
            thresholds=GovernorThresholds(
                background_normal_max_runs=5,
                background_warn_max_runs=2,
                warn_available_ram_mb=7000,
                critical_available_ram_mb=3000,
            ),
            host_probe=lambda: dict(self.probe_state),
        )
        self.probe_state["ram_available_mb"] = 8000
        self.assertEqual(custom_gov.evaluate(persist=False)["admitted_background_concurrency"], 5)
        self.probe_state["ram_available_mb"] = 6500
        ev_w = custom_gov.evaluate(persist=False)
        self.assertEqual(ev_w["ram_pressure_level"], "warn")
        self.assertEqual(ev_w["admitted_background_concurrency"], 2)
        self.probe_state["ram_available_mb"] = 2999
        self.assertEqual(custom_gov.evaluate(persist=False)["ram_pressure_level"], "critical")

    def test_g14_exact_ram_boundary_4096_vs_4097(self) -> None:
        # 4095 -> critical (<= 4 GB blocks all)
        self.probe_state["ram_available_mb"] = 4095
        ev_4095 = self.governor.evaluate(persist=False)
        self.assertEqual(ev_4095["ram_pressure_level"], "critical")
        self.assertEqual(ev_4095["admitted_background_concurrency"], 0)
        self.assertEqual(ev_4095["admitted_concurrency"], 0)

        # 4096 -> critical (not strictly > 4 GB)
        self.probe_state["ram_available_mb"] = 4096
        ev_4096 = self.governor.evaluate(persist=False)
        self.assertEqual(ev_4096["ram_pressure_level"], "critical")
        self.assertEqual(ev_4096["admitted_background_concurrency"], 0)
        self.assertEqual(ev_4096["admitted_concurrency"], 0)

        # 4097 -> normal (> 4 GB runs ALL tasks uncapped)
        self.probe_state["ram_available_mb"] = 4097
        ev_4097 = self.governor.evaluate(persist=False)
        self.assertEqual(ev_4097["ram_pressure_level"], "normal")
        self.assertIsNone(ev_4097["admitted_background_concurrency"])
        self.assertIsNone(ev_4097["admitted_concurrency"])
        self.assertTrue(ev_4097["unlimited_concurrency"])
        self.assertTrue(ev_4097["background_admission_allowed"])

        # 6144 -> normal & uncapped
        self.probe_state["ram_available_mb"] = 6144
        ev_6144 = self.governor.evaluate(persist=False)
        self.assertEqual(ev_6144["ram_pressure_level"], "normal")
        self.assertIsNone(ev_6144["admitted_background_concurrency"])

    def test_g15_disk_thresholds_wd_black_200gb_10gb_and_internal_ssd_20gb(self) -> None:
        # WD_BLACK >= 200 GB -> normal
        self.probe_state["wd_black_free_gb"] = 200.0
        self.assertEqual(self.governor.evaluate(persist=False)["ram_pressure_level"], "normal")

        # WD_BLACK < 200 GB and >= 10 GB -> advisory warn (still uncapped when physical RAM > 4 GB)
        self.probe_state["wd_black_free_gb"] = 150.0
        ev_w = self.governor.evaluate(persist=False)
        self.assertEqual(ev_w["ram_pressure_level"], "warn")
        self.assertIsNone(ev_w["admitted_background_concurrency"])
        self.assertTrue(ev_w["background_admission_allowed"])
        self.assertTrue(any("200.0GB" in r for r in ev_w["reasons"]))

        # WD_BLACK < 10 GB -> critical (0 slots)
        self.probe_state["wd_black_free_gb"] = 9.9
        ev_c = self.governor.evaluate(persist=False)
        self.assertEqual(ev_c["ram_pressure_level"], "critical")
        self.assertEqual(ev_c["admitted_background_concurrency"], 0)
        self.assertEqual(ev_c["admitted_concurrency"], 0)

        # Internal SSD < 20 GB -> warn
        self.probe_state["wd_black_free_gb"] = 500.0
        self.probe_state["internal_ssd_free_gb"] = 18.5
        ev_int = self.governor.evaluate(persist=False)
        self.assertEqual(ev_int["ram_pressure_level"], "warn")
        self.assertTrue(any("Internal SSD" in r for r in ev_int["reasons"]))

    def test_o1_daily_rollup_with_null_and_valid_ram(self) -> None:
        self.db.record_resource_snapshot(
            ram_available_mb=None,
            ram_pressure_level="warn",
            swap_used_mb=512,
            cpu_load_1m=2.0,
            wd_black_free_gb=500.0,
            active_agent_runs=1,
            heavy_workloads=[],
            admitted_concurrency=-1,
        )
        self.db.record_resource_snapshot(
            ram_available_mb=8000,
            ram_pressure_level="normal",
            swap_used_mb=1024,
            cpu_load_1m=3.5,
            wd_black_free_gb=499.0,
            active_agent_runs=3,
            heavy_workloads=[],
            admitted_concurrency=-1,
        )
        self.db.record_resource_snapshot(
            ram_available_mb=6000,
            ram_pressure_level="warn",
            swap_used_mb=256,
            cpu_load_1m=1.0,
            wd_black_free_gb=498.5,
            active_agent_runs=2,
            heavy_workloads=["chrome-automation"],
            admitted_concurrency=-1,
        )
        with self.db.connection() as conn:
            agg = conn.execute("SELECT * FROM resource_daily_aggregates").fetchone()
        self.assertEqual(agg["samples_count"], 3)
        self.assertEqual(agg["ram_available_min_mb"], 6000)
        self.assertEqual(agg["swap_peak_mb"], 1024)
        self.assertEqual(agg["peak_concurrent_runs"], 3)
        self.assertEqual(agg["warn_samples"], 2)
        self.assertEqual(classify_slot_kind("chat"), "interactive")
        self.assertEqual(classify_slot_kind("planning_turn"), "planning_turn")
        self.assertEqual(classify_slot_kind("cp_run"), "background")


class TestP0SlotLockLeaseLifecycle(unittest.TestCase):
    """Covers L01–L10 from Final Consensus Plan Section 4.2."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_p0_life_", dir="/Volumes/WD_BLACK/System/Temp")
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()
        _seed_adapters(self.db)
        self.snap_dir = self.vol / "System" / "Temp" / "snap"
        self.snap_dir.mkdir(parents=True, exist_ok=True)
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO projects_ref(project_id, slug, display_name, canonical_path, status, updated_at)
                VALUES ('proj_beta', 'beta', 'Beta', ?, 'active', '2026-12-12T00:00:00Z')
                """,
                (str(self.vol),),
            )
        self.probe_state = {
            "ram_available_mb": 10000,
            "swap_used_mb": 0,
            "cpu_load_1m": 1.0,
            "wd_black_free_gb": 500.0,
            "internal_ssd_free_gb": 60.0,
            "heavy_workloads": [],
        }
        self.governor = ResourceGovernor(
            self.db,
            self.guard,
            thresholds=GovernorThresholds(),
            host_probe=lambda: dict(self.probe_state),
        )
        self.rm = RunManager(self.db, self.guard, self.governor, poll_interval_seconds=0.04)

    def tearDown(self) -> None:
        self.rm.shutdown()
        self.db.close_all_connections()
        self._tmp.cleanup()

    def _submit(self, feature_id: str, cmd: list[str], *, profile: str = "fix", dispatch: bool = False) -> dict:
        return self.rm.submit_run(
            project_id="proj_beta",
            feature_id=feature_id,
            execution_profile=profile,
            title=f"Run {feature_id}",
            adapter_id="codex_local",
            cmd=cmd,
            repo_root=str(self.vol),
            execution_cwd=str(self.snap_dir),
            rendered_prompt="test",
            dispatch_immediately=dispatch,
        )

    def _get_work_item(self, work_item_id: str) -> dict:
        with self.db.connection() as conn:
            row = conn.execute("SELECT * FROM work_items WHERE id = ?", (work_item_id,)).fetchone()
            return dict(row) if row else {}

    def test_l01_l07_acquire_lock_and_normal_completion_leaves_zero_orphans(self) -> None:
        run = self._submit("feat.l01", [sys.executable, "-c", "import time; time.sleep(0.35); print('OK')"], dispatch=True)
        rid = run["id"]
        self.assertIn(run["execution_status"], ("claimed", "starting", "running"))
        # L01: 1 lease + 1 execution lock owned by rid
        locks = self.db.list_active_locks(project_id="proj_beta", feature_id="feat.l01")
        self.assertEqual(len(locks), 1)
        self.assertEqual(locks[0]["owner_run_id"], rid)
        self.assertEqual(self.governor.active_background_slot_count(), 1)

        # Also hold a cross-component factory_execution_lease under rid to verify atomic cleanup on terminal
        self.db.acquire_execution_leases(["project:beta"], holder_id=rid, workload_kind="cp_run", project_slug="beta")

        # L07: Wait for completion -> 0 leases, 0 locks, active_run_id cleared
        fin = _wait_for_run_status(self.db, rid, {"succeeded"})
        self.assertEqual(fin["execution_status"], "succeeded")
        # Wait briefly for monitor finally cleanup
        time.sleep(0.1)
        self.assertEqual(self.governor.active_slot_count(), 0)
        self.assertEqual(self.db.list_active_locks(project_id="proj_beta", feature_id="feat.l01"), [])
        self.assertEqual(self.db.list_execution_leases(), [])
        wi = self._get_work_item(run["work_item_id"])
        self.assertIsNone(wi["active_run_id"])

    def test_l02_lock_conflict_releases_governor_lease_and_keeps_queued(self) -> None:
        r1 = self._submit("feat.conflict", [sys.executable, "-c", "import time; time.sleep(0.4)"], dispatch=True)
        r2 = self._submit("feat.conflict", [sys.executable, "-c", "print('R2')"], dispatch=False)
        started = self.rm.dispatch_queued()
        self.assertEqual(started, [])
        # r2 hit LockConflictError -> its lease MUST have been released (only r1 holds a slot)
        self.assertEqual(self.governor.active_background_slot_count(), 1)
        r2_after = self.db.get_run(r2["id"])
        self.assertEqual(r2_after["execution_status"], ExecutionStatus.QUEUED.value)
        _wait_for_run_status(self.db, r1["id"], {"succeeded"})
        _wait_for_run_status(self.db, r2["id"], {"succeeded"})
        time.sleep(0.1)
        self.assertEqual(self.governor.active_slot_count(), 0)

    def test_l03_db_exception_during_acquire_lock_releases_lease_keeps_queued_and_breaks(self) -> None:
        r1 = self._submit("feat.db_err_1", [sys.executable, "-c", "print('OK1')"], dispatch=False)
        r2 = self._submit("feat.db_err_2", [sys.executable, "-c", "print('OK2')"], dispatch=False)

        with mock.patch.object(
            self.db,
            "acquire_execution_lock",
            side_effect=sqlite3.OperationalError("database is locked"),
        ) as m_acq:
            started = self.rm.dispatch_queued()
            self.assertEqual(started, [])
            # Must have broken after first failure (only 1 call, not looping through r2)
            self.assertEqual(m_acq.call_count, 1)

        # Zero leaked governor leases, both runs stay QUEUED, recovery error recorded
        self.assertEqual(self.governor.active_slot_count(), 0)
        self.assertEqual(self.db.get_run(r1["id"])["execution_status"], ExecutionStatus.QUEUED.value)
        self.assertEqual(self.db.get_run(r2["id"])["execution_status"], ExecutionStatus.QUEUED.value)
        self.assertTrue(any(e["stage"] == "acquire_execution_lock" for e in self.rm.get_recovery_errors()))

        # Next dispatch cycle retries cleanly and succeeds!
        started2 = self.rm.dispatch_queued()
        self.assertEqual(set(started2), {r1["id"], r2["id"]})
        _wait_for_run_status(self.db, r1["id"], {"succeeded"})
        _wait_for_run_status(self.db, r2["id"], {"succeeded"})
        time.sleep(0.1)
        self.assertEqual(self.governor.active_slot_count(), 0)

    def test_l04_process_launch_failure_transitions_failed_and_cleans_up(self) -> None:
        r1 = self._submit("feat.spawn_fail", [sys.executable, "-c", "print('never')"], dispatch=False)
        with mock.patch("control_plane.run_manager.subprocess.Popen", side_effect=OSError("spawn failed")):
            started = self.rm.dispatch_queued()
        self.assertEqual(started, [])
        r1_after = self.db.get_run(r1["id"])
        self.assertEqual(r1_after["execution_status"], ExecutionStatus.FAILED.value)
        self.assertEqual(self.governor.active_slot_count(), 0)
        self.assertEqual(self.db.list_active_locks(project_id="proj_beta", feature_id="feat.spawn_fail"), [])
        self.assertIsNone(self._get_work_item(r1["work_item_id"])["active_run_id"])

    def test_l05_secondary_db_error_on_failed_transition_logs_and_recovers_safely(self) -> None:
        r1 = self._submit("feat.sec_err", [sys.executable, "-c", "print('never')"], dispatch=False)
        real_transition = self.db.transition_run_execution

        def _flaky_transition(run_id, new_status, *args, **kwargs):
            if new_status == ExecutionStatus.FAILED.value:
                raise sqlite3.OperationalError("disk I/O error on FAILED transition")
            return real_transition(run_id, new_status, *args, **kwargs)

        with mock.patch("control_plane.run_manager.subprocess.Popen", side_effect=OSError("popen exploded")):
            with mock.patch.object(self.db, "transition_run_execution", side_effect=_flaky_transition):
                started = self.rm.dispatch_queued()

        self.assertEqual(started, [])
        # Governor lease released, dead unreconciled run does not leak a slot, execution lock safely released
        # by ownership-checked recovery, work_item active_run_id cleared, and secondary error recorded!
        self.assertEqual(self.governor.active_slot_count(), 0)
        self.assertEqual(self.db.list_active_locks(project_id="proj_beta", feature_id="feat.sec_err"), [])
        self.assertIsNone(self._get_work_item(r1["work_item_id"])["active_run_id"])
        errs = self.rm.get_recovery_errors()
        self.assertTrue(any(e["stage"] == "transition_to_failed" and "disk I/O error" in e["secondary_error"] for e in errs))
        self.assertIn(r1["id"], self.rm.get_pending_reconciliation())

        # Once DB recovers, next dispatch cycle automatically reconciles r1 to FAILED!
        self.rm.dispatch_queued()
        self.assertEqual(self.db.get_run(r1["id"])["execution_status"], ExecutionStatus.FAILED.value)
        self.assertNotIn(r1["id"], self.rm.get_pending_reconciliation())

        # Also verify: if process state is alive/uncertain during error, lock is PRESERVED (never double-runs)
        r_live = self._submit("feat.live_uncertain", [sys.executable, "-c", "print('x')"], dispatch=False)
        lk_live = self.db.acquire_execution_lock(
            project_id="proj_beta",
            feature_id="feat.live_uncertain",
            lock_mode=LockMode.EXCLUSIVE_WRITE,
            owner_run_id=r_live["id"],
        )
        fake_proc = mock.Mock()
        fake_proc.pid = 999999
        fake_proc.poll.return_value = None  # Still alive
        with self.rm._proc_lock:
            self.rm._spawned_supervisors[r_live["id"]] = fake_proc
        try:
            self.rm._recover_failed_start(
                r_live,
                lease_id=f"cp_run:{r_live['id']}",
                lock_id=lk_live["id"],
                primary_exc=sqlite3.OperationalError("RUNNING write failed"),
            )
            # Lock MUST stay held while process is alive!
            active_live = self.db.list_active_locks(project_id="proj_beta", feature_id="feat.live_uncertain")
            self.assertEqual(len(active_live), 1)
            self.assertEqual(active_live[0]["owner_run_id"], r_live["id"])
            self.assertIn(r_live["id"], self.rm.get_pending_reconciliation())
        finally:
            with self.rm._proc_lock:
                self.rm._spawned_supervisors.pop(r_live["id"], None)
            self.db.release_execution_lock(lock_id=lk_live["id"], owner_run_id=r_live["id"])

    def test_l06_l10_double_cleanup_and_changed_owner_never_release_new_owner_lock(self) -> None:
        r_a = self._submit("feat.own", [sys.executable, "-c", "print('A')"], dispatch=False)
        r_b = self._submit("feat.own", [sys.executable, "-c", "print('B')"], dispatch=False)

        lock_a = self.db.acquire_execution_lock(
            project_id="proj_beta",
            feature_id="feat.own",
            lock_mode=LockMode.EXCLUSIVE_WRITE,
            owner_run_id=r_a["id"],
        )
        # First cleanup succeeds
        self.assertEqual(self.db.release_execution_lock(lock_id=lock_a["id"], owner_run_id=r_a["id"]), 1)
        # L06: Second cleanup is a safe no-op
        self.assertEqual(self.db.release_execution_lock(lock_id=lock_a["id"], owner_run_id=r_a["id"]), 0)

        # Owner B acquires lock on same feature
        lock_b = self.db.acquire_execution_lock(
            project_id="proj_beta",
            feature_id="feat.own",
            lock_mode=LockMode.EXCLUSIVE_WRITE,
            owner_run_id=r_b["id"],
        )
        # L10: Calling cleanup with Owner A's owner_run_id (even passing lock_b's id!) MUST NOT release Owner B's lock!
        self.assertEqual(self.db.release_execution_lock(lock_id=lock_b["id"], owner_run_id=r_a["id"]), 0)
        self.assertEqual(self.db.release_execution_lock(owner_run_id=r_a["id"]), 0)
        active = self.db.list_active_locks(project_id="proj_beta", feature_id="feat.own")
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["owner_run_id"], r_b["id"])
        self.assertEqual(self.db.release_execution_lock(lock_id=lock_b["id"], owner_run_id=r_b["id"]), 1)

    def test_l08_two_workers_racing_same_execution_lock_only_one_wins(self) -> None:
        r1 = self._submit("feat.race", [sys.executable, "-c", "print('1')"], dispatch=False)
        r2 = self._submit("feat.race", [sys.executable, "-c", "print('2')"], dispatch=False)
        barrier = threading.Barrier(2)
        winners: list[str] = []
        conflicts: list[str] = []
        lk = threading.Lock()

        def _try_lock(rid: str) -> None:
            barrier.wait()
            try:
                self.db.acquire_execution_lock(
                    project_id="proj_beta",
                    feature_id="feat.race",
                    lock_mode=LockMode.EXCLUSIVE_WRITE,
                    owner_run_id=rid,
                )
                with lk:
                    winners.append(rid)
            except LockConflictError:
                with lk:
                    conflicts.append(rid)

        t1 = threading.Thread(target=_try_lock, args=(r1["id"],))
        t2 = threading.Thread(target=_try_lock, args=(r2["id"],))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(conflicts), 1)
        active = self.db.list_active_locks(project_id="proj_beta", feature_id="feat.race")
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["owner_run_id"], winners[0])

    def test_l09_startup_reconciliation_cleans_stuck_runs_and_orphan_locks(self) -> None:
        r_stuck = self._submit("feat.reconcile", [sys.executable, "-c", "print('stuck')"], dispatch=False)
        rid = r_stuck["id"]
        lock_rec = self.db.acquire_execution_lock(
            project_id="proj_beta",
            feature_id="feat.reconcile",
            lock_mode=LockMode.EXCLUSIVE_WRITE,
            owner_run_id=rid,
        )
        # Simulate run stuck in STARTING without supervisor process (e.g. crash/DB error before RUNNING)
        self.db.transition_run_execution(rid, ExecutionStatus.CLAIMED.value)
        self.db.transition_run_execution(rid, ExecutionStatus.STARTING.value)

        # Simulate a second run already terminal with an orphaned active lock row
        r_term = self._submit("feat.orphan_lock", [sys.executable, "-c", "print('t')"], dispatch=False)
        self.db.transition_run_execution(r_term["id"], ExecutionStatus.CANCELLED.value)
        orphan_lk = self.db.acquire_execution_lock(
            project_id="proj_beta",
            feature_id="feat.orphan_lock",
            lock_mode=LockMode.EXCLUSIVE_WRITE,
            owner_run_id=r_term["id"],
        )

        # Fresh RunManager simulates Control Plane restart
        rm2 = RunManager(self.db, self.guard, self.governor, poll_interval_seconds=0.04)
        try:
            rep = rm2.reconcile_on_startup()
            self.assertIn(rid, rep["interrupted"])
            self.assertIn(orphan_lk["id"], rep.get("released_orphan_locks", []))
            self.assertEqual(self.db.get_run(rid)["execution_status"], ExecutionStatus.INTERRUPTED.value)
            self.assertEqual(self.db.list_active_locks(project_id="proj_beta"), [])
            self.assertIsNotNone(lock_rec["id"])
        finally:
            rm2.shutdown()


class TestP1P2ObserverContextCompilerKpiAndParsing(unittest.TestCase):
    """Verifies P1/P2 hardening: ProactiveObserver auto-resolve, ContextCompiler bounded I/O, KPI breakdown, Codex cache parsing."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_p1p2_", dir="/Volumes/WD_BLACK/System/Temp")
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()
        _seed_adapters(self.db)
        self.gov_store = GovernanceStore(self.db)

    def tearDown(self) -> None:
        self.db.close_all_connections()
        self._tmp.cleanup()

    def test_context_compiler_bounded_io_and_streaming_hash(self) -> None:
        from control_plane.context_compiler import _extract_smart_code_excerpt, _file_sha256_short, _read_capped

        big_file = self.vol / "big_generated.ts"
        # Create a 1.5 MiB file with a secret near the top and symbols
        header = "export function handleChat() {\n  const key = 'sk-proj-secret123456789012';\n  return 1;\n}\n"
        big_file.write_text(header + ("// padding line 0123456789\n" * 60000), encoding="utf-8")

        digest = _file_sha256_short(big_file)
        self.assertEqual(len(digest), 16)

        capped, trunc1 = _read_capped(big_file, max_chars=400)
        self.assertTrue(trunc1)
        self.assertNotIn("sk-proj-secret123456789012", capped)
        self.assertIn("[REDACTED_API_KEY]", capped)

        excerpt, trunc2 = _extract_smart_code_excerpt(big_file, max_chars=500)
        self.assertTrue(trunc2)
        self.assertIn("handleChat", excerpt)
        self.assertNotIn("sk-proj-secret123456789012", excerpt)

    def test_codex_cached_input_and_reasoning_tokens_parsed(self) -> None:
        from adapters.parsing import parse_cli_output

        ndjson = "\n".join([
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Done"}}),
            json.dumps({
                "type": "turn.completed",
                "usage": {
                    "input_tokens": 84483,
                    "cached_input_tokens": 71168,
                    "output_tokens": 1433,
                    "reasoning_output_tokens": 412,
                },
            }),
        ])
        parsed = parse_cli_output("codex_local", ndjson, "")
        self.assertEqual(parsed["reply"], "Done")
        self.assertEqual(parsed["usage"]["input_tokens"], 84483)
        self.assertEqual(parsed["usage"]["cache_read_tokens"], 71168)
        self.assertEqual(parsed["usage"]["thinking_tokens"], 412)
        self.assertEqual(parsed["usage"]["output_tokens"], 1433)

    def test_kpi_token_efficiency_breakdown(self) -> None:
        from control_plane.kpi import KPIEngine

        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO projects_ref(project_id, slug, display_name, canonical_path, status, updated_at)
                VALUES ('proj_k', 'proj-k', 'Proj K', ?, 'active', '2026-12-12T00:00:00Z')
                """,
                (str(self.vol),),
            )
        r1 = self.db.record_conversational_run(
            project_id="proj_k",
            feature_id=None,
            conversation_id=None,
            adapter_id="codex_local",
            model="gpt-6.3-astra",
            run_kind="planning_turn",
            title="Plan Turn",
            repo_root=str(self.vol),
            execution_cwd=str(self.vol),
            ok=True,
            usage={"input_tokens": 10000, "output_tokens": 500, "total_tokens": 10500, "cached_input_tokens": 8000},
            duration_ms=2000,
        )
        r2 = self.db.record_conversational_run(
            project_id="proj_k",
            feature_id=None,
            conversation_id=None,
            adapter_id="agy_local",
            model="gemini-4-neon-xhigh",
            run_kind="chat_qa",
            title="Chat QA Fail",
            repo_root=str(self.vol),
            execution_cwd=str(self.vol),
            ok=False,
            usage={"input_tokens": 4000, "output_tokens": 100, "total_tokens": 4100, "cache_read_tokens": 2000},
            duration_ms=1000,
        )
        self.assertTrue(r1["run_id"] and r2["run_id"])
        summary = KPIEngine(self.db).compute_summary(project_id="proj_k")
        te = summary["token_efficiency"]
        self.assertEqual(te["wasted_tokens_non_succeeded"], 4100)
        self.assertEqual(te["tokens_per_succeeded_run"], 10500.0)
        self.assertEqual(len(te["by_project"]), 1)
        self.assertEqual(len(te["by_run_kind"]), 2)
        self.assertEqual(len(te["by_adapter_model"]), 2)
        self.assertEqual(len(te["by_status"]), 2)

    def test_proactive_observer_auto_resolves_passed_findings(self) -> None:
        from control_plane.proactive_observer import ProactiveObserver, _fingerprint

        proj_dir = self.vol / "projects" / "tools" / "demo-proj"
        (proj_dir / "project-os").mkdir(parents=True, exist_ok=True)
        (proj_dir / "project-os" / "current-state.md").write_text("# Current State\nUpdated: 2026-12-12\n", encoding="utf-8")
        (proj_dir / "project-os" / "architecture.md").write_text("# Architecture\nUpdated: 2026-12-12\n", encoding="utf-8")
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO projects_ref(project_id, slug, display_name, canonical_path, status, updated_at)
                VALUES ('proj_demo', 'demo-proj', 'Demo', ?, 'active', '2026-12-12T00:00:00Z')
                """,
                (str(proj_dir),),
            )
        # Seed a stale zombie finding (feature_map_invalid) and an unrelated custom finding
        self.gov_store.upsert_finding(
            project_id="proj_demo",
            feature_id=None,
            trigger_source="schedule",
            category="feature_map_invalid",
            severity="high",
            evidence={"error": "old error now fixed"},
            fingerprint=_fingerprint("feature_map_invalid", "__project__", "old error now fixed"),
        )
        self.gov_store.upsert_finding(
            project_id="proj_demo",
            feature_id=None,
            trigger_source="manual",
            category="custom_manual_note",
            severity="low",
            evidence={"note": "keep open"},
            fingerprint="custom_fp_1",
        )

        obs = ProactiveObserver(self.db, self.gov_store, sf_root=SF_ROOT)
        fake_health = {
            "health_score": 100,
            "health_status": "healthy",
            "feature_map": {"valid": True},
            "no_secrets_committed": True,
            "gates": {"G0": {"ok": True, "checks": []}, "G2": {"ok": True, "checks": []}},
        }
        with mock.patch("control_plane.proactive_observer.factory_health.evaluate_project", return_value=fake_health):
            res = obs.observe_project("demo-proj", trigger_source="manual")
        self.assertEqual(res["findings_resolved"], 1)
        remaining = self.gov_store.list_findings(project_id="proj_demo", status="open")
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0]["category"], "custom_manual_note")


if __name__ == "__main__":
    unittest.main()
