#!/usr/bin/env python3
"""Standalone regression tests for dashboard/preview_browser.py cleanup & lifecycle serialization."""

from __future__ import annotations

import contextlib
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(ROOT / "scripts"))

import chrome_profiles  # noqa: E402
import preview_browser  # noqa: E402

WD_BLACK_TEMP = Path("/Volumes/WD_BLACK/System/Temp")


def _wd_black_temp_base() -> str:
    cur = Path(tempfile.gettempdir()).resolve()
    if str(cur).startswith("/Volumes/WD_BLACK/System/Temp"):
        return str(cur)
    if WD_BLACK_TEMP.is_dir() and os.access(WD_BLACK_TEMP, os.W_OK):
        return str(WD_BLACK_TEMP)
    return str(cur)


class _FakeProc:
    def __init__(self, *, pid: int = 42424, exit_on_terminate: bool = True) -> None:
        self.pid = pid
        self.returncode: int | None = None
        self.exit_on_terminate = exit_on_terminate
        self.terminate_calls = 0
        self.kill_calls = 0

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is not None:
            return self.returncode
        raise preview_browser.subprocess.TimeoutExpired(cmd="chrome", timeout=timeout or 0.0)

    def terminate(self) -> None:
        self.terminate_calls += 1
        if self.exit_on_terminate:
            self.returncode = 0

    def kill(self) -> None:
        self.kill_calls += 1
        self.returncode = -9


class _FakeCDP:
    def __init__(
        self,
        *,
        fail_methods: dict[str, Exception] | None = None,
        close_exc: Exception | None = None,
        target_id_seq: list[str] | None = None,
        targets_list: list[dict] | None = None,
    ) -> None:
        self._alive = True
        self.fail_methods = dict(fail_methods or {})
        self.close_exc = close_exc
        self.target_id_seq = list(target_id_seq or [])
        self.targets_list = list(targets_list or [])
        self.calls: list[tuple[str, dict]] = []
        self.close_calls = 0

    def call(self, method: str, params: dict | None = None, timeout: float = 12.0) -> dict:
        payload = dict(params or {})
        self.calls.append((method, payload))
        if method in self.fail_methods:
            raise self.fail_methods[method]
        if method == "Browser.getWindowForTarget":
            return {"windowId": 1, "bounds": {"width": 1800, "height": 1000}}
        if method == "Browser.setWindowBounds":
            return {}
        if method == "Target.getTargets":
            return {"targetInfos": list(self.targets_list)}
        if method == "Target.createTarget":
            tid = self.target_id_seq.pop(0) if self.target_id_seq else "ext-tid-default"
            return {"targetId": tid}
        if method == "Target.closeTarget":
            return {"success": True}
        if method == "Extensions.triggerAction":
            return {}
        return {}

    def send_async(self, method: str, params: dict | None = None) -> None:
        self.calls.append((method, dict(params or {})))

    def close(self) -> None:
        self.close_calls += 1
        self._alive = False
        if self.close_exc is not None:
            raise self.close_exc


def _make_stub_session(
    *,
    profile_dir: Path,
    is_persistent: bool = False,
    browser_cdp: _FakeCDP | None = None,
    page_cdp: _FakeCDP | None = None,
    proc: _FakeProc | None = None,
    stderr_fh: object | None = None,
    ext_entry: dict | None = None,
) -> preview_browser.CDPBrowserSession:
    sess = preview_browser.CDPBrowserSession.__new__(preview_browser.CDPBrowserSession)
    sess.session_id = "cdp_test_sess"
    sess.owner_id = "owner-a"
    sess.task_label = "test-task"
    sess.width = 1280
    sess.height = 800
    sess.current_url = "http://127.0.0.1:3000"
    sess.title = "Test"
    sess.console_errors = []
    sess._console_lock = threading.Lock()
    sess.loaded_extensions = [ext_entry] if ext_entry is not None else []
    sess.extension_id = ext_entry["id"] if ext_entry else ""
    sess.extension_name = ext_entry["name"] if ext_entry else ""
    sess.extension_popup_url = ""
    sess.extension_warning = ""
    sess._ext_view = None
    sess.main_page_target_id = "main-page-1"
    sess.debug_port = 55555
    sess.last_activity = time.monotonic()
    sess._lock = threading.RLock()
    sess._title_refresh_lock = threading.Lock()
    sess._title_refresh_running = False
    sess._title_refresh_pending = False
    sess._frame_cond = threading.Condition()
    sess._frame_seq = 0
    sess._latest_frame = b""
    sess._last_png = b""
    sess._closed = False
    sess._stderr_fh = stderr_fh
    sess._stderr_path = None
    sess.profile_dir = profile_dir
    sess.is_persistent_profile = is_persistent
    sess._proc = proc or _FakeProc()
    sess._browser_cdp = browser_cdp if browser_cdp is not None else _FakeCDP()
    sess._page_cdp = page_cdp if page_cdp is not None else _FakeCDP()
    return sess


