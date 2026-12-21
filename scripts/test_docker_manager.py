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
            "active_disk_verified": True,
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

    def test_storage_probe_passive_never_touches_settings_and_attended_is_bounded(self):
        import builtins
        import os as _os
        from control_plane import docker_manager as manager

        for name in ("System", "DockerData"):
            (self.root / name).mkdir()
        settings = self.root / "Library/Group Containers/group.com.docker/settings-store.json"
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps(dict(DataFolder=str(self.root / "DockerData"), other="not-reported")))

        # 1) Passive probe (default allow_settings_probe=False) MUST make ZERO open/stat/lstat/resolve/subprocess
        #    calls touching Group Containers or settings-store.json — even if settings_reader is supplied!
        real_open = builtins.open
        real_stat = _os.stat
        real_lstat = _os.lstat
        real_resolve = Path.resolve

        def _guard_path(path_arg):
            s = str(path_arg)
            if "Group Containers" in s or "settings-store.json" in s:
                raise AssertionError(f"Passive probe illegally touched TCC path: {s}")

        def guarded_open(file, *a, **kw):
            _guard_path(file)
            return real_open(file, *a, **kw)

        def guarded_stat(path, *a, **kw):
            _guard_path(path)
            return real_stat(path, *a, **kw)

        def guarded_lstat(path, *a, **kw):
            _guard_path(path)
            return real_lstat(path, *a, **kw)

        def guarded_resolve(p, *a, **kw):
            _guard_path(p)
            return real_resolve(p, *a, **kw)

        reader_spy = mock.Mock(return_value=(str(self.root / "DockerData"), True, False, ""))
        with (
            mock.patch.object(builtins, "open", side_effect=guarded_open),
            mock.patch.object(_os, "stat", side_effect=guarded_stat),
            mock.patch.object(_os, "lstat", side_effect=guarded_lstat),
            mock.patch.object(Path, "resolve", autospec=True, side_effect=guarded_resolve),
            mock.patch.object(manager.subprocess, "run", side_effect=AssertionError("passive probe spawned subprocess")),
        ):
            passive = manager._default_probe_storage(self.root, self.root, settings_reader=reader_spy)
        reader_spy.assert_not_called()
        self.assertFalse(passive["setting_verified"])
        self.assertFalse(passive["setting_on_wd_black"])
        self.assertFalse(passive["safe_to_start"])
        self.assertEqual(passive["verification_mode"], "passive_skipped")

        # 2) Attended probe with injected settings_reader validates WD_BLACK DataFolder & rejects outside paths
        good_reader = lambda _p: (str(self.root / "DockerData"), True, False, "")
        status = manager._default_probe_storage(
            self.root, self.root, allow_settings_probe=True, settings_reader=good_reader
        )
        self.assertTrue(status["safe_to_start"])
        self.assertTrue(status["setting_verified"])
        self.assertTrue(status["setting_on_wd_black"])
        self.assertEqual(status["verification_mode"], "attended_settings")
        self.assertNotIn("not-reported", json.dumps(status))

        outside_reader = lambda _p: (str(self.root / "../outside"), True, False, "")
        bad_st = manager._default_probe_storage(
            self.root, self.root, allow_settings_probe=True, settings_reader=outside_reader
        )
        self.assertFalse(bad_st["setting_on_wd_black"])
        self.assertFalse(bad_st["safe_to_start"])

        tcc_reader = lambda _p: ("", False, True, "macOS TCC blocked")
        tcc_st = manager._default_probe_storage(
            self.root, self.root, allow_settings_probe=True, settings_reader=tcc_reader
        )
        self.assertTrue(tcc_st["tcc_blocked"])
        self.assertFalse(tcc_st["safe_to_start"])

        # 3) Attended subprocess reader stays strictly bounded at timeout=2 and fails closed on timeout
        with mock.patch.object(manager.subprocess, "run", side_effect=manager.subprocess.TimeoutExpired("reader", 2)) as run:
            timed = manager._default_probe_storage(self.root, self.root, allow_settings_probe=True)
            self.assertEqual(run.call_args.kwargs["timeout"], 2)
            self.assertFalse(timed["setting_verified"])
            self.assertFalse(timed["safe_to_start"])
            self.assertIn("timed out", timed["note"])

        self.storage_state = timed
        self.assertEqual(self.mgr.start(reason="test")["code"], "docker_storage_unverified")
        self.assertEqual(self.launch_calls, 0)

    def test_active_vm_disk_adversarial_process_and_raw_verification(self):
        import os as _os
        from control_plane import docker_manager as manager

        for name in ("System", "DockerData"):
            (self.root / name).mkdir()
        raw = self.root / "DockerData/Docker.raw"
        raw.touch()
        raw_str = str(raw)
        uid = _os.getuid()

        ps_with_docker = (
            f"  100 {uid} 1 /Applications/Docker.app/Contents/MacOS/com.docker.backend\n"
            f"  101 {uid} 100 /Applications/Docker.app/Contents/MacOS/com.docker.virtualization\n"
            f"  200 {uid} 1 /System/Library/Frameworks/Virtualization.framework/Versions/A/XPCServices/"
            f"com.apple.Virtualization.VirtualMachine.xpc/Contents/MacOS/com.apple.Virtualization.VirtualMachine\n"
            f"  300 {uid} 1 /opt/homebrew/bin/python3.14\n"
            f"  400 {uid + 1} 1 /Applications/Docker.app/Contents/MacOS/com.docker.virtualization\n"
        )
        ps_without_docker = (
            f"  200 {uid} 1 /System/Library/Frameworks/Virtualization.framework/Versions/A/XPCServices/"
            f"com.apple.Virtualization.VirtualMachine.xpc/Contents/MacOS/com.apple.Virtualization.VirtualMachine\n"
        )

        # Real macOS libSystem proc_pidpath resolves current Python executable cleanly
        if sys.platform == "darwin":
            self.assertTrue(manager._proc_pidpath(_os.getpid()).startswith("/"))

        # Use synthetic PIDs isolated from live host PIDs via _proc_pidpath mock
        with mock.patch.object(manager, "_proc_pidpath", return_value=""):
            # 1) Valid: Apple Virtualization XPC VM (even with truncated lsof cmd) + live Docker.app + exclusive raw
            lsof_holder_ok = f"p300\ncpython3.14\nu{uid}\nn{raw_str}\np200\nccom.apple.Virtualization.Virtua\nu{uid}\nn{raw_str}\n"
            lsof_cross_ok = (
                f"p100\nccom.docker.backend\nu{uid}\nn/Users/sever/.docker/run/docker.sock\n"
                f"p200\nccom.apple.Virtualization.Virtua\nu{uid}\nn{raw_str}\n"
            )
            with mock.patch.object(
                manager.subprocess,
                "run",
                side_effect=[
                    mock.Mock(returncode=0, stdout=lsof_holder_ok),
                    mock.Mock(returncode=0, stdout=ps_with_docker),
                    mock.Mock(returncode=0, stdout=lsof_cross_ok),
                ],
            ) as run:
                self.assertTrue(manager._active_vm_disk(raw))
                self.assertIn("+c", run.call_args_list[0].args[0])
                self.assertIn("0", run.call_args_list[0].args[0])
                self.assertEqual(run.call_args_list[1].args[0][:2], ["/bin/ps", "-ww"])

            # 2) Reject: simultaneous internal-SSD Docker.raw open by Docker backend/VM
            lsof_cross_dual_raw = (
                f"p100\nccom.docker.backend\nu{uid}\nn/Users/sever/Library/Containers/com.docker.docker/Data/vms/0/data/Docker.raw\n"
                f"p200\nccom.apple.Virtualization.Virtua\nu{uid}\nn{raw_str}\n"
            )
            with mock.patch.object(
                manager.subprocess,
                "run",
                side_effect=[
                    mock.Mock(returncode=0, stdout=lsof_holder_ok),
                    mock.Mock(returncode=0, stdout=ps_with_docker),
                    mock.Mock(returncode=0, stdout=lsof_cross_dual_raw),
                ],
            ):
                self.assertFalse(manager._active_vm_disk(raw))

            # 2b) Reject: a SECOND same-UID Virtualization.VirtualMachine PID (not holding WD_BLACK raw)
            #     holds an internal-SSD Docker.raw simultaneously
            ps_with_second_vm = (
                ps_with_docker
                + f"  250 {uid} 1 /System/Library/Frameworks/Virtualization.framework/Versions/A/XPCServices/"
                  f"com.apple.Virtualization.VirtualMachine.xpc/Contents/MacOS/com.apple.Virtualization.VirtualMachine\n"
            )
            lsof_cross_second_vm_internal = (
                f"p100\nccom.docker.backend\nu{uid}\nn/Users/sever/.docker/run/docker.sock\n"
                f"p200\nccom.apple.Virtualization.Virtua\nu{uid}\nn{raw_str}\n"
                f"p250\nccom.apple.Virtualization.Virtua\nu{uid}\nn/Users/sever/Library/Containers/com.docker.docker/Data/vms/0/data/Docker.raw\n"
            )
            with mock.patch.object(
                manager.subprocess,
                "run",
                side_effect=[
                    mock.Mock(returncode=0, stdout=lsof_holder_ok),
                    mock.Mock(returncode=0, stdout=ps_with_second_vm),
                    mock.Mock(returncode=0, stdout=lsof_cross_second_vm_internal),
                ],
            ) as run2:
                self.assertFalse(manager._active_vm_disk(raw))
                self.assertIn("250", run2.call_args_list[2].args[0][6].split(","))

            # 2c) End-to-end _default_probe_storage(running=True) returns active_disk_verified=True & raw_valid=True
            with mock.patch.object(
                manager.subprocess,
                "run",
                side_effect=[
                    mock.Mock(returncode=0, stdout=lsof_holder_ok),
                    mock.Mock(returncode=0, stdout=ps_with_docker),
                    mock.Mock(returncode=0, stdout=lsof_cross_ok),
                ],
            ):
                live_st = manager._default_probe_storage(self.root, self.root, running=True)
            self.assertTrue(live_st["active_disk_verified"])
            self.assertTrue(live_st["raw_valid"])
            self.assertTrue(live_st["safe_to_start"])
            self.assertFalse(live_st["setting_verified"])

            # 3) Reject: wrong UID holder even with Docker executable path
            lsof_wrong_uid = f"p400\nccom.docker.virtualization\nu{uid + 1}\nn{raw_str}\n"
            with mock.patch.object(manager.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=lsof_wrong_uid)):
                self.assertFalse(manager._active_vm_disk(raw))

            # 4) Reject: Virtualization.VirtualMachine without any live Docker.app process
            lsof_vz_only = f"p200\nccom.apple.Virtualization.Virtua\nu{uid}\nn{raw_str}\n"
            with mock.patch.object(
                manager.subprocess,
                "run",
                side_effect=[
                    mock.Mock(returncode=0, stdout=lsof_vz_only),
                    mock.Mock(returncode=0, stdout=ps_without_docker),
                ],
            ):
                self.assertFalse(manager._active_vm_disk(raw))

            # 5) Reject: basename-only `ps comm=` when proc_pidpath cannot resolve full path (fail closed)
            ps_basename_only = (
                f"  100 {uid} 1 com.docker.backend\n"
                f"  200 {uid} 1 com.apple.Virtualization.VirtualMachine\n"
            )
            with mock.patch.object(
                manager.subprocess,
                "run",
                side_effect=[
                    mock.Mock(returncode=0, stdout=lsof_holder_ok),
                    mock.Mock(returncode=0, stdout=ps_basename_only),
                ],
            ):
                self.assertFalse(manager._active_vm_disk(raw))

            # 6) Reject: cross-PID lsof fails (fail closed)
            with mock.patch.object(
                manager.subprocess,
                "run",
                side_effect=[
                    mock.Mock(returncode=0, stdout=lsof_holder_ok),
                    mock.Mock(returncode=0, stdout=ps_with_docker),
                    mock.Mock(returncode=1, stdout=""),
                ],
            ):
                self.assertFalse(manager._active_vm_disk(raw))

        # 7) Reject: symlinked Docker.raw
        real_elsewhere = self.root / "elsewhere.raw"
        real_elsewhere.touch()
        raw.unlink()
        raw.symlink_to(real_elsewhere)
        self.assertFalse(manager._active_vm_disk(raw))

    def test_volume_mount_and_pinned_uuid_guards(self):
        from control_plane import docker_manager as manager

        vol = self.root / "vol"
        (vol / "System").mkdir(parents=True)
        (vol / "DockerData").mkdir(parents=True)
        (vol / "DockerData/Docker.raw").touch()

        # 1) Valid external diskutil info + matching UUID
        ok_diskutil = lambda _p: {
            "Internal": False,
            "WritableVolume": True,
            "VolumeUUID": "6730DFC0-C7D4-46BD-96EF-C8E90C5E86A6",
        }
        st_ok = manager._default_probe_storage(
            vol,
            self.root,
            allow_settings_probe=True,
            expected_volume_uuid="6730DFC0-C7D4-46BD-96EF-C8E90C5E86A6",
            settings_reader=lambda _p: (str(vol / "DockerData"), True, False, ""),
            diskutil_probe=ok_diskutil,
        )
        self.assertTrue(st_ok["wd_black_mounted"])
        self.assertTrue(st_ok["safe_to_start"])

        # 2) UUID mismatch fails closed
        st_bad_uuid = manager._default_probe_storage(
            vol,
            self.root,
            allow_settings_probe=True,
            expected_volume_uuid="AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE",
            settings_reader=lambda _p: (str(vol / "DockerData"), True, False, ""),
            diskutil_probe=ok_diskutil,
        )
        self.assertFalse(st_bad_uuid["wd_black_mounted"])
        self.assertFalse(st_bad_uuid["safe_to_start"])

        # 3) Internal=True or WritableVolume=False fails closed
        st_internal = manager._default_probe_storage(
            vol,
            self.root,
            diskutil_probe=lambda _p: {"Internal": True, "WritableVolume": True, "VolumeUUID": "6730DFC0-C7D4-46BD-96EF-C8E90C5E86A6"},
        )
        self.assertFalse(st_internal["wd_black_mounted"])

        st_ro = manager._default_probe_storage(
            vol,
            self.root,
            diskutil_probe=lambda _p: {"Internal": False, "WritableVolume": False, "VolumeUUID": "6730DFC0-C7D4-46BD-96EF-C8E90C5E86A6"},
        )
        self.assertFalse(st_ro["wd_black_mounted"])

        # 4) Production pinned UUID ignores mutable env SF_WD_BLACK_VOLUME_UUID AND forged SF_ROOT/factory.yaml
        forged_root = self.root / "forged_sf"
        forged_root.mkdir()
        (forged_root / "factory.yaml").write_text(
            'storage:\n  volume_root: "/Volumes/WD_BLACK"\n  volume_uuid: "FORGED-UUID-0000"\n',
            encoding="utf-8",
        )
        with mock.patch.dict(manager.os.environ, {"SF_WD_BLACK_VOLUME_UUID": "FAKE-ENV-UUID", "SF_ROOT": str(forged_root)}):
            pinned = manager._load_pinned_volume_uuid(forged_root, Path("/Volumes/WD_BLACK"))
        self.assertEqual(pinned, "6730DFC0-C7D4-46BD-96EF-C8E90C5E86A6")

        # 4b) Live /Volumes/WD_BLACK integration check when mounted on this host
        wd_real = Path("/Volumes/WD_BLACK")
        if wd_real.is_dir() and (wd_real / "System").is_dir():
            live_mount = manager._verify_volume_mount(wd_real, wd_real / "DockerData", wd_real / "DockerData/Docker.raw")
            self.assertTrue(live_mount["wd_black_mounted"])
            self.assertEqual(live_mount["volume_uuid"], "6730DFC0-C7D4-46BD-96EF-C8E90C5E86A6")

        # 5) Symlinked Docker.raw sets raw_valid=False AND blocks DockerEngineManager.start()
        elsewhere_raw = self.root / "internal_Docker.raw"
        elsewhere_raw.touch()
        (vol / "DockerData/Docker.raw").unlink()
        (vol / "DockerData/Docker.raw").symlink_to(elsewhere_raw)
        st_bad_raw = manager._default_probe_storage(
            vol,
            self.root,
            allow_settings_probe=True,
            expected_volume_uuid="6730DFC0-C7D4-46BD-96EF-C8E90C5E86A6",
            settings_reader=lambda _p: (str(vol / "DockerData"), True, False, ""),
            diskutil_probe=ok_diskutil,
        )
        self.assertFalse(st_bad_raw["raw_valid"])
        self.assertFalse(st_bad_raw["safe_to_start"])
        self.storage_state = st_bad_raw
        r_bad_raw = self.mgr.start(reason="manual", allow_settings_probe=True)
        self.assertFalse(r_bad_raw["ok"])
        self.assertEqual(r_bad_raw["code"], "docker_raw_invalid")
        self.assertEqual(self.launch_calls, 0)

        # 6) No stale diskutil cache: changing diskutil output on consecutive calls takes effect immediately
        (vol / "DockerData/Docker.raw").unlink()
        (vol / "DockerData/Docker.raw").touch()
        seq = iter([
            {"Internal": False, "WritableVolume": True, "VolumeUUID": "6730DFC0-C7D4-46BD-96EF-C8E90C5E86A6"},
            {"Internal": False, "WritableVolume": True, "VolumeUUID": "DEAD0000-0000-0000-0000-000000000000"},
        ])
        s1 = manager._default_probe_storage(
            vol, self.root, expected_volume_uuid="6730DFC0-C7D4-46BD-96EF-C8E90C5E86A6", diskutil_probe=lambda _p: next(seq)
        )
        s2 = manager._default_probe_storage(
            vol, self.root, expected_volume_uuid="6730DFC0-C7D4-46BD-96EF-C8E90C5E86A6", diskutil_probe=lambda _p: next(seq)
        )
        self.assertTrue(s1["wd_black_mounted"])
        self.assertFalse(s2["wd_black_mounted"])

        # 7) Symlinked DockerData fails closed
        real_dd = self.root / "real_dd"
        real_dd.mkdir()
        (vol / "DockerData/Docker.raw").unlink()
        (vol / "DockerData").rmdir()
        (vol / "DockerData").symlink_to(real_dd)
        st_sym = manager._default_probe_storage(vol, self.root, diskutil_probe=ok_diskutil)
        self.assertFalse(st_sym["docker_data_ready"])
        self.assertFalse(st_sym["safe_to_start"])

    def test_already_running_toctou_custom_probe_and_cli_attended_guards(self):
        from control_plane import docker_manager as manager

        # 1) Already running on unverified/internal SSD MUST fail closed in BOTH start() and ensure_running_for_project()
        self.app_running = True
        self.daemon_ready = True
        self.storage_state["active_disk_verified"] = False
        r_start = self.mgr.start(reason="manual")
        self.assertFalse(r_start["ok"])
        self.assertEqual(r_start["code"], "docker_running_storage_unverified")
        self.assertTrue(r_start["already_running"])
        self.assertEqual(self.quit_calls, 0)  # never auto-stop user workloads

        r_ens = self.mgr.ensure_running_for_project(
            "demo", {"access": "verify_only", "auto_start": True}, scope="verify", lease_id="lease-bad"
        )
        self.assertFalse(r_ens["ok"])
        self.assertEqual(r_ens["code"], "docker_running_storage_unverified")
        self.assertEqual(self.mgr.active_leases(), [])  # no lease acquired when storage unverified
        self.assertEqual(self.quit_calls, 0)

        # 2) TOCTOU: settings flip to internal SSD between initial preflight and pre-launch re-check -> abort before launch
        self.app_running = False
        self.daemon_ready = False
        self.storage_state["active_disk_verified"] = True
        calls = {"n": 0}

        def flipping_probe(*, running=False, allow_settings_probe=False):
            calls["n"] += 1
            st = dict(self.storage_state)
            if calls["n"] >= 2:
                st["setting_on_wd_black"] = False
                st["data_folder_setting"] = "/Users/sever/Library/Containers/com.docker.docker"
                st["safe_to_start"] = False
            return st

        self.mgr._storage_probe = flipping_probe
        r_flip = self.mgr.start(reason="manual", allow_settings_probe=True)
        self.assertFalse(r_flip["ok"])
        self.assertEqual(r_flip["code"], "docker_data_not_on_wd_black")
        self.assertEqual(self.launch_calls, 0)

        # 3) Custom probe receives allow_settings_probe, and attended status does NOT poison passive status cache
        seen_flags: list[tuple[bool, bool]] = []

        def spy_probe(*, running=False, allow_settings_probe=False):
            seen_flags.append((running, allow_settings_probe))
            return dict(self.storage_state, setting_verified=allow_settings_probe, setting_on_wd_black=allow_settings_probe)

        self.mgr._storage_probe = spy_probe
        self.mgr._status_cache = None
        st_att = self.mgr.status(force=True, allow_settings_probe=True)
        self.assertTrue(st_att["storage"]["setting_verified"])
        self.assertIsNone(self.mgr._status_cache)
        st_pass = self.mgr.status(force=False)
        self.assertFalse(st_pass["storage"]["setting_verified"])
        self.assertEqual(seen_flags, [(False, True), (False, False)])

        # 4) Post-launch daemon_ready on unverified disk fails closed without auto-stop
        self.mgr._storage_probe = lambda *, running=False, allow_settings_probe=False: dict(
            self.storage_state, active_disk_verified=False if running else True
        )
        r_post = self.mgr.start(reason="manual", allow_settings_probe=True)
        self.assertFalse(r_post["ok"])
        self.assertEqual(r_post["code"], "docker_running_storage_unverified")
        self.assertEqual(self.launch_calls, 1)
        self.assertEqual(self.quit_calls, 0)

        # 4b) wait_ready=False MUST NOT return ok=True before runtime active_disk verification completes
        self.app_running = False
        self.daemon_ready = False
        r_nw_bad = self.mgr.start(reason="manual", wait_ready=False, allow_settings_probe=True)
        self.assertFalse(r_nw_bad["ok"])
        self.assertEqual(r_nw_bad["code"], "docker_running_storage_unverified")

        self.app_running = False
        self.daemon_ready = False
        orig_launch = self.mgr._launch_fn

        def launch_still_booting():
            self.launch_calls += 1
            self.app_running = True
            self.daemon_ready = False
            return True, "Launching..."

        self.mgr._launch_fn = launch_still_booting
        r_nw_pend = self.mgr.start(reason="manual", wait_ready=False, allow_settings_probe=True)
        self.assertFalse(r_nw_pend["ok"])
        self.assertTrue(r_nw_pend["pending"])
        self.assertEqual(r_nw_pend["code"], "start_verification_pending")
        self.mgr._launch_fn = orig_launch

        # 5) CLI --allow-tcc-settings-probe rejects SSH env and non-TTY stdin
        import contextlib
        import io as _io

        buf = _io.StringIO()
        with mock.patch.dict(manager.os.environ, {"SSH_CONNECTION": "1.2.3.4 22 5.6.7.8 50000"}), contextlib.redirect_stdout(buf):
            self.assertEqual(manager._cli_main(["start", "--allow-tcc-settings-probe", "--json"]), 2)
        self.assertEqual(json.loads(buf.getvalue())["code"], "attended_desktop_required")

        buf2 = _io.StringIO()
        with (
            mock.patch.dict(manager.os.environ, {}, clear=False),
            mock.patch.object(manager.sys, "stdin", mock.Mock(isatty=lambda: False)),
            contextlib.redirect_stdout(buf2),
        ):
            for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"):
                manager.os.environ.pop(k, None)
            self.assertEqual(manager._cli_main(["start", "--allow-tcc-settings-probe", "--json"]), 2)
        self.assertEqual(json.loads(buf2.getvalue())["code"], "attended_desktop_required")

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

                # POST /api/docker/start when unverified -> 409 conflict
                self.storage_state["setting_verified"] = False
                st_unv, _, raw_unv = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    "/api/docker/start",
                    headers=csrf_hdrs,
                    body=json.dumps({"wait_ready": True}).encode("utf-8"),
                )
                b_unv = json.loads(raw_unv.decode("utf-8"))
                self.assertEqual(st_unv, 409)
                self.assertEqual(b_unv["code"], "docker_storage_unverified")
                self.storage_state["setting_verified"] = True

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
