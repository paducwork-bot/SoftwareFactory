#!/usr/bin/env python3
"""
SoftwareFactory Reusable Chrome Session, Pacing & Lock Manager
==============================================================
Drop-in zero-dependency Python helper for any SoftwareFactory project using
either the shared profile (`shared`, configured in `factory.yaml`) or a dedicated profile created
via `sf chrome create <name>`.

Guarantees enforced out-of-the-box:
  1. Single canonical launch flags (`--profile-directory=Default`, `--use-mock-keychain`).
  2. Multi-task / multi-project concurrency on a shared profile via short lifecycle
     mutex + per-session lease & idle-window pool (`ProfileLeaseRegistry`), so 2+
     concurrent tasks on 1 Chrome profile (1 macOS Dock icon) never share the same
     window, while sequential tasks reuse the finished task's idle window and a
     single session never spawns extra windows for its own tabs.
  3. Automatic window isolation ONLY when needed:
     - Same session opening multiple tabs -> stays in that session's single window.
     - Previous task already finished (idle window available) -> reuses the idle
       window/tab instead of spawning new windows.
     - 2+ tasks running concurrently -> splits into separate windows (`newWindow: true`).
  4. Cookie-flush settle delay (`cookie_flush_settle_seconds`) + graceful shutdown
     (`CDP Browser.close` -> macOS AppKit terminate -> `SIGTERM` main PID only) +
     restart cooldown (`restart_cooldown_seconds`) ONLY once the last active lease exits.
  5. Jittered human-like pacing (`PacingController`), chunk pauses, and automatic
     risk circuit breaker (`RiskCircuitOpenError`) on repeated 429/auth challenges.
"""

from __future__ import annotations

import contextlib
import json
import os
import random
import re
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

_SF_SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"
if str(_SF_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SF_SCRIPTS))

import chrome_profiles as cp  # noqa: E402


ProfileLockError = cp.ProfileLockError


class RiskCircuitOpenError(RuntimeError):
    """Raised when consecutive risk/rate-limit/login failures trip the circuit breaker."""

    def __init__(self, message: str, *, cooldown_seconds: float, failures: int, last_reason: str = ""):
        super().__init__(message)
        self.cooldown_seconds = cooldown_seconds
        self.failures = failures
        self.last_reason = last_reason