def _make_manager_without_bg_thread() -> preview_browser.CDPBrowserManager:
    with (
        mock.patch.object(preview_browser.threading, "Thread") as fake_thread,
        mock.patch.object(preview_browser.atexit, "register"),
    ):
        fake_thread.return_value = mock.Mock()
        return preview_browser.CDPBrowserManager()


class PreviewBrowserCleanupTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(
            prefix="sf_test_preview_cleanup_",
            dir=_wd_black_temp_base(),
        )
        self.tmp_root = Path(self._tmp.name)
        self.state_root = self.tmp_root / "chrome-state"
        self.state_root.mkdir(parents=True, exist_ok=True)
        self.profile_dir = self.tmp_root / "sf-preview-persist-alpha"
        self.profile_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _sample_ext(self, *, default_popup: str = "", side_panel: str = "") -> dict:
        return {
            "id": "ext123",
            "name": "SampleExt",
            "version": "1.0.0",
            "manifest_version": 3,
            "path": "ext",
            "abs_path": str(self.tmp_root / "ext"),
            "project": "demo",
            "default_popup": default_popup,
            "side_panel": side_panel,
            "options_page": "options.html",
            "has_action": True,
            "has_content_scripts": False,
            "popup_url": "chrome-extension://ext123/popup.html",
            "sidepanel_url": "chrome-extension://ext123/sidepanel.html",
            "options_url": "chrome-extension://ext123/options.html",
        }

    def test_ext_view_panel_ws_connect_failure_closes_created_target(self) -> None:
        browser_cdp = _FakeCDP(target_id_seq=["opt-tid-ws-fail"])
        sess = _make_stub_session(
            profile_dir=self.profile_dir,
            browser_cdp=browser_cdp,
            ext_entry=self._sample_ext(),
        )

        with mock.patch.object(
            preview_browser,
            "_CDPConnection",
            side_effect=OSError("ws handshake failed"),
        ):
            with self.assertRaisesRegex(OSError, "ws handshake failed"):
                sess.trigger_extension_action("ext123", mode="options", width=460, height=720)

        close_calls = [p for m, p in browser_cdp.calls if m == "Target.closeTarget"]
        self.assertEqual(close_calls, [{"targetId": "opt-tid-ws-fail"}])
        self.assertIsNone(sess._ext_view)

    def test_ext_view_panel_setup_failures_close_created_target_once(self) -> None:
        # (a) Fallback popup branch (created_by_us=True) failing at Page.enable
        browser_cdp_popup = _FakeCDP(target_id_seq=["popup-tid-1"])
        ext_cdp_popup = _FakeCDP(fail_methods={"Page.enable": RuntimeError("Page.enable boom")})
        sess_popup = _make_stub_session(
            profile_dir=self.profile_dir,
            browser_cdp=browser_cdp_popup,
            ext_entry=self._sample_ext(default_popup="", side_panel=""),
        )
        with mock.patch.object(preview_browser, "_CDPConnection", return_value=ext_cdp_popup):
            with self.assertRaisesRegex(RuntimeError, "Page.enable boom"):
                sess_popup.trigger_extension_action("ext123", mode="popup", width=380, height=720)

        popup_closes = [p for m, p in browser_cdp_popup.calls if m == "Target.closeTarget"]
        self.assertEqual(popup_closes, [{"targetId": "popup-tid-1"}])
        self.assertGreaterEqual(ext_cdp_popup.close_calls, 1)

        # (b) Options branch (created_by_us=True) failing at Emulation.setDeviceMetricsOverride
        browser_cdp_emu = _FakeCDP(target_id_seq=["opt-tid-emu"])
        ext_cdp_emu = _FakeCDP(
            fail_methods={"Emulation.setDeviceMetricsOverride": RuntimeError("Emulation boom")}
        )
        sess_emu = _make_stub_session(
            profile_dir=self.profile_dir,
            browser_cdp=browser_cdp_emu,
            ext_entry=self._sample_ext(),
        )
        with mock.patch.object(preview_browser, "_CDPConnection", return_value=ext_cdp_emu):
            with self.assertRaisesRegex(RuntimeError, "Emulation boom"):
                sess_emu.trigger_extension_action("ext123", mode="options", width=460, height=720)

        emu_closes = [p for m, p in browser_cdp_emu.calls if m == "Target.closeTarget"]
        self.assertEqual(emu_closes, [{"targetId": "opt-tid-emu"}])
        self.assertGreaterEqual(ext_cdp_emu.close_calls, 1)

        # (c) Native chosen_target (created_by_us=False) must NOT call Target.closeTarget on failure
        native_targets = [
            {
                "targetId": "native-sp-1",
                "type": "page",
                "url": "chrome-extension://ext123/sidepanel.html",
            }
        ]
        browser_cdp_native = _FakeCDP(
            targets_list=[
                {"targetId": "tab-main-1", "type": "tab", "url": "http://127.0.0.1:3000"},
                *native_targets,
            ]
        )
        ext_cdp_native = _FakeCDP(fail_methods={"Page.enable": RuntimeError("native page fail")})
        sess_native = _make_stub_session(
            profile_dir=self.profile_dir,
            browser_cdp=browser_cdp_native,
            ext_entry=self._sample_ext(side_panel="sidepanel.html"),
        )
        with (
            mock.patch.object(preview_browser, "_CDPConnection", return_value=ext_cdp_native),
            mock.patch.object(
                sess_native,
                "_list_extension_page_targets",
                side_effect=[[], native_targets],
            ),
            mock.patch.object(preview_browser.time, "sleep"),
        ):
            with self.assertRaisesRegex(RuntimeError, "native page fail"):
                sess_native.trigger_extension_action("ext123", mode="sidepanel", width=380, height=720)

        native_closes = [p for m, p in browser_cdp_native.calls if m == "Target.closeTarget"]
        self.assertEqual(native_closes, [])

        # (d) Calling close() twice on a created_by_us=True panel invokes Target.closeTarget at most once
        browser_cdp_dup = _FakeCDP(target_id_seq=["opt-tid-dup"])
        ext_cdp_dup = _FakeCDP()
        sess_dup = _make_stub_session(
            profile_dir=self.profile_dir,
            browser_cdp=browser_cdp_dup,
            ext_entry=self._sample_ext(),
        )
        with mock.patch.object(preview_browser, "_CDPConnection", return_value=ext_cdp_dup):
            sess_dup.trigger_extension_action("ext123", mode="options", width=460, height=720)
        self.assertIsNotNone(sess_dup._ext_view)
        sess_dup._ext_view.close(browser_cdp_dup)
        sess_dup._ext_view.close(browser_cdp_dup)
        dup_closes = [p for m, p in browser_cdp_dup.calls if m == "Target.closeTarget"]
        self.assertEqual(dup_closes, [{"targetId": "opt-tid-dup"}])

    def test_persistent_close_and_concurrent_reopen_serialized(self) -> None:
        helpers_alive = {"value": True}
        in_helper_wait = threading.Event()
        lock_waits: list[float] = []
        orig_lifecycle_lock = chrome_profiles.lifecycle_lock

        @contextlib.contextmanager
        def _recording_lock(name: str, *, state_root: Path | None = None, wait_timeout: float = 45.0):
            lock_waits.append(wait_timeout)
            with orig_lifecycle_lock(name, state_root=self.state_root, wait_timeout=wait_timeout):
                yield

        def _fake_find_procs(profile_dir: Path, include_helpers: bool = True) -> list[int]:
            return [99991] if helpers_alive["value"] else []

        def _fake_wait_helpers(profile_dir: Path, timeout: float = 3.0, poll_interval: float = 0.15) -> bool:
            in_helper_wait.set()
            time.sleep(0.25)
            helpers_alive["value"] = False
            return True

        def _fake_launch(self_sess: preview_browser.CDPBrowserSession, args, env, *, mock_keychain: bool) -> None:
            self_sess._proc = _FakeProc(pid=55501)
            (self_sess.profile_dir / "DevToolsActivePort").write_text("55501\n/devtools/browser/test\n", encoding="utf-8")

        old_sess = _make_stub_session(
            profile_dir=self.profile_dir,
            is_persistent=True,
            browser_cdp=_FakeCDP(),
            page_cdp=_FakeCDP(),
            proc=_FakeProc(pid=55500),
        )

        reopen_errors: list[BaseException] = []
        reopen_box: list[preview_browser.CDPBrowserSession] = []

        with (
            mock.patch.object(chrome_profiles, "lifecycle_lock", side_effect=_recording_lock),
            mock.patch.object(chrome_profiles, "find_profile_processes", side_effect=_fake_find_procs),
            mock.patch.object(chrome_profiles, "_wait_for_helpers_exit", side_effect=_fake_wait_helpers),
            mock.patch.object(chrome_profiles, "_terminate_macos_app", return_value=False),
            mock.patch.object(chrome_profiles, "_owns_listener", return_value=True),
            mock.patch.object(chrome_profiles, "DEFAULT_COOKIE_FLUSH_SETTLE", 0.0),
            mock.patch.object(preview_browser, "find_chrome_binary", return_value="/fake/chrome"),
            mock.patch.object(
                preview_browser,
                "_ensure_wd_black_profile_dir",
                return_value=(self.profile_dir, True),
            ),
            mock.patch.object(preview_browser.CDPBrowserSession, "_launch", autospec=True, side_effect=_fake_launch),
            mock.patch.object(
                preview_browser.CDPBrowserSession,
                "_discover_page_ws_url",
                return_value=("ws://127.0.0.1:55501/devtools/page/p1", "p1"),
            ),
            mock.patch.object(preview_browser, "_CDPConnection", side_effect=lambda *a, **kw: _FakeCDP()),
        ):
            t_close = threading.Thread(target=old_sess.close, daemon=True)

            def _reopen() -> None:
                try:
                    assert in_helper_wait.wait(timeout=3.0), "close() did not reach helper wait"
                    new_sess = preview_browser.CDPBrowserSession(
                        url="http://127.0.0.1:3000",
                        persistent_profile_key="alpha",
                    )
                    reopen_box.append(new_sess)
                except BaseException as exc:
                    reopen_errors.append(exc)

            t_reopen = threading.Thread(target=_reopen, daemon=True)
            t_close.start()
            t_reopen.start()
            t_close.join(timeout=5.0)
            t_reopen.join(timeout=5.0)

        self.assertFalse(t_close.is_alive())
        self.assertFalse(t_reopen.is_alive())
        self.assertEqual(reopen_errors, [], f"Concurrent persistent reopen failed: {reopen_errors!r}")
        self.assertEqual(len(reopen_box), 1)
        self.assertFalse(helpers_alive["value"])
        self.assertIn(45.0, lock_waits)
        self.assertIn(60.0, lock_waits)

    def test_manager_reaper_and_get_session_serialize_persistent_teardown(self) -> None:
        # (a) Reaper loop vs concurrent start_session()
        mgr = _make_manager_without_bg_thread()
        helpers_alive = {"value": True}
        reap_close_entered = threading.Event()

        old_sess = _make_stub_session(
            profile_dir=self.profile_dir,
            is_persistent=True,
            proc=_FakeProc(pid=60001),
        )
        old_sess.last_activity = time.monotonic() - (mgr.IDLE_TIMEOUT_SECONDS + 10.0)
        mgr._session = old_sess

        orig_close = old_sess.close

        def _slow_reap_close() -> None:
            # Delay BEFORE entering chrome_profiles.lifecycle_lock to expose unlocked manager teardown gaps
            reap_close_entered.set()
            threading.Event().wait(0.2)
            helpers_alive["value"] = False
            orig_close()

        old_sess.close = _slow_reap_close  # type: ignore[method-assign]

        class _StopLoop(BaseException):
            pass

        real_sleep = time.sleep
        sleep_calls = {"n": 0}

        def _one_tick_sleep(secs: float) -> None:
            if secs == 30.0:
                sleep_calls["n"] += 1
                if sleep_calls["n"] > 1:
                    raise _StopLoop()
                return
            real_sleep(secs)

        def _fake_launch(self_sess: preview_browser.CDPBrowserSession, args, env, *, mock_keychain: bool) -> None:
            self_sess._proc = _FakeProc(pid=60002)
            (self_sess.profile_dir / "DevToolsActivePort").write_text("60002\n/devtools/browser/t2\n", encoding="utf-8")

        start_errors: list[BaseException] = []
        start_results: list[dict] = []

        with (
            mock.patch.object(chrome_profiles, "runtime_state_dir", return_value=self.state_root),
            mock.patch.object(
                chrome_profiles,
                "find_profile_processes",
                side_effect=lambda *a, **kw: [60001] if helpers_alive["value"] else [],
            ),
            mock.patch.object(chrome_profiles, "_wait_for_helpers_exit", return_value=True),
            mock.patch.object(chrome_profiles, "_terminate_macos_app", return_value=False),
            mock.patch.object(chrome_profiles, "_owns_listener", return_value=True),
            mock.patch.object(chrome_profiles, "DEFAULT_COOKIE_FLUSH_SETTLE", 0.0),
            mock.patch.object(preview_browser, "find_chrome_binary", return_value="/fake/chrome"),
            mock.patch.object(
                preview_browser,
                "_ensure_wd_black_profile_dir",
                return_value=(self.profile_dir, True),
            ),
            mock.patch.object(preview_browser.CDPBrowserSession, "_launch", autospec=True, side_effect=_fake_launch),
            mock.patch.object(
                preview_browser.CDPBrowserSession,
                "_discover_page_ws_url",
                return_value=("ws://127.0.0.1:60002/devtools/page/p2", "p2"),
            ),
            mock.patch.object(preview_browser, "_CDPConnection", side_effect=lambda *a, **kw: _FakeCDP()),
        ):
            def _run_reaper() -> None:
                with mock.patch.object(preview_browser.time, "sleep", side_effect=_one_tick_sleep):
                    try:
                        mgr._reaper_loop()
                    except _StopLoop:
                        pass

            def _run_start() -> None:
                try:
                    assert reap_close_entered.wait(timeout=3.0)
                    res = mgr.start_session(
                        url="http://127.0.0.1:3000",
                        persistent_profile_key="alpha",
                        owner_id="owner-b",
                    )
                    start_results.append(res)
                except BaseException as exc:
                    start_errors.append(exc)

            t_reap = threading.Thread(target=_run_reaper, daemon=True)
            t_start = threading.Thread(target=_run_start, daemon=True)
            t_reap.start()
            t_start.start()
            t_reap.join(timeout=5.0)
            t_start.join(timeout=5.0)

        self.assertEqual(start_errors, [], f"start_session raced reaper close: {start_errors!r}")
        self.assertEqual(len(start_results), 1)
        self.assertTrue(start_results[0]["running"])

        # (b) get_session() dead-session reap vs concurrent start_session()
        mgr2 = _make_manager_without_bg_thread()
        helpers_alive2 = {"value": True}
        get_close_entered = threading.Event()
        dead_proc = _FakeProc(pid=60010)
        dead_proc.returncode = 1
        dead_sess = _make_stub_session(
            profile_dir=self.profile_dir,
            is_persistent=True,
            proc=dead_proc,
        )
        mgr2._session = dead_sess
        orig_dead_close = dead_sess.close

        def _slow_dead_close() -> None:
            get_close_entered.set()
            time.sleep(0.2)
            helpers_alive2["value"] = False
            orig_dead_close()

        dead_sess.close = _slow_dead_close  # type: ignore[method-assign]

        start_errors2: list[BaseException] = []
        get_results2: list[object] = []

        with (
            mock.patch.object(chrome_profiles, "runtime_state_dir", return_value=self.state_root),
            mock.patch.object(
                chrome_profiles,
                "find_profile_processes",
                side_effect=lambda *a, **kw: [60010] if helpers_alive2["value"] else [],
            ),
            mock.patch.object(chrome_profiles, "_wait_for_helpers_exit", return_value=True),
            mock.patch.object(chrome_profiles, "_terminate_macos_app", return_value=False),
            mock.patch.object(chrome_profiles, "_owns_listener", return_value=True),
            mock.patch.object(chrome_profiles, "DEFAULT_COOKIE_FLUSH_SETTLE", 0.0),
            mock.patch.object(preview_browser, "find_chrome_binary", return_value="/fake/chrome"),
            mock.patch.object(
                preview_browser,
                "_ensure_wd_black_profile_dir",
                return_value=(self.profile_dir, True),
            ),
            mock.patch.object(preview_browser.CDPBrowserSession, "_launch", autospec=True, side_effect=_fake_launch),
            mock.patch.object(
                preview_browser.CDPBrowserSession,
                "_discover_page_ws_url",
                return_value=("ws://127.0.0.1:60002/devtools/page/p3", "p3"),
            ),
            mock.patch.object(preview_browser, "_CDPConnection", side_effect=lambda *a, **kw: _FakeCDP()),
        ):
            def _run_get() -> None:
                get_results2.append(mgr2.get_session())

            def _run_start2() -> None:
                try:
                    assert get_close_entered.wait(timeout=3.0)
                    mgr2.start_session(
                        url="http://127.0.0.1:3000",
                        persistent_profile_key="alpha",
                        owner_id="owner-c",
                    )
                except BaseException as exc:
                    start_errors2.append(exc)

            t_get = threading.Thread(target=_run_get, daemon=True)
            t_start2 = threading.Thread(target=_run_start2, daemon=True)
            t_get.start()
            t_start2.start()
            t_get.join(timeout=5.0)
            t_start2.join(timeout=5.0)

        self.assertEqual(get_results2, [None])
        self.assertEqual(start_errors2, [], f"start_session raced get_session dead reap: {start_errors2!r}")

        # (c) Healthy or empty get_session() must NOT block on _lifecycle_lock
        mgr3 = _make_manager_without_bg_thread()
        with mgr3._lifecycle_lock:
            done_empty = threading.Event()
            res_empty: list[object] = []

            def _read_empty() -> None:
                res_empty.append(mgr3.get_session())
                done_empty.set()

            t_e = threading.Thread(target=_read_empty, daemon=True)
            t_e.start()
            self.assertTrue(done_empty.wait(timeout=0.5), "Empty get_session() blocked on _lifecycle_lock")
            self.assertEqual(res_empty, [None])

            live_sess = _make_stub_session(profile_dir=self.profile_dir, is_persistent=True)
            mgr3._session = live_sess
            done_live = threading.Event()
            res_live: list[object] = []

            def _read_live() -> None:
                res_live.append(mgr3.get_session())
                done_live.set()

            t_l = threading.Thread(target=_read_live, daemon=True)
            t_l.start()
            self.assertTrue(done_live.wait(timeout=0.5), "Healthy get_session() blocked on _lifecycle_lock")
            self.assertEqual(res_live, [live_sess])

    def test_persistent_close_lock_failure_still_cleans_up_proc_and_fds(self) -> None:
        for lock_err in (
            chrome_profiles.ProfileLockError("Chrome profile is busy"),
            OSError("lock directory unavailable"),
        ):
            with self.subTest(lock_err=type(lock_err).__name__):
                stderr_path = self.tmp_root / f"stderr-{type(lock_err).__name__}.log"
                stderr_fh = stderr_path.open("wb")
                proc = _FakeProc(pid=70001, exit_on_terminate=True)
                browser_cdp = _FakeCDP(close_exc=OSError("socket already reset"))
                sess = _make_stub_session(
                    profile_dir=self.profile_dir,
                    is_persistent=True,
                    browser_cdp=browser_cdp,
                    proc=proc,
                    stderr_fh=stderr_fh,
                )

                @contextlib.contextmanager
                def _failing_lock(*args, **kwargs):
                    raise lock_err
                    yield  # pragma: no cover

                try:
                    with (
                        mock.patch.object(chrome_profiles, "lifecycle_lock", side_effect=_failing_lock),
                        mock.patch.object(chrome_profiles, "_terminate_macos_app", return_value=False),
                        mock.patch.object(chrome_profiles, "DEFAULT_COOKIE_FLUSH_SETTLE", 0.0),
                    ):
                        caught_err: BaseException | None = None
                        try:
                            sess.close()
                        except BaseException as exc:
                            caught_err = exc

                    self.assertIsInstance(
                        caught_err,
                        type(lock_err),
                        f"Expected {type(lock_err).__name__}, got {type(caught_err).__name__}: {caught_err}",
                    )
                    self.assertIn(str(lock_err), str(caught_err))
                    self.assertEqual(proc.poll(), 0, "Chrome process was orphaned after lifecycle_lock failure")
                    self.assertGreaterEqual(proc.terminate_calls, 1)
                    self.assertEqual(browser_cdp.close_calls, 1)
                    self.assertTrue(stderr_fh.closed, "stderr file handle was leaked after lifecycle_lock failure")
                    self.assertIsNone(sess._stderr_fh)
                finally:
                    if not stderr_fh.closed:
                        stderr_fh.close()

    def test_startup_timeout_preserved_when_close_raises_incomplete_shutdown(self) -> None:
        def _fake_launch(self_sess: preview_browser.CDPBrowserSession, args, env, *, mock_keychain: bool) -> None:
            self_sess._proc = _FakeProc(pid=80001, exit_on_terminate=True)

        with (
            mock.patch.object(chrome_profiles, "runtime_state_dir", return_value=self.state_root),
            mock.patch.object(chrome_profiles, "find_profile_processes", return_value=[]),
            mock.patch.object(chrome_profiles, "_wait_for_helpers_exit", return_value=False),
            mock.patch.object(chrome_profiles, "_terminate_macos_app", return_value=False),
            mock.patch.object(chrome_profiles, "DEFAULT_COOKIE_FLUSH_SETTLE", 0.0),
            mock.patch.object(preview_browser, "find_chrome_binary", return_value="/fake/chrome"),
            mock.patch.object(
                preview_browser,
                "_ensure_wd_black_profile_dir",
                return_value=(self.profile_dir, True),
            ),
            mock.patch.object(preview_browser.CDPBrowserSession, "_launch", autospec=True, side_effect=_fake_launch),
            mock.patch.object(
                preview_browser.CDPBrowserSession,
                "_wait_for_devtools_port",
                side_effect=TimeoutError("Timed out waiting for Chrome DevToolsActivePort"),
            ),
        ):
            caught: BaseException | None = None
            try:
                preview_browser.CDPBrowserSession(
                    url="http://127.0.0.1:3000",
                    persistent_profile_key="timeout-case",
                )
            except BaseException as exc:
                caught = exc

        self.assertIsInstance(
            caught,
            TimeoutError,
            f"Expected root TimeoutError, got {type(caught).__name__}: {caught}",
        )
        self.assertIn("Timed out waiting for Chrome DevToolsActivePort", str(caught))
        if hasattr(caught, "__notes__"):
            notes_text = "\n".join(getattr(caught, "__notes__", []))
            self.assertIn("Chrome preview shutdown is incomplete. Profile kept intact.", notes_text)


if __name__ == "__main__":
    unittest.main()
