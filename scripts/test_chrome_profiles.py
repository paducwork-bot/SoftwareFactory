#!/usr/bin/env python3
"""Unit tests for scripts/chrome_profiles.py and shared/libs/chrome-manager/chrome_session.py."""

from __future__ import annotations

import io
import json
import os
import socket
import random
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent
SF_ROOT = SCRIPTS_DIR.parent
CHROME_MGR_DIR = SF_ROOT / "shared/libs/chrome-manager"
for p in (SCRIPTS_DIR, CHROME_MGR_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import chrome_profiles as cp  # noqa: E402
import chrome_session as cs  # noqa: E402


def _make_factory(root: Path, yaml_extra: str = "") -> None:
    (root / "shared/chrome-profiles").mkdir(parents=True, exist_ok=True)
    (root / "projects/learning/language-extension").mkdir(parents=True, exist_ok=True)
    (root / "projects/automation/feedcontrolbot/app/feedcrawler-runner").mkdir(parents=True, exist_ok=True)
    (root / "factory.yaml").write_text(
        "factory:\n"
        '  name: "SoftwareFactory"\n'
        "\n"
        "projects:\n"
        "  feedcontrolbot:\n"
        "    category: automation\n"
        "    status: active\n"
        "    path: projects/automation/feedcontrolbot\n"
        "  language-extension:\n"
        "    category: learning\n"
        "    status: active\n"
        "    path: projects/learning/language-extension\n"
        "  agent-scroll:\n"
        "    category: automation\n"
        "    status: paused\n"
        "    path: projects/automation/agent-scroll\n"
        "\n"
        "shared:\n"
        "  chrome_profiles:\n"
        "    path: shared/chrome-profiles\n"
        '    policy: "centralized_only"\n'
        '    default_profile: "shared"\n'
        "    project_routes:\n"
        "      feedcontrolbot: feedcontrolbot\n"
        "      language-extension: language-extension\n"
        "      agent-scroll: shared\n"
        "    lifecycle_policy:\n"
        '      keychain_mode: "mock"\n'
        '      profile_directory: "Default"\n'
        "      cookie_flush_settle_seconds: 3.0\n"
        "      graceful_close_timeout_seconds: 15.0\n"
        "      sigterm_timeout_seconds: 10.0\n"
        "      restart_cooldown_seconds: 2.5\n"
        "      request_delay_min_seconds: 1.5\n"
        "      request_delay_max_seconds: 3.5\n"
        "      target_delay_min_seconds: 3.0\n"
        "      target_delay_max_seconds: 7.0\n"
        "      chunk_size: 20\n"
        "      chunk_pause_min_seconds: 20.0\n"
        "      chunk_pause_max_seconds: 30.0\n"
        "      risk_failure_threshold: 3\n"
        "      risk_cooldown_seconds: 900\n"
        "    profiles:\n"
        "      shared:\n"
        "        scope: shared\n"
        '        project: "*"\n'
        '        description: "Shared profile for general projects"\n'
        "        debug_port: 9220\n"
        "        profile_directory: Default\n"
        "        keychain_mode: mock\n"
        '        start_url: "about:blank"\n'
        "      feedcontrolbot:\n"
        "        scope: dedicated\n"
        "        project: projects/automation/feedcontrolbot\n"
        '        description: "FeedControlBot crawler"\n'
        "        debug_port: 9222\n"
        "        profile_directory: Default\n"
        "        keychain_mode: mock\n"
        '        start_url: "https://www.tiktok.com/"\n'
        "      language-extension:\n"
        "        scope: dedicated\n"
        "        project: projects/learning/language-extension\n"
        '        description: "OnlyDict QA"\n'
        "        debug_port: 9224\n"
        "        profile_directory: Default\n"
        "        keychain_mode: mock\n"
        '        start_url: "about:blank"\n'
        f"{yaml_extra}"
        "\n"
        "  agent_config:\n"
        "    base_template: shared/agent-config/base-project-os\n",
        encoding="utf-8",
    )


def _seed_valid_profile(path: Path) -> None:
    (path / "Default").mkdir(parents=True, exist_ok=True)
    (path / "Local State").write_text("{}", encoding="utf-8")
    (path / "Default/Cookies").write_bytes(b"sqlite")
    (path / "Default/Preferences").write_text("{}", encoding="utf-8")


class IsolatedState(unittest.TestCase):
    def setUp(self):
        state = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {"SF_CHROME_STATE_DIR": state}))


