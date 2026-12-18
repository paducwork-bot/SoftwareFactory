#!/usr/bin/env python3
"""Comprehensive Test Suite — Docker Engine Lifecycle Manager & Per-Project Docker Governance.

Verifies:
  1. Global & per-project Docker policy sanitization, clamping, and atomic persistence
  2. Start preflight guards (WD_BLACK mount guard, DataFolder location guard, 24GB RAM guard + force_ram)
  3. Stop safety guards (running containers guard + stop_containers, active factory leases guard + force)
  4. Per-project permission enforcement (`disabled` | `verify_only` | `agent_allowed`), on-demand auto-start,
     auto-stop after run, and scheduled idle auto-stop (`maybe_auto_stop_idle`)
  5. GovernanceStore SQLite persistence (`docker_policy` <-> `env_network_policy_json` lossless merge)
  6. macOS Seatbelt SBPL opt-in Docker socket exception while preserving credential/live-repo hard-denies
  7. Verifier H1 Docker permission blocking & command/project detection
  8. Dashboard HTTP API routes (`/api/docker/*`) and UI/CLI wiring
"""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(SF_ROOT / "dashboard"), str(SF_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import server as dash_server  # noqa: E402
from control_plane.db import ControlPlaneDB  # noqa: E402
from control_plane.docker_manager import (  # noqa: E402
    DEFAULT_DOCKER_POLICY,
    DEFAULT_PROJECT_DOCKER_POLICY,
    DockerEngineManager,
    command_uses_docker,
    project_has_docker_files,
    sanitize_docker_policy,
    sanitize_project_docker_policy,
)
from control_plane.governance_store import GovernanceStore  # noqa: E402
from control_plane.sandbox import build_sbpl_profile  # noqa: E402
from control_plane.verifier import verify_worktree  # noqa: E402
from test_control_plane_cp1 import _make_test_guard  # noqa: E402
from test_control_plane_phase4 import _dispatch_handler  # noqa: E402


class DockerManagerTestSuite(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_docker_mgr_test_")
        self.root = Path(self._tmp.name)
        self.data_dir = self.root / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.fake_app = self.root / "Docker.app"
        self.fake_app.mkdir()

        self.fake_now = 1_760_000_000.0
        self.app_running = False
        self.daemon_ready = False
        self.containers: list[dict] = []
        self.storage_state: dict = {
            "volume_root": "/Volumes/WD_BLACK",
            "wd_black_mounted": True,
            "docker_data_dir": "/Volumes/WD_BLACK/DockerData",
            "docker_data_ready": True,
            "docker_raw_exists": True,
            "docker_raw_size_gb": 12.4,
            "data_folder_setting": "/Volumes/WD_BLACK/DockerData",
            "setting_verified": True,
            "setting_on_wd_black": True,
            "tcc_blocked": False,
            "note": "",
            "safe_to_start": True,
        }
        self.ram_state: dict = {
            "ram_available_mb": 8192,
            "swap_used_mb": 256,
            "pressure": "normal",
            "heavy_workloads": [],
        }
        self.launch_calls: int = 0
        self.quit_calls: int = 0
        self.stopped_container_batches: list[list[str]] = []

        def fake_procs():
            if not self.app_running:
                return []
            return [
                {"pid": 5001, "mem_mb": 320.0, "etime_seconds": 3600, "cmd": "/Applications/Docker.app/Contents/MacOS/com.docker.backend"},
                {"pid": 5002, "mem_mb": 180.0, "etime_seconds": 3600, "cmd": "/Applications/Docker.app/Contents/MacOS/com.docker.virtualization"},
            ]

        def fake_daemon(_bin):
            if not self.daemon_ready:
                return {
                    "daemon_ready": False,
                    "server_version": "",
                    "containers_running": 0,
                    "containers_total": 0,
                    "containers": [],
                    "error": "Cannot connect to Docker daemon",
                }
            running = sum(1 for c in self.containers if c.get("running"))
            return {
                "daemon_ready": True,
                "server_version": "29.5.3",
                "containers_running": running,
                "containers_total": len(self.containers),
                "containers": list(self.containers),
                "error": "",
            }

        def fake_launch():
            self.launch_calls += 1
            self.app_running = True
            self.daemon_ready = True
            return True, "Launched Docker.app"

        def fake_stop_containers(ids: list[str]):
            self.stopped_container_batches.append(list(ids))
            for c in self.containers:
                if c["id"] in ids:
                    c["running"] = False
                    c["state"] = "exited"
            return True, f"Stopped {len(ids)} container(s)"

        def fake_quit():
            self.quit_calls += 1
            self.app_running = False
            self.daemon_ready = False
            return True, "Stopped via docker desktop stop"

        def fake_sleep(sec: float):
            self.fake_now += sec

        self.mgr = DockerEngineManager(
            sf_root=SF_ROOT,
            data_dir=self.data_dir,
            app_path=self.fake_app,
            docker_bin_finder=lambda: "/opt/homebrew/bin/docker",
            procs_probe=fake_procs,
            daemon_probe=fake_daemon,
            storage_probe=lambda: dict(self.storage_state),
            ram_probe=lambda: dict(self.ram_state),
            launch_fn=fake_launch,
            stop_containers_fn=fake_stop_containers,
            quit_fn=fake_quit,
            sleep_fn=fake_sleep,
            now_fn=lambda: self.fake_now,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_policy_sanitization_and_persistence(self) -> None:
        pol = self.mgr.get_policy()
        self.assertEqual(pol["auto_stop_idle_minutes"], DEFAULT_DOCKER_POLICY["auto_stop_idle_minutes"])
        self.assertTrue(pol["require_wd_black_mount"])
        self.assertTrue(pol["auto_stop_factory_started_only"])
        self.assertFalse(pol["auto_stop_idle_enabled"])

        res = self.mgr.update_policy({
            "auto_stop_idle_enabled": True,
            "auto_stop_idle_minutes": 99999,  # clamped to 1440
            "min_free_ram_mb_to_start": 100,  # clamped to 512
        })
        self.assertTrue(res["ok"])
        self.assertTrue(res["policy"]["auto_stop_idle_enabled"])
        self.assertEqual(res["policy"]["auto_stop_idle_minutes"], 1440)
        self.assertEqual(res["policy"]["min_free_ram_mb_to_start"], 512)
        self.assertEqual(self.mgr.get_policy()["auto_stop_idle_minutes"], 1440)

        # Per-project policy sanitization
        self.assertEqual(sanitize_project_docker_policy(None), DEFAULT_PROJECT_DOCKER_POLICY)
        p_ver = sanitize_project_docker_policy({"access": "verify_only"})
        self.assertEqual(p_ver["access"], "verify_only")
        self.assertTrue(p_ver["auto_start"])
        self.assertFalse(p_ver["auto_stop_after_run"])

        p_dis = sanitize_project_docker_policy({"access": "disabled", "auto_start": True})
        self.assertFalse(p_dis["auto_start"])

        with self.assertRaises(ValueError):
            sanitize_project_docker_policy({"access": "root_everywhere"}, strict=True)

    def test_desktop_cli_and_clean_environment(self):
        from control_plane import docker_manager as manager
        with mock.patch.object(Path, "is_file", return_value=True), \
             mock.patch.dict(manager.os.environ, {"SF_AI_API_KEY": "private"}), \
             mock.patch.object(manager.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            self.assertTrue(manager._default_launch_docker(manager.DOCKER_APP_PATH)[0])
            self.assertEqual(run.call_args.args[0][1:], ["desktop", "start", "--detach"])
            self.assertNotIn("SF_AI_API_KEY", run.call_args.kwargs["env"])
            self.assertTrue(manager._default_quit_docker()[0])
            self.assertEqual(run.call_args.args[0][1:], ["desktop", "stop"])

    def test_local_socket_only_and_no_stop_when_container_inventory_fails(self):
        from control_plane import docker_manager as manager
        info = mock.Mock(returncode=0,stdout="29.5.3")
        failed = mock.Mock(returncode=1,stdout="")
        with mock.patch.dict(manager.os.environ, {"DOCKER_HOST":"tcp://wrong.invalid","DOCKER_CONTEXT":"remote",
                                                   "SF_AI_API_KEY":"private"}), mock.patch.object(
                manager.subprocess,"run",side_effect=[info,failed,info]) as run:
            report = manager._default_probe_daemon("docker")
            self.assertTrue(report["daemon_ready"])
            self.assertFalse(report["inventory_verified"])
            self.assertTrue(manager._default_stop_containers("docker",["demo"])[0])
            for call in run.call_args_list:
                self.assertEqual(call.args[0][1:3],["--host", "unix://"+str(Path.home()/".docker/run/docker.sock")])
                self.assertFalse(set(call.kwargs["env"]) & {"DOCKER_HOST","DOCKER_CONTEXT","SF_AI_API_KEY"})
        with mock.patch.object(self.mgr,"status",return_value=dict(report,state="running",active_leases=[])):
            self.assertEqual(self.mgr.maybe_auto_stop_idle()["reason"],"docker_inventory_unverified")
            self.assertEqual(self.mgr.stop()["code"],"docker_inventory_unverified")

    def test_storage_probe_is_bounded_and_missing_settings_do_not_authorize_start(self):
        from control_plane import docker_manager as manager
        for name in ("System","DockerData"):
            (self.root/name).mkdir()
        settings = self.root/"Library/Group Containers/group.com.docker/settings-store.json"
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps(dict(DataFolder=str(self.root/"DockerData"),other="not-reported")))
        status = manager._default_probe_storage(self.root,self.root)
        self.assertTrue(status["safe_to_start"])
        self.assertNotIn("not-reported",json.dumps(status))
        settings.write_text(json.dumps(dict(DataFolder=str(self.root/"../outside"))))
        self.assertFalse(manager._default_probe_storage(self.root,self.root)["safe_to_start"])
        with mock.patch.object(manager.subprocess,"run",side_effect=manager.subprocess.TimeoutExpired("reader",2)) as run:
            status = manager._default_probe_storage(self.root,self.root)
            self.assertEqual(run.call_args.kwargs["timeout"],2)
            self.assertFalse(status["setting_verified"])
            self.assertFalse(status["safe_to_start"])
            self.assertIn("timed out",status["note"])
        (self.root/"DockerData/Docker.raw").touch()
        for process, expected in (("python",False),("com.apple.Virtualization.Virtua",True)):
            with mock.patch.object(manager.subprocess,"run",return_value=mock.Mock(
                    returncode=0,stdout="p42\nc"+process+"\n")) as run:
                live = manager._default_probe_storage(self.root,self.root,running=True)
                self.assertEqual(live["active_disk_verified"],expected)
                self.assertFalse(live["setting_verified"])
                self.assertEqual(run.call_count,1)
                self.assertEqual(run.call_args.args[0][0],"/usr/sbin/lsof")
        self.storage_state = status
        self.assertEqual(self.mgr.start(reason="test")["code"],"docker_storage_unverified")
        self.assertEqual(self.launch_calls,0)

    def test_02_start_guards_wd_black_and_ram(self) -> None:
        # 1) Block when WD_BLACK/DockerData is unmounted
        self.storage_state["wd_black_mounted"] = False
        self.storage_state["safe_to_start"] = False
        r1 = self.mgr.start(reason="manual")
        self.assertFalse(r1["ok"])
        self.assertEqual(r1["code"], "wd_black_not_mounted")
        self.assertEqual(self.launch_calls, 0)

        # 2) Block when DataFolder setting explicitly points outside WD_BLACK
        self.storage_state["wd_black_mounted"] = True
        self.storage_state["setting_on_wd_black"] = False
        self.storage_state["data_folder_setting"] = "/Users/sever/Library/Containers/com.docker.docker"
        r2 = self.mgr.start(reason="manual")
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["code"], "docker_data_not_on_wd_black")
        self.assertEqual(self.launch_calls, 0)

        # Restore valid WD_BLACK state
        self.storage_state["setting_on_wd_black"] = True
        self.storage_state["data_folder_setting"] = "/Volumes/WD_BLACK/DockerData"
        self.storage_state["safe_to_start"] = True

        # 3) Block when RAM pressure is critical unless force_ram=True
        self.ram_state["pressure"] = "critical"
        self.ram_state["ram_available_mb"] = 900
        r3 = self.mgr.start(reason="manual")
        self.assertFalse(r3["ok"])
        self.assertEqual(r3["code"], "ram_pressure_critical")
        self.assertTrue(r3["requires_force_ram"])
        self.assertEqual(self.launch_calls, 0)

        # 4) Succeed with force_ram=True
        r4 = self.mgr.start(reason="manual", force_ram=True)
        self.assertTrue(r4["ok"])
        self.assertTrue(r4["ready"])
        self.assertEqual(self.launch_calls, 1)
        self.assertEqual(r4["status"]["state"], "running")

        # 5) Idempotent when already running
        r5 = self.mgr.start(reason="manual")
        self.assertTrue(r5["ok"])
        self.assertTrue(r5["already_running"])
        self.assertEqual(self.launch_calls, 1)

    def test_03_stop_guards_containers_and_leases(self) -> None:
        self.app_running = True
        self.daemon_ready = True
        self.containers = [
            {"id": "c1", "name": "pg-dev", "image": "postgres:16", "state": "running", "status": "Up 5m", "running": True},
        ]

        # 1) Active factory lease blocks stop unless force=True
        self.mgr.acquire_lease("h1:run_1", project_slug="backend-demo", scope="verify")
        r_lease = self.mgr.stop(reason="manual")
        self.assertFalse(r_lease["ok"])
        self.assertEqual(r_lease["code"], "active_factory_leases")
        self.assertEqual(self.quit_calls, 0)
        self.mgr.release_lease("h1:run_1")

        # 2) Running container blocks stop unless stop_containers=True
        r_ctr = self.mgr.stop(reason="manual")
        self.assertFalse(r_ctr["ok"])
        self.assertEqual(r_ctr["code"], "containers_running")
        self.assertTrue(r_ctr["requires_container_stop"])
        self.assertEqual(self.quit_calls, 0)

        # 3) Stop with stop_containers=True stops container first then quits Docker cleanly
        r_ok = self.mgr.stop(reason="manual", stop_containers=True)
        self.assertTrue(r_ok["ok"])
        self.assertEqual(r_ok["stopped_containers"], 1)
        self.assertEqual(self.stopped_container_batches, [["c1"]])
        self.assertEqual(self.quit_calls, 1)
        self.assertEqual(r_ok["status"]["state"], "stopped")

        # 4) Idempotent when already stopped
        r_again = self.mgr.stop(reason="manual")
        self.assertTrue(r_again["ok"])
        self.assertTrue(r_again["already_stopped"])
        self.assertEqual(self.quit_calls, 1)

    def test_04_per_project_ensure_and_idle_autostop(self) -> None:
        # 1) Disabled project is rejected when factory_full_access=False (default)
        r_dis = self.mgr.ensure_running_for_project("demo", {"access": "disabled"}, scope="verify")
        self.assertFalse(r_dis["ok"])
        self.assertEqual(r_dis["code"], "docker_permission_denied")

        # 1b) Global factory_full_access=True grants inherited agent_allowed + auto_start to default/disabled projects
        self.mgr.update_policy({"factory_full_access": True})
        eff = self.mgr.effective_project_policy({"access": "disabled"})
        self.assertEqual(eff["access"], "agent_allowed")
        self.assertTrue(eff["auto_start"])
        self.assertTrue(eff["inherited_global"])
        # Explicit verify_only override is preserved
        eff_vo = self.mgr.effective_project_policy({"access": "verify_only", "auto_start": False})
        self.assertEqual(eff_vo["access"], "verify_only")
        self.assertFalse(eff_vo["auto_start"])
        self.assertFalse(eff_vo["inherited_global"])
        r_glob = self.mgr.ensure_running_for_project("demo", {"access": "disabled"}, scope="verify")
        self.assertTrue(r_glob["ok"])
        self.assertTrue(r_glob["started_by_call"])
        self.mgr.stop(reason="test_reset")
        self.mgr.update_policy({"factory_full_access": False})

        # 2) verify_only rejects agent scope, allows verify scope + auto-start
        r_ag = self.mgr.ensure_running_for_project("demo", {"access": "verify_only"}, scope="agent")
        self.assertFalse(r_ag["ok"])
        self.assertEqual(r_ag["code"], "docker_agent_permission_denied")

        pol_v = {"access": "verify_only", "auto_start": True, "auto_stop_after_run": True}
        r_ver = self.mgr.ensure_running_for_project("demo", pol_v, scope="verify", lease_id="h1:r1")
        self.assertTrue(r_ver["ok"])
        self.assertTrue(r_ver["started_by_call"])
        self.assertEqual(r_ver["status"]["started_by"], "factory")
        self.assertEqual(len(self.mgr.active_leases()), 1)

        # While lease active, idle auto-stop must NOT stop Docker
        self.fake_now += 7200
        idle_blocked = self.mgr.maybe_auto_stop_idle()
        self.assertTrue(idle_blocked["skipped"])
        self.assertEqual(idle_blocked["reason"], "active_leases")

        # Release with auto_stop_after_run=True -> stops immediately since 0 containers & factory started
        rel = self.mgr.release_project_lease("h1:r1", project_docker_policy=pol_v, started_by_call=True)
        self.assertTrue(rel["auto_stopped"])
        self.assertEqual(self.mgr.status(force=True)["state"], "stopped")

        # 3) Factory auto-start without auto_stop_after_run -> stopped by scheduled idle auto-stop after 30m
        r_f = self.mgr.ensure_running_for_project(
            "demo", {"access": "agent_allowed", "auto_start": True, "auto_stop_after_run": False}, scope="agent"
        )
        self.assertTrue(r_f["ok"])
        # First status() records _idle_since_ts
        st1 = self.mgr.status(force=True)
        self.assertEqual(st1["idle_seconds"], 0)
        self.fake_now += 10 * 60
        sk_early = self.mgr.maybe_auto_stop_idle()
        self.assertTrue(sk_early["skipped"])
        self.assertEqual(sk_early["reason"], "below_idle_threshold")
        self.fake_now += 25 * 60
        stopped_idle = self.mgr.maybe_auto_stop_idle()
        self.assertFalse(stopped_idle["skipped"])
        self.assertTrue(stopped_idle["ok"])
        self.assertEqual(self.mgr.status(force=True)["state"], "stopped")

        # 4) Manual session is protected when auto_stop_idle_enabled=False
        self.mgr.start(reason="manual")
        self.mgr.status(force=True)
        self.fake_now += 60 * 60
        sk_man = self.mgr.maybe_auto_stop_idle()
        self.assertTrue(sk_man["skipped"])
        self.assertEqual(sk_man["reason"], "manual_session_protected")

        # Enabling global auto_stop_idle_enabled stops manual session too once idle
        self.mgr.update_policy({"auto_stop_idle_enabled": True, "auto_stop_idle_minutes": 15})
        stopped_man = self.mgr.maybe_auto_stop_idle()
        self.assertFalse(stopped_man["skipped"])
        self.assertTrue(stopped_man["ok"])

    def test_05_governance_store_docker_policy_merge(self) -> None:
        guard = _make_test_guard(self.root / "gov_test")
        db = ControlPlaneDB(guard)
        db.initialize()
        gov = GovernanceStore(db)

        with db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO projects_ref(project_id, slug, display_name, canonical_path, status, updated_at)
                VALUES ('p_demo', 'demo-svc', 'Demo Service', 'projects/tools/demo-svc', 'active', '2026-12-14T00:00:00Z')
                """
            )

        pol0 = gov.get_or_create_project_policy("p_demo")
        self.assertEqual(pol0["docker_policy"], DEFAULT_PROJECT_DOCKER_POLICY)

        # Save network policy first, then docker_policy -> both preserved!
        gov.update_project_policy("p_demo", {"env_network_policy": {"network_policy": "deny_all"}})
        pol1 = gov.update_project_policy(
            "p_demo",
            {"docker_policy": {"access": "verify_only", "auto_start": True, "auto_stop_after_run": True}},
        )
        self.assertEqual(pol1["env_network_policy"]["network_policy"], "deny_all")
        self.assertEqual(pol1["docker_policy"]["access"], "verify_only")
        self.assertTrue(pol1["docker_policy"]["auto_start"])
        self.assertTrue(pol1["docker_policy"]["auto_stop_after_run"])

        # Updating env_network_policy without 'docker' key keeps docker_policy intact!
        pol2 = gov.update_project_policy("p_demo", {"env_network_policy": {"network_policy": "adapter_only"}})
        self.assertEqual(pol2["env_network_policy"]["network_policy"], "adapter_only")
        self.assertEqual(pol2["docker_policy"]["access"], "verify_only")

        # Invalid access raises ValueError
        with self.assertRaises(ValueError):
            gov.update_project_policy("p_demo", {"docker_policy": {"access": "bogus"}})

        db.close_all_connections()

    def test_06_seatbelt_sbpl_docker_socket_opt_in(self) -> None:
        cwd = self.root / "wt"
        scratch = self.root / "scratch"
        cwd.mkdir(exist_ok=True)
        scratch.mkdir(exist_ok=True)

        sbpl_default = build_sbpl_profile(
            adapter_id="codex_local",
            execution_cwd=cwd,
            run_scratch_dir=scratch,
            volume_root=self.root,
            readonly_workspace=False,
        )
        self.assertIn(";; 7. Default-deny Docker daemon sockets", sbpl_default)
        self.assertIn('(deny network-outbound\n    (literal "/var/run/docker.sock")', sbpl_default)
        self.assertNotIn("/Applications/Docker.app", sbpl_default)

        sbpl_docker = build_sbpl_profile(
            adapter_id="codex_local",
            execution_cwd=cwd,
            run_scratch_dir=scratch,
            volume_root=self.root,
            readonly_workspace=False,
            allow_docker_socket=True,
        )
        self.assertIn("/var/run/docker.sock", sbpl_docker)
        self.assertIn("/Applications/Docker.app", sbpl_docker)
        self.assertIn('(allow network-outbound\n    (literal "/var/run/docker.sock")', sbpl_docker)
        self.assertIn(";; 7. Opt-in per-project Docker daemon socket exception", sbpl_docker)
        # Sensitive paths remain hard-denied!
        self.assertIn("/.ssh", sbpl_docker)
        self.assertIn("/.aws", sbpl_docker)
        self.assertIn("shared/credentials", sbpl_docker)

    def test_07_verifier_docker_detection_and_h1_block(self) -> None:
        self.assertTrue(command_uses_docker(["docker", "compose", "run", "test"]))
        self.assertTrue(command_uses_docker("docker build ."))
        self.assertTrue(command_uses_docker(["sh", "-c", "docker ps"]))
        self.assertFalse(command_uses_docker(["pytest", "-q"]))

        pdir = self.root / "proj_dk"
        pdir.mkdir()
        self.assertFalse(project_has_docker_files(pdir))
        (pdir / "Dockerfile").write_text("FROM node:22-alpine\n", encoding="utf-8")
        self.assertTrue(project_has_docker_files(pdir))

        # verify_worktree with docker_blocked_reason short-circuits H1 cleanly with rc=126
        with (
            mock.patch("control_plane.verifier.compute_worktree_diff_manifest", return_value={
                "diff_hash": "abc123", "changed_files": [], "files_changed_count": 0, "lines_changed_count": 0
            }),
            mock.patch("control_plane.verifier.validate_worktree_paths", return_value={"ok": True, "violations": []}),
            mock.patch("control_plane.verifier.run_h2_security_and_lint", return_value={
                "passed": True, "violations": [], "error_fingerprint": ""
            }),
        ):
            ver = verify_worktree(
                worktree_path=pdir,
                execution_profile="fix",
                base_commit="HEAD",
                test_command=["docker", "compose", "run", "test"],
                volume_root=self.root,
                docker_blocked_reason="Dự án chưa được cấp quyền Docker",
            )
            self.assertFalse(ver["passed"])
            self.assertFalse(ver["h1_deterministic"])
            self.assertEqual(ver["h1"]["exit_code"], 126)
            self.assertIn("chưa được cấp quyền Docker", ver["h1"]["output_tail"])

    def test_08_http_api_routes_and_ui_wiring(self) -> None:
        guard = _make_test_guard(self.root / "http_test")
        db = ControlPlaneDB(guard)
        db.initialize()
        gov = GovernanceStore(db)
        with db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO projects_ref(project_id, slug, display_name, canonical_path, status, updated_at)
                VALUES ('p_api', 'api-demo', 'API Demo', 'projects/tools/api-demo', 'active', '2026-12-14T00:00:00Z')
                """
            )

        fake_cp = mock.MagicMock()
        fake_cp.docker = self.mgr
        fake_cp.db = db
        fake_cp.gov = gov
        fake_cp.ensure_initialized.return_value = {"ok": True}

        csrf_hdrs = {
            "Host": "127.0.0.1:3456",
            "Origin": "http://127.0.0.1:3456",
            "X-SF-Requested-With": "SoftwareFactory",
            "Content-Type": "application/json",
        }

        try:
            with (
                mock.patch.object(dash_server, "get_control_plane", return_value=fake_cp),
                mock.patch.object(dash_server, "_load_auth_config", return_value=("", "test-secret")),
            ):
                # GET /api/docker/status
                st, _, raw = _dispatch_handler(
                    dash_server.DashboardHandler, "GET", "/api/docker/status?refresh=1", headers=csrf_hdrs
                )
                body = json.loads(raw.decode("utf-8"))
                self.assertEqual(st, 200)
                self.assertTrue(body["ok"])
                self.assertEqual(body["state"], "stopped")
                self.assertEqual(len(body["projects"]), 1)
                self.assertEqual(body["projects"][0]["slug"], "api-demo")

                # POST /api/docker/start (succeeds)
                st2, _, raw2 = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    "/api/docker/start",
                    headers=csrf_hdrs,
                    body=json.dumps({"wait_ready": True}).encode("utf-8"),
                )
                b2 = json.loads(raw2.decode("utf-8"))
                self.assertEqual(st2, 200)
                self.assertTrue(b2["ok"])
                self.assertEqual(b2["status"]["state"], "running")

                # POST /api/docker/stop with running container -> 409 conflict
                self.containers = [{"id": "c9", "name": "redis", "image": "redis:7", "state": "running", "status": "Up", "running": True}]
                st3, _, raw3 = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    "/api/docker/stop",
                    headers=csrf_hdrs,
                    body=json.dumps({"stop_containers": False}).encode("utf-8"),
                )
                b3 = json.loads(raw3.decode("utf-8"))
                self.assertEqual(st3, 409)
                self.assertTrue(b3["requires_container_stop"])

                # POST /api/docker/stop with stop_containers=True -> 200
                st4, _, raw4 = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    "/api/docker/stop",
                    headers=csrf_hdrs,
                    body=json.dumps({"stop_containers": True}).encode("utf-8"),
                )
                b4 = json.loads(raw4.decode("utf-8"))
                self.assertEqual(st4, 200)
                self.assertTrue(b4["ok"])
                self.assertEqual(b4["status"]["state"], "stopped")

                # POST /api/docker/policy -> 200
                st5, _, raw5 = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    "/api/docker/policy",
                    headers=csrf_hdrs,
                    body=json.dumps({"auto_stop_idle_enabled": True, "auto_stop_idle_minutes": 20}).encode("utf-8"),
                )
                b5 = json.loads(raw5.decode("utf-8"))
                self.assertEqual(st5, 200)
                self.assertTrue(b5["policy"]["auto_stop_idle_enabled"])
                self.assertEqual(b5["policy"]["auto_stop_idle_minutes"], 20)

                # POST /api/docker/project-permission -> 200, 400 invalid, 404 unknown
                st6, _, raw6 = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    "/api/docker/project-permission",
                    headers=csrf_hdrs,
                    body=json.dumps({
                        "project": "api-demo",
                        "docker_policy": {"access": "verify_only", "auto_start": True},
                    }).encode("utf-8"),
                )
                b6 = json.loads(raw6.decode("utf-8"))
                self.assertEqual(st6, 200)
                self.assertEqual(b6["docker_policy"]["access"], "verify_only")

                st7, _, _ = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    "/api/docker/project-permission",
                    headers=csrf_hdrs,
                    body=json.dumps({"project": "api-demo", "access": "invalid_mode"}).encode("utf-8"),
                )
                self.assertEqual(st7, 400)

                st8, _, _ = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    "/api/docker/project-permission",
                    headers=csrf_hdrs,
                    body=json.dumps({"project": "no-such-proj", "access": "verify_only"}).encode("utf-8"),
                )
                self.assertEqual(st8, 404)
        finally:
            db.close_all_connections()

        # Static UI & CLI wiring sanity checks
        tools_js = (SF_ROOT / "dashboard" / "static" / "tools-hub.js").read_text(encoding="utf-8")
        self.assertIn("/api/docker/status", tools_js)
        self.assertIn("/api/docker/start", tools_js)
        self.assertIn("/api/docker/stop", tools_js)
        self.assertIn("/api/docker/policy", tools_js)
        self.assertIn("/api/docker/project-permission", tools_js)
        self.assertIn("th-docker-runtime-box", tools_js)
        self.assertIn("th-dk-pol-full-access", tools_js)

        cp_js = (SF_ROOT / "dashboard" / "static" / "control-plane-pages.js").read_text(encoding="utf-8")
        self.assertIn("gov-docker-access", cp_js)
        self.assertIn("gov-docker-autostart", cp_js)
        self.assertIn("docker_policy", cp_js)

        cli_sh = (SF_ROOT / "scripts" / "factory-cli.sh").read_text(encoding="utf-8")
        self.assertIn("_sf_docker", cli_sh)
        self.assertIn("docker_manager.py", cli_sh)


if __name__ == "__main__":
    unittest.main(verbosity=2)
