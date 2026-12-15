#!/usr/bin/env python3
"""Comprehensive Test Suite — Host Cleanup Advisor & Auto-Cleanup Engine.

Verifies:
  1. Policy persistence, clamping, and atomic updates
  2. Strict protected process tree invariants (dashboard + active verify child + Antigravity + KeepAlive LaunchAgents)
  3. Orphan verification server detection & cleanup (PPID=1 / .mission-artifacts/verification-*)
  4. ~/.gemini/antigravity-cli TTL pruning & IDE oversized log/scratch cleanup (preserving .db & .md artifacts)
  5. Strict 3-tier safety enforcement (safe_auto vs manual_confirm vs guided_sudo)
  6. Per-item sub_target manual cleanup (e.g. closing only Chrome feedcontrolbot, graceful pg_ctl for local postgres)
  7. Scheduled auto-cleanup interval throttling (`maybe_run_scheduled_cleanup`)
  8. Dashboard HTTP API endpoints (`/api/storage/cleanup`, `/api/storage/cleanup/run`, `/api/storage/cleanup/policy`)
  9. Dashboard UI wiring (`index.html` + `static/host-cleanup.js`)
"""

from __future__ import annotations

import json
import os
import signal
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
from control_plane.host_cleanup import (  # noqa: E402
    DEFAULT_CLEANUP_POLICY,
    HostCleanupEngine,
    _parse_etime_seconds,
    sanitize_cleanup_policy,
)
from test_control_plane_phase4 import _dispatch_handler  # noqa: E402


def _make_proc(
    pid: int,
    ppid: int,
    cmd: str,
    *,
    user: str = "sever",
    etime: str = "02:30:00",
    mem_mb: float = 120.0,
    cmprs_mb: float = 20.0,
    cpu: float = 0.0,
    cwd: str = "",
    ports: list[int] | None = None,
) -> dict:
    return {
        "pid": pid,
        "ppid": ppid,
        "user": user,
        "etime": etime,
        "etime_seconds": _parse_etime_seconds(etime),
        "cpu": cpu,
        "rss_mb": mem_mb,
        "mem_mb": mem_mb,
        "cmprs_mb": cmprs_mb,
        "cmd": cmd,
        "cwd": cwd,
        "ports": list(ports or []),
    }


def _set_mtime(path: Path, ts: float) -> None:
    os.utime(path, (ts, ts))