class ChromeProfilesTest(IsolatedState):
    def test_parse_manifest_reads_profiles_scope_and_lifecycle_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_factory(root)
            manifest = cp.parse_chrome_profiles_manifest(root)
            self.assertEqual(manifest["base_path"], "shared/chrome-profiles")
            self.assertEqual(manifest["policy"], "centralized_only")
            self.assertEqual(manifest["default_profile"], "shared")
            self.assertEqual(manifest["lifecycle_policy"]["cookie_flush_settle_seconds"], 3.0)
            self.assertEqual(manifest["lifecycle_policy"]["restart_cooldown_seconds"], 2.5)
            self.assertEqual(manifest["lifecycle_policy"]["chunk_size"], 20)
            self.assertEqual(
                sorted(manifest["profiles"].keys()),
                ["feedcontrolbot", "language-extension", "shared"],
            )
            self.assertEqual(manifest["profiles"]["shared"]["scope"], "shared")
            self.assertEqual(manifest["profiles"]["shared"]["debug_port"], 9220)
            self.assertEqual(manifest["profiles"]["feedcontrolbot"]["scope"], "dedicated")
            self.assertEqual(manifest["profiles"]["language-extension"]["debug_port"], 9224)

    def test_resolve_profile_dir_defaults_to_shared_and_rejects_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_factory(root)
            self.assertEqual(
                cp.resolve_profile_dir(root),
                (root / "shared/chrome-profiles/shared").resolve(),
            )
            self.assertEqual(
                cp.resolve_profile_dir(root, "feedcontrolbot"),
                (root / "shared/chrome-profiles/feedcontrolbot").resolve(),
            )
            for bad in ("..", "../escape", "a/b", "a\\b"):
                with self.assertRaises(ValueError):
                    cp.resolve_profile_dir(root, bad)

    def test_create_profile_registers_allocates_port_and_writes_valid_launcher(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_factory(root)
            (root / "shared/chrome-profiles/shared").mkdir(parents=True, exist_ok=True)
            _seed_valid_profile(root / "shared/chrome-profiles/feedcontrolbot")
            _seed_valid_profile(root / "shared/chrome-profiles/language-extension")

            launcher_rel = "projects/tools/new-bot/bin/open-chrome-profile.sh"
            created = cp.create_profile(
                root,
                "new-bot",
                project="projects/tools/new-bot",
                description="Dedicated bot profile",
                start_url="https://example.com/",
                write_launcher=launcher_rel,
            )
            self.assertTrue(created["ok"])
            self.assertEqual(created["debug_port"], 9226)
            self.assertEqual(created["scope"], "dedicated")
            self.assertEqual(created["keychain_mode"], "mock")
            self.assertTrue((root / "shared/chrome-profiles/new-bot").is_dir())

            # Verify factory.yaml updated cleanly without breaking sibling sections
            manifest = cp.parse_chrome_profiles_manifest(root)
            self.assertIn("new-bot", manifest["profiles"])
            self.assertEqual(manifest["profiles"]["new-bot"]["debug_port"], 9226)
            self.assertIn("agent_config:", (root / "factory.yaml").read_text(encoding="utf-8"))

            # Verify launcher script passes bash -n and resolves centralized path
            launcher_path = root / launcher_rel
            self.assertTrue(launcher_path.is_file())
            syntax = subprocess.run(["bash", "-n", str(launcher_path)], capture_output=True, text=True)
            self.assertEqual(syntax.returncode, 0, syntax.stderr)
            (root / "scripts").mkdir()
            (root / "scripts/chrome_profiles.py").write_text(
                "import json, sys\nprint(json.dumps(sys.argv[1:]))\n"
            )
            dry = subprocess.run(
                [str(launcher_path)],
                env={**os.environ, "SF_ROOT": str(root)},
                capture_output=True,
                text=True,
            )
            self.assertEqual(dry.returncode, 0, dry.stderr)
            self.assertEqual(json.loads(dry.stdout), [
                "--sf-root", str(root), "open", "--wait-ready", "--", "new-bot", "https://example.com/"
            ])

            # Duplicate name & duplicate port must be rejected
            with self.assertRaises(ValueError):
                cp.create_profile(root, "new-bot")
            with self.assertRaises(ValueError):
                cp.create_profile(root, "another-bot", debug_port=9226)
            with self.assertRaises(ValueError):
                cp.create_profile(root, "../bad")

    def test_doctor_detects_orphaned_crash_temps_and_stray_profiles(self):
        self.enterContext(mock.patch.object(cp, "_snapshot_ps_commands", return_value=[]))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_factory(root)
            (root / "shared/chrome-profiles/shared").mkdir(parents=True, exist_ok=True)
            _seed_valid_profile(root / "shared/chrome-profiles/language-extension")
            _seed_valid_profile(root / "shared/chrome-profiles/feedcontrolbot")

            # Clean state passes even when `shared` has not been launched yet
            ok_report = cp.verify_profiles(root)
            self.assertTrue(ok_report["ok"], ok_report)
            self.assertEqual(ok_report["errors"], [])

            # Seed orphaned `.com.google.Chrome.*` crash temp file
            (root / "shared/chrome-profiles/feedcontrolbot/Default/.com.google.Chrome.abc123").write_text(
                "tmp", encoding="utf-8"
            )
            warn_report = cp.verify_profiles(root)
            self.assertTrue(warn_report["ok"])
            self.assertTrue(any("orphaned_crash_temp_files:1" in w for w in warn_report["warnings"]))

            # Add stray project-local profiles
            _seed_valid_profile(root / "projects/learning/language-extension/.chrome-test-profile")
            _seed_valid_profile(
                root / "projects/automation/feedcontrolbot/app/feedcrawler-runner/.chrome-feedcontrol-profile"
            )
            bad_report = cp.verify_profiles(root)
            self.assertFalse(bad_report["ok"])
            self.assertEqual(
                bad_report["stray_project_profiles"],
                [
                    "projects/automation/feedcontrolbot/app/feedcrawler-runner/.chrome-feedcontrol-profile",
                    "projects/learning/language-extension/.chrome-test-profile",
                ],
            )

    def test_build_chrome_args_and_process_matching(self):
        p = "/Volumes/WD_BLACK/Documents/SoftwareFactory/shared/chrome-profiles/shared"
        args = cp.build_chrome_args(p, 9220, "about:blank")
        self.assertIn(f"--user-data-dir={p}", args)
        self.assertIn("--profile-directory=Default", args)
        self.assertIn("--remote-debugging-port=9220", args)
        self.assertIn("--use-mock-keychain", args)
        self.assertTrue(cp._command_matches_profile_dir(f"Chrome --user-data-dir={p} --no-first-run", p))
        self.assertFalse(cp._command_matches_profile_dir(f"Chrome --user-data-dir={p}-extra", p))
        self.assertTrue(cp._is_helper_process_command("Chrome Helper --type=utility --user-data-dir=" + p))

    def test_project_routes_save_resolve_override_and_sync_feedcontrolbot_env(self):
        self.enterContext(mock.patch.object(cp, "_snapshot_ps_commands", return_value=[]))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_factory(root)
            (root / "shared/chrome-profiles/shared").mkdir(parents=True, exist_ok=True)
            _seed_valid_profile(root / "shared/chrome-profiles/feedcontrolbot")
            _seed_valid_profile(root / "shared/chrome-profiles/language-extension")

            # Seed fake feedcontrolbot .env to verify automatic sync on route save
            fc_env = root / "projects/automation/feedcontrolbot/app/feedcrawler-runner/.env"
            fc_env.write_text(
                "CHROME_PROFILE_DIR=/old/path\nCHROME_DEBUG_PORT=9222\nBOT_TOKEN=test\n",
                encoding="utf-8",
            )

            # Create dedicated profile & route agent-scroll immediately
            created = cp.create_profile(
                root,
                "agent-scroll-pro",
                route_project="agent-scroll",
                description="Dedicated agent-scroll profile",
            )
            self.assertEqual(created["debug_port"], 9226)
            self.assertEqual(created["routed_project"], "agent-scroll")
            resolved_as = cp.resolve_project_chrome(root, "agent-scroll")
            self.assertEqual(resolved_as["profile"], "agent-scroll-pro")
            self.assertEqual(resolved_as["debug_port"], 9226)
            self.assertTrue(resolved_as["explicit"])

            # Re-route feedcontrolbot to shared -> must override owning profile AND sync .env!
            res = cp.set_project_routes(root, {"feedcontrolbot": "shared"})
            self.assertTrue(res["ok"])
            self.assertEqual(len(res["synced_files"]), 1)
            resolved_fc = cp.resolve_project_chrome(root, "feedcontrolbot")
            self.assertEqual(resolved_fc["profile"], "shared")
            self.assertEqual(resolved_fc["debug_port"], 9220)
            env_text = fc_env.read_text(encoding="utf-8")
            self.assertIn(f"CHROME_PROFILE_DIR={resolved_fc['path']}", env_text)
            self.assertIn("CHROME_DEBUG_PORT=9220", env_text)
            self.assertIn("BOT_TOKEN=test", env_text)

            # Unknown profile must be rejected
            with self.assertRaises(ValueError):
                cp.set_project_routes(root, {"agent-scroll": "nonexistent-profile"})

            # ManagedChromeSession(project=...) must follow saved route!
            state_dir = root / "state"
            with mock.patch.dict(os.environ, {"SF_CHROME_STATE_DIR": str(state_dir)}):
                sess = cs.ManagedChromeSession(project="agent-scroll", sf_root=root)
                self.assertEqual(sess.profile, "agent-scroll-pro")
                self.assertEqual(sess.debug_port, 9226)

    def test_close_profile_discovers_running_port_and_normalizes_sticky_crash(self):
        import json as _json

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_factory(root)
            pdir = root / "shared/chrome-profiles/feedcontrolbot"
            _seed_valid_profile(pdir)
            prefs = pdir / "Default/Preferences"
            prefs.write_text(
                _json.dumps({"profile": {"exit_type": "Crashed", "name": "Person 1"}, "custom": 42}),
                encoding="utf-8",
            )
            os.chmod(prefs, 0o600)
            state_dir = root / "state"

            running_proc = [{"pid": 4100, "debug_port": 9227, "command": f"Chrome --user-data-dir={pdir} --remote-debugging-port=9227"}]

            def fake_find_procs(path, *, include_helpers=False, ps_snapshot=None):
                # 1st & 2nd calls (before & after settle) -> running; subsequent calls -> exited
                fake_find_procs.calls += 1
                if not include_helpers and fake_find_procs.calls <= 2:
                    return running_proc
                return []

            fake_find_procs.calls = 0

            def fake_check_cdp(port, timeout=0.6):
                if port == 9227 and fake_find_procs.calls <= 2:
                    return {"port": 9227, "browser": "Chrome/158", "ws_url": "ws://127.0.0.1:9227/devtools/browser/abc"}
                return None

            with (
                mock.patch.dict(os.environ, {"SF_CHROME_STATE_DIR": str(state_dir)}),
                mock.patch.object(cp, "find_profile_processes", side_effect=fake_find_procs),
                mock.patch.object(cp.time, "sleep"),
                mock.patch.object(cp, "check_cdp_port", side_effect=fake_check_cdp),
                mock.patch.object(cp, "_owns_listener", return_value=True) as listener,
                mock.patch.object(cp, "_send_cdp_browser_close", return_value=True) as send_close,
                mock.patch.object(cp.os, "kill") as kill_mock,
            ):
                res = cp.close_profile(root, "feedcontrolbot", settle_seconds=0.0)

            self.assertTrue(res["ok"])
            self.assertEqual(res["method"], "cdp_browser_close")
            self.assertEqual(res["cdp_port_used"], 9227)
            listener.assert_called_once_with(4100, 9227)
            self.assertTrue(res["normalized_exit_type"])
            send_close.assert_called_once_with("ws://127.0.0.1:9227/devtools/browser/abc")
            kill_mock.assert_not_called()

            updated = _json.loads(prefs.read_text(encoding="utf-8"))
            self.assertEqual(updated["profile"]["exit_type"], "Normal")
            self.assertEqual(updated["profile"]["name"], "Person 1")
            self.assertEqual(updated["custom"], 42)
            self.assertEqual(prefs.stat().st_mode & 0o777, 0o600)

    def test_close_profile_uses_macos_appkit_terminate_before_sigterm(self):
        import json as _json

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_factory(root)
            pdir = root / "shared/chrome-profiles/feedcontrolbot"
            _seed_valid_profile(pdir)
            prefs = pdir / "Default/Preferences"
            prefs.write_text(_json.dumps({"profile": {"exit_type": "SessionEnded"}}), encoding="utf-8")
            state_dir = root / "state"

            running_proc = [{"pid": 4242, "debug_port": 9222, "command": f"Chrome --user-data-dir={pdir} --use-mock-keychain --profile-directory=Default"}]
            call_state = {"terminated": False}

            def fake_find_procs(path, *, include_helpers=False, ps_snapshot=None):
                if call_state["terminated"]:
                    return []
                return running_proc

            def fake_appkit(pid, timeout=5.0):
                call_state["terminated"] = True
                return pid == 4242

            with (
                mock.patch.dict(os.environ, {"SF_CHROME_STATE_DIR": str(state_dir)}),
                mock.patch.object(cp.sys, "platform", "darwin"),
                mock.patch.object(cp, "find_profile_processes", side_effect=fake_find_procs),
                mock.patch.object(cp.time, "sleep"),
                mock.patch.object(cp, "check_cdp_port", return_value=None),
                mock.patch.object(cp, "_terminate_macos_app", side_effect=fake_appkit) as appkit_mock,
                mock.patch.object(cp.os, "kill") as kill_mock,
            ):
                res = cp.close_profile(root, "feedcontrolbot", settle_seconds=0.0)

            self.assertTrue(res["ok"])
            self.assertEqual(res["method"], "macos_app_terminate")
            self.assertTrue(res["normalized_exit_type"])
            appkit_mock.assert_called_once_with(4242)
            kill_mock.assert_not_called()
            self.assertEqual(_json.loads(prefs.read_text(encoding="utf-8"))["profile"]["exit_type"], "Normal")

    def test_close_profile_sigterm_fallback_does_not_mask_unclean_exit(self):
        import json as _json

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_factory(root)
            pdir = root / "shared/chrome-profiles/feedcontrolbot"
            _seed_valid_profile(pdir)
            prefs = pdir / "Default/Preferences"
            prefs.write_text(_json.dumps({"profile": {"exit_type": "Crashed"}}), encoding="utf-8")
            state_dir = root / "state"

            running_proc = [{"pid": 4343, "debug_port": 9222, "command": f"Chrome --user-data-dir={pdir} --use-mock-keychain --profile-directory=Default"}]
            killed = {"done": False}

            def fake_find_procs(path, *, include_helpers=False, ps_snapshot=None):
                return [] if killed["done"] else running_proc

            def fake_kill(pid, sig):
                killed["done"] = True

            with (
                mock.patch.dict(os.environ, {"SF_CHROME_STATE_DIR": str(state_dir)}),
                mock.patch.object(cp, "find_profile_processes", side_effect=fake_find_procs),
                mock.patch.object(cp.time, "sleep"),
                mock.patch.object(cp, "check_cdp_port", return_value=None),
                mock.patch.object(cp, "_terminate_macos_app", return_value=False),
                mock.patch.object(cp.os, "kill", side_effect=fake_kill) as kill_mock,
            ):
                res = cp.close_profile(root, "feedcontrolbot", settle_seconds=0.0)

            self.assertTrue(res["ok"])
            self.assertEqual(res["method"], "sigterm_main_pid")
            self.assertFalse(res["normalized_exit_type"])
            kill_mock.assert_called_once_with(4343, 15)
            self.assertEqual(_json.loads(prefs.read_text(encoding="utf-8"))["profile"]["exit_type"], "Crashed")

    def test_inspect_profile_warns_unclean_exit_only_when_stopped(self):
        import json as _json

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_factory(root)
            pdir = root / "shared/chrome-profiles/feedcontrolbot"
            _seed_valid_profile(pdir)
            (pdir / "Default/Preferences").write_text(
                _json.dumps({"profile": {"exit_type": "Crashed"}}),
                encoding="utf-8",
            )
            meta = cp.parse_chrome_profiles_manifest(root)["profiles"]["feedcontrolbot"]

            with (
                mock.patch.object(cp, "find_profile_processes", return_value=[]),
                mock.patch.object(cp, "check_cdp_port", return_value=None),
            ):
                stopped = cp.inspect_profile(root, "feedcontrolbot", meta, include_size=False)
            self.assertEqual(stopped["last_exit_type"], "Crashed")
            self.assertIn("unclean_last_exit:Crashed", stopped["warnings"])

            with (
                mock.patch.object(cp, "find_profile_processes", return_value=[{"pid": 999, "debug_port": 9222, "command": "Chrome"}]),
                mock.patch.object(cp, "check_cdp_port", return_value=None),
            ):
                running = cp.inspect_profile(root, "feedcontrolbot", meta, include_size=False)
            self.assertIsNone(running["last_exit_type"])
            self.assertFalse(any(w.startswith("unclean_last_exit:") for w in running["warnings"]))


class ChromeLifecycleGuardTests(IsolatedState):
    def setUp(self):
        super().setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _make_factory(self.root)
        self.pdir = cp.resolve_profile_dir(self.root)
        _seed_valid_profile(self.pdir)
        self.proc = {"pid": 4100, "debug_port": 9220, "command": f"Chrome --user-data-dir={self.pdir} --use-mock-keychain --profile-directory=Default"}
        self.info = {"port": 9220, "ws_url": "ws://127.0.0.1:9220/devtools/browser/fake"}

    def test_port_occupied_by_unrelated_listener_never_launches_or_closes(self):
        sock = self.enterContext(socket.socket())
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        port = sock.getsockname()[1]
        fy = self.root / "factory.yaml"
        fy.write_text(fy.read_text().replace("debug_port: 9220", f"debug_port: {port}"))
        with (
            mock.patch.object(cp, "find_profile_processes", return_value=[]),
            mock.patch.object(cp, "check_cdp_port", return_value=self.info),
            mock.patch.object(cp, "_send_cdp_browser_close") as close,
            mock.patch.object(cp.subprocess, "Popen") as spawn,
        ):
            with self.assertRaisesRegex(RuntimeError, str(port)):
                cp.open_profile(self.root)
            self.assertEqual(cp.close_profile(self.root)["method"], "not_running")
            status = cp.inspect_profile(self.root, "shared", {"debug_port": port}, include_size=False)
            self.assertFalse(status["running"])
            self.assertIn(f"cdp_port_owner_mismatch:{port}", status["warnings"])
            close.assert_not_called()
            spawn.assert_not_called()

    def test_remote_debugger_or_wrong_pid_is_not_trusted(self):
        for ws in ("ws://example.org:9220/devtools/browser/a", "ws://127.0.0.1:9222/devtools/browser/b"):
            with mock.patch.object(cp, "_local_cdp_json", return_value={"webSocketDebuggerUrl": ws}):
                self.assertIsNone(cp.check_cdp_port(9220))
        with (mock.patch.object(cp, "check_cdp_port", return_value=self.info),
              mock.patch.object(cp, "_owns_listener", return_value=False)):
            self.assertIsNone(cp._find_active_cdp(self.pdir, [self.proc], 9220))

    def test_refuse_unverified_process_and_preserve_lock_when_ps_fails(self):
        rows = [(1, "python worker.py --user-data-dir=" + str(self.pdir)),
                (2, "Chrome Helper --type=utility --user-data-dir=" + str(self.pdir)),
                (3, "Chrome --user-data-dir=" + str(self.pdir) + "-other")]
        self.assertEqual(cp.find_profile_processes(self.pdir, ps_snapshot=rows), [])
        lock = self.pdir / "SingletonLock"
        lock.touch()
        with mock.patch.object(cp.subprocess, "run", side_effect=OSError):
            with self.assertRaises(RuntimeError):
                cp.clean_stale_locks(self.pdir)
        self.assertTrue(lock.exists())

    def test_close_refuses_active_lease_even_if_registered_while_settling(self):
        def join(_delay):
            cs.ProfileLeaseRegistry("shared").register("other", launched_browser=False, keep_open=False)
        with (mock.patch.object(cp, "find_profile_processes", return_value=[self.proc]),
              mock.patch.object(cp.time, "sleep", side_effect=join) as wait,
              mock.patch.object(cp, "_send_cdp_browser_close") as close):
            with self.assertRaises(cp.ProfileLockError):
                cp.close_profile(self.root, settle_seconds=0)
            with self.assertRaises(cp.ProfileLockError):
                cp.close_profile(self.root)
            wait.assert_called_once_with(3.0)
            close.assert_not_called()

    def test_inconsistent_keychain_and_live_singleton_are_protected(self):
        proc = dict(self.proc, command=f"Chrome --user-data-dir={self.pdir} --profile-directory=Default")
        with mock.patch.object(cp, "find_profile_processes", return_value=[proc]):
            with self.assertRaisesRegex(RuntimeError, "missing_mock_keychain_flag"):
                cp.open_profile(self.root)
            self.assertIsNone(cp.live_profile_port(self.root, "shared"))
        lock = self.pdir / "SingletonLock"
        lock.symlink_to(f"host-{os.getpid()}")
        with mock.patch.object(cp, "find_profile_processes", return_value=[]):
            with self.assertRaises(cp.ProfileLockError):
                cp.clean_stale_locks(self.pdir)
        self.assertTrue(lock.is_symlink())

    def test_capture_borrows_actual_port_and_releases_on_error(self):
        with (mock.patch.object(cp, "find_profile_processes", return_value=[self.proc]),
              mock.patch.object(cp, "_find_active_cdp", return_value=dict(self.info, port=9255))):
            with self.assertRaisesRegex(ValueError, "interrupted"):
                with cs.borrow_live_profile(self.root, "shared") as port:
                    self.assertEqual(port, 9255)
                    self.assertTrue(cp.active_profile_leases("shared")[0]["protect_idle_tabs"])
                    with self.assertRaises(cp.ProfileLockError):
                        cp.close_profile(self.root)
                    raise ValueError("interrupted")
            self.assertFalse(cp.has_active_profile_leases("shared"))
        with cs.borrow_live_profile(self.root, "missing") as port:
            self.assertIsNone(port)

    def test_pid_change_cancels_shutdown(self):
        with (mock.patch.object(cp, "find_profile_processes", side_effect=[[self.proc], [dict(self.proc, pid=99)]]),
              mock.patch.object(cp.time, "sleep"),
              mock.patch.object(cp, "_send_cdp_browser_close") as close,
              mock.patch.object(cp.os, "kill") as kill):
            with self.assertRaises(RuntimeError):
                cp.close_profile(self.root)
            close.assert_not_called()
            kill.assert_not_called()

    def test_helper_timeout_never_normalizes_or_removes_locks(self):
        with (mock.patch.object(cp, "find_profile_processes", side_effect=[[self.proc], [self.proc], []]),
              mock.patch.object(cp.time, "sleep"),
              mock.patch.object(cp, "_find_active_cdp", return_value=self.info),
              mock.patch.object(cp, "_send_cdp_browser_close", return_value=True),
              mock.patch.object(cp, "_wait_for_helpers_exit", return_value=False),
              mock.patch.object(cp, "clean_stale_locks") as clean,
              mock.patch.object(cp, "_normalize_clean_exit_preferences") as normalize):
            result = cp.close_profile(self.root)
            self.assertFalse(result["ok"])
            clean.assert_not_called()
            normalize.assert_not_called()

    def test_cli_preserves_project_url_and_reports_missing_cdp(self):
        with mock.patch.object(cp, "open_profile", return_value={"ok": True}) as opened, mock.patch("sys.stdout", new=io.StringIO()):
            self.assertEqual(cp.main(["--sf-root", str(self.root), "open", "--project", "language-extension",
                                      "--wait-ready", "https://example.org/", "--json"]), 0)
            self.assertEqual(opened.call_args.args[1:], ("language-extension", "https://example.org/"))
        with (mock.patch.object(cp, "find_profile_processes", return_value=[self.proc]),
              mock.patch.object(cp, "_find_active_cdp", return_value=None),
              mock.patch.object(cp, "wait_for_cdp_ready", return_value=None),
              mock.patch("sys.stdout", new=io.StringIO()) as stdout):
            self.assertEqual(cp.main(["--sf-root", str(self.root), "open", "--wait-ready", "--json"]), 1)
            self.assertFalse(json.loads(stdout.getvalue())["ok"])

    def test_exclusive_session_blocks_regular_session_and_manual_open(self):
        with (mock.patch.object(cp, "find_profile_processes", return_value=[self.proc]),
              mock.patch.object(cp, "_find_active_cdp", return_value=self.info)):
            with cs.ManagedChromeSession(sf_root=self.root, exclusive=True):
                with self.assertRaises(cp.ProfileLockError):
                    cp.open_profile(self.root)
                with self.assertRaises(cp.ProfileLockError):
                    with cs.ManagedChromeSession(sf_root=self.root):
                        self.fail()
            with cs.ManagedChromeSession(sf_root=self.root):
                with self.assertRaises(cp.ProfileLockError):
                    with cs.ManagedChromeSession(sf_root=self.root, exclusive=True):
                        self.fail()

    def test_busy_window_creation_failure_cannot_fall_back_to_other_task(self):
        with (mock.patch.object(cp, "find_profile_processes", return_value=[self.proc]),
              mock.patch.object(cp, "_find_active_cdp", return_value=self.info),
              mock.patch.object(cp, "cdp_call", return_value={"error": {}}) as rpc,
              cs.ManagedChromeSession(sf_root=self.root)):
            with self.assertRaises(RuntimeError):
                cp.open_profile(self.root, new_window_if_running="if_busy")
            self.assertEqual(rpc.call_count, 1)
            self.assertTrue(rpc.call_args.args[2]["newWindow"])

    def test_lifecycle_lock_serializes_processes(self):
        code = """import chrome_profiles as cp
try:
    with cp.lifecycle_lock('shared', wait_timeout=0):
        pass
except cp.ProfileLockError:
    raise SystemExit(42)
"""
        with cp.lifecycle_lock("shared"):
            self.assertEqual(subprocess.run([sys.executable, "-B", "-c", code], cwd=SCRIPTS_DIR).returncode, 42)
        with cp.lifecycle_lock("shared", wait_timeout=0):
            pass

    def test_private_or_unverified_tab_is_never_reused(self):
        for ctx, pages in (("incognito", [{"id": "old"}]), (None, [])):
            with (mock.patch.object(cp, "find_profile_processes", return_value=[self.proc]),
                  mock.patch.object(cp, "_find_active_cdp", return_value=self.info),
                  mock.patch.object(cp, "list_cdp_targets", return_value=pages),
                  mock.patch.object(cp, "get_cdp_window_id", return_value=7),
                  mock.patch.object(cp, "create_cdp_target", side_effect=[{"target_id": "old"}, {"target_id": "new"}])):
                with cs.ManagedChromeSession(sf_root=self.root, keep_open=True) as first:
                    first.acquire_task_target(browser_context_id=ctx)
                with cs.ManagedChromeSession(sf_root=self.root) as second:
                    result = second.acquire_task_target(allow_reuse_idle_tab=True, track_for_close=False)
                    self.assertEqual(result["target_id"], "new")


class ChromeSessionLibraryTest(IsolatedState):
    def test_pacing_controller_jitter_chunks_and_circuit_breaker(self):
        sleeps: list[float] = []
        policy = cs.ProfileLifecyclePolicy(
            request_delay_min_seconds=1.5,
            request_delay_max_seconds=3.5,
            target_delay_min_seconds=3.0,
            target_delay_max_seconds=7.0,
            chunk_size=3,
            chunk_pause_min_seconds=20.0,
            chunk_pause_max_seconds=30.0,
            risk_failure_threshold=3,
            risk_cooldown_seconds=900.0,
        )
        pacing = cs.PacingController(policy, sleep_fn=sleeps.append, rng=random.Random(42))

        req_d = pacing.sleep_request()
        self.assertGreaterEqual(req_d, 1.5)
        self.assertLessEqual(req_d, 3.5)

        d1 = pacing.after_item(has_more=True)
        d2 = pacing.after_item(has_more=True)
        d3 = pacing.after_item(has_more=True)  # 3rd item -> chunk pause!
        d4 = pacing.after_item(has_more=False)  # last item -> no sleep
        self.assertTrue(3.0 <= d1 <= 7.0)
        self.assertTrue(3.0 <= d2 <= 7.0)
        self.assertTrue(20.0 <= d3 <= 30.0)
        self.assertEqual(d4, 0.0)

        pacing.record_risk_failure("http_429")
        pacing.record_risk_failure("http_429")
        pacing.record_success()  # resets consecutive counter
        self.assertEqual(pacing.consecutive_risk_failures, 0)
        pacing.record_risk_failure("challenge_1")
        pacing.record_risk_failure("challenge_2")
        with self.assertRaises(cs.RiskCircuitOpenError) as ctx:
            pacing.record_risk_failure("challenge_3")
        self.assertEqual(ctx.exception.failures, 3)
        self.assertEqual(ctx.exception.cooldown_seconds, 900.0)

    def test_profile_lock_excludes_concurrent_and_recovers_stale_pid(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_root = Path(tmp) / "locks"
            lock1 = cs.ProfileLock("shared", lock_root=lock_root, wait_timeout=0.1, poll_interval=0.05)
            lock2 = cs.ProfileLock("shared", lock_root=lock_root, wait_timeout=0.1, poll_interval=0.05)
            with lock1:
                with self.assertRaises(cs.ProfileLockError):
                    lock2.acquire()
            # Released -> second lock succeeds
            with lock2:
                self.assertTrue(lock2.lock_dir.is_dir())

            # Simulate stale lock with dead PID
            stale_dir = lock_root / "shared.lock"
            stale_dir.mkdir(parents=True)
            (stale_dir / "pid").write_text("999999\n", encoding="utf-8")
            with cs.ProfileLock("shared", lock_root=lock_root, wait_timeout=0.5):
                self.assertEqual(int((stale_dir / "pid").read_text().strip()), os.getpid())

    def test_managed_session_attach_first_leaves_browser_open_and_owned_closes_gracefully(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_factory(root)
            (root / "shared/chrome-profiles/shared").mkdir(parents=True, exist_ok=True)
            state_dir = root / "state"

            with mock.patch.dict(os.environ, {"SF_CHROME_STATE_DIR": str(state_dir)}):
                # Case 1: Chrome already running -> attach-first, NEVER call close_profile
                with (
                    mock.patch.object(
                        cp,
                        "open_profile",
                        return_value={
                            "ok": True,
                            "already_running": True,
                            "profile": "shared",
                            "path": str(root / "shared/chrome-profiles/shared"),
                            "debug_port": 9220,
                            "ws_url": "ws://127.0.0.1:9220/devtools/browser/1",
                        },
                    ),
                    mock.patch.object(cp, "cdp_call", side_effect=[{"targetId": "tab-1"}, {"success": True}]) as cdp_mock,
                    mock.patch.object(cp, "close_profile") as close_mock,
                ):
                    with cs.ManagedChromeSession("shared", sf_root=root) as sess:
                        self.assertTrue(sess.reused)
                        self.assertFalse(sess.owned)
                        with sess.temp_tab("https://example.com") as tid:
                            self.assertEqual(tid, "tab-1")
                    close_mock.assert_not_called()
                    self.assertEqual(cdp_mock.call_count, 2)

                # Case 2: Owned launch -> waits cookie_flush_settle_seconds & calls close_profile
                with (
                    mock.patch.object(
                        cp,
                        "open_profile",
                        return_value={
                            "ok": True,
                            "already_running": False,
                            "pid": 8877,
                            "profile": "shared",
                            "path": str(root / "shared/chrome-profiles/shared"),
                            "debug_port": 9220,
                            "ws_url": "ws://127.0.0.1:9220/devtools/browser/2",
                        },
                    ),
                    mock.patch.object(cp, "close_profile") as close_mock,
                ):
                    with cs.ManagedChromeSession("shared", sf_root=root) as sess:
                        self.assertFalse(sess.reused)
                        self.assertTrue(sess.owned)
                    close_mock.assert_called_once_with(root.resolve(), "shared", settle_seconds=3.0, expected_pid=8877, _managed=True)

    def test_open_profile_opens_separate_window_via_cdp_when_already_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_factory(root)
            pdir = root / "shared/chrome-profiles/shared"
            _seed_valid_profile(pdir)

            running_proc = [{"pid": 5100, "debug_port": 9220, "command": f"Chrome --user-data-dir={pdir} --use-mock-keychain --profile-directory=Default"}]
            cdp_info = {"port": 9220, "browser": "Chrome/158", "ws_url": "ws://127.0.0.1:9220/devtools/browser/xyz"}

            with (
                mock.patch.object(cp, "find_profile_processes", return_value=running_proc),
                mock.patch.object(cp, "_find_active_cdp", return_value=cdp_info),
                mock.patch.object(
                    cp,
                    "cdp_call",
                    side_effect=[
                        {"targetId": "target-win-2"},
                        {},
                        {"windowId": 42},
                    ],
                ) as cdp_mock,
                mock.patch.object(cp.subprocess, "Popen") as popen_mock,
            ):
                res = cp.open_profile(
                    root,
                    "shared",
                    "https://project-b.local/",
                    new_window_if_running=True,
                )

            self.assertTrue(res["ok"])
            self.assertTrue(res["already_running"])
            self.assertTrue(res["opened_new_window"])
            self.assertEqual(res["target_id"], "target-win-2")
            self.assertEqual(res["window_id"], 42)
            self.assertEqual(res["url"], "https://project-b.local/")
            popen_mock.assert_not_called()
            first_call = cdp_mock.call_args_list[0]
            self.assertEqual(first_call.args[1], "Target.createTarget")
            self.assertEqual(first_call.args[2], {"url": "https://project-b.local/", "newWindow": True})

    def test_create_cdp_target_falls_back_when_new_window_unsupported(self):
        with mock.patch.object(
            cp,
            "cdp_call",
            side_effect=[None, {"targetId": "fallback-tab-1"}],
        ) as cdp_mock:
            res = cp.create_cdp_target("ws://127.0.0.1:9220/devtools/browser/1", "https://example.com", new_window=True)

        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res["target_id"], "fallback-tab-1")
        self.assertFalse(res["new_window"])
        self.assertEqual(cdp_mock.call_count, 2)
        self.assertEqual(cdp_mock.call_args_list[0].args[2], {"url": "https://example.com", "newWindow": True})
        self.assertEqual(cdp_mock.call_args_list[1].args[2], {"url": "https://example.com"})

    def test_managed_session_concurrent_tasks_separate_windows_and_refcounted_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_factory(root)
            (root / "shared/chrome-profiles/shared").mkdir(parents=True, exist_ok=True)
            state_dir = root / "state"

            open_side_effects = [
                {
                    "ok": True,
                    "already_running": False,
                    "pid": 8877,
                    "profile": "shared",
                    "path": str(root / "shared/chrome-profiles/shared"),
                    "debug_port": 9220,
                    "ws_url": "ws://127.0.0.1:9220/devtools/browser/shared-1",
                },
                {
                    "ok": True,
                    "already_running": True,
                    "profile": "shared",
                    "path": str(root / "shared/chrome-profiles/shared"),
                    "debug_port": 9220,
                    "ws_url": "ws://127.0.0.1:9220/devtools/browser/shared-1",
                },
            ]
            cdp_side_effects = [
                {"targetId": "win-task-1"},
                {"targetId": "win-task-2"},
                {"success": True},
                {"success": True},
            ]

            with (
                mock.patch.dict(os.environ, {"SF_CHROME_STATE_DIR": str(state_dir)}),
                mock.patch.object(cp, "open_profile", side_effect=open_side_effects),
                mock.patch.object(cp, "cdp_call", side_effect=cdp_side_effects) as cdp_mock,
                mock.patch.object(cp, "close_profile") as close_mock,
            ):
                s1 = cs.ManagedChromeSession("shared", project="app-clone", task="task-1", sf_root=root)
                s2 = cs.ManagedChromeSession("shared", project="app-clone", task="task-2", sf_root=root)
                s1.__enter__()
                self.assertTrue(s1.owned)
                self.assertEqual(s1.active_leases_on_enter, 1)
                t1 = s1.open_tab("https://task1.local")
                self.assertEqual(t1, "win-task-1")

                # Second task enters concurrently without ProfileLockError!
                s2.__enter__()
                self.assertTrue(s2.reused)
                self.assertEqual(s2.active_leases_on_enter, 2)
                t2 = s2.open_tab("https://task2.local")
                self.assertEqual(t2, "win-task-2")

                # Task 1 exits first -> closes ONLY its own window, must NOT close Chrome!
                s1.__exit__(None, None, None)
                close_mock.assert_not_called()

                # Task 2 exits last -> closes its window AND gracefully shuts down Chrome!
                s2.__exit__(None, None, None)
                close_mock.assert_called_once_with(root.resolve(), "shared", settle_seconds=3.0, expected_pid=8877, _managed=True)

            self.assertEqual(cdp_mock.call_args_list[0].args[2], {"url": "https://task1.local"})
            self.assertEqual(cdp_mock.call_args_list[1].args[2], {"url": "https://task2.local", "newWindow": True})
            self.assertEqual(cdp_mock.call_args_list[2].args[1], "Target.closeTarget")
            self.assertEqual(cdp_mock.call_args_list[2].args[2], {"targetId": "win-task-1"})
            self.assertEqual(cdp_mock.call_args_list[3].args[1], "Target.closeTarget")
            self.assertEqual(cdp_mock.call_args_list[3].args[2], {"targetId": "win-task-2"})

    def test_same_session_multiple_tabs_and_sequential_tasks_reuse_single_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_factory(root)
            (root / "shared/chrome-profiles/shared").mkdir(parents=True, exist_ok=True)
            state_dir = root / "state"

            # 1) Same session opens 2 tabs -> NEVER passes newWindow=True!
            with (
                mock.patch.dict(os.environ, {"SF_CHROME_STATE_DIR": str(state_dir)}),
                mock.patch.object(
                    cp,
                    "open_profile",
                    return_value={"ok": True, "already_running": True, "profile": "shared", "debug_port": 9220, "ws_url": "ws://127.0.0.1:9220/devtools/browser/1"},
                ),
                mock.patch.object(cp, "list_cdp_targets", return_value=[]),
                mock.patch.object(
                    cp,
                    "cdp_call",
                    side_effect=[
                        {"targetId": "tab-a"},
                        {},  # activateTarget(tab-a) before sibling tab
                        {"targetId": "tab-b"},
                        {"success": True},
                        {"success": True},
                    ],
                ) as cdp_mock,
            ):
                with cs.ManagedChromeSession("shared", sf_root=root) as sess:
                    t1 = sess.open_tab("https://a.local")
                    t2 = sess.open_tab("https://b.local")
                    self.assertEqual((t1, t2), ("tab-a", "tab-b"))

            create_calls = [c for c in cdp_mock.call_args_list if c.args[1] == "Target.createTarget"]
            self.assertEqual(len(create_calls), 2)
            self.assertNotIn("newWindow", create_calls[0].args[2])
            self.assertNotIn("newWindow", create_calls[1].args[2])

            # 2) Sequential tasks with keep_open=True -> Task 2 reuses Task 1's finished idle window/tab!
            live_tab = [{"id": "idle-tab-1", "type": "page", "url": "https://app.example.com/"}]
            with (
                mock.patch.dict(os.environ, {"SF_CHROME_STATE_DIR": str(state_dir)}),
                mock.patch.object(
                    cp,
                    "open_profile",
                    return_value={"ok": True, "already_running": True, "profile": "shared", "debug_port": 9220, "ws_url": "ws://127.0.0.1:9220/devtools/browser/1"},
                ),
                mock.patch.object(cp, "list_cdp_targets", return_value=live_tab),
                mock.patch.object(cp, "get_cdp_window_id", return_value=777),
                mock.patch.object(cp, "cdp_call", return_value={"targetId": "idle-tab-1"}) as cdp_mock,
            ):
                # Task 1 runs and keeps its window open -> returned to idle_windows on exit
                with cs.ManagedChromeSession("shared", keep_open=True, sf_root=root) as s1:
                    acq1 = s1.acquire_task_target("https://app.example.com/", allow_reuse_idle_tab=True, track_for_close=False)
                    self.assertEqual(acq1["target_id"], "idle-tab-1")
                    self.assertFalse(acq1["new_window"])

                # Task 2 starts AFTER Task 1 finished -> MUST reuse idle-tab-1 directly (0 Target.createTarget calls!)
                cdp_mock.reset_mock()
                with cs.ManagedChromeSession("shared", keep_open=True, sf_root=root) as s2:
                    acq2 = s2.acquire_task_target("https://app.example.com/", allow_reuse_idle_tab=True, track_for_close=False)
                    self.assertTrue(acq2["reused_tab"])
                    self.assertEqual(acq2["target_id"], "idle-tab-1")
                    self.assertEqual(acq2["window_id"], 777)
                cdp_mock.assert_not_called()

    def test_open_profile_if_busy_reuses_when_idle_and_splits_when_task_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_factory(root)
            pdir = root / "shared/chrome-profiles/shared"
            _seed_valid_profile(pdir)
            state_dir = root / "state"
            running_proc = [{"pid": 5100, "debug_port": 9220, "command": f"Chrome --user-data-dir={pdir} --use-mock-keychain --profile-directory=Default"}]
            cdp_info = {"port": 9220, "browser": "Chrome/158", "ws_url": "ws://127.0.0.1:9220/devtools/browser/xyz"}

            with (
                mock.patch.dict(os.environ, {"SF_CHROME_STATE_DIR": str(state_dir)}),
                mock.patch.object(cp, "find_profile_processes", return_value=running_proc),
                mock.patch.object(cp, "_find_active_cdp", return_value=cdp_info),
            ):
                # Idle (0 leases) -> reuses existing window (no newWindow: True)
                with mock.patch.object(cp, "cdp_call", side_effect=[{"targetId": "t-idle"}, {}, {"windowId": 10}]) as cdp_mock:
                    res_idle = cp.open_profile(root, "shared", "https://idle.local/", new_window_if_running="if_busy")
                self.assertFalse(res_idle["opened_new_window"])
                self.assertTrue(res_idle["reused_existing_window"])
                self.assertEqual(cdp_mock.call_args_list[0].args[2], {"url": "https://idle.local/"})

                # Active lease present -> splits into a new window (newWindow: True)
                leases_dir = state_dir / "leases" / "shared"
                leases_dir.mkdir(parents=True, exist_ok=True)
                (leases_dir / "lease-active.json").write_text(f'{{"session_id":"active","pid":{os.getpid()}}}', encoding="utf-8")
                with mock.patch.object(cp, "cdp_call", side_effect=[{"targetId": "t-busy"}, {}, {"windowId": 20}]) as cdp_mock:
                    res_busy = cp.open_profile(root, "shared", "https://busy.local/", new_window_if_running="if_busy")
                self.assertTrue(res_busy["opened_new_window"])
                self.assertFalse(res_busy["reused_existing_window"])
                self.assertEqual(cdp_mock.call_args_list[0].args[2], {"url": "https://busy.local/", "newWindow": True})

    def test_managed_session_keep_open_and_stale_lease_pruning_and_exclusive_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_factory(root)
            (root / "shared/chrome-profiles/shared").mkdir(parents=True, exist_ok=True)
            state_dir = root / "state"

            # Seed a stale lease owned by a dead PID -> must be pruned automatically
            leases_dir = state_dir / "leases" / "shared"
            leases_dir.mkdir(parents=True, exist_ok=True)
            (leases_dir / "lease-dead.json").write_text('{"session_id":"dead","pid":999999}', encoding="utf-8")

            with (
                mock.patch.dict(os.environ, {"SF_CHROME_STATE_DIR": str(state_dir)}),
                mock.patch.object(
                    cp,
                    "open_profile",
                    side_effect=[
                        {"ok": True, "already_running": False, "profile": "shared", "debug_port": 9220, "ws_url": "ws://127.0.0.1:9220/devtools/browser/1"},
                        {"ok": True, "already_running": True, "profile": "shared", "debug_port": 9220, "ws_url": "ws://127.0.0.1:9220/devtools/browser/1"},
                    ],
                ),
                mock.patch.object(cp, "close_profile") as close_mock,
            ):
                s1 = cs.ManagedChromeSession("shared", keep_open=True, sf_root=root)
                s2 = cs.ManagedChromeSession("shared", keep_open=False, sf_root=root)
                s1.__enter__()
                self.assertEqual(s1.active_leases_on_enter, 1)  # stale dead lease pruned!
                s2.__enter__()
                self.assertEqual(s2.active_leases_on_enter, 2)
                s1.__exit__(None, None, None)
                s2.__exit__(None, None, None)
                # Because s1 had keep_open=True, Chrome stays open even after s2 exits last
                close_mock.assert_not_called()

            # Exclusive mode still blocks a second exclusive session on the same profile
            with (
                mock.patch.dict(os.environ, {"SF_CHROME_STATE_DIR": str(state_dir)}),
                mock.patch.object(
                    cp,
                    "open_profile",
                    return_value={"ok": True, "already_running": True, "profile": "shared", "debug_port": 9220, "ws_url": "ws://127.0.0.1:9220/devtools/browser/1"},
                ),
            ):
                ex1 = cs.ManagedChromeSession("shared", exclusive=True, lock_wait_timeout=0.1, sf_root=root)
                ex2 = cs.ManagedChromeSession("shared", exclusive=True, lock_wait_timeout=0.1, sf_root=root)
                with ex1:
                    with self.assertRaises(cs.ProfileLockError):
                        ex2.__enter__()


class ChromeRepairAndStrictCloseTests(IsolatedState):
    def setUp(self):
        super().setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _make_factory(self.root)
        self.pdir = cp.resolve_profile_dir(self.root, "shared")
        _seed_valid_profile(self.pdir)
        os.chmod(self.pdir, 0o700)

    @staticmethod
    def _run_ws_server(behavior: str):
        """Spawn a one-shot local WebSocket test server for cdp_call_detailed semantics."""
        import threading

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def _serve():
            try:
                srv.settimeout(3.0)
                conn, _ = srv.accept()
                with conn:
                    conn.settimeout(3.0)
                    buf = b""
                    while b"\r\n\r\n" not in buf:
                        chunk = conn.recv(4096)
                        if not chunk:
                            return
                        buf += chunk
                    if behavior == "bad_handshake":
                        conn.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
                        return
                    conn.sendall(
                        b"HTTP/1.1 101 Switching Protocols\r\n"
                        b"Upgrade: websocket\r\n"
                        b"Connection: Upgrade\r\n\r\n"
                    )
                    # Read client RPC frame header + masked payload
                    hdr = conn.recv(2)
                    if len(hdr) < 2:
                        return
                    length = hdr[1] & 0x7F
                    if length == 126:
                        length = int.from_bytes(conn.recv(2), "big")
                    elif length == 127:
                        length = int.from_bytes(conn.recv(8), "big")
                    _ = conn.recv(4 + length)

                    if behavior == "response":
                        payload = b'{"id":1,"result":{}}'
                        conn.sendall(bytes([0x81, len(payload)]) + payload)
                    elif behavior == "cdp_error":
                        payload = b'{"id":1,"error":{"code":-32000,"message":"denied"}}'
                        conn.sendall(bytes([0x81, len(payload)]) + payload)
                    elif behavior == "disconnect":
                        return  # Close socket without sending JSON response
                    elif behavior == "timeout":
                        time.sleep(1.0)
            except OSError:
                pass
            finally:
                srv.close()

        t = threading.Thread(target=_serve, daemon=True)
        t.start()
        return port, t

    def test_cdp_call_detailed_distinguishes_response_disconnect_timeout_and_connect_failed(self):
        port, t = self._run_ws_server("response")
        ws = f"ws://127.0.0.1:{port}/devtools/browser/test"
        status, payload = cp.cdp_call_detailed(ws, "Browser.close", timeout=2.0)
        t.join(timeout=2.0)
        self.assertEqual(status, "response")
        self.assertEqual(payload, {})

        port, t = self._run_ws_server("disconnect")
        ws = f"ws://127.0.0.1:{port}/devtools/browser/test"
        self.assertEqual(cp._send_cdp_browser_close_status(ws, timeout=2.0), "sent_disconnected")
        t.join(timeout=2.0)

        port, t = self._run_ws_server("disconnect")
        ws = f"ws://127.0.0.1:{port}/devtools/browser/test"
        self.assertFalse(cp._send_cdp_browser_close(ws, timeout=2.0))
        t.join(timeout=2.0)

        port, t = self._run_ws_server("timeout")
        ws = f"ws://127.0.0.1:{port}/devtools/browser/test"
        self.assertEqual(cp._send_cdp_browser_close_status(ws, timeout=0.25), "timeout")
        t.join(timeout=2.0)

        port, t = self._run_ws_server("bad_handshake")
        ws = f"ws://127.0.0.1:{port}/devtools/browser/test"
        self.assertEqual(cp._send_cdp_browser_close_status(ws, timeout=2.0), "connect_failed")
        t.join(timeout=2.0)

        port, t = self._run_ws_server("cdp_error")
        ws = f"ws://127.0.0.1:{port}/devtools/browser/test"
        self.assertEqual(cp._send_cdp_browser_close_status(ws, timeout=2.0), "error")
        t.join(timeout=2.0)

    def test_close_profile_refuses_to_normalize_when_singleton_lock_remains_after_exit(self):
        import json as _json

        prefs = self.pdir / "Default/Preferences"
        prefs.write_text(_json.dumps({"profile": {"exit_type": "Crashed"}}), encoding="utf-8")
        # Simulate unclean death mid-close: Chrome left SingletonLock behind (dead PID).
        os.symlink("localhost-999999", self.pdir / "SingletonLock")
        running_proc = [{
            "pid": 5151,
            "debug_port": 9220,
            "command": f"Chrome --user-data-dir={self.pdir} --use-mock-keychain --profile-directory=Default",
        }]
        exited = {"done": False}

        def fake_find(path, *, include_helpers=False, ps_snapshot=None):
            return [] if exited["done"] else running_proc

        def fake_cdp_close(ws_url, timeout=5.0):
            exited["done"] = True
            return True

        with (
            mock.patch.object(cp, "find_profile_processes", side_effect=fake_find),
            mock.patch.object(cp.time, "sleep"),
            mock.patch.object(cp, "check_cdp_port", return_value={"port": 9220, "ws_url": "ws://127.0.0.1:9220/devtools/browser/x"}),
            mock.patch.object(cp, "_owns_listener", return_value=True),
            mock.patch.object(cp, "_send_cdp_browser_close", side_effect=fake_cdp_close),
        ):
            res = cp.close_profile(self.root, "shared", settle_seconds=0.0)

        self.assertTrue(res["ok"])
        self.assertFalse(res["graceful"])
        self.assertFalse(res["normalized_exit_type"])
        self.assertIn("SingletonLock", res["cleaned_locks"])
        self.assertEqual(_json.loads(prefs.read_text(encoding="utf-8"))["profile"]["exit_type"], "Crashed")

    def test_repair_profile_cleans_locks_normalizes_exit_writes_audit_and_is_idempotent(self):
        import json as _json

        prefs = self.pdir / "Default/Preferences"
        prefs.write_text(
            _json.dumps({"profile": {"exit_type": "Crashed", "exited_cleanly": False, "keep": "yes"}}),
            encoding="utf-8",
        )
        os.chmod(prefs, 0o600)
        os.symlink("localhost-999999", self.pdir / "SingletonLock")
        (self.pdir / "DevToolsActivePort").write_text("9220\n/devtools/browser/x\n", encoding="utf-8")

        with (
            mock.patch.object(cp, "find_profile_processes", return_value=[]),
            mock.patch.object(cp, "check_cdp_port", return_value=None),
        ):
            first = cp.repair_profile(self.root, "shared")
            second = cp.repair_profile(self.root, "shared")

        self.assertTrue(first["ok"])
        self.assertTrue(first["repaired"])
        self.assertTrue(first["clean"])
        self.assertEqual(first["previous_exit_type"], "Crashed")
        self.assertEqual(first["last_exit_type"], "Normal")
        self.assertTrue(first["normalized_exit_type"])
        self.assertIn("SingletonLock", first["cleaned_locks"])
        self.assertIn("DevToolsActivePort", first["cleaned_locks"])
        self.assertEqual(first["remaining_warnings"], [])
        self.assertEqual(first["remaining_issues"], [])
        updated = _json.loads(prefs.read_text(encoding="utf-8"))
        self.assertEqual(updated["profile"]["exit_type"], "Normal")
        self.assertTrue(updated["profile"]["exited_cleanly"])
        self.assertEqual(updated["profile"]["keep"], "yes")
        self.assertEqual(prefs.stat().st_mode & 0o777, 0o600)

        # Second repair is a clean idempotent no-op
        self.assertTrue(second["ok"])
        self.assertFalse(second["repaired"])
        self.assertTrue(second["clean"])
        self.assertFalse(second["normalized_exit_type"])
        self.assertEqual(second["cleaned_locks"], [])

        # Metadata-only audit log written without secrets
        audit_file = cp.runtime_state_dir() / "recovery" / "shared.history.jsonl"
        self.assertTrue(audit_file.is_file())
        entries = [_json.loads(ln) for ln in audit_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["previous_exit_type"], "Crashed")
        self.assertTrue(entries[0]["normalized_exit_type"])

    def test_repair_profile_preserves_non_repairable_warnings_and_reports_clean_false(self):
        import json as _json

        prefs = self.pdir / "Default/Preferences"
        prefs.write_text(_json.dumps({"profile": {"exit_type": "SessionEnded"}}), encoding="utf-8")
        # Simulate frozen Cookies (> 48h older than Local State) -> must NOT be masked!
        now = time.time()
        os.utime(self.pdir / "Default/Cookies", (now - 48 * 3600, now - 48 * 3600))
        os.utime(self.pdir / "Local State", (now, now))

        with (
            mock.patch.object(cp, "find_profile_processes", return_value=[]),
            mock.patch.object(cp, "check_cdp_port", return_value=None),
        ):
            res = cp.repair_profile(self.root, "shared")

        self.assertTrue(res["ok"])
        self.assertTrue(res["repaired"])
        self.assertFalse(res["clean"])
        self.assertTrue(res["normalized_exit_type"])
        self.assertTrue(any(w.startswith("cookies_mtime_lag_hours:") for w in res["remaining_warnings"]))

    def test_repair_profile_fail_closed_guards_and_symlink_protection(self):
        import json as _json

        prefs = self.pdir / "Default/Preferences"
        prefs.write_text(_json.dumps({"profile": {"exit_type": "Crashed"}}), encoding="utf-8")

        # 1. Unregistered profile -> 404 not_found
        with self.assertRaises(cp.ChromeProfileRepairError) as ctx:
            cp.repair_profile(self.root, "ghost-profile")
        self.assertEqual(ctx.exception.error_code, "not_found")
        self.assertEqual(ctx.exception.status_code, 404)

        # 2. Running main or helper process -> 409 busy
        with mock.patch.object(cp, "find_profile_processes", return_value=[{"pid": 777, "command": "Chrome --type=utility"}]):
            with self.assertRaises(cp.ChromeProfileRepairError) as ctx:
                cp.repair_profile(self.root, "shared")
        self.assertEqual(ctx.exception.error_code, "busy")
        self.assertEqual(ctx.exception.status_code, 409)

        # 3. Active lease -> 409 busy
        with (
            mock.patch.object(cp, "active_profile_leases", return_value=[{"pid": os.getpid()}]),
            mock.patch.object(cp, "find_profile_processes", return_value=[]),
        ):
            with self.assertRaises(cp.ChromeProfileRepairError) as ctx:
                cp.repair_profile(self.root, "shared")
        self.assertEqual(ctx.exception.error_code, "busy")
        self.assertEqual(ctx.exception.status_code, 409)

        # 4. Live SingletonLock PID -> 409 live_lock, Preferences untouched
        os.symlink(f"localhost-{os.getpid()}", self.pdir / "SingletonLock")
        try:
            with mock.patch.object(cp, "find_profile_processes", return_value=[]):
                with self.assertRaises(cp.ChromeProfileRepairError) as ctx:
                    cp.repair_profile(self.root, "shared")
            self.assertEqual(ctx.exception.error_code, "live_lock")
            self.assertEqual(ctx.exception.status_code, 409)
            self.assertEqual(_json.loads(prefs.read_text(encoding="utf-8"))["profile"]["exit_type"], "Crashed")
        finally:
            (self.pdir / "SingletonLock").unlink(missing_ok=True)

        # 5. Symlink on Preferences -> 400 symlink_blocked, external target untouched
        outside = self.root / "outside-prefs.json"
        outside.write_text(_json.dumps({"profile": {"exit_type": "Crashed"}}), encoding="utf-8")
        prefs.unlink()
        os.symlink(outside, prefs)
        with mock.patch.object(cp, "find_profile_processes", return_value=[]):
            with self.assertRaises(cp.ChromeProfileRepairError) as ctx:
                cp.repair_profile(self.root, "shared")
        self.assertEqual(ctx.exception.error_code, "symlink_blocked")
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(_json.loads(outside.read_text(encoding="utf-8"))["profile"]["exit_type"], "Crashed")

        # 6. Symlink on parent directory Default -> 400 symlink_blocked, external target untouched
        outside_dir = self.root / "outside-default"
        outside_dir.mkdir()
        (outside_dir / "Preferences").write_text(_json.dumps({"profile": {"exit_type": "Crashed"}}), encoding="utf-8")
        import shutil as _shutil
        _shutil.rmtree(self.pdir / "Default")
        os.symlink(outside_dir, self.pdir / "Default")
        with mock.patch.object(cp, "find_profile_processes", return_value=[]):
            with self.assertRaises(cp.ChromeProfileRepairError) as ctx:
                cp.repair_profile(self.root, "shared")
        self.assertEqual(ctx.exception.error_code, "symlink_blocked")
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(
            _json.loads((outside_dir / "Preferences").read_text(encoding="utf-8"))["profile"]["exit_type"],
            "Crashed",
        )

        # 7. Invalid nested profile structure -> 400 invalid_structure
        bad_dir = self.root / "shared/chrome-profiles/feedcontrolbot"
        (bad_dir / "nested-inner").mkdir(parents=True, exist_ok=True)
        (bad_dir / "nested-inner/Local State").write_text("{}", encoding="utf-8")
        with mock.patch.object(cp, "find_profile_processes", return_value=[]):
            with self.assertRaises(cp.ChromeProfileRepairError) as ctx:
                cp.repair_profile(self.root, "feedcontrolbot")
        self.assertEqual(ctx.exception.error_code, "invalid_structure")
        self.assertEqual(ctx.exception.status_code, 400)

    def test_open_profile_preserves_unclean_exit_without_auto_normalizing(self):
        import json as _json

        prefs = self.pdir / "Default/Preferences"
        prefs.write_text(_json.dumps({"profile": {"exit_type": "Crashed"}}), encoding="utf-8")
        fake_proc = mock.MagicMock(pid=9191)
        fake_proc.poll.return_value = None
        fake_proc.wait.return_value = 0

        with (
            mock.patch.object(cp, "find_profile_processes", return_value=[]),
            mock.patch.object(cp.subprocess, "Popen", return_value=fake_proc),
        ):
            res = cp.open_profile(self.root, "shared", wait_ready=False)

        self.assertTrue(res["ok"])
        self.assertEqual(_json.loads(prefs.read_text(encoding="utf-8"))["profile"]["exit_type"], "Crashed")

    def test_dashboard_repair_route_scope_and_status_mapping(self):
        dashboard_dir = str(Path(__file__).resolve().parent.parent / "dashboard")
        if dashboard_dir not in sys.path:
            sys.path.insert(0, dashboard_dir)
        import auth_store
        from routes import projects as projects_routes

        # POST /api/chrome-profiles/repair must require admin scope for Bearer tokens
        for low_scope in (frozenset({"read"}), frozenset({"health"}), frozenset({"control_plane"}), frozenset({"deploy"})):
            allowed, req = auth_store.bearer_scope_allows(low_scope, "POST", "/api/chrome-profiles/repair")
            self.assertFalse(allowed)
            self.assertEqual(req, "admin")
        allowed, _ = auth_store.bearer_scope_allows(frozenset({"admin"}), "POST", "/api/chrome-profiles/repair")
        self.assertTrue(allowed)

        # Route dispatcher maps ok/409/404 status codes accurately
        captured = []

        class _DummyHandler:
            def _json_response(self, payload, status=200):
                captured.append((status, payload))

        class _DummySrv:
            def __init__(self, result):
                self._result = result

            def api_chrome_repair(self, body):
                return self._result

        handled = projects_routes.handle_projects_post(
            _DummyHandler(),
            "/api/chrome-profiles/repair",
            {"profile": "shared"},
            _DummySrv({"ok": True, "result": {"clean": True}}),
        )
        self.assertTrue(handled)
        self.assertEqual(captured[-1][0], 200)

        handled_busy = projects_routes.handle_projects_post(
            _DummyHandler(),
            "/api/chrome-profiles/repair",
            {"profile": "shared"},
            _DummySrv({"ok": False, "status": 409, "error_code": "busy", "error": "busy"}),
        )
        self.assertTrue(handled_busy)
        self.assertEqual(captured[-1][0], 409)

    def test_strict_clean_locks_and_normalize_fail_closed_on_fsync_or_unlink_io_error(self):
        import errno as _errno
        import json as _json

        prefs = self.pdir / "Default/Preferences"
        prefs.write_text(_json.dumps({"profile": {"exit_type": "Crashed"}}), encoding="utf-8")
        os.symlink("localhost-999999", self.pdir / "SingletonLock")

        # strict=True must raise ChromeProfileRepairError if unlink fails with EACCES
        with (
            mock.patch.object(cp, "find_profile_processes", return_value=[]),
            mock.patch.object(cp.os, "unlink", side_effect=OSError(_errno.EACCES, "denied")),
        ):
            with self.assertRaises(cp.ChromeProfileRepairError) as ctx:
                cp.clean_stale_locks(self.pdir, strict=True)
        self.assertEqual(ctx.exception.error_code, "repair_failed")
        (self.pdir / "SingletonLock").unlink(missing_ok=True)

        # _normalize_clean_exit_preferences must fail closed (return False) if dir fsync raises EIO
        real_fsync = os.fsync
        fsync_calls = {"n": 0}

        def fail_second_fsync(fd):
            fsync_calls["n"] += 1
            if fsync_calls["n"] >= 2:
                raise OSError(_errno.EIO, "io error")
            return real_fsync(fd)

        with (
            mock.patch.object(cp, "find_profile_processes", return_value=[]),
            mock.patch.object(cp.os, "fsync", side_effect=fail_second_fsync),
        ):
            self.assertFalse(cp._normalize_clean_exit_preferences(self.pdir))

    def test_close_profile_fails_closed_on_normalize_or_lock_cleanup_error(self):
        import errno as _errno
        import json as _json

        prefs = self.pdir / "Default/Preferences"
        prefs.write_text(_json.dumps({"profile": {"exit_type": "Crashed"}}), encoding="utf-8")
        running_proc = [{
            "pid": 5252,
            "debug_port": 9220,
            "command": f"Chrome --user-data-dir={self.pdir} --use-mock-keychain --profile-directory=Default",
        }]
        exited = {"done": False}

        def fake_find(path, *, include_helpers=False, ps_snapshot=None):
            return [] if exited["done"] else running_proc

        def fake_cdp_close(ws_url, timeout=5.0):
            exited["done"] = True
            return True

        with (
            mock.patch.object(cp, "find_profile_processes", side_effect=fake_find),
            mock.patch.object(cp.time, "sleep"),
            mock.patch.object(cp, "check_cdp_port", return_value={"port": 9220, "ws_url": "ws://127.0.0.1:9220/devtools/browser/x"}),
            mock.patch.object(cp, "_owns_listener", return_value=True),
            mock.patch.object(cp, "_send_cdp_browser_close", side_effect=fake_cdp_close),
            mock.patch.object(cp, "_normalize_clean_exit_preferences", return_value=False),
        ):
            res = cp.close_profile(self.root, "shared", settle_seconds=0.0)
        self.assertFalse(res["ok"])
        self.assertIn("Preferences", res["error"])

        # Also fail closed if strict lock cleanup fails
        prefs.write_text(_json.dumps({"profile": {"exit_type": "Normal"}}), encoding="utf-8")
        os.symlink("localhost-999999", self.pdir / "SingletonLock")
        try:
            with (
                mock.patch.object(cp, "find_profile_processes", return_value=[]),
                mock.patch.object(cp.os, "unlink", side_effect=OSError(_errno.EACCES, "denied")),
            ):
                res2 = cp.close_profile(self.root, "shared", settle_seconds=0.0)
            self.assertFalse(res2["ok"])
            self.assertIn("error", res2)
        finally:
            (self.pdir / "SingletonLock").unlink(missing_ok=True)

    def test_normalize_aborts_on_preferences_inode_swap_and_lock_rejects_symlink(self):
        import json as _json

        prefs = self.pdir / "Default/Preferences"
        prefs.write_text(_json.dumps({"profile": {"exit_type": "Crashed", "v": 1}}), encoding="utf-8")
        swapped = {"done": False}
        orig_find = cp.find_profile_processes

        def swap_mid_flight(path, *, include_helpers=False, ps_snapshot=None):
            # On the 3rd check (just before os.replace), swap Preferences to a new file inode!
            swap_mid_flight.calls += 1
            if swap_mid_flight.calls == 3 and not swapped["done"]:
                swapped["done"] = True
                replacement = self.pdir / "Default/.swap-new"
                replacement.write_text(_json.dumps({"profile": {"exit_type": "Crashed", "v": 2}}), encoding="utf-8")
                os.replace(replacement, prefs)
            return []

        swap_mid_flight.calls = 0
        with mock.patch.object(cp, "find_profile_processes", side_effect=swap_mid_flight):
            self.assertFalse(cp._normalize_clean_exit_preferences(self.pdir))
        # The swapped-in file must NOT have been overwritten
        self.assertEqual(_json.loads(prefs.read_text(encoding="utf-8"))["profile"]["v"], 2)

        # lifecycle_lock must reject symlinked lock file via O_NOFOLLOW
        locks_dir = cp.runtime_state_dir() / "locks"
        locks_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        outside = self.root / "outside-lock-target"
        outside.write_text("keep", encoding="utf-8")
        sym_lock = locks_dir / "symlinked_prof.lifecycle.flock"
        os.symlink(outside, sym_lock)
        with self.assertRaises(OSError):
            with cp.lifecycle_lock("symlinked_prof"):
                pass

    def test_repair_rejects_corrupted_preferences_json_instead_of_reporting_clean(self):
        prefs = self.pdir / "Default/Preferences"
        prefs.write_text("{corrupted-json", encoding="utf-8")

        with (
            mock.patch.object(cp, "find_profile_processes", return_value=[]),
            mock.patch.object(cp, "check_cdp_port", return_value=None),
        ):
            inspected = cp.inspect_profile(self.root, "shared", {"debug_port": 9220}, include_size=False)
            self.assertIn("preferences_invalid_json", inspected["warnings"])
            with self.assertRaises(cp.ChromeProfileRepairError) as ctx:
                cp.repair_profile(self.root, "shared")
            self.assertEqual(ctx.exception.error_code, "invalid_structure")
            self.assertEqual(ctx.exception.status_code, 400)

    def test_cdp_state_and_inspect_detect_port_mismatch_and_owner_classification(self):
        proc = [{
            "pid": 5511,
            "debug_port": 9227,
            "command": f"Chrome --user-data-dir={self.pdir} --profile-directory=Default --use-mock-keychain --remote-debugging-address=127.0.0.1 --remote-debugging-port=9227",
        }]
        def fake_check(port, timeout=1.5):
            if port == 9227:
                return {"port": 9227, "browser": "Chrome/159", "ws_url": "ws://127.0.0.1:9227/devtools/browser/abc"}
            return None

        with (
            mock.patch.object(cp, "find_profile_processes", return_value=proc),
            mock.patch.object(cp, "check_cdp_port", side_effect=fake_check),
            mock.patch.object(cp, "_owns_listener", side_effect=lambda pid, port: pid == 5511 and port == 9227),
        ):
            state = cp.get_profile_cdp_state(self.root, "shared")
            self.assertEqual(state["configured_debug_port"], 9220)
            self.assertEqual(state["live_debug_port"], 9227)
            self.assertTrue(state["cdp_active"])
            self.assertFalse(state["cdp_ready_on_configured_port"])
            self.assertEqual(state["listener_pid"], 5511)
            self.assertEqual(state["owner_classification"], "managed_port_mismatch")

            inspected = cp.inspect_profile(self.root, "shared", {"debug_port": 9220}, include_size=False)
            self.assertEqual(inspected["live_debug_port"], 9227)
            self.assertFalse(inspected["cdp_ready_on_configured_port"])
            self.assertEqual(inspected["owner_classification"], "managed_port_mismatch")
            self.assertIn("cdp_port_mismatch:configured=9220,live=9227", inspected["warnings"])

            # open_profile with require_configured_port=True must fail closed without killing Chrome
            with mock.patch.object(cp, "_close_locked") as close_mock:
                with self.assertRaises(RuntimeError) as ctx:
                    cp.open_profile(self.root, "shared", wait_ready=True, require_configured_port=True)
                self.assertIn("9227", str(ctx.exception))
                self.assertIn("9220", str(ctx.exception))
                close_mock.assert_not_called()

    def test_resolve_mcp_binary_and_launcher_fail_closed_and_stdout_pure(self):
        import inspect
        import io
        import sf_chrome_mcp_launcher as launcher

        # build_launcher_command must NOT expose an extra_args escape hatch
        self.assertNotIn("extra_args", inspect.signature(launcher.build_launcher_command).parameters)

        # Missing volume fails closed (no PATH fallback)
        missing_vol = self.root / "unmounted-vol"
        with self.assertRaises(RuntimeError):
            cp.resolve_chrome_devtools_mcp_binary(volume_root=missing_vol)

        # Fake WD_BLACK volume containing both System/Environments and sf_root
        fake_vol = self.root / "fake-wd"
        fake_bin = fake_vol / "System" / "Environments" / "npm-global" / "bin" / "chrome-devtools-mcp"
        fake_bin.parent.mkdir(parents=True, exist_ok=True)
        fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(fake_bin, 0o755)
        self.assertEqual(cp.resolve_chrome_devtools_mcp_binary(volume_root=fake_vol), fake_bin)

        # Symlink escaping fake_vol/System/Environments at file level must be rejected
        outside_dir = self.root / "outside-env"
        outside_bin = outside_dir / "npm-global" / "bin" / "chrome-devtools-mcp"
        outside_bin.parent.mkdir(parents=True, exist_ok=True)
        outside_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(outside_bin, 0o755)
        fake_bin.unlink()
        os.symlink(outside_bin, fake_bin)
        with self.assertRaises(RuntimeError):
            cp.resolve_chrome_devtools_mcp_binary(volume_root=fake_vol)

        # Parent-directory symlink bypass: Environments -> outside_dir must be rejected
        sym_vol = self.root / "sym-wd"
        (sym_vol / "System").mkdir(parents=True, exist_ok=True)
        os.symlink(outside_dir, sym_vol / "System" / "Environments")
        with self.assertRaises(RuntimeError):
            cp.resolve_chrome_devtools_mcp_binary(volume_root=sym_vol)

        # Parent-directory symlink bypass: System -> outside_sys must be rejected
        outside_sys = self.root / "outside-sys"
        ob2 = outside_sys / "Environments" / "npm-global" / "bin" / "chrome-devtools-mcp"
        ob2.parent.mkdir(parents=True, exist_ok=True)
        ob2.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(ob2, 0o755)
        sym_vol2 = self.root / "sym-wd2"
        sym_vol2.mkdir(parents=True, exist_ok=True)
        os.symlink(outside_sys, sym_vol2 / "System")
        with self.assertRaises(RuntimeError):
            cp.resolve_chrome_devtools_mcp_binary(volume_root=sym_vol2)

        # Restore valid binary on fake_vol
        fake_bin.unlink()
        fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(fake_bin, 0o755)

        # sf_root outside volume_root must be rejected!
        with self.assertRaises(RuntimeError):
            launcher.build_launcher_command(self.root, "shared", volume_root=fake_vol)

        # Create sf_root INSIDE fake_vol for valid launcher checks
        sf_in_vol = fake_vol / "Documents" / "SoftwareFactory"
        (sf_in_vol / "shared" / "chrome-profiles" / "shared").mkdir(parents=True, exist_ok=True)
        (sf_in_vol / "factory.yaml").write_text(
            (self.root / "factory.yaml").read_text(encoding="utf-8"), encoding="utf-8"
        )

        with mock.patch.object(
            cp, "get_profile_cdp_state",
            return_value={"configured_debug_port": 9220, "live_debug_port": None, "owner_classification": "stopped", "cdp_ready_on_configured_port": False},
        ):
            b, argv, env, _ = launcher.build_launcher_command(sf_in_vol, "shared", volume_root=fake_vol)
            self.assertEqual(b, fake_bin)
            self.assertIn("http://127.0.0.1:9220", argv)
            self.assertEqual(env["PUPPETEER_SKIP_DOWNLOAD"], "true")

        for bad_state in (
            {"owner_classification": "managed_port_mismatch", "live_debug_port": 9227, "listener_pid": 99},
            {"owner_classification": "foreign_listener"},
            {"owner_classification": "unverified_launch", "launch_issues": ["missing_mock_keychain_flag"]},
            {"owner_classification": "multiple_processes", "pids": [1, 2]},
        ):
            with mock.patch.object(cp, "get_profile_cdp_state", return_value=bad_state):
                with self.assertRaises(RuntimeError):
                    launcher.build_launcher_command(sf_in_vol, "shared", volume_root=fake_vol)

        # CLI --check-only & rejected flags must keep stdout completely empty (JSON-RPC stdout purity)
        with (
            mock.patch.object(launcher, "build_launcher_command", return_value=(fake_bin, [str(fake_bin)], {}, {"configured_debug_port": 9220, "owner_classification": "stopped", "cdp_ready_on_configured_port": False})),
            mock.patch("sys.stdout", new_callable=io.StringIO) as out_buf,
            mock.patch("sys.stderr", new_callable=io.StringIO) as err_buf,
        ):
            rc = launcher.main(["--profile", "shared", "--check-only"])
            self.assertEqual(rc, 0)
            self.assertEqual(out_buf.getvalue(), "")
            self.assertIn("ready_now=False", err_buf.getvalue())

        # Override flags like --browserUrl and --sf-root must be rejected by argparse
        for bad_cli in (
            ["--profile", "shared", "--browserUrl", "http://127.0.0.1:9229"],
            ["--profile", "shared", "--sf-root", "/tmp"],
        ):
            with (
                mock.patch("sys.stdout", new_callable=io.StringIO) as out_buf,
                mock.patch("sys.stderr", new_callable=io.StringIO),
            ):
                with self.assertRaises(SystemExit) as ex:
                    launcher.main(bad_cli)
                self.assertNotEqual(ex.exception.code, 0)
                self.assertEqual(out_buf.getvalue(), "")

    def test_inspect_agent_mcp_readiness_detects_plugin_and_drift(self):
        fake_home = self.root / "home"
        fake_vol = self.root / "wd"
        fake_bin = fake_vol / "System" / "Environments" / "npm-global" / "bin" / "chrome-devtools-mcp"
        fake_bin.parent.mkdir(parents=True, exist_ok=True)
        fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(fake_bin, 0o755)

        pdir = fake_home / ".gemini" / "config" / "plugins" / "sf-chrome-qa"
        (pdir / "rules").mkdir(parents=True, exist_ok=True)
        (pdir / "plugin.json").write_text('{"name":"sf-chrome-qa"}\n', encoding="utf-8")
        (pdir / "mcp_config.json").write_text('{"mcpServers":{}}\n', encoding="utf-8")
        (pdir / "rules" / "AGENTS.md").write_text("# rule\n", encoding="utf-8")
        (fake_home / ".gemini" / "config" / "config.json").write_text(
            '{"plugins":{"sf-chrome-qa":{"enabled":true}}}\n', encoding="utf-8"
        )
        (fake_home / ".gemini" / "config" / "mcp_config.json").write_text(
            '{"mcpServers":{"sf-tool-broker":{}}}\n', encoding="utf-8"
        )

        rep = cp.inspect_agent_mcp_readiness(self.root, home_dir=fake_home, volume_root=fake_vol)
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["antigravity"]["plugin"], "sf-chrome-qa")
        self.assertTrue(rep["antigravity"]["ready"])
        self.assertNotIn("antigravity_chrome_plugin_missing", rep["warnings"])
        self.assertNotIn("antigravity_duplicate_global_chrome_mcp", rep["warnings"])


if __name__ == "__main__":
    unittest.main()