@dataclass(frozen=True)
class ProfileLifecyclePolicy:
    keychain_mode: str = "mock"
    profile_directory: str = "Default"
    cookie_flush_settle_seconds: float = 3.0
    graceful_close_timeout_seconds: float = 15.0
    sigterm_timeout_seconds: float = 10.0
    restart_cooldown_seconds: float = 2.5
    request_delay_min_seconds: float = 1.5
    request_delay_max_seconds: float = 3.5
    target_delay_min_seconds: float = 3.0
    target_delay_max_seconds: float = 7.0
    chunk_size: int = 20
    chunk_pause_min_seconds: float = 20.0
    chunk_pause_max_seconds: float = 30.0
    risk_failure_threshold: int = 3
    risk_cooldown_seconds: float = 900.0

    @classmethod
    def from_factory(cls, sf_root: Path | None = None) -> "ProfileLifecyclePolicy":
        root = cp.get_sf_root(sf_root)
        raw = cp.parse_chrome_profiles_manifest(root).get("lifecycle_policy", {})
        return cls(
            keychain_mode=str(raw.get("keychain_mode", "mock")),
            profile_directory=str(raw.get("profile_directory", "Default")),
            cookie_flush_settle_seconds=float(raw.get("cookie_flush_settle_seconds", 3.0)),
            graceful_close_timeout_seconds=float(raw.get("graceful_close_timeout_seconds", 15.0)),
            sigterm_timeout_seconds=float(raw.get("sigterm_timeout_seconds", 10.0)),
            restart_cooldown_seconds=float(raw.get("restart_cooldown_seconds", 2.5)),
            request_delay_min_seconds=float(raw.get("request_delay_min_seconds", 1.5)),
            request_delay_max_seconds=float(raw.get("request_delay_max_seconds", 3.5)),
            target_delay_min_seconds=float(raw.get("target_delay_min_seconds", 3.0)),
            target_delay_max_seconds=float(raw.get("target_delay_max_seconds", 7.0)),
            chunk_size=int(raw.get("chunk_size", 20)),
            chunk_pause_min_seconds=float(raw.get("chunk_pause_min_seconds", 20.0)),
            chunk_pause_max_seconds=float(raw.get("chunk_pause_max_seconds", 30.0)),
            risk_failure_threshold=int(raw.get("risk_failure_threshold", 3)),
            risk_cooldown_seconds=float(raw.get("risk_cooldown_seconds", 900.0)),
        )


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class ProfileLock:
    """Atomic cross-process lock for a Chrome profile on WD_BLACK temp state dir."""

    def __init__(
        self,
        profile_name: str,
        *,
        lock_root: Path | None = None,
        wait_timeout: float = 30.0,
        poll_interval: float = 0.25,
        stale_without_pid_seconds: float = 60.0,
    ):
        safe_name = re.sub(r"[^A-Za-z0-9_-]+", "_", profile_name.strip() or "shared")
        base = lock_root or (cp.runtime_state_dir() / "locks")
        base.mkdir(parents=True, exist_ok=True)
        self.profile_name = profile_name
        self.lock_dir = base / f"{safe_name}.lock"
        self.pid_file = self.lock_dir / "pid"
        self.wait_timeout = max(0.0, float(wait_timeout))
        self.poll_interval = max(0.05, float(poll_interval))
        self.stale_without_pid_seconds = max(5.0, float(stale_without_pid_seconds))
        self._acquired = False

    def _try_clear_stale(self) -> bool:
        if not self.lock_dir.exists():
            return False
        if self.pid_file.is_file():
            try:
                holder_pid = int(self.pid_file.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                holder_pid = -1
            if holder_pid > 0 and _pid_is_alive(holder_pid):
                return False
        else:
            try:
                age = time.time() - self.lock_dir.stat().st_mtime
            except OSError:
                return False
            if age < self.stale_without_pid_seconds:
                return False

        try:
            self.pid_file.unlink(missing_ok=True)
            self.lock_dir.rmdir()
            return True
        except OSError:
            return False

    def acquire(self) -> bool:
        deadline = time.monotonic() + self.wait_timeout
        while True:
            try:
                os.mkdir(self.lock_dir)
                self.pid_file.write_text(f"{os.getpid()}\n", encoding="utf-8")
                self._acquired = True
                return True
            except FileExistsError:
                if self._try_clear_stale():
                    continue
                if time.monotonic() >= deadline:
                    raise ProfileLockError(
                        f"Chrome profile '{self.profile_name}' is busy (lock held at {self.lock_dir})"
                    )
                time.sleep(self.poll_interval)

    def release(self) -> None:
        if not self._acquired:
            return
        try:
            self.pid_file.unlink(missing_ok=True)
            self.lock_dir.rmdir()
        except OSError:
            pass
        self._acquired = False

    def __enter__(self) -> "ProfileLock":
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


class ProfileLeaseRegistry:
    """
    Cross-process refcounted session leases for a Chrome profile on WD_BLACK state dir.

    Allows multiple projects or tasks to share a single Chrome profile process (1 Dock icon)
    with separate windows (`newWindow: true`) while coordinating launch/shutdown safely via
    a brief lifecycle mutex so Chrome is only shut down when the LAST active lease exits.
    """

    def __init__(
        self,
        profile_name: str,
        *,
        state_root: Path | None = None,
        wait_timeout: float = 30.0,
    ):
        safe_name = re.sub(r"[^A-Za-z0-9_-]+", "_", profile_name.strip() or "shared")
        base = state_root or cp.runtime_state_dir()
        self.profile_name = profile_name
        self.safe_name = safe_name
        self.leases_dir = base / "leases" / safe_name
        self.leases_dir.mkdir(parents=True, exist_ok=True)
        self.lifecycle_file = self.leases_dir / "_lifecycle.json"
        self.state_root = base
        self.wait_timeout = wait_timeout

    @property
    def lifecycle_lock(self):
        return cp.lifecycle_lock(self.safe_name, state_root=self.state_root, wait_timeout=self.wait_timeout)

    def _lease_path(self, session_id: str) -> Path:
        safe_sid = re.sub(r"[^A-Za-z0-9_-]+", "_", session_id.strip() or "session")
        return self.leases_dir / f"lease-{safe_sid}.json"

    @staticmethod
    def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{time.time_ns()}")
        tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, path)

    @staticmethod
    def _read_json(path: Path) -> dict[str, Any] | None:
        try:
            if not path.is_file():
                return None
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def prune_stale(self) -> list[dict[str, Any]]:
        """Remove lease files whose owner PID is no longer alive and return active leases."""
        return cp.active_profile_leases(self.profile_name, state_root=self.state_root, prune=True)

    def list_active(self) -> list[dict[str, Any]]:
        return self.prune_stale()

    def other_active_leases(self, exclude_session_id: str) -> list[dict[str, Any]]:
        return [
            item
            for item in self.prune_stale()
            if str(item.get("session_id") or "") != exclude_session_id
        ]

    def busy_window_ids(self, exclude_session_id: str) -> set[int]:
        busy: set[int] = set()
        for item in self.other_active_leases(exclude_session_id):
            wid = item.get("window_id")
            if wid is not None:
                try:
                    busy.add(int(wid))
                except (TypeError, ValueError):
                    pass
        return busy

    def _get_idle_windows(self, lc: dict[str, Any]) -> list[dict[str, Any]]:
        raw = lc.get("idle_windows")
        if not isinstance(raw, list):
            return []
        return [dict(item) for item in raw if isinstance(item, dict)]

    def pop_idle_window(
        self,
        *,
        busy_window_ids: set[int],
        live_target_ids: set[str] | None = None,
    ) -> dict[str, Any] | None:
        """Claim an idle reusable window not held by any running task (caller holds `lifecycle_lock`)."""
        lc = self._read_json(self.lifecycle_file) or {}
        idle = self._get_idle_windows(lc)
        if not idle:
            return None

        kept: list[dict[str, Any]] = []
        chosen: dict[str, Any] | None = None
        # Inspect most-recently-released idle windows first
        for entry in reversed(idle):
            tid = str(entry.get("target_id") or "")
            raw_wid = entry.get("window_id")
            wid: int | None = None
            if raw_wid is not None:
                try:
                    wid = int(raw_wid)
                except (TypeError, ValueError):
                    wid = None
            # Prune entries whose target no longer exists in live Chrome
            if live_target_ids is not None and (not tid or tid not in live_target_ids):
                continue
            if chosen is None and (wid is None or wid not in busy_window_ids):
                chosen = {"window_id": wid, "target_id": tid, "reusable_tab": bool(entry.get("reusable_tab", True))}
                continue
            kept.append(entry)
        kept.reverse()

        if kept != idle:
            lc["idle_windows"] = kept[-16:]
            self._write_json_atomic(self.lifecycle_file, lc)
        return chosen

    def update_lease_window(
        self,
        session_id: str,
        *,
        window_id: int | None = None,
        target_id: str = "",
    ) -> None:
        """Record or clear the active window/target owned by `session_id` (caller holds `lifecycle_lock`)."""
        lp = self._lease_path(session_id)
        data = self._read_json(lp)
        if data is None:
            return
        data["window_id"] = int(window_id) if window_id is not None else None
        data["target_id"] = str(target_id or "")
        self._write_json_atomic(lp, data)

        if window_id is not None or target_id:
            lc = self._read_json(self.lifecycle_file) or {}
            idle = self._get_idle_windows(lc)
            if idle:
                filtered = [
                    e
                    for e in idle
                    if not (
                        (window_id is not None and e.get("window_id") == int(window_id))
                        or (target_id and str(e.get("target_id") or "") == target_id)
                    )
                ]
                if len(filtered) != len(idle):
                    lc["idle_windows"] = filtered
                    self._write_json_atomic(self.lifecycle_file, lc)

    def register(
        self,
        session_id: str,
        *,
        launched_browser: bool,
        keep_open: bool,
        project: str = "",
        task: str = "",
        debug_port: int | None = None,
        exclusive: bool = False,
        browser_pid: int | None = None,
        protect_idle_tabs: bool = False,
    ) -> int:
        """Register a live session lease (caller MUST hold `self.lifecycle_lock`)."""
        prior = self.prune_stale()
        existing_lc = self._read_json(self.lifecycle_file) or {}
        existing_idle = self._get_idle_windows(existing_lc)
        if launched_browser:
            lc: dict[str, Any] = {
                "auto_launched": True,
                "keep_open": bool(keep_open),
                "idle_windows": [],
            }
        elif not prior:
            # Chrome was already running outside any active lease (user-opened or kept open from prior task)
            lc = {
                "auto_launched": False,
                "keep_open": bool(keep_open),
                "idle_windows": existing_idle,
            }
        else:
            lc = {
                "auto_launched": bool(existing_lc.get("auto_launched", False)),
                "keep_open": bool(existing_lc.get("keep_open", False)) or bool(keep_open),
                "idle_windows": existing_idle,
            }
        lc["browser_pid"] = browser_pid if launched_browser else existing_lc.get("browser_pid")
        self._write_json_atomic(self.lifecycle_file, lc)

        lease_payload = {
            "session_id": session_id,
            "pid": os.getpid(),
            "profile": self.profile_name,
            "exclusive": exclusive,
            "protect_idle_tabs": protect_idle_tabs,
            "debug_port": int(debug_port) if debug_port else None,
            "project": project,
            "task": task,
            "window_id": None,
            "target_id": "",
            "launched_browser": bool(launched_browser),
            "keep_open": bool(keep_open),
            "created_at": round(time.time(), 3),
        }
        self._write_json_atomic(self._lease_path(session_id), lease_payload)
        return len(prior) + 1

    def release(
        self,
        session_id: str,
        *,
        keep_open: bool = False,
        idle_window: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Release a session lease and report whether the browser should shut down (caller holds `lifecycle_lock`)."""
        self._lease_path(session_id).unlink(missing_ok=True)
        remaining_leases = self.prune_stale()
        lc = self._read_json(self.lifecycle_file) or {}
        eff_keep_open = bool(lc.get("keep_open", False)) or bool(keep_open)
        idle = self._get_idle_windows(lc)

        if idle_window and (idle_window.get("target_id") or idle_window.get("window_id") is not None):
            wid = idle_window.get("window_id")
            tid = str(idle_window.get("target_id") or "")
            idle = [
                e
                for e in idle
                if not (
                    (wid is not None and e.get("window_id") == int(wid))
                    or (tid and str(e.get("target_id") or "") == tid)
                )
            ]
            idle.append({
                "window_id": int(wid) if wid is not None else None,
                "target_id": tid,
                "reusable_tab": bool(idle_window.get("reusable_tab", True)),
                "updated_at": round(time.time(), 3),
            })
            idle = idle[-16:]

        if remaining_leases:
            lc["keep_open"] = eff_keep_open
            lc["idle_windows"] = idle
            self._write_json_atomic(self.lifecycle_file, lc)
            return {
                "remaining": len(remaining_leases),
                "should_close_browser": False,
                "auto_launched": bool(lc.get("auto_launched", False)),
                "keep_open": eff_keep_open,
            }

        should_close = bool(lc.get("auto_launched", False)) and not eff_keep_open
        if should_close:
            try:
                self.lifecycle_file.unlink(missing_ok=True)
            except OSError:
                pass
        elif idle:
            # Keep idle_windows persisted so the next sequential task reuses this window instead of spawning a new one
            self._write_json_atomic(
                self.lifecycle_file,
                {
                    "auto_launched": False,
                    "keep_open": eff_keep_open,
                    "idle_windows": idle,
                },
            )
        else:
            try:
                self.lifecycle_file.unlink(missing_ok=True)
            except OSError:
                pass
        return {
            "remaining": 0,
            "should_close_browser": should_close,
            "browser_pid": lc.get("browser_pid"),
            "auto_launched": bool(lc.get("auto_launched", False)),
            "keep_open": eff_keep_open,
        }


@contextlib.contextmanager
def borrow_live_profile(sf_root: Path, profile: str) -> Iterator[int | None]:
    """Protect a tab selected by an external CDP client without opening a browser or navigating."""
    if profile not in cp.parse_chrome_profiles_manifest(sf_root)["profiles"]:
        yield None
        return
    registry = ProfileLeaseRegistry(profile)
    session_id = uuid.uuid4().hex
    with registry.lifecycle_lock:
        live = cp.active_profile_leases(profile)
        port = None if any(item.get("exclusive") for item in live) else cp.live_profile_port(sf_root, profile)
        if port:
            registry.register(
                session_id, launched_browser=False, keep_open=True, task="cdp_capture",
                debug_port=port, protect_idle_tabs=True,
            )
    try:
        yield port
    finally:
        if port:
            with registry.lifecycle_lock:
                registry.release(session_id)


class PacingController:
    """Enforces jittered human-like delays, batch chunk pauses, and risk circuit breaker."""

    def __init__(
        self,
        policy: ProfileLifecyclePolicy | None = None,
        *,
        sleep_fn: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
    ):
        self.policy = policy or ProfileLifecyclePolicy()
        self._sleep = sleep_fn
        self._rng = rng or random.Random()
        self.items_processed = 0
        self.consecutive_risk_failures = 0
        self.total_sleep_seconds = 0.0

    def _sleep_range(self, low: float, high: float) -> float:
        lo = max(0.0, float(low))
        hi = max(lo, float(high))
        duration = round(self._rng.uniform(lo, hi), 3) if hi > lo else lo
        if duration > 0:
            self._sleep(duration)
            self.total_sleep_seconds += duration
        return duration

    def sleep_request(self) -> float:
        """Short jittered delay between API / DOM / tab actions."""
        return self._sleep_range(
            self.policy.request_delay_min_seconds,
            self.policy.request_delay_max_seconds,
        )

    def sleep_target(self) -> float:
        """Medium jittered delay between distinct pages/accounts/targets."""
        return self._sleep_range(
            self.policy.target_delay_min_seconds,
            self.policy.target_delay_max_seconds,
        )

    def sleep_chunk_pause(self) -> float:
        """Longer cooldown pause after completing a chunk of targets."""
        return self._sleep_range(
            self.policy.chunk_pause_min_seconds,
            self.policy.chunk_pause_max_seconds,
        )

    def after_item(self, *, has_more: bool = True) -> float:
        """Call after each processed target; inserts target delay or chunk pause automatically."""
        self.items_processed += 1
        if not has_more:
            return 0.0
        chunk = max(1, int(self.policy.chunk_size))
        if self.items_processed % chunk == 0:
            return self.sleep_chunk_pause()
        return self.sleep_target()

    def record_success(self) -> None:
        self.consecutive_risk_failures = 0

    def record_risk_failure(self, reason: str = "rate_limit_or_auth_challenge") -> None:
        self.consecutive_risk_failures += 1
        threshold = max(1, int(self.policy.risk_failure_threshold))
        if self.consecutive_risk_failures >= threshold:
            raise RiskCircuitOpenError(
                f"Risk circuit tripped after {self.consecutive_risk_failures} consecutive failures "
                f"(last={reason}). Stop automation, respect {self.policy.risk_cooldown_seconds:.0f}s cooldown, "
                "and re-verify/re-login manually via `sf chrome open <profile>`.",
                cooldown_seconds=self.policy.risk_cooldown_seconds,
                failures=self.consecutive_risk_failures,
                last_reason=reason,
            )


class ManagedChromeSession:
    """
    Canonical attach-first, session-preserving Chrome lifecycle context manager.

    Supports concurrent projects & tasks sharing the same Chrome profile by giving each
    task an isolated Chrome window (`newWindow: true` inside the same single Chrome process)
    and coordinating browser shutdown via refcounted leases (`ProfileLeaseRegistry`).

    Usage:
        with ManagedChromeSession("shared", project="app-clone") as sess:
            with sess.temp_tab("https://example.com") as tab_id:
                sess.pacing.sleep_request()
                ...
    """

    def __init__(
        self,
        profile: str | None = None,
        *,
        project: str | None = None,
        task: str = "",
        sf_root: Path | None = None,
        start_url: str | None = None,
        lock_wait_timeout: float = 30.0,
        ready_timeout: float = 20.0,
        keep_open: bool = False,
        exclusive: bool = False,
        sleep_fn: Callable[[float], None] = time.sleep,
    ):
        self.sf_root = cp.get_sf_root(sf_root)
        manifest = cp.parse_chrome_profiles_manifest(self.sf_root)
        if profile:
            self.profile = profile.strip()
        elif project:
            self.profile = cp.resolve_project_chrome(self.sf_root, project)["profile"]
        else:
            self.profile = manifest["default_profile"]
        if self.profile not in manifest["profiles"]:
            raise ValueError(
                f"Profile '{self.profile}' is not registered in factory.yaml. "
                f"Use 'shared' or run `sf chrome create {self.profile}` first."
            )
        self.meta = manifest["profiles"][self.profile]
        self.policy = ProfileLifecyclePolicy.from_factory(self.sf_root)
        self.pacing = PacingController(self.policy, sleep_fn=sleep_fn)
        self.project_name = (project or "").strip()
        self.task_name = (task or "").strip()
        self.session_id = uuid.uuid4().hex[:12]
        self.start_url = start_url
        self.ready_timeout = float(ready_timeout)
        self.keep_open = keep_open
        self.exclusive = bool(exclusive)
        self._sleep = sleep_fn
        self._lock = ProfileLock(self.profile, wait_timeout=lock_wait_timeout)
        self._leases = ProfileLeaseRegistry(self.profile, wait_timeout=lock_wait_timeout)
        self._lease_registered = False

        self.profile_dir = cp.resolve_profile_dir(self.sf_root, self.profile)
        self.debug_port = int(self.meta.get("debug_port") or 9220)
        self.ws_url: str = ""
        self.browser_pid: int | None = None
        self._private_context = False
        self.owned: bool = False
        self.reused: bool = False
        self.active_leases_on_enter: int = 0
        self.window_id: int | None = None
        self.primary_target_id: str = ""
        self._open_tabs: list[str] = []
        self._idle_window_on_exit: dict[str, Any] | None = None

    @property
    def cdp_http_url(self) -> str:
        return f"http://127.0.0.1:{self.debug_port}"

    def __enter__(self) -> "ManagedChromeSession":
        if self._lease_registered:
            raise ProfileLockError("This Chrome session is already active")
        if self.exclusive:
            self._lock.acquire()
        try:
            with self._leases.lifecycle_lock:
                active = cp.active_profile_leases(self.profile)
                if (self.exclusive and active) or any(item.get("exclusive") for item in active):
                    raise ProfileLockError(f"Chrome profile '{self.profile}' is busy")
                res = cp.open_profile(
                    self.sf_root, self.profile, self.start_url,
                    wait_ready=True, ready_timeout=self.ready_timeout, _managed=True,
                )
                self.reused = bool(res.get("already_running"))
                self.owned = not self.reused
                self.browser_pid = res.get("pid") or (res.get("pids") or [None])[0]
                self.debug_port = int(res.get("debug_port") or self.debug_port)
                self.ws_url = str(res.get("ws_url") or "")
                self._open_tabs.clear()
                self._idle_window_on_exit = None
                self._private_context = False
                self.primary_target_id = ""
                self.window_id = None
                try:
                    if not self.ws_url:
                        raise RuntimeError(f"Chrome CDP :{self.debug_port} is not ready")
                    self.active_leases_on_enter = self._leases.register(
                        self.session_id, launched_browser=self.owned, keep_open=self.keep_open,
                        project=self.project_name, task=self.task_name, debug_port=self.debug_port,
                        exclusive=self.exclusive, browser_pid=self.browser_pid,
                    )
                    self._lease_registered = True
                except BaseException:
                    if self.owned and self.browser_pid:
                        cp.close_profile(self.sf_root, self.profile, expected_pid=self.browser_pid, _managed=True)
                    raise
            return self
        except BaseException:
            if self.exclusive:
                self._lock.release()
            raise

    def mark_window_reusable_on_exit(
        self,
        *,
        window_id: int | None = None,
        target_id: str = "",
        reusable_tab: bool = True,
    ) -> None:
        """Record a kept-open window/tab to return to the idle pool when this session exits."""
        wid = window_id if window_id is not None else self.window_id
        tid = target_id or self.primary_target_id
        if wid is not None or tid:
            self._idle_window_on_exit = {
                "window_id": wid,
                "target_id": tid,
                "reusable_tab": bool(reusable_tab),
            }

    def acquire_task_target(
        self,
        url: str = "about:blank",
        *,
        new_window: bool | None = None,
        allow_reuse_idle_tab: bool = False,
        browser_context_id: str | None = None,
        track_for_close: bool = True,
    ) -> dict[str, Any]:
        """
        Acquire a working tab/window with smart concurrency-aware window pooling:
          - Same session opening additional tabs stays inside its OWN window (never spawns extra windows).
          - If a previous task finished and left an idle window, reuse that window (and tab if allowed).
          - If NO other task is running concurrently, reuse Chrome's existing idle window (0 new windows).
          - ONLY when 2+ tasks run concurrently (and no non-busy idle window is free) open `newWindow=True`.
        """
        if not self._lease_registered:
            raise RuntimeError("Chrome session is not active")
        with self._leases.lifecycle_lock:
            if browser_context_id:
                self._private_context = True
            live_targets = cp.list_cdp_targets(self.debug_port)
            live_ids = {str(t.get("id") or "") for t in live_targets if t.get("id")}
            has_live_probe = bool(live_targets)

            # Verify if this session's previously claimed primary target is still alive
            if self.primary_target_id and has_live_probe and self.primary_target_id not in live_ids:
                self.primary_target_id = ""
                self.window_id = None
                if self._lease_registered:
                    self._leases.update_lease_window(self.session_id, window_id=None, target_id="")

            # Case 1: Explicit caller override (`new_window=True` or `new_window=False`)
            if new_window is not None:
                if not new_window and self.primary_target_id:
                    try:
                        cp.cdp_call(self.ws_url, "Target.activateTarget", {"targetId": self.primary_target_id})
                    except Exception:
                        pass
                created = cp.create_cdp_target(
                    self.ws_url,
                    url,
                    new_window=bool(new_window),
                    require_new_window=bool(new_window),
                    browser_context_id=browser_context_id,
                )
                tid = str((created or {}).get("target_id") or "")
                if not tid:
                    raise RuntimeError(f"Failed to open CDP tab for {url}")
                wid = cp.get_cdp_window_id(self.ws_url, tid) if has_live_probe else None
                if not self.primary_target_id:
                    self.primary_target_id = tid
                    self.window_id = wid
                    if self._lease_registered:
                        self._leases.update_lease_window(self.session_id, window_id=wid, target_id=tid)
                if track_for_close:
                    self._open_tabs.append(tid)
                return {
                    "target_id": tid,
                    "window_id": wid if wid is not None else self.window_id,
                    "new_window": bool((created or {}).get("new_window", new_window)),
                    "reused_tab": False,
                }

            # Case 2: Auto mode — THIS session already owns a live window -> open sibling tab inside SAME window!
            if self.primary_target_id:
                try:
                    cp.cdp_call(self.ws_url, "Target.activateTarget", {"targetId": self.primary_target_id})
                except Exception:
                    pass
                created = cp.create_cdp_target(
                    self.ws_url,
                    url,
                    new_window=False,
                    browser_context_id=browser_context_id,
                )
                tid = str((created or {}).get("target_id") or "")
                if not tid:
                    raise RuntimeError(f"Failed to open CDP tab for {url}")
                if track_for_close:
                    self._open_tabs.append(tid)
                return {
                    "target_id": tid,
                    "window_id": self.window_id,
                    "new_window": False,
                    "reused_tab": False,
                }

            # Case 3: Auto mode — First window claim for THIS session
            other_leases = self._leases.other_active_leases(self.session_id)
            busy_wids = {item["window_id"] for item in other_leases if item.get("window_id") is not None}

            # 3a: Try claiming a non-busy idle window left behind by a previously finished task
            if not browser_context_id and has_live_probe and not any(item.get("protect_idle_tabs") for item in other_leases):
                idle = self._leases.pop_idle_window(
                    busy_window_ids=busy_wids,
                    live_target_ids=live_ids,
                )
                if idle:
                    idle_tid = str(idle.get("target_id") or "")
                    idle_wid = idle.get("window_id")
                    same_url = any(t.get("id") == idle_tid and t.get("url") == url for t in live_targets)
                    if allow_reuse_idle_tab and idle.get("reusable_tab") and idle_tid and (url == "about:blank" or same_url):
                        if idle_wid is None and has_live_probe:
                            idle_wid = cp.get_cdp_window_id(self.ws_url, idle_tid)
                        self.primary_target_id = idle_tid
                        self.window_id = int(idle_wid) if idle_wid is not None else None
                        if self._lease_registered:
                            self._leases.update_lease_window(
                                self.session_id,
                                window_id=self.window_id,
                                target_id=idle_tid,
                            )
                        return {
                            "target_id": idle_tid,
                            "window_id": self.window_id,
                            "new_window": False,
                            "reused_tab": True,
                        }
                    # Open a fresh tab inside that idle window (no new window spawned)
                    if idle_tid:
                        try:
                            cp.cdp_call(self.ws_url, "Target.activateTarget", {"targetId": idle_tid})
                        except Exception:
                            pass
                    created = cp.create_cdp_target(self.ws_url, url, new_window=False)
                    tid = str((created or {}).get("target_id") or "")
                    if not tid:
                        raise RuntimeError(f"Failed to open CDP tab for {url}")
                    wid = (
                        int(idle_wid)
                        if idle_wid is not None
                        else (cp.get_cdp_window_id(self.ws_url, tid) if has_live_probe else None)
                    )
                    self.primary_target_id = tid
                    self.window_id = wid
                    if self._lease_registered:
                        self._leases.update_lease_window(self.session_id, window_id=wid, target_id=tid)
                    if track_for_close:
                        self._open_tabs.append(tid)
                    return {
                        "target_id": tid,
                        "window_id": wid,
                        "new_window": False,
                        "reused_tab": False,
                    }

            # 3b: Freshly launched Chrome with a single untouched blank startup tab -> reuse it directly
            if (
                allow_reuse_idle_tab
                and url == "about:blank"
                and not self.reused
                and not other_leases
                and not browser_context_id
                and len(live_targets) == 1
            ):
                first_url = str(live_targets[0].get("url") or "")
                first_tid = str(live_targets[0].get("id") or "")
                if first_tid and first_url in ("about:blank", "chrome://newtab/", ""):
                    wid = cp.get_cdp_window_id(self.ws_url, first_tid)
                    self.primary_target_id = first_tid
                    self.window_id = wid
                    if self._lease_registered:
                        self._leases.update_lease_window(self.session_id, window_id=wid, target_id=first_tid)
                    return {
                        "target_id": first_tid,
                        "window_id": wid,
                        "new_window": False,
                        "reused_tab": True,
                    }

            # 3c: Split into a NEW window ONLY when another task is actively running concurrently!
            want_new_window = len(other_leases) > 0
            created = cp.create_cdp_target(
                self.ws_url,
                url,
                new_window=want_new_window,
                require_new_window=want_new_window,
                browser_context_id=browser_context_id,
            )
            tid = str((created or {}).get("target_id") or "")
            if not tid:
                raise RuntimeError(f"Failed to open CDP tab for {url}")
            wid = cp.get_cdp_window_id(self.ws_url, tid) if has_live_probe else None
            self.primary_target_id = tid
            self.window_id = wid
            if self._lease_registered:
                self._leases.update_lease_window(self.session_id, window_id=wid, target_id=tid)
            if track_for_close:
                self._open_tabs.append(tid)
            return {
                "target_id": tid,
                "window_id": wid,
                "new_window": bool((created or {}).get("new_window", want_new_window)),
                "reused_tab": False,
            }

    def open_tab(
        self,
        url: str = "about:blank",
        *,
        new_window: bool | None = None,
        browser_context_id: str | None = None,
    ) -> str:
        """
        Open a temporary tab via CDP `Target.createTarget`.
        By default (`new_window=None`), reuses the session's window / an idle window when no other
        task is running, and automatically opens a separate window (`newWindow=True`) when 2+
        tasks run concurrently on the same profile.
        """
        acquired = self.acquire_task_target(
            url,
            new_window=new_window,
            allow_reuse_idle_tab=False,
            browser_context_id=browser_context_id,
            track_for_close=True,
        )
        return str(acquired["target_id"])

    def close_tab(self, target_id: str) -> bool:
        """Close ONLY a temporary tab/window via CDP `Target.closeTarget`."""
        if not self._lease_registered or target_id not in self._open_tabs:
            return False
        res = cp.cdp_call(self.ws_url, "Target.closeTarget", {"targetId": target_id})
        if not res or not res.get("success"):
            return False
        if target_id in self._open_tabs:
            self._open_tabs.remove(target_id)
        if target_id == self.primary_target_id:
            if self._open_tabs:
                self.primary_target_id = self._open_tabs[0]
            else:
                self.primary_target_id = ""
                self.window_id = None
                if self._lease_registered:
                    try:
                        with self._leases.lifecycle_lock:
                            self._leases.update_lease_window(self.session_id, window_id=None, target_id="")
                    except Exception:
                        pass
        return bool(res)

    @contextlib.contextmanager
    def temp_tab(
        self,
        url: str = "about:blank",
        *,
        new_window: bool | None = None,
        browser_context_id: str | None = None,
    ) -> Iterator[str]:
        target_id = self.open_tab(
            url,
            new_window=new_window,
            browser_context_id=browser_context_id,
        )
        try:
            yield target_id
        except BaseException as original:
            try:
                self.close_tab(target_id)
            except Exception as cleanup_error:
                original.add_note(f"Chrome tab cleanup failed: {cleanup_error}")
            raise
        else:
            self.close_tab(target_id)

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        try:
            idle_win = self._idle_window_on_exit
            if not self.keep_open:
                for tid in list(self._open_tabs):
                    try:
                        self.close_tab(tid)
                    except Exception:
                        pass
            elif idle_win is None and (self.primary_target_id or self.window_id is not None):
                idle_win = {
                    "window_id": self.window_id,
                    "target_id": self.primary_target_id,
                    "reusable_tab": True,
                }
            if self._lease_registered:
                with self._leases.lifecycle_lock:
                    rel = self._leases.release(
                        self.session_id,
                        keep_open=self.keep_open,
                        idle_window=idle_win if self.keep_open and not self._private_context else None,
                    )
                    self._lease_registered = False
                    if rel.get("should_close_browser"):
                        result = cp.close_profile(
                            self.sf_root, self.profile, settle_seconds=self.policy.cookie_flush_settle_seconds,
                            expected_pid=rel.get("browser_pid") or self.browser_pid, _managed=True,
                        )
                        if not result.get("ok"):
                            raise RuntimeError(result.get("error") or "Chrome shutdown failed")
        finally:
            if self.exclusive:
                self._lock.release()