class TestHostCleanupEngine(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(
            prefix="sf_host_cleanup_",
            dir="/Volumes/WD_BLACK/System/Temp",
        )
        self.tmp_root = Path(self._tmp.name)
        self.sf_root = self.tmp_root / "SoftwareFactory"
        self.data_dir = self.sf_root / "dashboard" / "data"
        self.home_dir = self.tmp_root / "home_sever"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.home_dir.mkdir(parents=True, exist_ok=True)

        self.fake_now = 1_800_000_000.0
        self.killed: list[tuple[int, int]] = []
        self.quit_apps: list[str] = []
        self.pg_stopped: list[Path] = []
        self.retention_calls: list[bool] = []
        self.docker_containers = 0

        self.sample_memory = {
            "total_ram_gb": 24.0,
            "used_ram_gb": 16.5,
            "free_mb": 2048.0,
            "active_mb": 8192.0,
            "inactive_mb": 6144.0,
            "wired_mb": 3200.0,
            "compressor_mb": 2400.0,
            "stored_in_compressor_mb": 9000.0,
            "available_mb": 8192.0,
            "memory_free_pct": 72,
            "swap_total_mb": 4096.0,
            "swap_used_mb": 2800.0,
            "swap_free_mb": 1296.0,
            "uptime_seconds": 16 * 86400,
            "uptime_days": 16.0,
            "load_avg": [2.1, 2.3, 2.5],
            "status": "warn",
        }

        self.sample_procs = [
            # Live dashboard server (self_pid=5000) and its active verify child (5001 -> 5002) - MUST BE PROTECTED
            _make_proc(5000, 1, "/opt/homebrew/bin/python3 dashboard/server.py", mem_mb=150.0, ports=[3456]),
            _make_proc(
                5001,
                5000,
                f"/opt/homebrew/bin/node {self.sf_root}/projects/products/app-clone/node_modules/next/dist/bin/next dev --hostname 127.0.0.1 --port 3311",
                etime="00:05:00",
                mem_mb=90.0,
                cwd=f"{self.sf_root}/projects/products/app-clone",
            ),
            _make_proc(5002, 5001, "next-server (v15.5.29)", etime="00:05:00", mem_mb=650.0, ports=[3311]),
            # Production KeepAlive LaunchAgent - MUST BE PROTECTED
            _make_proc(6000, 1, "next-server (v15.5.29)", etime="05-00:00:00", mem_mb=200.0, ports=[3000]),
            # Antigravity IDE - MUST BE PROTECTED
            _make_proc(7000, 1, "/Applications/Antigravity.app/Contents/MacOS/Antigravity", mem_mb=900.0),
            # ORPHAN #1: PPID=1 ephemeral next dev on port 3310 idle 2h30m -> SAFE AUTO
            _make_proc(
                8001,
                1,
                f"/opt/homebrew/bin/node {self.sf_root}/projects/products/app-clone/node_modules/next/dist/bin/next dev --hostname 127.0.0.1 --port 3310",
                etime="02:30:00",
                mem_mb=70.0,
                cwd=f"{self.sf_root}/projects/products/app-clone",
            ),
            _make_proc(8002, 8001, "next-server (v15.5.29)", etime="02:30:00", mem_mb=1800.0, ports=[3310]),
            # ORPHAN #2: verification-r29 artifact server idle 1d 18h -> SAFE AUTO
            _make_proc(
                8100,
                1,
                "npm run dev",
                etime="01-18:00:00",
                mem_mb=25.0,
                cwd=f"{self.sf_root}/projects/products/bottradeforex-clone/.mission-artifacts/verification-r29-independent/workspace",
            ),
            _make_proc(
                8101,
                8100,
                "next-server (v15.5.29)",
                etime="01-18:00:00",
                mem_mb=1100.0,
                ports=[3349],
                cwd=f"{self.sf_root}/projects/products/bottradeforex-clone/.mission-artifacts/verification-r29-independent/workspace",
            ),
            # Idle Docker Desktop (0 containers) -> MANUAL CONFIRM
            _make_proc(9001, 1, "/Applications/Docker.app/Contents/MacOS/com.docker.backend", etime="14-00:00:00", mem_mb=420.0),
            # Idle Desktop apps -> MANUAL CONFIRM
            _make_proc(9100, 1, "/Applications/Visual Studio Code.app/Contents/MacOS/Code", etime="10-00:00:00", mem_mb=350.0, cpu=0.1),
            _make_proc(9101, 1, "/System/Applications/Notes.app/Contents/MacOS/Notes", etime="20-00:00:00", mem_mb=110.0, cpu=0.0),
            # Stale dev servers -> MANUAL CONFIRM
            _make_proc(9200, 1, "node app/apps/mobile/node_modules/expo/bin/cli start app/apps/mobile --lan --port 8081", etime="01-02:00:00", mem_mb=400.0, ports=[8081]),
            _make_proc(9201, 1, "/opt/homebrew/bin/cloudflared tunnel --config /dev/null --url http://127.0.0.1:8081", etime="05-00:00:00", mem_mb=28.0, ports=[20244]),
            _make_proc(
                9202,
                1,
                f"/opt/homebrew/bin/postgres -D {self.sf_root}/projects/learning/hackvideo/.local/postgres -p 55432",
                etime="08-00:00:00",
                mem_mb=35.0,
                ports=[55432],
            ),
            # Heavy browsers -> MANUAL CONFIRM
            _make_proc(9300, 1, "/System/Applications/Safari.app/Contents/MacOS/Safari", etime="03-00:00:00", mem_mb=1500.0, cpu=1.0),
            _make_proc(
                9310,
                1,
                f"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --user-data-dir={self.sf_root}/shared/chrome-profiles/feedcontrolbot --remote-debugging-port=9222",
                etime="06:00:00",
                mem_mb=950.0,
                cpu=22.0,
                ports=[9222],
            ),
            # Guided sudo detections
            _make_proc(9400, 1, "/System/Library/CoreServices/loginwindow.app/Contents/MacOS/loginwindow console", user="user1", etime="11-00:00:00", mem_mb=60.0),
            _make_proc(9401, 1, "/System/Applications/Safari.app/Contents/MacOS/Safari", user="user1", etime="11-00:00:00", mem_mb=2600.0),
            _make_proc(183, 1, "/usr/sbin/coreaudiod", user="_coreaudiod", etime="23-00:00:00", mem_mb=2100.0, cmprs_mb=600.0),
        ]

        self.launch_agents = {
            "pid_to_label": {6000: "com.onlydict.mexxai.web", 5000: "com.softwarefactory.dashboard"},
            "label_to_pid": {"com.onlydict.mexxai.web": 6000, "com.softwarefactory.dashboard": 5000},
            "keepalive_labels": {"com.onlydict.mexxai.web", "com.softwarefactory.dashboard"},
        }

        # Seed fake ~/.gemini files
        cli_conv = self.home_dir / ".gemini" / "antigravity-cli" / "conversations"
        cli_brain = self.home_dir / ".gemini" / "antigravity-cli" / "brain"
        cli_conv.mkdir(parents=True, exist_ok=True)
        cli_brain.mkdir(parents=True, exist_ok=True)

        old_db = cli_conv / "old-session-1.db"
        old_db.write_bytes(b"x" * (2 * 1024 * 1024))  # 2 MB
        _set_mtime(old_db, self.fake_now - 72 * 3600)

        fresh_db = cli_conv / "fresh-session-1.db"
        fresh_db.write_bytes(b"y" * (1 * 1024 * 1024))
        _set_mtime(fresh_db, self.fake_now - 2 * 3600)

        old_brain = cli_brain / "old-session-1"
        old_brain.mkdir()
        (old_brain / "log.txt").write_bytes(b"z" * (512 * 1024))
        _set_mtime(old_brain / "log.txt", self.fake_now - 72 * 3600)
        _set_mtime(old_brain, self.fake_now - 72 * 3600)

        fresh_brain = cli_brain / "fresh-session-1"
        fresh_brain.mkdir()
        (fresh_brain / "log.txt").write_bytes(b"w" * (128 * 1024))
        _set_mtime(fresh_brain / "log.txt", self.fake_now - 3600)
        _set_mtime(fresh_brain, self.fake_now - 3600)

        # Seed IDE brain oversized log + heavy scratch + preserved artifact
        ide_conv = self.home_dir / ".gemini" / "antigravity" / "brain" / "conv-bloated"
        step_dir = ide_conv / ".system_generated" / "steps" / "42"
        step_dir.mkdir(parents=True, exist_ok=True)
        big_log = step_dir / "output.txt"
        big_log.write_bytes(b"L" * (60 * 1024 * 1024))  # 60 MB (>50 MB default)
        _set_mtime(big_log, self.fake_now - 48 * 3600)

        artifact_md = ide_conv / "walkthrough.md"
        artifact_md.write_text("# Keep this artifact\n", encoding="utf-8")

        scratch_dir = ide_conv / "scratch"
        scratch_dir.mkdir(parents=True, exist_ok=True)
        scratch_blob = scratch_dir / "frames.bin"
        scratch_blob.write_bytes(b"S" * (25 * 1024 * 1024))  # 25 MB (tests custom threshold)
        _set_mtime(scratch_blob, self.fake_now - 5 * 86400)
        _set_mtime(scratch_dir, self.fake_now - 5 * 86400)

        def _fake_retention(*, dry_run: bool = False):
            self.retention_calls.append(dry_run)
            return {
                "ok": True,
                "dry_run": dry_run,
                "deleted_log_files_count": 3,
                "truncated_log_files_count": 1,
                "expired_prompts_nulled": 2,
                "pruned_resource_snapshots": 10,
                "cleaned_worktrees": [] if dry_run else ["wt-1"],
                "freed_bytes": 15 * 1024 * 1024,
            }

        self.engine = HostCleanupEngine(
            sf_root=self.sf_root,
            data_dir=self.data_dir,
            home_dir=self.home_dir,
            retention_runner=_fake_retention,
            memory_probe=lambda: dict(self.sample_memory),
            process_probe=lambda: [dict(p) for p in self.sample_procs],
            launch_agents_probe=lambda _h: dict(self.launch_agents),
            docker_containers_probe=lambda: self.docker_containers,
            uid_probe=lambda u: 502 if u == "user1" else None,
            kill_fn=lambda pid, sig: self.killed.append((pid, sig)),
            quit_app_fn=lambda name: (self.quit_apps.append(name) or True, f"quit {name}"),
            pg_stop_fn=lambda d: (self.pg_stopped.append(d) or True, f"stopped {d}"),
            current_user="sever",
            self_pid=5000,
            now_fn=lambda: self.fake_now,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_policy_sanitization_and_persistence(self) -> None:
        pol = self.engine.get_policy()
        self.assertTrue(pol["auto_enabled"])
        self.assertEqual(pol["interval_hours"], DEFAULT_CLEANUP_POLICY["interval_hours"])

        res = self.engine.update_policy({
            "auto_enabled": False,
            "interval_hours": 999,       # clamped to 168
            "agy_cli_max_age_hours": 1,  # clamped to 6
            "ide_scratch_min_mb": 20,
        })
        self.assertTrue(res["ok"])
        saved = self.engine.get_policy()
        self.assertFalse(saved["auto_enabled"])
        self.assertEqual(saved["interval_hours"], 168)
        self.assertEqual(saved["agy_cli_max_age_hours"], 6)
        self.assertEqual(saved["ide_scratch_min_mb"], 20)
        self.assertTrue(self.engine.policy_path.is_file())

    def test_02_scan_classifies_all_three_tiers_and_protects_live_processes(self) -> None:
        self.engine.update_policy({"ide_scratch_min_mb": 20})
        scan = self.engine.scan(force=True)
        self.assertTrue(scan["ok"])
        by_id = {p["id"]: p for p in scan["proposals"]}

        # Orphan verify servers MUST catch 8001/8002 and 8100/8101, NEVER 5001/5002 (live child) or 6000 (KeepAlive)
        orph = by_id["orphan_verify_servers"]
        self.assertEqual(orph["tier"], "safe_auto")
        self.assertTrue(orph["actionable"])
        orph_pids = {pid for item in orph["evidence"] for pid in item["pids"]}
        self.assertEqual(orph_pids, {8001, 8002, 8100, 8101})
        self.assertNotIn(5001, orph_pids)
        self.assertNotIn(5002, orph_pids)
        self.assertNotIn(6000, orph_pids)
        self.assertNotIn(7000, orph_pids)

        # agy CLI old sessions detected (>48h), fresh kept
        agy = by_id["agy_cli_old_sessions"]
        self.assertTrue(agy["actionable"])
        self.assertEqual(agy["evidence"][0]["old_conv_files"], 1)
        self.assertEqual(agy["evidence"][0]["old_brain_dirs"], 1)
        self.assertEqual(agy["evidence"][0]["kept_recent"], 1)

        # IDE oversized log (60MB) & scratch (25MB) detected
        ide = by_id["ide_oversized_logs_scratch"]
        self.assertTrue(ide["actionable"])
        self.assertEqual(ide["count"], 2)

        # Tier 2 manual_confirm proposals present
        self.assertIn("idle_docker_desktop", by_id)
        self.assertIn("idle_desktop_apps", by_id)
        self.assertIn("stale_dev_servers", by_id)
        self.assertIn("heavy_browsers", by_id)

        # Tier 3 guided_sudo proposals present with exact copyable commands
        self.assertIn("other_logged_in_users", by_id)
        self.assertIn("sudo launchctl bootout gui/502", by_id["other_logged_in_users"]["command"])
        self.assertIn("coreaudiod_leak", by_id)
        self.assertEqual(by_id["coreaudiod_leak"]["command"], "sudo killall coreaudiod")
        self.assertIn("long_uptime_restart", by_id)

    def test_03_safe_auto_cleanup_execution_preserves_fresh_and_artifacts(self) -> None:
        self.engine.update_policy({"ide_scratch_min_mb": 20})
        dry = self.engine.execute_cleanup(mode="safe_auto", dry_run=True, trigger="manual")
        self.assertTrue(dry["ok"])
        self.assertEqual(self.killed, [])
        self.assertTrue((self.home_dir / ".gemini/antigravity-cli/conversations/old-session-1.db").exists())

        res = self.engine.execute_cleanup(mode="safe_auto", dry_run=False, trigger="auto", allow_manual=False)
        self.assertTrue(res["ok"])
        # Only orphan PIDs killed
        killed_pids = {pid for pid, sig in self.killed if sig == signal.SIGTERM}
        self.assertEqual(killed_pids, {8001, 8002, 8100, 8101})
        # Old agy CLI deleted, fresh kept
        self.assertFalse((self.home_dir / ".gemini/antigravity-cli/conversations/old-session-1.db").exists())
        self.assertFalse((self.home_dir / ".gemini/antigravity-cli/brain/old-session-1").exists())
        self.assertTrue((self.home_dir / ".gemini/antigravity-cli/conversations/fresh-session-1.db").exists())
        self.assertTrue((self.home_dir / ".gemini/antigravity-cli/brain/fresh-session-1").exists())
        # Oversized IDE log & scratch deleted, markdown artifact preserved!
        self.assertFalse((self.home_dir / ".gemini/antigravity/brain/conv-bloated/.system_generated/steps/42/output.txt").exists())
        self.assertFalse((self.home_dir / ".gemini/antigravity/brain/conv-bloated/scratch").exists())
        self.assertTrue((self.home_dir / ".gemini/antigravity/brain/conv-bloated/walkthrough.md").exists())
        # Retention ran non-dry
        self.assertIn(False, self.retention_calls)
        # History recorded
        hist = self.engine.get_history()
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["trigger"], "auto")

    def test_04_safety_boundaries_block_manual_and_guided_without_consent(self) -> None:
        # Auto trigger or allow_manual=False MUST refuse manual_confirm items
        res = self.engine.execute_cleanup(
            proposal_ids=["idle_docker_desktop", "heavy_browsers", "coreaudiod_leak", "other_logged_in_users"],
            trigger="auto",
            allow_manual=True,  # even if allow_manual=True, trigger="auto" must refuse!
        )
        by_id = {r["id"]: r for r in res["entry"]["results"]}
        self.assertTrue(by_id["idle_docker_desktop"]["skipped"])
        self.assertEqual(by_id["idle_docker_desktop"]["reason"], "manual_confirmation_required")
        self.assertTrue(by_id["heavy_browsers"]["skipped"])
        self.assertTrue(by_id["coreaudiod_leak"]["skipped"])
        self.assertEqual(by_id["coreaudiod_leak"]["reason"], "requires_terminal_sudo")
        self.assertEqual(self.quit_apps, [])
        self.assertEqual(self.killed, [])

    def test_05_manual_subtarget_execution_and_docker_non_idle_guard(self) -> None:
        # Close ONLY Chrome feedcontrolbot without quitting Safari
        res_br = self.engine.execute_cleanup(
            proposal_ids=["heavy_browsers"],
            trigger="manual",
            allow_manual=True,
            sub_target="chrome:feedcontrolbot",
        )
        self.assertTrue(res_br["ok"])
        self.assertEqual(self.quit_apps, [])
        self.assertEqual([pid for pid, _ in self.killed], [9310])

        # Stop ONLY hackvideo local postgres via pg_ctl
        res_pg = self.engine.execute_cleanup(
            proposal_ids=["stale_dev_servers"],
            trigger="manual",
            allow_manual=True,
            sub_target="9202",
        )
        self.assertTrue(res_pg["ok"])
        self.assertEqual(len(self.pg_stopped), 1)
        self.assertTrue(str(self.pg_stopped[0]).endswith("hackvideo/.local/postgres"))

        # Docker Desktop with active containers MUST NOT be quit
        self.docker_containers = 2
        res_dock = self.engine.execute_cleanup(
            proposal_ids=["idle_docker_desktop"],
            trigger="manual",
            allow_manual=True,
        )
        self.assertTrue(res_dock["entry"]["results"][0]["skipped"])
        self.assertEqual(self.quit_apps, [])

    def test_06_scheduled_auto_cleanup_throttling(self) -> None:
        first = self.engine.maybe_run_scheduled_cleanup()
        self.assertTrue(first["ok"])
        self.assertFalse(first.get("skipped", False))

        # Immediately calling again within interval_hours (6h) must skip
        second = self.engine.maybe_run_scheduled_cleanup()
        self.assertTrue(second["ok"])
        self.assertTrue(second["skipped"])
        self.assertEqual(second["reason"], "interval_not_elapsed")

        # Advance 7 hours -> should run again
        self.fake_now += 7 * 3600
        third = self.engine.maybe_run_scheduled_cleanup()
        self.assertTrue(third["ok"])
        self.assertFalse(third.get("skipped", False))

        # Disabled policy -> must skip
        self.engine.update_policy({"auto_enabled": False})
        self.fake_now += 12 * 3600
        fourth = self.engine.maybe_run_scheduled_cleanup()
        self.assertTrue(fourth["skipped"])
        self.assertEqual(fourth["reason"], "auto_disabled")

    def test_07_http_api_routes_and_ui_wiring(self) -> None:
        fake_cp = mock.MagicMock()
        fake_cp.host_cleanup = self.engine
        fake_cp.ensure_initialized.return_value = {"ok": True}
        csrf_hdrs = {
            "Host": "127.0.0.1:3456",
            "Origin": "http://127.0.0.1:3456",
            "X-SF-Requested-With": "SoftwareFactory",
            "Content-Type": "application/json",
        }

        with (
            mock.patch.object(dash_server, "get_control_plane", return_value=fake_cp),
            mock.patch.object(dash_server, "_load_auth_config", return_value=("", "test-secret")),
        ):
            st, _hdrs, raw = _dispatch_handler(
                dash_server.DashboardHandler,
                "GET",
                "/api/storage/cleanup?refresh=1",
                headers=csrf_hdrs,
            )
            body = json.loads(raw.decode("utf-8"))
            self.assertEqual(st, 200)
            self.assertTrue(body["ok"])
            self.assertIn("memory", body)
            self.assertIn("proposals", body)
            self.assertIn("policy", body)

            st2, _hdrs2, raw2 = _dispatch_handler(
                dash_server.DashboardHandler,
                "POST",
                "/api/storage/cleanup/policy",
                headers=csrf_hdrs,
                body=json.dumps({"interval_hours": 12, "auto_enabled": True}).encode("utf-8"),
            )
            body2 = json.loads(raw2.decode("utf-8"))
            self.assertEqual(st2, 200)
            self.assertTrue(body2["ok"])
            self.assertEqual(body2["policy"]["interval_hours"], 12)

            st3, _hdrs3, raw3 = _dispatch_handler(
                dash_server.DashboardHandler,
                "POST",
                "/api/storage/cleanup/run",
                headers=csrf_hdrs,
                body=json.dumps({"mode": "safe_auto", "dry_run": True}).encode("utf-8"),
            )
            body3 = json.loads(raw3.decode("utf-8"))
            self.assertEqual(st3, 200)
            self.assertTrue(body3["ok"])
            self.assertTrue(body3["dry_run"])
            self.assertIn("scan", body3)

            # Invalid mode must return 400
            st4, _hdrs4, raw4 = _dispatch_handler(
                dash_server.DashboardHandler,
                "POST",
                "/api/storage/cleanup/run",
                headers=csrf_hdrs,
                body=json.dumps({"mode": "invalid_mode"}).encode("utf-8"),
            )
            body4 = json.loads(raw4.decode("utf-8"))
            self.assertEqual(st4, 400)
            self.assertFalse(body4["ok"])

        # Static UI wiring sanity check
        idx_html = (SF_ROOT / "dashboard" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="storage-subtabs"', idx_html)
        self.assertIn('id="storage-cleanup-panel"', idx_html)
        self.assertIn('id="storage-cleanup-strip"', idx_html)
        self.assertIn('/static/host-cleanup.js', idx_html)
        self.assertIn('id="chrome-live-card"', idx_html)
        self.assertIn('id="chrome-live-table"', idx_html)
        self.assertIn('chrome-stop-process', idx_html)
        hc_js = (SF_ROOT / "dashboard" / "static" / "host-cleanup.js").read_text(encoding="utf-8")
        self.assertIn("hc-live-browsers-card", hc_js)
        self.assertIn("orphan_preview_chrome", hc_js)
        self.assertIn("orphan_test_runners", hc_js)
        self.assertIn("hc-pol-orphan-browser", hc_js)
        self.assertIn("hc-pol-orphan-test", hc_js)

    def test_08_live_browser_tracker_and_orphan_chrome_cleanup(self) -> None:
        # 1) Orphaned sf-preview-chrome-* (PPID=1, 1d 2h old) + 2 helpers -> SAFE AUTO
        self.sample_procs.extend([
            _make_proc(
                9501,
                1,
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --headless=new --remote-debugging-port=0 --user-data-dir=/Volumes/WD_BLACK/System/Temp/sf-preview-chrome-f1ab444c67",
                etime="01-02:00:00",
                mem_mb=160.0,
            ),
            _make_proc(
                9502,
                9501,
                "/Applications/Google Chrome.app/Contents/Frameworks/Google Chrome Framework.framework/Helpers/Google Chrome Helper (Renderer) --type=renderer --user-data-dir=/Volumes/WD_BLACK/System/Temp/sf-preview-chrome-f1ab444c67",
                etime="01-02:00:00",
                mem_mb=240.0,
            ),
            _make_proc(
                9503,
                9501,
                "/Applications/Google Chrome.app/Contents/Frameworks/Google Chrome Framework.framework/Helpers/Google Chrome Helper (GPU) --type=gpu-process --user-data-dir=/Volumes/WD_BLACK/System/Temp/sf-preview-chrome-f1ab444c67",
                etime="01-02:00:00",
                mem_mb=120.0,
            ),
            # 2) Live sf-preview-chrome owned by current Dashboard (PPID=5000) -> PROTECTED
            _make_proc(
                5050,
                5000,
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --headless=new --remote-debugging-port=0 --user-data-dir=/Volumes/WD_BLACK/System/Temp/sf-preview-chrome-live00001",
                etime="01:00:00",
                mem_mb=180.0,
            ),
            # 3) Active Antigravity -> agent-scroll facebook -> registered shared profile -> NOT orphan
            _make_proc(7010, 7000, "/Applications/Antigravity.app/Contents/Resources/bin/language_server --standalone", etime="00:10:00", mem_mb=200.0),
            _make_proc(7020, 7010, "node dist/cli.js facebook --max-per-group 2", etime="00:03:00", mem_mb=90.0),
            _make_proc(
                7030,
                7020,
                f"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --user-data-dir={self.sf_root}/shared/chrome-profiles/shared --remote-debugging-port=9222 --new-window about:blank",
                etime="00:03:00",
                mem_mb=320.0,
                ports=[9222],
            ),
            # 4) Orphaned Playwright Chromium test browser (PPID=1, 2h old) -> SAFE AUTO
            _make_proc(
                9520,
                1,
                "/Volumes/WD_BLACK/System/Caches/playwright/chromium-1208/chrome-mac/Chromium.app/Contents/MacOS/Chromium --user-data-dir=/Volumes/WD_BLACK/System/Temp/playwright_chromiumdev_profile-abc123",
                etime="02:00:00",
                mem_mb=210.0,
            ),
            # 5) Personal Chrome (no automation user-data-dir) -> manual_only, NEVER auto-killed
            _make_proc(
                9530,
                1,
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                etime="04-00:00:00",
                mem_mb=400.0,
            ),
        ])

        scan = self.engine.scan(force=True)
        by_id = {p["id"]: p for p in scan["proposals"]}
        live_by_pid = {b["root_pid"]: b for b in scan["live_browsers"]}

        # Verify live browser attribution & RAM clustering
        self.assertIn(9501, live_by_pid)
        self.assertEqual(live_by_pid[9501]["category"], "sf_preview_orphan")
        self.assertTrue(live_by_pid[9501]["is_orphan"])
        self.assertEqual(live_by_pid[9501]["procs_count"], 3)
        self.assertEqual(live_by_pid[9501]["helper_count"], 2)
        self.assertAlmostEqual(live_by_pid[9501]["mem_mb"], 520.0, places=1)
        self.assertEqual(live_by_pid[9501]["stop_mode"], "sigterm")

        self.assertEqual(live_by_pid[5050]["category"], "sf_preview_active")
        self.assertFalse(live_by_pid[5050]["is_orphan"])
        self.assertTrue(live_by_pid[5050]["protected"])
        self.assertEqual(live_by_pid[5050]["stop_mode"], "protected")
        self.assertIn("SoftwareFactory Dashboard", live_by_pid[5050]["caller_label"])

        self.assertEqual(live_by_pid[7030]["category"], "registered_profile")
        self.assertEqual(live_by_pid[7030]["profile"], "shared")
        self.assertEqual(live_by_pid[7030]["stop_mode"], "profile_close")
        self.assertIn("Antigravity Agent", live_by_pid[7030]["caller_label"])
        self.assertIn("agent-scroll (facebook)", live_by_pid[7030]["caller_label"])

        self.assertEqual(live_by_pid[9520]["category"], "playwright_test")
        self.assertTrue(live_by_pid[9520]["is_orphan"])
        self.assertEqual(live_by_pid[9530]["category"], "other_chrome")
        self.assertEqual(live_by_pid[9530]["stop_mode"], "manual_only")

        # Verify Tier-1 orphan_preview_chrome catches ONLY 9501 & 9520, NOT 5050/7030/9310/9530
        orph_br = by_id["orphan_preview_chrome"]
        self.assertEqual(orph_br["tier"], "safe_auto")
        self.assertTrue(orph_br["actionable"])
        self.assertEqual({x["root_pid"] for x in orph_br["evidence"]}, {9501, 9520})

        # Ensure sf-preview-chrome-* is NOT duplicated in Tier-2 heavy_browsers
        heavy_profs = {b.get("profile") for b in by_id["heavy_browsers"]["evidence"]}
        self.assertNotIn("sf-preview-chrome-f1ab444c67", heavy_profs)
        self.assertIn("feedcontrolbot", heavy_profs)

        # Test stop_browser_process security guards
        r_prot = self.engine.stop_browser_process(5050)
        self.assertFalse(r_prot["ok"])
        self.assertEqual(r_prot["status"], 403)

        r_pers = self.engine.stop_browser_process(9530)
        self.assertFalse(r_pers["ok"])
        self.assertEqual(r_pers["status"], 403)

        r_reg = self.engine.stop_browser_process(9310)
        self.assertFalse(r_reg["ok"])
        self.assertEqual(r_reg["status"], 400)

        r_miss = self.engine.stop_browser_process(99999)
        self.assertFalse(r_miss["ok"])
        self.assertEqual(r_miss["status"], 404)

        # Valid stop of orphan preview Chrome
        r_ok = self.engine.stop_browser_process(9501)
        self.assertTrue(r_ok["ok"])
        self.assertEqual(r_ok["stopped_pid"], 9501)
        self.assertEqual(self.killed, [(9501, signal.SIGTERM)])

        # Safe cleanup for orphan_preview_chrome
        self.killed.clear()
        res_clean = self.engine.execute_cleanup(
            proposal_ids=["orphan_preview_chrome"],
            trigger="auto",
            allow_manual=False,
        )
        self.assertTrue(res_clean["ok"])
        self.assertEqual({pid for pid, _ in self.killed}, {9501, 9520})

    def test_09_orphan_test_runners_detection_and_safe_cleanup(self) -> None:
        self.sample_procs.extend([
            # Stuck orphaned Node test (PPID=1, 4h old, 0% CPU) -> CAUGHT
            _make_proc(
                9601,
                1,
                "/opt/homebrew/Cellar/node/26.0.0/bin/node --test-concurrency=0 --import ./tsx/loader.mjs tests/sprint93-round188.test.ts",
                etime="04:10:00",
                mem_mb=36.0,
                cpu=0.0,
                cwd=f"{self.sf_root}/projects/products/app-clone",
            ),
            # Stuck orphaned pytest (PPID=1, 2h old, 0.1% CPU) -> CAUGHT
            _make_proc(
                9602,
                1,
                "/Volumes/WD_BLACK/System/Environments/venv/bin/pytest tests/test_api.py",
                etime="02:00:00",
                mem_mb=85.0,
                cpu=0.1,
                cwd=f"{self.sf_root}/projects/automation/feedcontrolbot",
            ),
            # Active child test under Antigravity (PPID=7000) -> PROTECTED
            _make_proc(
                7040,
                7000,
                "node --test .test-dist/tests/crawler.test.js",
                etime="01:00:00",
                mem_mb=60.0,
                cpu=0.0,
            ),
            # High-CPU orphan test -> SKIPPED (actively running)
            _make_proc(
                9603,
                1,
                "node --test tests/heavy-bench.test.ts",
                etime="01:00:00",
                mem_mb=120.0,
                cpu=45.0,
            ),
            # Fresh orphan test (<30 min) -> SKIPPED
            _make_proc(
                9604,
                1,
                "node --test tests/fresh.test.ts",
                etime="00:05:00",
                mem_mb=40.0,
                cpu=0.0,
            ),
            # Standalone dev server -> MUST NOT be classified as orphan test runner
            _make_proc(
                9605,
                1,
                "/opt/homebrew/bin/python3 tools/dashboard_server.py --host 127.0.0.1 --port 8787",
                etime="02-00:00:00",
                mem_mb=155.0,
                cpu=0.0,
            ),
        ])

        scan = self.engine.scan(force=True)
        by_id = {p["id"]: p for p in scan["proposals"]}
        ot = by_id["orphan_test_runners"]
        self.assertEqual(ot["tier"], "safe_auto")
        self.assertTrue(ot["actionable"])
        self.assertEqual({t["root_pid"] for t in ot["evidence"]}, {9601, 9602})

        res = self.engine.execute_cleanup(
            proposal_ids=["orphan_test_runners"],
            trigger="auto",
            allow_manual=False,
        )
        self.assertTrue(res["ok"])
        self.assertEqual({pid for pid, _ in self.killed}, {9601, 9602})

    def test_10_chrome_live_tracker_http_endpoints(self) -> None:
        self.sample_procs.append(
            _make_proc(
                9710,
                1,
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --headless=new --remote-debugging-port=0 --user-data-dir=/Volumes/WD_BLACK/System/Temp/sf-preview-chrome-api9710",
                etime="03:00:00",
                mem_mb=300.0,
            )
        )
        fake_cp = mock.MagicMock()
        fake_cp.host_cleanup = self.engine
        fake_cp.ensure_initialized.return_value = {"ok": True}
        csrf_hdrs = {
            "Host": "127.0.0.1:3456",
            "Origin": "http://127.0.0.1:3456",
            "X-SF-Requested-With": "SoftwareFactory",
            "Content-Type": "application/json",
        }
        with (
            mock.patch.object(dash_server, "get_control_plane", return_value=fake_cp),
            mock.patch.object(dash_server, "_load_auth_config", return_value=("", "test-secret")),
        ):
            st1, _, raw1 = _dispatch_handler(
                dash_server.DashboardHandler,
                "GET",
                "/api/chrome-profiles/processes",
                headers=csrf_hdrs,
            )
            b1 = json.loads(raw1.decode("utf-8"))
            self.assertEqual(st1, 200)
            self.assertTrue(b1["ok"])
            self.assertIn(9710, {x["root_pid"] for x in b1["live_browsers"]})
            self.assertEqual(b1["live_summary"]["orphan_count"], 1)

            st2, _, raw2 = _dispatch_handler(
                dash_server.DashboardHandler,
                "POST",
                "/api/chrome-profiles/processes/stop",
                headers=csrf_hdrs,
                body=json.dumps({"pid": 9710}).encode("utf-8"),
            )
            b2 = json.loads(raw2.decode("utf-8"))
            self.assertEqual(st2, 200)
            self.assertTrue(b2["ok"])
            self.assertEqual(b2["stopped_pid"], 9710)
            self.assertIn("overview", b2)
            self.assertEqual(self.killed, [(9710, signal.SIGTERM)])

            st3, _, raw3 = _dispatch_handler(
                dash_server.DashboardHandler,
                "POST",
                "/api/chrome-profiles/processes/stop",
                headers=csrf_hdrs,
                body=json.dumps({"pid": "not-a-pid"}).encode("utf-8"),
            )
            self.assertEqual(st3, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
