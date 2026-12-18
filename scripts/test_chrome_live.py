"""Opt-in, loopback-only Chrome lifecycle tests on a disposable WD_BLACK profile."""

from __future__ import annotations

import os
import shutil
import socket
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / p) for p in ("scripts", "dashboard", "shared/libs/web-qa", "shared/libs/chrome-manager")]

import chrome_profiles as cp
import preview_browser as preview
from chrome_session import ManagedChromeSession
from control_plane.mission_playbooks import mission_capture_lease
from web_qa.cdp_driver import ChromeTabDriver


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Cache-Control", "no-store")
        if self.path == "/set":
            self.send_header("Set-Cookie", "sf_fixture=1; Path=/; HttpOnly; SameSite=Strict; Max-Age=120")
        self.end_headers()
        ok = "sf_fixture=1" in self.headers.get("Cookie", "")
        self.wfile.write(b"<title>present</title>" if ok else b"<title>missing</title>")


@unittest.skipUnless(os.environ.get("SF_CHROME_LIVE") == "1", "set SF_CHROME_LIVE=1 for disposable Chrome")
class ChromeLiveTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(preview.WD_BLACK_SYSTEM.is_dir())
        self.root = Path(tempfile.mkdtemp(prefix="sf-live-", dir=preview.WD_BLACK_PROFILES))
        self.addCleanup(self.cleanup_profile)
        state = self.enterContext(tempfile.TemporaryDirectory(dir=preview.WD_BLACK_TEMP))
        self.enterContext(mock.patch.dict(os.environ, {"SF_CHROME_STATE_DIR": state}))
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        (self.root / "factory.yaml").write_text(
            "shared:\n  chrome_profiles:\n    default_profile: fixture\n    profiles:\n"
            f"      fixture:\n        debug_port: {self.port}\n"
        )
        self.profile = cp.resolve_profile_dir(self.root)
        original = cp.build_chrome_args

        def headless(*args, **kwargs):
            return ["--headless=new", "--disable-background-networking", "--disable-sync",
                    "--no-proxy-server", *original(*args, **kwargs)]

        self.enterContext(mock.patch.object(cp, "build_chrome_args", headless))
        self.enterContext(mock.patch.dict(os.environ, {"CHROME_BIN": cp.DEFAULT_CHROME_BIN}))

    def cleanup_profile(self):
        if hasattr(self, "profile"):
            self.assertFalse(cp.find_profile_processes(self.profile, include_helpers=True))
        shutil.rmtree(self.root)

    def test_cookie_and_local_storage_survive_real_restart(self):
        site = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Fixture))
        thread = threading.Thread(target=site.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(site.shutdown)
        url = f"http://127.0.0.1:{site.server_port}"
        for visit in range(2):
            with ChromeTabDriver(sf_root=self.root) as driver:
                driver.goto(url + ("/set" if visit == 0 else "/check"))
                if visit == 0:
                    driver.eval_js("localStorage.setItem('sf_fixture', '1')")
                else:
                    self.assertEqual(driver.eval_js("document.title"), "present")
                    self.assertTrue(driver.eval_js("localStorage.getItem('sf_fixture') === '1'"))
            self.assertEqual(cp._read_profile_exit_type(self.profile), "Normal")
            self.assertFalse(cp._has_lock_files(self.profile))
            self.assertFalse(cp.has_active_profile_leases("fixture"))
            self.assertFalse(cp.find_profile_processes(self.profile, include_helpers=True))

    def test_concurrent_ownership_and_manual_open(self):
        with ManagedChromeSession(sf_root=self.root) as first:
            one = first.acquire_task_target(allow_reuse_idle_tab=True)
            self.assertIsNotNone(one["window_id"])
            with ManagedChromeSession(sf_root=self.root) as second:
                two = second.acquire_task_target()
                self.assertEqual(first.browser_pid, second.browser_pid)
                self.assertIsNotNone(two["window_id"])
                self.assertNotEqual(one["window_id"], two["window_id"])
                with self.assertRaises(cp.ProfileLockError):
                    cp.close_profile(self.root)
            manual = cp.open_profile(self.root, wait_ready=True, new_window_if_running="if_busy")
            self.assertTrue(manual["opened_new_window"])
        try:
            self.assertTrue(cp._owns_listener(first.browser_pid, self.port))
            self.assertIn(manual["target_id"], [item["id"] for item in cp.list_cdp_targets(self.port)])
        finally:
            result = cp.close_profile(self.root, expected_pid=first.browser_pid)
            self.assertEqual(result["method"], "cdp_browser_close")
            self.assertTrue(result["ok"])
            self.assertFalse(result["normalized_exit_type"])

    def test_racing_workers_launch_once_and_capture_uses_verified_port(self):
        barrier = threading.Barrier(2, timeout=20)
        def worker():
            barrier.wait()
            with ManagedChromeSession(sf_root=self.root) as session:
                barrier.wait()
                target = session.acquire_task_target()
                barrier.wait()
                return session.browser_pid, session.owned, target["window_id"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(worker) for _ in range(2)]
            first, second = [job.result() for job in jobs]
        self.assertEqual(first[0], second[0])
        self.assertNotEqual(first[1], second[1])
        self.assertNotEqual(first[2], second[2])
        self.assertFalse(cp.find_profile_processes(self.profile, include_helpers=True))
        launched = cp.open_profile(self.root, wait_ready=True)
        try:
            with mission_capture_lease(self.root, "fixture", self.port + 1) as actual:
                self.assertEqual(actual, self.port)
                with self.assertRaises(cp.ProfileLockError):
                    cp.close_profile(self.root)
        finally:
            self.assertTrue(cp.close_profile(self.root, expected_pid=launched["pid"])["ok"])

    def test_private_tab_cannot_become_next_persistent_target(self):
        with ChromeTabDriver(sf_root=self.root, fresh_context=True, keep_open=True) as private:
            private_id = private._target_id
            pid = private._chrome_session.browser_pid
        try:
            with ChromeTabDriver(sf_root=self.root) as public:
                self.assertNotEqual(private_id, public._target_id)
                self.assertIn(private_id, [row["id"] for row in public.list_targets()])
        finally:
            result = cp.close_profile(self.root, expected_pid=pid)
            self.assertTrue(result["graceful"])

    def test_preview_closes_cleanly(self):
        with mock.patch.object(preview, "WD_BLACK_PROFILES", self.root):
            for key in ("", "private-fixture"):
                sess = preview.CDPBrowserSession(url="about:blank", persistent_profile_key=key)
                self.profile = sess.profile_dir
                try:
                    self.assertTrue(sess.is_alive())
                    self.assertEqual(sess._page_cdp.call("Runtime.evaluate", {"expression": "1+1"})["result"]["value"], 2)
                finally:
                    sess.close()
                self.assertEqual(sess._proc.returncode, 0)
                if key:
                    self.assertEqual(cp._read_profile_exit_type(self.profile), "Normal")
                else:
                    self.assertFalse(self.profile.exists())


if __name__ == "__main__":
    unittest.main()
