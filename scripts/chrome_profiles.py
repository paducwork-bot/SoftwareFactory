#!/usr/bin/env python3
"""
SoftwareFactory Centralized Chrome Profile Manager
==================================================
Single source of truth for managing persistent Chrome profiles stored under
`<SF_ROOT>/shared/chrome-profiles/` and registered in `factory.yaml`.

Design invariants (from postmortem 2026-11-30 & standards/chrome-profile-standard.md):
  1. Centralized only: project repos MUST NOT store local Chrome profiles.
  2. Shared vs Dedicated:
     - The active profile and ports come from factory.yaml.
     - Dedicated profiles are provisioned via `sf chrome create <name>`.
  3. One profile = one purpose & one keychain mode forever (`--use-mock-keychain`
     + `--profile-directory=Default` on macOS).
  4. Session preservation & graceful shutdown: settle delay before close ->
     CDP `Browser.close` (15s, probing running/active/configured ports) ->
     macOS native `NSRunningApplication.terminate()` (Cmd+Q equivalent, 10s) ->
     `SIGTERM` MAIN browser PID only (10s, never `--type=*` helpers) ->
     helper flush wait + sticky-crash `Preferences` normalization ->
     restart cooldown before reopen.
  5. Metadata only: NEVER read or print cookies, tokens, `Login Data`, or secrets.

Zero external dependencies (Python 3 standard library only).
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import errno
import fcntl
import http.client
import json
import os
import re
import shlex
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

DEFAULT_CHROME_BIN = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
DEFAULT_PROFILE_NAME = "shared"
DEFAULT_PROFILE_DIRECTORY = "Default"
DEFAULT_KEYCHAIN_MODE = "mock"
DEFAULT_GRACEFUL_CLOSE_TIMEOUT = 15.0
DEFAULT_TERMINATE_TIMEOUT = 10.0
DEFAULT_COOKIE_FLUSH_SETTLE = 3.0
DEFAULT_RESTART_COOLDOWN = 2.5

DEFAULT_LIFECYCLE_POLICY: dict[str, Any] = {
    "keychain_mode": DEFAULT_KEYCHAIN_MODE,
    "profile_directory": DEFAULT_PROFILE_DIRECTORY,
    "cookie_flush_settle_seconds": DEFAULT_COOKIE_FLUSH_SETTLE,
    "graceful_close_timeout_seconds": DEFAULT_GRACEFUL_CLOSE_TIMEOUT,
    "sigterm_timeout_seconds": DEFAULT_TERMINATE_TIMEOUT,
    "restart_cooldown_seconds": DEFAULT_RESTART_COOLDOWN,
    "request_delay_min_seconds": 1.5,
    "request_delay_max_seconds": 3.5,
    "target_delay_min_seconds": 3.0,
    "target_delay_max_seconds": 7.0,
    "chunk_size": 20,
    "chunk_pause_min_seconds": 20.0,
    "chunk_pause_max_seconds": 30.0,
    "risk_failure_threshold": 3,
    "risk_cooldown_seconds": 900,
}

_PROFILE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,40}$")
_DEBUG_PORT_PATTERN = re.compile(r"--remote-debugging-port=(\d+)")
_SINGLETON_LOCK_FILES = (
    "SingletonLock",
    "SingletonSocket",
    "SingletonCookie",
    "RunningChromeVersion",
)
_LOCK_FILES = (
    *_SINGLETON_LOCK_FILES,
    "DevToolsActivePort",
)
STRAY_PROFILE_DIR_NAMES = frozenset({
    ".chrome-test-profile",
    ".chrome-feedcontrol-profile",
    ".chrome-profile-run",
    ".chrome-profile",
    ".chrome-profile-shared",
})
_SCAN_SKIP_DIRS = frozenset({
    ".git",
    "node_modules",
    ".venv",
    "venv",
    ".next",
    ".turbo",
    ".plasmo",
    ".pnpm-store",
    "dist",
    "build",
    "coverage",
    "__pycache__",
    "referral-source-code",
    "referral",
    "artifacts",
    "output",
    "data",
    "backups",
    "archive",
})


def get_sf_root(override: str | Path | None = None) -> Path:
    if override:
        return Path(override).resolve()
    env_root = os.environ.get("SF_ROOT")
    if env_root:
        return Path(env_root).resolve()
    return Path(__file__).resolve().parent.parent


def _strip_quotes(val: str) -> str:
    val = val.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1]
    return val


def _parse_scalar(val: str) -> Any:
    s = _strip_quotes(val)
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    if re.fullmatch(r"-?\d+\.\d+", s):
        return float(s)
    if s.lower() == "true":
        return True
    if s.lower() == "false":
        return False
    return s


def parse_chrome_profiles_manifest(sf_root: Path) -> dict[str, Any]:
    """Parse `shared.chrome_profiles` (including `project_routes`, `lifecycle_policy` & `profiles`) without PyYAML."""
    fy = sf_root / "factory.yaml"
    result: dict[str, Any] = {
        "base_path": "shared/chrome-profiles",
        "policy": "centralized_only",
        "default_profile": DEFAULT_PROFILE_NAME,
        "project_routes": {},
        "lifecycle_policy": dict(DEFAULT_LIFECYCLE_POLICY),
        "profiles": {},
    }
    if not fy.is_file():
        return result

    in_shared = False
    in_chrome = False
    sub_section: str | None = None  # "profiles" | "lifecycle_policy" | "project_routes" | None
    cur_profile: str | None = None

    for raw_line in fy.read_text(encoding="utf-8", errors="ignore").splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        indent = len(raw_line) - len(raw_line.lstrip(" "))

        if indent == 0:
            in_shared = stripped.rstrip(":") == "shared"
            in_chrome = False
            sub_section = None
            cur_profile = None
            continue

        if not in_shared:
            continue

        if indent == 2:
            in_chrome = stripped.rstrip(":") == "chrome_profiles"
            sub_section = None
            cur_profile = None
            continue

        if not in_chrome:
            continue

        if indent == 4:
            key, _, val = stripped.partition(":")
            key = key.strip()
            val = _strip_quotes(val)
            if key in ("profiles", "lifecycle_policy", "project_routes"):
                sub_section = key
                cur_profile = None
            else:
                sub_section = None
                cur_profile = None
                if key == "path" and val:
                    result["base_path"] = val
                elif key == "policy" and val:
                    result["policy"] = val
                elif key == "default_profile" and val:
                    result["default_profile"] = val
            continue

        if sub_section == "project_routes" and indent >= 6 and ":" in stripped:
            key, _, val = stripped.partition(":")
            proj = _strip_quotes(key)
            prof = _strip_quotes(val)
            if proj and prof:
                result["project_routes"][proj] = prof
            continue

        if sub_section == "lifecycle_policy" and indent >= 6 and ":" in stripped:
            key, _, val = stripped.partition(":")
            key = key.strip()
            if key in result["lifecycle_policy"]:
                result["lifecycle_policy"][key] = _parse_scalar(val)
            continue

        if sub_section != "profiles":
            continue

        if indent == 6 and stripped.endswith(":"):
            cur_profile = stripped[:-1].strip()
            result["profiles"][cur_profile] = {
                "name": cur_profile,
                "scope": "shared" if cur_profile == result["default_profile"] else "dedicated",
                "project": "",
                "description": "",
                "debug_port": None,
                "profile_directory": DEFAULT_PROFILE_DIRECTORY,
                "keychain_mode": DEFAULT_KEYCHAIN_MODE,
                "start_url": "about:blank",
            }
            continue

        if indent >= 8 and cur_profile is not None and ":" in stripped:
            key, _, val = stripped.partition(":")
            key = key.strip()
            val = _strip_quotes(val)
            entry = result["profiles"][cur_profile]
            if key == "debug_port":
                try:
                    entry["debug_port"] = int(val)
                except ValueError:
                    entry["debug_port"] = None
            elif key in (
                "scope",
                "project",
                "description",
                "profile_directory",
                "keychain_mode",
                "start_url",
            ):
                entry[key] = val

    return result


def profiles_root(sf_root: Path) -> Path:
    manifest = parse_chrome_profiles_manifest(sf_root)
    return (sf_root / manifest["base_path"]).resolve()


def default_profile_name(sf_root: Path) -> str:
    manifest = parse_chrome_profiles_manifest(sf_root)
    return str(manifest.get("default_profile") or DEFAULT_PROFILE_NAME)


def resolve_profile_dir(sf_root: Path, name: str | None = None) -> Path:
    clean = (name or default_profile_name(sf_root)).strip()
    if not clean or "/" in clean or "\\" in clean or clean in (".", ".."):
        raise ValueError(f"Invalid profile name: {name!r}")
    path = profiles_root(sf_root) / clean
    if path.is_symlink():
        raise ValueError(f"Chrome profile must not be a symlink: {clean}")
    return path


def runtime_state_dir() -> Path:
    env_dir = os.environ.get("SF_CHROME_STATE_DIR", "").strip()
    if env_dir:
        d = Path(env_dir).expanduser()
        d.mkdir(parents=True, exist_ok=True)
        return d
    wd_temp = Path("/Volumes/WD_BLACK/System/Temp")
    if not wd_temp.is_dir():
        raise RuntimeError("WD_BLACK/System/Temp is unavailable. Chrome state requires WD_BLACK.")
    state = wd_temp / "sf-chrome-state"
    state.mkdir(mode=0o700, exist_ok=True)
    return state


class ProfileLockError(RuntimeError):
    """Chrome is busy or already in use by an exclusive session."""


class ChromeProfileRepairError(RuntimeError):
    """Fail-closed error raised when a Chrome profile cannot be safely repaired."""

    def __init__(self, message: str, *, error_code: str = "repair_failed", status_code: int = 400):
        super().__init__(message)
        self.error_code = error_code
        self.status_code = status_code


@contextlib.contextmanager
def lifecycle_lock(name: str, *, state_root: Path | None = None, wait_timeout: float = 45.0) -> Iterator[None]:
    """Serialize launch/attach, lease changes and shutdown across CLI, dashboard and workers (O_NOFOLLOW)."""
    base = state_root or runtime_state_dir()
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    locks = base / "locks"
    locks.mkdir(mode=0o700, parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", name)
    base_fd = os.open(str(base.resolve(strict=True)), os.O_RDONLY | os.O_DIRECTORY)
    try:
        locks_fd = os.open("locks", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=base_fd)
    finally:
        os.close(base_fd)
    lock_fd = -1
    try:
        # Keep the inode stable. O_NOFOLLOW prevents symlink substitution; kernel releases flock on crash.
        lock_fd = os.open(
            f"{safe}.lifecycle.flock",
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
            dir_fd=locks_fd,
        )
        if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
            raise ProfileLockError(f"Chrome lifecycle lock for '{name}' is not a regular file")
        deadline = time.monotonic() + max(0.0, wait_timeout)
        while True:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ProfileLockError(f"Chrome profile '{name}' is busy")
                time.sleep(0.08)
        yield
    finally:
        if lock_fd >= 0:
            try:
                os.close(lock_fd)
            except OSError:
                pass
        os.close(locks_fd)


def _last_closed_marker(name: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", name)
    return runtime_state_dir() / f"{safe}.last_closed"


def record_profile_closed(name: str) -> None:
    try:
        _last_closed_marker(name).write_text(f"{time.time():.6f}\n", encoding="utf-8")
    except OSError:
        pass


def remaining_restart_cooldown(name: str, cooldown_seconds: float) -> float:
    if cooldown_seconds <= 0:
        return 0.0
    marker = _last_closed_marker(name)
    if not marker.is_file():
        return 0.0
    try:
        closed_at = float(marker.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0.0
    elapsed = time.time() - closed_at
    if elapsed < 0:
        return 0.0
    return max(0.0, cooldown_seconds - elapsed)


def _fmt_mtime(path: Path) -> str | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")


_PROFILE_SIZE_CACHE_LOCK = threading.Lock()
_PROFILE_SIZE_CACHE: dict[str, tuple[float, int, str, int]] = {}
_PROFILE_SIZE_CACHE_TTL = 60.0


def _disk_size_human(path: Path, timeout: float = 5.0) -> str:
    try:
        res = subprocess.run(
            ["du", "-sh", str(path)],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.split()[0]
    except Exception:
        pass
    return "?"


def _batch_disk_sizes(paths: list[Path], timeout: float = 10.0) -> dict[str, str]:
    """Run parallel `du -sh` across profile directories (much faster on APFS NVMe than single-threaded du)."""
    valid = [p for p in paths if p.is_dir()]
    if not valid:
        return {}
    if len(valid) == 1:
        return {str(valid[0]): _disk_size_human(valid[0], timeout=timeout)}
    from concurrent.futures import ThreadPoolExecutor
    out: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=min(6, len(valid))) as pool:
        futs = {str(p): pool.submit(_disk_size_human, p, timeout) for p in valid}
        for k, fut in futs.items():
            out[k] = fut.result()
    return out


def _profile_disk_cache_path(sf_root: Path) -> Path:
    return sf_root / "dashboard" / "data" / ".chrome-profile-size-cache.json"


def _load_profile_disk_cache(sf_root: Path) -> dict[str, dict[str, Any]]:
    p = _profile_disk_cache_path(sf_root)
    try:
        if p.is_file():
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _save_profile_disk_cache(sf_root: Path, data: dict[str, dict[str, Any]]) -> None:
    p = _profile_disk_cache_path(sf_root)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, p)
    except Exception:
        pass


def _profile_sig(pdir: Path) -> str:
    parts = []
    for target in (pdir, pdir / "Local State", pdir / "Default" / "Preferences"):
        try:
            st = target.stat()
            parts.append(f"{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            parts.append("0")
    return "|".join(parts)


def _file_count(path: Path) -> int:
    """Fast zero-stat file counter using os.scandir d_type checks (~10x faster than os.walk)."""
    total = 0
    stack = [str(path)]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for de in it:
                    try:
                        if de.is_dir(follow_symlinks=False):
                            stack.append(de.path)
                        else:
                            total += 1
                    except OSError:
                        pass
        except OSError:
            pass
    return total


def _snapshot_ps_commands() -> list[tuple[int, str]]:
    """Capture `ps -axo pid=,command=` once so multiple profiles don't fork `ps` N times."""
    try:
        res = subprocess.run(
            ["ps", "-axww", "-o", "pid=,command="],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5.0,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Cannot verify Chrome processes") from exc
    if res.returncode != 0 or not res.stdout.strip():
        raise RuntimeError("Cannot verify Chrome processes")
    rows: list[tuple[int, str]] = []
    for raw_line in res.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        try:
            rows.append((int(parts[0]), parts[1]))
        except ValueError:
            continue
    if not rows:
        raise RuntimeError("No readable process snapshot for Chrome")
    return rows


def _count_orphaned_chrome_temps(profile_dir: Path, profile_directory: str) -> int:
    """Count orphaned `.com.google.Chrome.*` atomic-write crash files (metadata only)."""
    count = 0
    for check_dir in (profile_dir, profile_dir / profile_directory):
        if not check_dir.is_dir():
            continue
        try:
            for entry in check_dir.iterdir():
                if entry.name.startswith(".com.google.Chrome."):
                    count += 1
        except OSError:
            pass
    return count


def _command_matches_profile_dir(command: str, profile_path: str) -> bool:
    needle = f"--user-data-dir={profile_path}"
    start = 0
    while True:
        idx = command.find(needle, start)
        if idx == -1:
            return False
        end = idx + len(needle)
        if (not idx or command[idx - 1].isspace()) and (end == len(command) or command[end].isspace()):
            return True
        start = end


def _is_helper_process_command(command: str) -> bool:
    return bool(re.search(r"(?:^|\s)--type=", command or ""))


def _extract_debug_port(command: str) -> int | None:
    m = _DEBUG_PORT_PATTERN.search(command or "")
    if not m:
        return None
    try:
        port = int(m.group(1))
        return port if port > 0 else None
    except ValueError:
        return None


def find_profile_processes(
    profile_dir: Path,
    *,
    include_helpers: bool = False,
    ps_snapshot: list[tuple[int, str]] | None = None,
) -> list[dict[str, Any]]:
    """Return running Chrome processes matching exact `--user-data-dir=<profile_dir>`."""
    profile_path = str(profile_dir.resolve())
    rows = ps_snapshot if ps_snapshot is not None else _snapshot_ps_commands()
    matched: list[dict[str, Any]] = []
    for pid, command in rows:
        if not _command_matches_profile_dir(command, profile_path):
            continue
        helper = _is_helper_process_command(command)
        if helper and not include_helpers:
            continue
        # ps flattens argv. Shell wrappers and scripts can contain the same flag.
        binary = Path(command.split(" --", 1)[0]).name
        if not helper and not re.fullmatch(
            r"(?:Google Chrome(?: for Testing| Canary| Beta| Dev)?|Chrome|Chromium|chrome|chromium|google-chrome(?:-stable)?|chrome-headless-shell)", binary
        ):
            continue
        matched.append({
            "pid": pid,
            "debug_port": _extract_debug_port(command),
            "command": command,
        })
    return matched


def _launch_issues(proc: dict[str, Any]) -> list[str]:
    flags = proc["command"].split(" -- ", 1)[0].split()
    issues = []
    if "--use-mock-keychain" not in flags:
        issues.append("missing_mock_keychain_flag")
    if "--profile-directory=Default" not in flags:
        issues.append("missing_default_profile_flag")
    if any(f.startswith("--remote-debugging-address=") and f != "--remote-debugging-address=127.0.0.1" for f in flags):
        issues.append("non_loopback_debugger")
    return issues


def _local_cdp_json(port: int, path: str, timeout: float) -> Any:
    """Never follow a redirect or use an HTTP proxy for a debugger request."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        if resp.status == 200:
            return json.loads(resp.read(8 * 1024 * 1024))
    except (OSError, ValueError, http.client.HTTPException):
        pass
    finally:
        conn.close()
    return None


def check_cdp_port(port: int | None, timeout: float = 0.6) -> dict[str, Any] | None:
    if not port or not 1 <= port <= 65535:
        return None
    data = _local_cdp_json(port, "/json/version", timeout)
    ws = str(data.get("webSocketDebuggerUrl") or "") if isinstance(data, dict) else ""
    if re.fullmatch(rf"ws://127\.0\.0\.1:{port}/devtools/browser/[A-Za-z0-9_-]+", ws):
        return {"port": port, "browser": data.get("Browser", ""), "ws_url": ws}
    return None


def _owns_listener(pid: int, port: int) -> bool:
    """Require the exact browser PID to own the loopback listener, even after a port race."""
    try:
        result = subprocess.run(
            ["/usr/sbin/lsof" if sys.platform == "darwin" else "lsof", "-nP", "-a", "-p", str(pid), f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpn"],
            capture_output=True, text=True, timeout=2.0,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    lines = result.stdout.splitlines()
    return result.returncode == 0 and f"p{pid}" in lines and f"n127.0.0.1:{port}" in lines


def _read_devtools_active_port(profile_dir: Path) -> int | None:
    active_file = profile_dir / "DevToolsActivePort"
    try:
        first_line = active_file.read_text(encoding="utf-8", errors="ignore").splitlines()[0].strip()
        port = int(first_line)
        return port if 1 <= port <= 65535 else None
    except (OSError, IndexError, ValueError):
        return None


def _candidate_debug_ports(
    profile_dir: Path,
    procs: list[dict[str, Any]],
    configured_port: int | None,
) -> list[int]:
    ports: list[int] = []
    for proc in procs:
        p = proc.get("debug_port")
        if isinstance(p, int) and 1 <= p <= 65535 and p not in ports:
            ports.append(p)
    active = _read_devtools_active_port(profile_dir)
    if active and active not in ports:
        ports.append(active)
    if isinstance(configured_port, int) and 1 <= configured_port <= 65535 and configured_port not in ports:
        ports.append(configured_port)
    return ports


def _find_active_cdp(
    profile_dir: Path,
    procs: list[dict[str, Any]],
    configured_port: int | None,
    *,
    timeout: float = 2.0,
) -> dict[str, Any] | None:
    if len(procs) != 1:
        return None
    for port in _candidate_debug_ports(profile_dir, procs, configured_port):
        info = check_cdp_port(port, timeout=timeout)
        if info and _owns_listener(procs[0]["pid"], port):
            return info
    return None


def resolve_chrome_devtools_mcp_binary(
    *,
    volume_root: Path | None = None,
    override_path: str | Path | None = None,
) -> Path:
    """Resolve the canonical `chrome-devtools-mcp` binary strictly inside `<vol>/System/Environments`.

    Verifies every parent boundary (`<vol>`, `System`, `Environments`) is a real non-symlink directory
    under the canonical volume root and rejects any binary (or symlink target) escaping `Environments`.
    Never falls back to `PATH` or internal SSD paths.
    """
    vol = Path(volume_root) if volume_root is not None else Path("/Volumes/WD_BLACK")
    if volume_root is None and str(vol) != "/Volumes/WD_BLACK":
        raise RuntimeError(f"Non-canonical WD_BLACK volume rejected: {vol}")
    if not vol.is_dir():
        raise RuntimeError(f"WD_BLACK storage volume is not mounted ({vol}).")
    vol_real = vol.resolve(strict=True)

    sys_dir = vol / "System"
    if sys_dir.is_symlink() or not sys_dir.is_dir():
        raise RuntimeError(f"WD_BLACK System directory is missing or symlinked ({sys_dir}).")
    sys_real = sys_dir.resolve(strict=True)
    try:
        sys_real.relative_to(vol_real)
    except ValueError as exc:
        raise RuntimeError(f"WD_BLACK System escapes volume root: {sys_real}") from exc

    env_dir = sys_dir / "Environments"
    if env_dir.is_symlink() or not env_dir.is_dir():
        raise RuntimeError(f"WD_BLACK Environments directory is missing or symlinked ({env_dir}).")
    env_real = env_dir.resolve(strict=True)
    try:
        env_real.relative_to(sys_real)
    except ValueError as exc:
        raise RuntimeError(f"WD_BLACK Environments escapes System root: {env_real}") from exc

    if override_path is not None and str(override_path).strip():
        cand = Path(str(override_path).strip())
        if cand.name != "chrome-devtools-mcp" or not cand.is_file() or not os.access(cand, os.X_OK):
            raise RuntimeError(f"Invalid chrome-devtools-mcp override binary: {cand}")
        real_cand = cand.resolve(strict=True)
        try:
            real_cand.relative_to(env_real)
        except ValueError as exc:
            raise RuntimeError(f"chrome-devtools-mcp override escapes WD_BLACK/System/Environments: {real_cand}") from exc
        return cand

    npm_global = env_dir / "npm-global"
    if npm_global.is_symlink():
        raise RuntimeError(f"WD_BLACK npm-global must not be a symlink: {npm_global}")
    bin_path = npm_global / "bin" / "chrome-devtools-mcp"
    if not bin_path.is_file():
        raise RuntimeError(f"`chrome-devtools-mcp` binary not found on WD_BLACK: {bin_path}")
    real_bin = bin_path.resolve(strict=True)
    try:
        real_bin.relative_to(env_real)
    except ValueError as exc:
        raise RuntimeError(f"`chrome-devtools-mcp` escapes WD_BLACK/System/Environments: {real_bin}") from exc
    if not os.access(bin_path, os.X_OK):
        raise RuntimeError(f"`chrome-devtools-mcp` binary is not executable: {bin_path}")
    return bin_path


def _classify_security_zone(name: str, meta: dict[str, Any] | None) -> str:
    low_name = (name or "").lower()
    raw = str((meta or {}).get("security_zone") or "").strip().lower()
    if raw in ("automation", "throwaway_qa"):
        return raw
    if "qa" in low_name or "throwaway" in low_name or "ephemeral" in low_name:
        return "throwaway_qa"
    return "automation"


def _classify_cdp_owner(
    *,
    procs: list[dict[str, Any]],
    configured_port: int | None,
    live_port: int | None,
    foreign_listener: bool,
    launch_issues: list[str],
) -> str:
    if len(procs) > 1:
        return "multiple_processes"
    if not procs:
        return "foreign_listener" if foreign_listener else "stopped"
    if launch_issues:
        return "unverified_launch"
    if live_port and configured_port and live_port == configured_port:
        return "managed_matching"
    if live_port and configured_port and live_port != configured_port:
        return "managed_port_mismatch"
    if live_port and not configured_port:
        return "managed_port_mismatch"
    if foreign_listener:
        return "foreign_listener"
    return "cdp_not_ready"


def get_profile_cdp_state(
    sf_root: Path,
    name: str | None = None,
    *,
    manifest: dict[str, Any] | None = None,
    ps_snapshot: list[tuple[int, str]] | None = None,
    timeout: float = 0.6,
) -> dict[str, Any]:
    """Single read-only source of truth for a managed Chrome profile's canonical path, port, owner, and CDP readiness."""
    manifest = manifest if manifest is not None else parse_chrome_profiles_manifest(sf_root)
    target_name = (name or manifest["default_profile"]).strip()
    meta = manifest["profiles"].get(target_name) or {}
    pdir = resolve_profile_dir(sf_root, target_name)
    exists = pdir.is_dir()
    configured_port = meta.get("debug_port") if isinstance(meta.get("debug_port"), int) else None
    procs = find_profile_processes(pdir, include_helpers=False, ps_snapshot=ps_snapshot) if exists else []

    cdp = check_cdp_port(configured_port, timeout=timeout) if (exists and configured_port) else None
    foreign_listener = bool(cdp) and (len(procs) != 1 or not _owns_listener(procs[0]["pid"], configured_port))
    if foreign_listener:
        cdp = None
    if procs and not cdp:
        cdp = _find_active_cdp(pdir, procs, configured_port, timeout=timeout)

    live_port = int(cdp["port"]) if (isinstance(cdp, dict) and isinstance(cdp.get("port"), int)) else None
    launch_issues: list[str] = []
    for proc in procs:
        launch_issues.extend(_launch_issues(proc))

    leases = active_profile_leases(target_name)
    lease_owners = sorted({
        str(item.get("owner") or item.get("project") or f"pid:{item.get('pid')}")
        for item in leases
        if isinstance(item, dict)
    })
    owner_classification = _classify_cdp_owner(
        procs=procs,
        configured_port=configured_port,
        live_port=live_port,
        foreign_listener=foreign_listener,
        launch_issues=launch_issues,
    )
    cdp_ready_on_configured_port = bool(
        meta
        and exists
        and owner_classification == "managed_matching"
        and configured_port is not None
        and live_port == configured_port
    )
    return {
        "profile": target_name,
        "registered": bool(meta),
        "path": str(pdir),
        "exists": exists,
        "security_zone": _classify_security_zone(target_name, meta),
        "keychain_mode": meta.get("keychain_mode") or DEFAULT_KEYCHAIN_MODE,
        "profile_directory": meta.get("profile_directory") or DEFAULT_PROFILE_DIRECTORY,
        "configured_debug_port": configured_port,
        "live_debug_port": live_port,
        "cdp_active": bool(cdp),
        "cdp_ready_on_configured_port": cdp_ready_on_configured_port,
        "running": bool(procs),
        "pids": [p["pid"] for p in procs],
        "listener_pid": procs[0]["pid"] if (cdp and len(procs) == 1) else None,
        "foreign_listener": foreign_listener,
        "launch_issues": launch_issues,
        "active_leases": len(leases),
        "lease_owners": lease_owners,
        "owner_classification": owner_classification,
        "ws_url": str((cdp or {}).get("ws_url") or ""),
    }


def live_profile_port(sf_root: Path, name: str) -> int | None:
    """Resolve an existing debugger without opening Chrome or trusting a saved port."""
    meta = parse_chrome_profiles_manifest(sf_root)["profiles"].get(name)
    if not meta:
        return None
    directory = resolve_profile_dir(sf_root, name)
    processes = find_profile_processes(directory)
    if any(_launch_issues(proc) for proc in processes):
        return None
    info = _find_active_cdp(directory, processes, meta.get("debug_port"), timeout=0.6)
    return info["port"] if info else None


def wait_for_cdp_ready(
    port: int, timeout: float = 20.0, poll_interval: float = 0.15, *,
    pid: int | None = None, process: subprocess.Popen | None = None,
) -> dict[str, Any] | None:
    deadline = time.monotonic() + max(0.5, float(timeout))
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            return None
        info = check_cdp_port(port, timeout=min(1.0, max(0.05, deadline - time.monotonic())))
        if info and (pid is None or _owns_listener(pid, port)):
            return info
        time.sleep(poll_interval)
    return None


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("WebSocket closed")
        buf.extend(chunk)
    return bytes(buf)


def _ws_read_text_frame(sock: socket.socket) -> str | None:
    while True:
        hdr = _recv_exact(sock, 2)
        opcode = hdr[0] & 0x0F
        masked = bool(hdr[1] & 0x80)
        length = hdr[1] & 0x7F
        if length == 126:
            length = struct.unpack("!H", _recv_exact(sock, 2))[0]
        elif length == 127:
            length = struct.unpack("!Q", _recv_exact(sock, 8))[0]
        mask_key = _recv_exact(sock, 4) if masked else b""
        payload = _recv_exact(sock, length) if length else b""
        if masked:
            payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
        if opcode == 0x8:  # close
            return None
        if opcode == 0x9:  # ping -> pong
            pong = bytearray([0x8A, 0x80 | min(len(payload), 125)])
            m = os.urandom(4)
            pong.extend(m)
            pong.extend(bytes(b ^ m[i % 4] for i, b in enumerate(payload[:125])))
            sock.sendall(bytes(pong))
            continue
        if opcode in (0x1, 0x0):
            return payload.decode("utf-8", errors="ignore")


def cdp_call_detailed(
    ws_url: str,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    timeout: float = 5.0,
) -> tuple[str, dict[str, Any] | None]:
    """
    Minimal pure-stdlib RFC 6455 WebSocket RPC helper returning explicit outcome status:
      - ("response", result_dict): Chrome returned JSON response for id=1 without "error".
      - ("error", msg_or_none): invalid URL, CDP error payload, or unexpected socket error.
      - ("connect_failed", None): TCP connect or HTTP 101 WebSocket handshake failed.
      - ("sent_disconnected", None): RPC frame sent, then peer closed/reset socket before response.
      - ("timeout", None): timed out waiting for response after sending RPC frame.
    """
    m = re.match(r"^ws://([^:/]+)(?::(\d+))?(/.*)$", ws_url)
    if not m:
        return ("error", None)
    host = m.group(1)
    port = int(m.group(2) or 80)
    path = m.group(3)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    req = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        f"Upgrade: websocket\r\n"
        f"Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        f"Sec-WebSocket-Version: 13\r\n\r\n"
    ).encode("ascii")

    sent = False
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(req)
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    return ("connect_failed", None)
                buf += chunk
            if b"101" not in buf.split(b"\r\n", 1)[0]:
                return ("connect_failed", None)

            body: dict[str, Any] = {"id": 1, "method": method}
            if params:
                body["params"] = params
            payload = json.dumps(body).encode("utf-8")
            mask = os.urandom(4)
            header = bytearray([0x81])
            length = len(payload)
            if length < 126:
                header.append(0x80 | length)
            elif length < 65536:
                header.append(0x80 | 126)
                header.extend(struct.pack("!H", length))
            else:
                header.append(0x80 | 127)
                header.extend(struct.pack("!Q", length))
            header.extend(mask)
            masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            sock.sendall(bytes(header) + masked)
            sent = True

            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                remaining = max(0.05, deadline - time.monotonic())
                sock.settimeout(remaining)
                try:
                    raw = _ws_read_text_frame(sock)
                except (EOFError, ConnectionResetError, BrokenPipeError):
                    return ("sent_disconnected", None)
                except TimeoutError:
                    return ("timeout", None)
                except OSError:
                    return ("error", None)
                if raw is None:
                    return ("sent_disconnected", None)
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict) and msg.get("id") == 1:
                    if "error" in msg:
                        return ("error", msg)
                    return ("response", msg.get("result") if "result" in msg else msg)
            return ("timeout", None)
    except TimeoutError:
        return ("timeout" if sent else "connect_failed", None)
    except OSError:
        return ("sent_disconnected" if sent else "connect_failed", None)


def cdp_call(ws_url: str, method: str, params: dict[str, Any] | None = None, *, timeout: float = 5.0) -> dict[str, Any] | None:
    """Minimal pure-stdlib RFC 6455 WebSocket RPC helper for Chrome DevTools Protocol."""
    status, payload = cdp_call_detailed(ws_url, method, params, timeout=timeout)
    if status == "response":
        return payload if isinstance(payload, dict) else {}
    if status == "error" and isinstance(payload, dict):
        return payload
    return None


def _send_cdp_browser_close_status(ws_url: str, timeout: float = 5.0) -> str:
    """Send CDP `Browser.close` and return explicit status (`response`, `sent_disconnected`, `timeout`, `connect_failed`, `error`)."""
    status, _ = cdp_call_detailed(ws_url, "Browser.close", timeout=timeout)
    return status


def _send_cdp_browser_close(ws_url: str, timeout: float = 5.0) -> bool:
    """Return True ONLY when Chrome explicitly confirmed `Browser.close` with a valid JSON response."""
    return _send_cdp_browser_close_status(ws_url, timeout=timeout) == "response"


def list_cdp_targets(port: int, *, timeout: float = 2.0) -> list[dict[str, Any]]:
    """Return open `page` targets reported by Chrome DevTools `/json/list`."""
    if not port or port <= 0:
        return []
    items = _local_cdp_json(port, "/json/list", timeout)
    if isinstance(items, list):
        return [t for t in items if isinstance(t, dict) and t.get("type") == "page"]
    return []


def get_cdp_window_id(ws_url: str, target_id: str, *, timeout: float = 3.0) -> int | None:
    """Return Chrome windowId owning `target_id` via CDP `Browser.getWindowForTarget`."""
    if not ws_url or not target_id:
        return None
    try:
        win_info = cdp_call(ws_url, "Browser.getWindowForTarget", {"targetId": target_id}, timeout=timeout)
        raw_wid = (win_info or {}).get("windowId")
        return int(raw_wid) if raw_wid is not None else None
    except Exception:
        return None


def active_profile_leases(
    profile_name: str, *, state_root: Path | None = None, prune: bool = False,
) -> list[dict[str, Any]]:
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", profile_name)
    leases_dir = (state_root or runtime_state_dir()) / "leases" / safe
    active = []
    try:
        entries = sorted(leases_dir.iterdir())
    except FileNotFoundError:
        return []
    for lp in entries:
        if not lp.match("lease-*.json"):
            continue
        try:
            data = json.loads(lp.read_text(encoding="utf-8"))
            pid = int(data.get("pid") or -1) if isinstance(data, dict) else -1
            if pid <= 0:
                raise ValueError("missing lease pid")
            os.kill(pid, 0)
        except ProcessLookupError:
            if prune:
                lp.unlink(missing_ok=True)
            continue
        except FileNotFoundError:
            continue
        except (OSError, TypeError, ValueError, OverflowError):
            # Never infer that a profile is idle from unreadable state.
            data = {"exclusive": True}
        active.append(data)
    return active


def has_active_profile_leases(profile_name: str, *, exclude_pid: int | None = None) -> bool:
    return any(exclude_pid is None or item.get("pid") != exclude_pid for item in active_profile_leases(profile_name))


def _keep_manual_window(name: str) -> None:
    """Manual open during automation transfers browser lifetime to the user."""
    path = runtime_state_dir() / "leases" / name / "_lifecycle.json"
    if path.is_file():
        state = json.loads(path.read_text(encoding="utf-8"))
        if state.get("auto_launched") and not state.get("keep_open"):
            state["keep_open"] = True
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(state), encoding="utf-8")
            os.replace(tmp, path)


def create_cdp_target(
    ws_url: str,
    url: str = "about:blank",
    *,
    new_window: bool = True,
    browser_context_id: str | None = None,
    activate: bool = False,
    fetch_window_id: bool = False,
    require_new_window: bool = False,
    timeout: float = 5.0,
) -> dict[str, Any] | None:
    """Create a Chrome tab or isolated window via CDP `Target.createTarget` (same single Chrome process)."""
    target_url = url or "about:blank"
    params: dict[str, Any] = {"url": target_url}
    if browser_context_id:
        params["browserContextId"] = browser_context_id
    if new_window:
        params["newWindow"] = True

    used_new_window = bool(new_window)
    res = cdp_call(ws_url, "Target.createTarget", params, timeout=timeout)
    target_id = str((res or {}).get("targetId") or "")
    if not target_id and not require_new_window:
        # Bidirectional fallback:
        # - If `newWindow: true` is rejected by an older/mock environment -> retry without `newWindow`.
        # - If `newWindow: false` fails (e.g. macOS Chrome running with 0 open windows or startup race) -> retry with `newWindow: true`.
        fallback_params = dict(params)
        if new_window:
            fallback_params.pop("newWindow", None)
            used_new_window = False
        else:
            fallback_params["newWindow"] = True
            used_new_window = True
        res = cdp_call(ws_url, "Target.createTarget", fallback_params, timeout=timeout)
        target_id = str((res or {}).get("targetId") or "")
    if not target_id:
        return None

    window_id: int | None = None
    if activate:
        try:
            cdp_call(ws_url, "Target.activateTarget", {"targetId": target_id}, timeout=min(timeout, 3.0))
        except Exception:
            pass
    if fetch_window_id:
        try:
            win_info = cdp_call(ws_url, "Browser.getWindowForTarget", {"targetId": target_id}, timeout=min(timeout, 3.0))
            raw_wid = (win_info or {}).get("windowId")
            if raw_wid is not None:
                window_id = int(raw_wid)
        except Exception:
            window_id = None

    return {
        "target_id": target_id,
        "window_id": window_id,
        "new_window": used_new_window,
    }


def _terminate_macos_app(pid: int, timeout: float = 5.0) -> bool:
    """Ask a macOS Chrome/Chromium instance to quit cleanly via AppKit (equivalent to Cmd+Q)."""
    if sys.platform != "darwin":
        return False
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    jxa = (
        'ObjC.import("AppKit");'
        f"var app = $.NSRunningApplication.runningApplicationWithProcessIdentifier({pid});"
        'var bid = app && app.bundleIdentifier ? ObjC.unwrap(app.bundleIdentifier) : "";'
        'var name = app && app.localizedName ? ObjC.unwrap(app.localizedName) : "";'
        'var isChrome = /chrome|chromium/i.test(bid) || /chrome|chromium/i.test(name);'
        "(app && isChrome) ? app.terminate : false;"
    )
    try:
        res = subprocess.run(
            ["osascript", "-l", "JavaScript", "-e", jxa],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return res.returncode == 0 and res.stdout.strip().lower() == "true"
    except (OSError, subprocess.SubprocessError):
        return False


def _wait_for_helpers_exit(
    profile_dir: Path,
    timeout: float = 3.0,
    poll_interval: float = 0.15,
) -> bool:
    """Passively wait for helper processes (NetworkService/StorageService) to finish flushing after main exit."""
    deadline = time.monotonic() + max(0.0, float(timeout))
    while time.monotonic() < deadline:
        if not find_profile_processes(profile_dir, include_helpers=True):
            return True
        time.sleep(poll_interval)
    return not find_profile_processes(profile_dir, include_helpers=True)


def _validate_path_segment(segment: str, label: str) -> str:
    clean = str(segment or "").strip()
    if not clean or "/" in clean or "\\" in clean or "\x00" in clean or clean in (".", ".."):
        raise ChromeProfileRepairError(f"Invalid {label}: {segment!r}", error_code="invalid_structure", status_code=400)
    return clean


def _open_profile_dir_fd(profile_dir: Path, *, profiles_root_path: Path | None = None) -> int:
    """Open `profile_dir` safely via resolved parent + O_DIRECTORY|O_NOFOLLOW (anti-symlink TOCTOU)."""
    prof_name = _validate_path_segment(profile_dir.name, "profile directory name")
    try:
        parent_resolved = profile_dir.parent.resolve(strict=True)
    except OSError as exc:
        raise ChromeProfileRepairError(
            f"Profile parent directory is unavailable: {profile_dir.parent}",
            error_code="invalid_structure",
            status_code=400,
        ) from exc
    if profiles_root_path is not None:
        try:
            root_resolved = profiles_root_path.resolve(strict=True)
        except OSError as exc:
            raise ChromeProfileRepairError(
                f"Profiles root is unavailable: {profiles_root_path}",
                error_code="invalid_structure",
                status_code=400,
            ) from exc
        if parent_resolved != root_resolved:
            raise ChromeProfileRepairError(
                f"Chrome profile escapes profiles root: {prof_name}",
                error_code="symlink_blocked",
                status_code=400,
            )
    parent_fd = os.open(str(parent_resolved), os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            return os.open(prof_name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ChromeProfileRepairError(
                    f"Chrome profile directory must not be a symlink: {prof_name}",
                    error_code="symlink_blocked",
                    status_code=400,
                ) from exc
            if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                raise ChromeProfileRepairError(
                    f"Chrome profile directory missing or invalid: {prof_name}",
                    error_code="invalid_structure",
                    status_code=400,
                ) from exc
            raise
    finally:
        os.close(parent_fd)


def _open_profile_subdir_fd(
    profile_dir: Path,
    profile_directory: str = DEFAULT_PROFILE_DIRECTORY,
    *,
    profiles_root_path: Path | None = None,
) -> int:
    """Open `<profile_dir>/<profile_directory>` via chained O_DIRECTORY|O_NOFOLLOW dir_fds."""
    sub_name = _validate_path_segment(profile_directory or DEFAULT_PROFILE_DIRECTORY, "profile_directory")
    pdir_fd = _open_profile_dir_fd(profile_dir, profiles_root_path=profiles_root_path)
    try:
        try:
            return os.open(sub_name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=pdir_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ChromeProfileRepairError(
                    f"Chrome profile subdirectory must not be a symlink: {sub_name}",
                    error_code="symlink_blocked",
                    status_code=400,
                ) from exc
            if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                raise ChromeProfileRepairError(
                    f"Chrome profile subdirectory missing or invalid: {sub_name}",
                    error_code="invalid_structure",
                    status_code=400,
                ) from exc
            raise
    finally:
        os.close(pdir_fd)


def _inspect_profile_exit_type(
    profile_dir: Path,
    profile_directory: str = DEFAULT_PROFILE_DIRECTORY,
) -> tuple[str, str | None]:
    """
    Read ONLY `profile.exit_type` metadata via dir_fd + O_NOFOLLOW (never exposes secrets).
    Returns `(state, exit_type)` where `state` is one of: `"missing"`, `"valid"`, `"unreadable"`, `"invalid"`.
    """
    try:
        sub_fd = _open_profile_subdir_fd(profile_dir, profile_directory)
    except ChromeProfileRepairError as exc:
        return ("missing", None) if exc.error_code == "invalid_structure" else ("unreadable", None)
    except OSError:
        return ("unreadable", None)
    try:
        rfd = os.open("Preferences", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=sub_fd)
    except FileNotFoundError:
        return ("missing", None)
    except OSError:
        return ("unreadable", None)
    finally:
        try:
            os.close(sub_fd)
        except OSError:
            pass
    try:
        st = os.fstat(rfd)
        if not stat.S_ISREG(st.st_mode):
            return ("invalid", None)
        with os.fdopen(rfd, "rb") as fh:
            rfd = -1
            raw = fh.read().decode("utf-8", errors="ignore")
    except OSError:
        return ("unreadable", None)
    finally:
        if rfd >= 0:
            try:
                os.close(rfd)
            except OSError:
                pass
    try:
        data = json.loads(raw)
    except ValueError:
        return ("invalid", None)
    if not isinstance(data, dict):
        return ("invalid", None)
    prof = data.get("profile")
    if prof is not None and not isinstance(prof, dict):
        return ("invalid", None)
    val = prof.get("exit_type") if isinstance(prof, dict) else None
    return ("valid", str(val) if isinstance(val, str) and val else None)


def _read_profile_exit_type(
    profile_dir: Path,
    profile_directory: str = DEFAULT_PROFILE_DIRECTORY,
) -> str | None:
    """Read ONLY `profile.exit_type` metadata from Preferences via dir_fd + O_NOFOLLOW (never exposes secrets)."""
    state, val = _inspect_profile_exit_type(profile_dir, profile_directory)
    return val if state == "valid" else None


def _normalize_clean_exit_preferences(
    profile_dir: Path,
    profile_directory: str = DEFAULT_PROFILE_DIRECTORY,
    *,
    profiles_root_path: Path | None = None,
    raise_on_symlink: bool = False,
) -> bool:
    """Clear Chromium sticky-crash `profile.exit_type` via dir_fd + O_NOFOLLOW ONLY with 0 main/helper PIDs."""
    if find_profile_processes(profile_dir, include_helpers=True):
        return False
    try:
        sub_fd = _open_profile_subdir_fd(
            profile_dir,
            profile_directory,
            profiles_root_path=profiles_root_path,
        )
    except ChromeProfileRepairError:
        if raise_on_symlink:
            raise
        return False
    except OSError:
        return False

    tmp_name = f".Preferences.sf_tmp.{os.getpid()}.{time.time_ns()}"
    tmp_created = False
    try:
        try:
            rfd = os.open("Preferences", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=sub_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP and raise_on_symlink:
                raise ChromeProfileRepairError(
                    "Chrome Preferences must not be a symlink",
                    error_code="symlink_blocked",
                    status_code=400,
                ) from exc
            return False

        try:
            st = os.fstat(rfd)
            if not stat.S_ISREG(st.st_mode):
                if raise_on_symlink:
                    raise ChromeProfileRepairError(
                        "Chrome Preferences must be a regular file",
                        error_code="invalid_structure",
                        status_code=400,
                    )
                return False
            orig_mode = (st.st_mode & 0o777) or 0o600
            orig_identity = (st.st_dev, st.st_ino)
            with os.fdopen(rfd, "rb") as fh:
                rfd = -1
                data = json.loads(fh.read().decode("utf-8"))
        except (OSError, ValueError):
            return False
        finally:
            if rfd >= 0:
                try:
                    os.close(rfd)
                except OSError:
                    pass

        if not isinstance(data, dict):
            return False
        prof = data.get("profile")
        if not isinstance(prof, dict):
            return False

        changed = False
        if prof.get("exit_type") in ("Crashed", "SessionEnded"):
            prof["exit_type"] = "Normal"
            changed = True
        if prof.get("exited_cleanly") is False:
            prof["exited_cleanly"] = True
            changed = True
        if not changed:
            return False

        # Re-verify no process appeared while parsing Preferences.
        if find_profile_processes(profile_dir, include_helpers=True):
            return False

        encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        wfd = os.open(
            tmp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            orig_mode,
            dir_fd=sub_fd,
        )
        tmp_created = True
        try:
            os.fchmod(wfd, orig_mode)
            with os.fdopen(wfd, "wb") as fh:
                wfd = -1
                fh.write(encoded)
                fh.flush()
                os.fsync(fh.fileno())
        finally:
            if wfd >= 0:
                try:
                    os.close(wfd)
                except OSError:
                    pass

        if find_profile_processes(profile_dir, include_helpers=True):
            return False
        try:
            cur_st = os.stat("Preferences", dir_fd=sub_fd, follow_symlinks=False)
        except OSError:
            return False
        if not stat.S_ISREG(cur_st.st_mode) or (cur_st.st_dev, cur_st.st_ino) != orig_identity:
            return False
        os.replace(tmp_name, "Preferences", src_dir_fd=sub_fd, dst_dir_fd=sub_fd)
        tmp_created = False
        try:
            os.fsync(sub_fd)
        except OSError as exc:
            if exc.errno not in (errno.EINVAL, errno.ENOTSUP):
                return False
        return True
    except OSError:
        return False
    finally:
        if tmp_created:
            try:
                os.unlink(tmp_name, dir_fd=sub_fd)
            except OSError:
                pass
        try:
            os.close(sub_fd)
        except OSError:
            pass


def validate_chrome_start_url(url: str | None) -> str:
    """Strictly validate Chrome launch URLs (P1.5 High #7): allow only http://, https://, or about:blank."""
    raw = str(url or "about:blank").strip()
    if not raw:
        return "about:blank"
    if raw.startswith("-"):
        raise ValueError(f"Disallowed Chrome URL (must not start with '-'): {raw!r}")
    if any(ch in raw for ch in ("\x00", "\r", "\n", "\t", " ", "`", "$", ";", "|", "&")):
        raise ValueError(f"Disallowed control/shell character in Chrome URL: {raw!r}")
    if raw == "about:blank":
        return "about:blank"
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError(
            f"Unsupported Chrome URL scheme ({parsed.scheme or 'none'}): only http://, https://, and about:blank are allowed."
        )
    return raw


def build_chrome_args(
    user_data_dir: Path | str,
    debug_port: int,
    start_url: str | None = None,
    *,
    profile_directory: str = DEFAULT_PROFILE_DIRECTORY,
    keychain_mode: str = DEFAULT_KEYCHAIN_MODE,
    new_window: bool = True,
) -> list[str]:
    args = [
        f"--user-data-dir={os.path.abspath(os.fspath(user_data_dir))}",
        f"--profile-directory={profile_directory or DEFAULT_PROFILE_DIRECTORY}",
        "--remote-debugging-address=127.0.0.1",
        f"--remote-debugging-port={int(debug_port)}",
    ]
    if (keychain_mode or DEFAULT_KEYCHAIN_MODE).lower() == "mock":
        args.append("--use-mock-keychain")
    args.extend([
        "--no-first-run",
        "--no-default-browser-check",
    ])
    if new_window:
        args.append("--new-window")
    if start_url:
        safe_url = validate_chrome_start_url(start_url)
        args.extend(["--", safe_url])
    return args


def _has_singleton_locks(profile_dir: Path) -> list[str]:
    """Return real Chromium ProcessSingleton locks currently on disk (excludes DevToolsActivePort)."""
    found: list[str] = []
    for name in _SINGLETON_LOCK_FILES:
        p = profile_dir / name
        if p.exists() or p.is_symlink():
            found.append(name)
    return found


def _has_lock_files(profile_dir: Path) -> list[str]:
    found: list[str] = []
    for name in _LOCK_FILES:
        p = profile_dir / name
        if p.exists() or p.is_symlink():
            found.append(name)
    return found


def clean_stale_locks(
    profile_dir: Path,
    *,
    profiles_root_path: Path | None = None,
    strict: bool = False,
) -> list[str]:
    """Remove stale Singleton* / DevToolsActivePort locks via dir_fd ONLY if no Chrome process is alive."""
    if find_profile_processes(profile_dir, include_helpers=True):
        return []
    try:
        pdir_fd = _open_profile_dir_fd(profile_dir, profiles_root_path=profiles_root_path)
    except (OSError, ChromeProfileRepairError):
        if strict:
            raise
        return []
    try:
        # An unrecognized binary or a separate launcher may already own Chromium's singleton.
        try:
            target = os.readlink("SingletonLock", dir_fd=pdir_fd)
        except OSError:
            target = ""
        if target:
            match = re.search(r"-(\d+)$", target)
            if match:
                try:
                    os.kill(int(match.group(1)), 0)
                except ProcessLookupError:
                    pass
                else:
                    raise ProfileLockError("Chrome SingletonLock is owned by a live process")
        removed: list[str] = []
        for name in _LOCK_FILES:
            try:
                os.unlink(name, dir_fd=pdir_fd)
                removed.append(name)
            except FileNotFoundError:
                pass
            except OSError as exc:
                if strict:
                    raise ChromeProfileRepairError(
                        f"Không thể xóa file khóa cũ '{name}': {exc}",
                        error_code="repair_failed",
                        status_code=500,
                    ) from exc
        if removed:
            try:
                os.fsync(pdir_fd)
            except OSError as exc:
                if strict and exc.errno not in (errno.EINVAL, errno.ENOTSUP):
                    raise ChromeProfileRepairError(
                        f"Không thể fsync thư mục profile sau khi dọn khóa: {exc}",
                        error_code="repair_failed",
                        status_code=500,
                    ) from exc
        return removed
    finally:
        os.close(pdir_fd)


def allocate_next_debug_port(sf_root: Path, *, start_port: int = 9226) -> int:
    manifest = parse_chrome_profiles_manifest(sf_root)
    used = {
        int(meta["debug_port"])
        for meta in manifest["profiles"].values()
        if meta.get("debug_port")
    }
    port = start_port
    while port in used:
        port += 2
    return port


def _render_launcher_script(profile_name: str, debug_port: int, start_url: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", str(profile_name or "")):
        raise ValueError(f"Invalid Chrome profile name for launcher: {profile_name!r}")
    safe_url = validate_chrome_start_url(start_url)
    quoted_profile = shlex.quote(profile_name)
    quoted_url = shlex.quote(safe_url)
    return f"""#!/usr/bin/env bash
set -euo pipefail
# Generated by sf chrome create. Resolve the current port (initially {int(debug_port)}) at runtime.
PROFILE_NAME={quoted_profile}
DEFAULT_START_URL={quoted_url}
START_URL="${{1:-$DEFAULT_START_URL}}"
root="${{SF_ROOT:-}}"
if [[ -z "$root" ]]; then
  root="$(cd "$(dirname "${{BASH_SOURCE[0]}}")" && pwd)"
  while [[ "$root" != "/" && ! -f "$root/scripts/chrome_profiles.py" ]]; do
    root="$(dirname "$root")"
  done
  if [[ "$root" == "/" ]]; then root=/Volumes/WD_BLACK/Documents/SoftwareFactory; fi
fi
exec python3 "$root/scripts/chrome_profiles.py" --sf-root "$root" open --wait-ready -- "$PROFILE_NAME" "$START_URL"
"""


def _append_profile_to_factory_yaml(
    sf_root: Path,
    *,
    name: str,
    scope: str,
    project: str,
    description: str,
    debug_port: int,
    start_url: str,
) -> None:
    fy = sf_root / "factory.yaml"
    if not fy.is_file():
        raise FileNotFoundError(f"factory.yaml not found at {fy}")

    lines = fy.read_text(encoding="utf-8").splitlines(keepends=True)
    in_shared = False
    in_chrome = False
    in_profiles = False
    insert_idx: int | None = None

    for idx, raw_line in enumerate(lines):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if indent == 0:
            if in_profiles and insert_idx is None:
                insert_idx = idx
            in_shared = stripped.rstrip(":") == "shared"
            in_chrome = False
            in_profiles = False
            continue
        if in_shared and indent == 2:
            if in_profiles and insert_idx is None:
                insert_idx = idx
            in_chrome = stripped.rstrip(":") == "chrome_profiles"
            in_profiles = False
            continue
        if in_chrome and indent == 4:
            if in_profiles and insert_idx is None:
                insert_idx = idx
            in_profiles = stripped.rstrip(":") == "profiles"
            continue

    if insert_idx is None and in_profiles:
        insert_idx = len(lines)
    if insert_idx is None:
        raise RuntimeError("Could not locate `shared.chrome_profiles.profiles:` section in factory.yaml")

    # Insert right before any trailing blank lines preceding the next section
    while insert_idx > 0 and lines[insert_idx - 1].strip() == "":
        insert_idx -= 1

    safe_desc = description.replace('"', '\\"')
    safe_url = start_url.replace('"', '\\"')
    safe_proj = f'"{project}"' if project == "*" else project
    block = (
        f"      {name}:\n"
        f"        scope: {scope}\n"
        f"        project: {safe_proj}\n"
        f'        description: "{safe_desc}"\n'
        f"        debug_port: {int(debug_port)}\n"
        f"        profile_directory: {DEFAULT_PROFILE_DIRECTORY}\n"
        f"        keychain_mode: {DEFAULT_KEYCHAIN_MODE}\n"
        f'        start_url: "{safe_url}"\n'
    )
    lines.insert(insert_idx, block)
    tmp_fy = fy.with_name(".factory.yaml.tmp.chrome")
    tmp_fy.write_text("".join(lines), encoding="utf-8")
    os.replace(tmp_fy, fy)


_PROJECT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,60}$")


def parse_registered_projects(sf_root: Path) -> dict[str, dict[str, Any]]:
    """Parse top-level `projects:` registry from factory.yaml without PyYAML."""
    fy = sf_root / "factory.yaml"
    projects: dict[str, dict[str, Any]] = {}
    if not fy.is_file():
        return projects

    in_projects = False
    cur_proj: str | None = None
    for raw_line in fy.read_text(encoding="utf-8", errors="ignore").splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if indent == 0:
            in_projects = stripped.rstrip(":") == "projects"
            cur_proj = None
            continue
        if not in_projects:
            continue
        if indent == 2 and stripped.endswith(":"):
            cur_proj = stripped[:-1].strip()
            projects[cur_proj] = {
                "name": cur_proj,
                "category": "",
                "status": "paused",
                "path": "",
                "description": "",
            }
            continue
        if indent >= 4 and cur_proj is not None and ":" in stripped:
            key, _, val = stripped.partition(":")
            key = key.strip()
            if key in ("category", "status", "path", "description"):
                projects[cur_proj][key] = _strip_quotes(val)
    return projects


def resolve_project_chrome(
    sf_root: Path,
    project_name: str,
    *,
    manifest: dict[str, Any] | None = None,
    proot: Path | None = None,
) -> dict[str, Any]:
    """Resolve the active Chrome profile route for a project (explicit route > owning profile > default)."""
    clean_proj = project_name.strip().rstrip("/").split("/")[-1]
    manifest = manifest if manifest is not None else parse_chrome_profiles_manifest(sf_root)
    profiles = manifest["profiles"]
    routes = manifest["project_routes"]
    default_name = str(manifest.get("default_profile") or DEFAULT_PROFILE_NAME)

    explicit = False
    chosen: str | None = None
    if clean_proj in routes and routes[clean_proj] in profiles:
        chosen = routes[clean_proj]
        explicit = True
    else:
        for pname, meta in profiles.items():
            owner = str(meta.get("project") or "").strip().rstrip("/")
            if owner and owner != "*" and (owner == clean_proj or owner.split("/")[-1] == clean_proj):
                chosen = pname
                break
    if not chosen:
        chosen = default_name if default_name in profiles else (next(iter(profiles), DEFAULT_PROFILE_NAME))

    meta = profiles.get(chosen) or {}
    pdir = (proot / chosen) if proot is not None else resolve_profile_dir(sf_root, chosen)
    return {
        "project": clean_proj,
        "profile": chosen,
        "explicit": explicit,
        "path": str(pdir),
        "debug_port": int(meta.get("debug_port") or 9220),
        "profile_directory": meta.get("profile_directory") or DEFAULT_PROFILE_DIRECTORY,
        "keychain_mode": meta.get("keychain_mode") or DEFAULT_KEYCHAIN_MODE,
        "start_url": meta.get("start_url") or "about:blank",
        "scope": meta.get("scope") or ("shared" if chosen == default_name else "dedicated"),
    }


def list_project_routes(
    sf_root: Path,
    *,
    include_archived: bool = False,
    manifest: dict[str, Any] | None = None,
    profiles: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return every registered project with its currently effective Chrome profile route."""
    projects = parse_registered_projects(sf_root)
    manifest = manifest if manifest is not None else parse_chrome_profiles_manifest(sf_root)
    explicit_routes = manifest["project_routes"]
    proot = (sf_root / manifest["root_rel"]).resolve() if manifest.get("root_rel") else profiles_root(sf_root)
    plist = profiles if profiles is not None else list_profiles(sf_root, include_size=False)
    profiles_info = {p["name"]: p for p in plist}

    status_order = {"active": 0, "paused": 1, "sandbox": 2, "archived": 3}
    items: list[dict[str, Any]] = []
    for pname, pmeta in projects.items():
        status = pmeta.get("status") or "paused"
        if not include_archived and status == "archived" and pname not in explicit_routes:
            continue
        resolved = resolve_project_chrome(sf_root, pname, manifest=manifest, proot=proot)
        pinfo = profiles_info.get(resolved["profile"]) or {}
        items.append({
            "project": pname,
            "category": pmeta.get("category", ""),
            "status": status,
            "project_path": pmeta.get("path", ""),
            "description": pmeta.get("description", ""),
            "profile": resolved["profile"],
            "explicit": resolved["explicit"],
            "debug_port": resolved["debug_port"],
            "profile_path": resolved["path"],
            "scope": resolved["scope"],
            "running": bool(pinfo.get("running", False)),
        })

    # Include any explicit route whose project key wasn't in `projects:`
    for pname in sorted(explicit_routes):
        if pname in projects:
            continue
        resolved = resolve_project_chrome(sf_root, pname, manifest=manifest, proot=proot)
        pinfo = profiles_info.get(resolved["profile"]) or {}
        items.append({
            "project": pname,
            "category": "",
            "status": "custom",
            "project_path": "",
            "description": "",
            "profile": resolved["profile"],
            "explicit": True,
            "debug_port": resolved["debug_port"],
            "profile_path": resolved["path"],
            "scope": resolved["scope"],
            "running": bool(pinfo.get("running", False)),
        })

    items.sort(key=lambda r: (status_order.get(r["status"], 9), r["project"]))
    return items


def _write_project_routes_to_factory_yaml(sf_root: Path, routes: dict[str, str]) -> None:
    fy = sf_root / "factory.yaml"
    if not fy.is_file():
        raise FileNotFoundError(f"factory.yaml not found at {fy}")

    lines = fy.read_text(encoding="utf-8").splitlines(keepends=True)
    in_shared = False
    in_chrome = False
    routes_start: int | None = None
    routes_end: int | None = None
    chrome_insert_idx: int | None = None

    for idx, raw_line in enumerate(lines):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if indent == 0:
            if routes_start is not None and routes_end is None:
                routes_end = idx
            if in_chrome and chrome_insert_idx is None:
                chrome_insert_idx = idx
            in_shared = stripped.rstrip(":") == "shared"
            in_chrome = False
            continue
        if in_shared and indent == 2:
            if routes_start is not None and routes_end is None:
                routes_end = idx
            if in_chrome and chrome_insert_idx is None:
                chrome_insert_idx = idx
            in_chrome = stripped.rstrip(":") == "chrome_profiles"
            continue
        if in_chrome and indent == 4:
            key = stripped.partition(":")[0].strip()
            if routes_start is not None and routes_end is None:
                routes_end = idx
            if key == "project_routes":
                routes_start = idx
            elif key in ("lifecycle_policy", "profiles") and chrome_insert_idx is None:
                chrome_insert_idx = idx

    if routes_start is not None and routes_end is None:
        routes_end = len(lines)
    if routes_start is None and chrome_insert_idx is None:
        raise RuntimeError("Could not locate `shared.chrome_profiles:` section in factory.yaml")

    block_lines = ["    project_routes:\n"]
    for proj in sorted(routes.keys()):
        block_lines.append(f"      {proj}: {routes[proj]}\n")

    if routes_start is not None and routes_end is not None:
        while routes_end > routes_start + 1 and lines[routes_end - 1].strip() == "":
            routes_end -= 1
        lines[routes_start:routes_end] = block_lines
    else:
        assert chrome_insert_idx is not None
        lines[chrome_insert_idx:chrome_insert_idx] = block_lines

    tmp_fy = fy.with_name(".factory.yaml.tmp.routes")
    tmp_fy.write_text("".join(lines), encoding="utf-8")
    os.replace(tmp_fy, fy)


def _sync_project_env_after_route(sf_root: Path, project_name: str, resolved: dict[str, Any]) -> str | None:
    """Keep project local `.env` overrides (e.g. feedcontrolbot runner `.env`) synced with saved route."""
    if project_name != "feedcontrolbot":
        return None
    env_path = sf_root / "projects/automation/feedcontrolbot/app/feedcrawler-runner/.env"
    if not env_path.is_file():
        return None

    orig_lines = env_path.read_text(encoding="utf-8").splitlines(keepends=True)
    new_lines: list[str] = []
    saw_dir = False
    saw_port = False
    for line in orig_lines:
        stripped = line.strip()
        if stripped.startswith("CHROME_PROFILE_DIR="):
            new_lines.append(f"CHROME_PROFILE_DIR={resolved['path']}\n")
            saw_dir = True
        elif stripped.startswith("CHROME_DEBUG_PORT="):
            new_lines.append(f"CHROME_DEBUG_PORT={int(resolved['debug_port'])}\n")
            saw_port = True
        else:
            new_lines.append(line)
    if not saw_dir:
        new_lines.append(f"CHROME_PROFILE_DIR={resolved['path']}\n")
    if not saw_port:
        new_lines.append(f"CHROME_DEBUG_PORT={int(resolved['debug_port'])}\n")

    tmp_env = env_path.with_name(".env.tmp.chrome_route")
    tmp_env.write_text("".join(new_lines), encoding="utf-8")
    os.replace(tmp_env, env_path)
    return str(env_path)


def set_project_routes(sf_root: Path, updates: dict[str, str]) -> dict[str, Any]:
    """Validate, persist project->Chrome profile routes in factory.yaml, and sync dependent `.env` files."""
    if not isinstance(updates, dict) or not updates:
        raise ValueError("Routes mapping must be a non-empty object of {project: profile}.")

    manifest = parse_chrome_profiles_manifest(sf_root)
    valid_profiles = set(manifest["profiles"].keys())
    merged = dict(manifest["project_routes"])

    cleaned_updates: dict[str, str] = {}
    for raw_proj, raw_prof in updates.items():
        proj = str(raw_proj or "").strip()
        prof = str(raw_prof or "").strip()
        if not _PROJECT_NAME_RE.match(proj):
            raise ValueError(f"Invalid project name: {proj!r}")
        if prof not in valid_profiles:
            raise ValueError(f"Unknown Chrome profile {prof!r} for project {proj!r}. Available: {sorted(valid_profiles)}")
        merged[proj] = prof
        cleaned_updates[proj] = prof

    _write_project_routes_to_factory_yaml(sf_root, merged)

    synced_files: list[str] = []
    for proj in cleaned_updates:
        resolved = resolve_project_chrome(sf_root, proj)
        synced = _sync_project_env_after_route(sf_root, proj, resolved)
        if synced:
            synced_files.append(synced)

    return {
        "ok": True,
        "updated": cleaned_updates,
        "synced_files": synced_files,
        "routes": list_project_routes(sf_root),
    }


def create_profile(
    sf_root: Path,
    name: str,
    *,
    project: str = "",
    description: str = "",
    debug_port: int | None = None,
    start_url: str = "about:blank",
    scope: str = "dedicated",
    write_launcher: str | Path | None = None,
    route_project: str = "",
) -> dict[str, Any]:
    """Create & register a new centralized Chrome profile with canonical session-hygiene settings."""
    clean_name = name.strip()
    if not _PROFILE_NAME_RE.match(clean_name):
        raise ValueError(
            f"Invalid profile name {name!r}: must match ^[a-z0-9][a-z0-9_-]{{1,40}}$ (lowercase letters, digits, -, _)."
        )
    if scope not in ("dedicated", "shared"):
        raise ValueError(f"Invalid scope {scope!r}: expected 'dedicated' or 'shared'.")

    manifest = parse_chrome_profiles_manifest(sf_root)
    if clean_name in manifest["profiles"]:
        raise ValueError(f"Chrome profile {clean_name!r} is already registered in factory.yaml.")

    pdir = resolve_profile_dir(sf_root, clean_name)
    if pdir.exists():
        raise ValueError(f"Chrome profile directory already exists on disk: {pdir}")

    used_ports = {
        int(meta["debug_port"]): pname
        for pname, meta in manifest["profiles"].items()
        if meta.get("debug_port")
    }
    if debug_port is None:
        port = allocate_next_debug_port(sf_root)
    else:
        port = int(debug_port)
        if not (9200 <= port <= 9999):
            raise ValueError(f"debug_port must be between 9200 and 9999 (got {port}).")
        if port in used_ports:
            raise ValueError(f"debug_port {port} is already assigned to profile {used_ports[port]!r}.")

    resolved_project = project.strip()
    if not resolved_project and scope == "shared":
        resolved_project = "*"
    resolved_desc = description.strip() or (
        f"Dedicated Chrome profile for {resolved_project or clean_name} (canonical --use-mock-keychain)"
    )

    safe_start_url = validate_chrome_start_url(start_url or "about:blank")
    pdir.mkdir(parents=True, exist_ok=False, mode=0o700)
    try:
        os.chmod(pdir, 0o700)
    except OSError:
        pass
    _append_profile_to_factory_yaml(
        sf_root,
        name=clean_name,
        scope=scope,
        project=resolved_project,
        description=resolved_desc,
        debug_port=port,
        start_url=safe_start_url,
    )

    launcher_written: str | None = None
    if write_launcher:
        lp = Path(write_launcher)
        if not lp.is_absolute():
            lp = (sf_root / lp).resolve()
        lp.parent.mkdir(parents=True, exist_ok=True)
        lp.write_text(_render_launcher_script(clean_name, port, safe_start_url), encoding="utf-8")
        lp.chmod(0o755)
        launcher_written = str(lp)

    routed_project: str | None = None
    route_target = route_project.strip()
    if route_target:
        set_project_routes(sf_root, {route_target: clean_name})
        routed_project = route_target

    return {
        "ok": True,
        "name": clean_name,
        "scope": scope,
        "project": resolved_project,
        "routed_project": routed_project,
        "description": resolved_desc,
        "path": str(pdir),
        "debug_port": port,
        "profile_directory": DEFAULT_PROFILE_DIRECTORY,
        "keychain_mode": DEFAULT_KEYCHAIN_MODE,
        "start_url": start_url or "about:blank",
        "launcher_script": launcher_written,
    }


def inspect_profile(
    sf_root: Path,
    name: str,
    meta: dict[str, Any] | None = None,
    *,
    include_size: bool = True,
    include_file_count: bool = True,
    proot: Path | None = None,
    ps_snapshot: list[tuple[int, str]] | None = None,
    precomputed_size: str | None = None,
    precomputed_files: int | None = None,
    precomputed_cdp: tuple[bool, dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Inspect a managed profile's metadata ONLY (never reads cookies/tokens/Login Data)."""
    pdir = (proot / name) if proot is not None else resolve_profile_dir(sf_root, name)
    exists = pdir.is_dir()
    meta = meta or {}
    profile_directory = meta.get("profile_directory") or DEFAULT_PROFILE_DIRECTORY
    keychain_mode = meta.get("keychain_mode") or DEFAULT_KEYCHAIN_MODE
    local_state = pdir / "Local State"
    sub_dir = pdir / profile_directory
    cookies_file = sub_dir / "Cookies"
    prefs_file = sub_dir / "Preferences"
    locks = _has_lock_files(pdir) if exists else []
    procs = find_profile_processes(pdir, include_helpers=False, ps_snapshot=ps_snapshot) if exists else []
    debug_port = meta.get("debug_port")
    if precomputed_cdp is not None and precomputed_cdp[0]:
        cdp = precomputed_cdp[1]
    else:
        cdp = check_cdp_port(debug_port) if (exists and debug_port) else None
    foreign_cdp = bool(cdp) and (len(procs) != 1 or not _owns_listener(procs[0]["pid"], debug_port))
    if foreign_cdp:
        cdp = None
    if procs and not cdp:
        cdp = _find_active_cdp(pdir, procs, debug_port, timeout=0.6)
    running = bool(procs)
    orphaned_temps = _count_orphaned_chrome_temps(pdir, profile_directory) if exists else 0
    prefs_state, last_exit_type = (
        _inspect_profile_exit_type(pdir, profile_directory)
        if (exists and not running)
        else ("missing", None)
    )

    issues: list[str] = []
    warnings: list[str] = []
    valid_structure = True
    initialized = local_state.is_file()

    if not exists:
        valid_structure = False
        issues.append("missing_directory")
    else:
        if not initialized:
            nested = [
                child.name
                for child in sorted(pdir.iterdir())
                if child.is_dir() and (child / "Local State").is_file()
            ]
            if nested:
                valid_structure = False
                issues.append(f"nested_profile_dir:{','.join(nested)}")
        if locks and not running:
            warnings.append("stale_lock_files")
        if orphaned_temps > 0:
            warnings.append(f"orphaned_crash_temp_files:{orphaned_temps}")
        if last_exit_type in ("Crashed", "SessionEnded"):
            warnings.append(f"unclean_last_exit:{last_exit_type}")
        elif prefs_state == "invalid":
            warnings.append("preferences_invalid_json")
        elif prefs_state == "unreadable":
            warnings.append("preferences_unreadable")
        try:
            dir_mode = pdir.stat().st_mode & 0o777
            if (dir_mode & 0o077) != 0:
                warnings.append(f"permissive_dir_mode:{oct(dir_mode)}")
        except OSError:
            pass

    if keychain_mode != "mock":
        warnings.append(f"non_mock_keychain_mode:{keychain_mode}")
    if profile_directory != DEFAULT_PROFILE_DIRECTORY:
        warnings.append(f"non_default_profile_directory:{profile_directory}")

    if foreign_cdp:
        warnings.append(f"cdp_port_owner_mismatch:{debug_port}")
    live_debug_port = int(cdp["port"]) if (isinstance(cdp, dict) and isinstance(cdp.get("port"), int)) else None
    if running and live_debug_port and debug_port and live_debug_port != debug_port:
        warnings.append(f"cdp_port_mismatch:configured={debug_port},live={live_debug_port}")
    if running and not cdp:
        warnings.append("cdp_not_ready")
    launch_issues: list[str] = []
    for proc in procs:
        launch_issues.extend(_launch_issues(proc))
    warnings.extend(launch_issues)
    security_zone = _classify_security_zone(name, meta)
    owner_classification = _classify_cdp_owner(
        procs=procs,
        configured_port=debug_port if isinstance(debug_port, int) else None,
        live_port=live_debug_port,
        foreign_listener=foreign_cdp,
        launch_issues=launch_issues,
    )
    cdp_ready_on_configured_port = bool(
        meta
        and exists
        and owner_classification == "managed_matching"
        and isinstance(debug_port, int)
        and live_debug_port == debug_port
    )

    # Check frozen-cookie syndrome (Local State updated > 24h after Cookies)
    cookies_drift_hours: float | None = None
    if initialized and cookies_file.is_file():
        try:
            drift = (local_state.stat().st_mtime - cookies_file.stat().st_mtime) / 3600.0
            if drift > 24.0:
                cookies_drift_hours = round(drift, 1)
                warnings.append(f"cookies_mtime_lag_hours:{cookies_drift_hours}")
        except OSError:
            pass

    if exists and include_size:
        size_val = precomputed_size if precomputed_size is not None else _disk_size_human(pdir)
        if include_file_count:
            files_val = precomputed_files if precomputed_files is not None else _file_count(pdir)
        else:
            files_val = 0
    else:
        size_val = "0B"
        files_val = 0

    return {
        "name": name,
        "scope": meta.get("scope") or ("shared" if name == DEFAULT_PROFILE_NAME else "dedicated"),
        "security_zone": security_zone,
        "path": str(pdir),
        "exists": exists,
        "initialized": initialized,
        "registered": bool(meta),
        "project": meta.get("project", ""),
        "description": meta.get("description", ""),
        "debug_port": debug_port,
        "configured_debug_port": debug_port,
        "live_debug_port": live_debug_port,
        "cdp_ready_on_configured_port": cdp_ready_on_configured_port,
        "listener_pid": procs[0]["pid"] if (cdp and len(procs) == 1) else None,
        "foreign_listener": foreign_cdp,
        "owner_classification": owner_classification,
        "profile_directory": profile_directory,
        "keychain_mode": keychain_mode,
        "start_url": meta.get("start_url") or "about:blank",
        "size": size_val,
        "files": files_val,
        "has_local_state": initialized,
        "has_cookies": cookies_file.is_file(),
        "has_preferences": prefs_file.is_file(),
        "last_used": _fmt_mtime(local_state) or (_fmt_mtime(pdir) if exists else None),
        "cookies_mtime": _fmt_mtime(cookies_file),
        "cookies_drift_hours": cookies_drift_hours,
        "orphaned_temp_files": orphaned_temps,
        "last_exit_type": last_exit_type,
        "lock_files": locks,
        "has_stale_lock": bool(locks and not running),
        "running": running,
        "pids": [p["pid"] for p in procs],
        "cdp_active": bool(cdp),
        "active_leases": len(active_profile_leases(name)),
        "valid_structure": valid_structure,
        "issues": issues,
        "warnings": warnings,
    }


def list_profiles(
    sf_root: Path,
    *,
    include_size: bool = True,
    include_file_count: bool = True,
    manifest: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    manifest = manifest if manifest is not None else parse_chrome_profiles_manifest(sf_root)
    registered: dict[str, dict[str, Any]] = manifest["profiles"]
    root = (sf_root / manifest["root_rel"]).resolve() if manifest.get("root_rel") else profiles_root(sf_root)

    disk_names: set[str] = set()
    if root.is_dir():
        for child in root.iterdir():
            if child.is_dir() and not child.name.startswith("."):
                disk_names.add(child.name)

    def _sort_key(n: str) -> tuple[int, str]:
        scope = (registered.get(n) or {}).get("scope")
        return (0 if scope == "shared" or n == manifest["default_profile"] else 1, n)

    all_names = sorted(set(registered.keys()) | disk_names, key=_sort_key)
    ps_snap = _snapshot_ps_commands()
    pdirs = {n: root / n for n in all_names}
    existing_names = [n for n in all_names if pdirs[n].is_dir()]

    # Batch size & parallel zero-stat file counts with 60s TTL cache per (path, mtime_ns)
    sizes_map: dict[str, str] = {}
    files_map: dict[str, int] = {}
    cdp_map: dict[str, dict[str, Any] | None] = {}

    if include_size and existing_names:
        now_m = time.monotonic()
        now_wall = time.time()
        disk_cache = _load_profile_disk_cache(sf_root)
        disk_cache_dirty = False
        need_size_dirs: list[Path] = []
        need_count_names: list[str] = []
        sigs: dict[str, str] = {}
        for n in existing_names:
            pdir = pdirs[n]
            sig = _profile_sig(pdir)
            sigs[n] = sig
            with _PROFILE_SIZE_CACHE_LOCK:
                hit = _PROFILE_SIZE_CACHE.get(str(pdir))
            if hit and (now_m - hit[0]) < _PROFILE_SIZE_CACHE_TTL and hit[1] == sig:
                sizes_map[n] = hit[2]
                if include_file_count and hit[3] >= 0:
                    files_map[n] = hit[3]
                elif include_file_count:
                    need_count_names.append(n)
                continue
            dhit = disk_cache.get(str(pdir))
            if (
                isinstance(dhit, dict)
                and dhit.get("sig") == sig
                and isinstance(dhit.get("size"), str)
                and dhit["size"] != "?"
                and (now_wall - float(dhit.get("ts", 0.0))) < 600.0
            ):
                sizes_map[n] = dhit["size"]
                if include_file_count:
                    fc_val = dhit.get("files")
                    if isinstance(fc_val, int) and fc_val >= 0:
                        files_map[n] = fc_val
                    else:
                        need_count_names.append(n)
            else:
                need_size_dirs.append(pdir)
                if include_file_count:
                    need_count_names.append(n)

        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(8, max(2, len(existing_names) + 1))) as pool:
            du_fut = pool.submit(_batch_disk_sizes, need_size_dirs) if need_size_dirs else None
            cnt_futs = {n: pool.submit(_file_count, pdirs[n]) for n in need_count_names}
            cdp_futs = {
                n: pool.submit(check_cdp_port, (registered.get(n) or {}).get("debug_port"))
                for n in existing_names
                if (registered.get(n) or {}).get("debug_port")
            }
            if du_fut is not None:
                batch_du = du_fut.result()
                for pdir in need_size_dirs:
                    sizes_map[pdir.name] = batch_du.get(str(pdir), "?")
            for n, fut in cnt_futs.items():
                files_map[n] = fut.result()
            for n, fut in cdp_futs.items():
                cdp_map[n] = fut.result()

        with _PROFILE_SIZE_CACHE_LOCK:
            ts_now = time.monotonic()
            for n in existing_names:
                if n in sizes_map:
                    key = str(pdirs[n])
                    prev = _PROFILE_SIZE_CACHE.get(key)
                    fc = files_map[n] if n in files_map else (prev[3] if prev and prev[1] == sigs[n] else -1)
                    _PROFILE_SIZE_CACHE[key] = (ts_now, sigs[n], sizes_map[n], fc)
                    if n in need_count_names or pdirs[n] in need_size_dirs:
                        disk_cache[key] = {"sig": sigs[n], "size": sizes_map[n], "files": fc, "ts": now_wall}
                        disk_cache_dirty = True
        if disk_cache_dirty:
            _save_profile_disk_cache(sf_root, disk_cache)
    elif existing_names:
        ports_to_check = [
            (n, (registered.get(n) or {}).get("debug_port"))
            for n in existing_names
            if (registered.get(n) or {}).get("debug_port")
        ]
        if len(ports_to_check) > 1:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=min(6, len(ports_to_check))) as pool:
                futs = {n: pool.submit(check_cdp_port, port) for n, port in ports_to_check}
                for n, fut in futs.items():
                    cdp_map[n] = fut.result()
        elif len(ports_to_check) == 1:
            n, port = ports_to_check[0]
            cdp_map[n] = check_cdp_port(port)

    return [
        inspect_profile(
            sf_root,
            name,
            registered.get(name),
            include_size=include_size,
            include_file_count=include_file_count,
            proot=root,
            ps_snapshot=ps_snap,
            precomputed_size=sizes_map.get(name),
            precomputed_files=files_map.get(name),
            precomputed_cdp=(True, cdp_map.get(name)) if name in cdp_map or not (registered.get(name) or {}).get("debug_port") else None,
        )
        for name in all_names
    ]


def find_stray_project_profiles(sf_root: Path) -> list[str]:
    """Detect any Chrome profile directories left inside `projects/` instead of `shared/chrome-profiles/`."""
    projects_dir = sf_root / "projects"
    if not projects_dir.is_dir():
        return []

    strays: list[str] = []
    for cat_dir in sorted(projects_dir.iterdir()):
        if not cat_dir.is_dir() or cat_dir.name.startswith("."):
            continue
        for proj_dir in sorted(cat_dir.iterdir()):
            if not proj_dir.is_dir() or proj_dir.name.startswith("."):
                continue
            for root_str, dirnames, filenames in os.walk(proj_dir):
                cur = Path(root_str)
                rel_parts = cur.relative_to(proj_dir).parts
                depth = len(rel_parts)

                if cur != proj_dir and cur.name in STRAY_PROFILE_DIR_NAMES:
                    strays.append(str(cur.relative_to(sf_root)))
                    dirnames[:] = []
                    continue

                if cur != proj_dir and "Local State" in filenames and "Default" in dirnames:
                    strays.append(str(cur.relative_to(sf_root)))
                    dirnames[:] = []
                    continue

                if depth >= 3:
                    dirnames[:] = []
                    continue

                dirnames[:] = [
                    d
                    for d in sorted(dirnames)
                    if d not in _SCAN_SKIP_DIRS and (d in STRAY_PROFILE_DIR_NAMES or not d.startswith("."))
                ]
    return sorted(set(strays))


def verify_profiles(
    sf_root: Path,
    *,
    manifest: dict[str, Any] | None = None,
    profiles: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    manifest = manifest if manifest is not None else parse_chrome_profiles_manifest(sf_root)
    profiles = profiles if profiles is not None else list_profiles(sf_root, include_size=False, manifest=manifest)
    strays = find_stray_project_profiles(sf_root)
    errors: list[str] = []
    warnings: list[str] = []

    default_name = manifest["default_profile"]
    if default_name not in manifest["profiles"]:
        errors.append(f"Default shared profile {default_name!r} is not registered in factory.yaml")

    ports_seen: dict[int, str] = {}
    for p in profiles:
        name = p["name"]
        if not p["registered"]:
            warnings.append(f"Unregistered profile directory in shared/chrome-profiles/: {name}")
        if not p["exists"]:
            errors.append(f"Registered profile directory missing: {p['path']}")
        if not p["valid_structure"]:
            errors.append(f"Invalid profile structure for {name}: {', '.join(p['issues'])}")
        for w in p.get("warnings", []):
            warnings.append(f"{name}: {w}")
        port = p.get("debug_port")
        if port:
            if port in ports_seen:
                errors.append(f"Duplicate debug_port {port}: used by both {ports_seen[port]} and {name}")
            else:
                ports_seen[port] = name

    for stray in strays:
        errors.append(f"Stray project-local Chrome profile detected: {stray}")

    return {
        "ok": len(errors) == 0,
        "profiles_root": str(profiles_root(sf_root)),
        "default_profile": default_name,
        "lifecycle_policy": manifest["lifecycle_policy"],
        "profile_count": len(profiles),
        "stray_project_profiles": strays,
        "errors": errors,
        "warnings": warnings,
        "profiles": profiles,
    }


def open_profile(
    sf_root: Path,
    name: str | None = None,
    url: str | None = None,
    *,
    chrome_bin: str | None = None,
    wait_ready: bool = False,
    ready_timeout: float = 20.0,
    new_window_if_running: bool | str = False,
    require_configured_port: bool = False,
    _managed: bool = False,
) -> dict[str, Any]:
    manifest = parse_chrome_profiles_manifest(sf_root)
    target_name = (name or manifest["default_profile"]).strip()
    meta = manifest["profiles"].get(target_name)
    if not meta:
        raise ValueError(f"Profile {target_name!r} is not registered in factory.yaml")

    with contextlib.nullcontext() if _managed else lifecycle_lock(target_name):
        active = active_profile_leases(target_name)
        if any(item.get("exclusive") for item in active):
            raise ProfileLockError(f"Chrome profile '{target_name}' đang được sử dụng độc quyền.")
        result = _open_locked(
            resolve_profile_dir(sf_root, target_name), target_name, meta, manifest["lifecycle_policy"],
            url, chrome_bin, wait_ready, ready_timeout, new_window_if_running, bool(active),
            require_configured_port=require_configured_port,
        )
        if not _managed and active:
            _keep_manual_window(target_name)
        return result


def _open_locked(
    pdir: Path, name: str, meta: dict[str, Any], policy: dict[str, Any],
    url: str | None, chrome_bin: str | None, wait_ready: bool, ready_timeout: float,
    mode: bool | str, busy: bool, *, require_configured_port: bool = False,
) -> dict[str, Any]:
    configured_port = int(meta.get("debug_port") or 0)
    port = configured_port
    if not 1 <= port <= 65535:
        raise ValueError(f"Invalid Chrome debug port for '{name}'")
    if meta.get("keychain_mode") != "mock" or meta.get("profile_directory") != DEFAULT_PROFILE_DIRECTORY:
        raise ValueError(f"Chrome profile '{name}' requires Default and mock keychain")
    target_url = validate_chrome_start_url(url or meta.get("start_url") or "about:blank")
    pdir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(pdir, 0o700)
    existing = find_profile_processes(pdir)
    if len(existing) > 1:
        raise RuntimeError(f"Multiple Chrome processes for '{name}'. Refusing to attach.")
    result = {
        "ok": True, "profile": name, "path": str(pdir), "url": target_url, "debug_port": port,
        "configured_debug_port": configured_port, "port_mismatch": False,
        "already_running": bool(existing), "ws_url": "", "target_id": "", "window_id": None,
        "opened_new_window": False, "reused_existing_window": False,
    }
    if existing:
        issues = _launch_issues(existing[0])
        if issues:
            raise RuntimeError(f"Chrome '{name}' đang chạy sai cấu hình: {', '.join(issues)}")
        pid = existing[0]["pid"]
        result["pids"] = [pid]
        port = int(existing[0].get("debug_port") or _read_devtools_active_port(pdir) or port)
        info = _find_active_cdp(pdir, existing, port, timeout=1.0)
        if not info and (wait_ready or mode):
            info = wait_for_cdp_ready(port, timeout=ready_timeout, pid=pid)
        if not info and (wait_ready or mode):
            raise RuntimeError(f"Chrome '{name}' CDP :{port} chưa sẵn sàng hoặc sai tiến trình.")
        live_p = int(info["port"]) if info else port
        if live_p != configured_port:
            result["port_mismatch"] = True
            if require_configured_port:
                raise RuntimeError(
                    f"Chrome '{name}' đang chạy lệch cổng CDP :{live_p} "
                    f"(chuẩn factory.yaml là :{configured_port}, PID {pid}). "
                    f"Không tự gắn nhầm cổng và không dừng tiến trình đang chạy."
                )
        if info:
            result.update(debug_port=info["port"], ws_url=info["ws_url"])
        if mode:
            separate = busy if mode == "if_busy" else True
            created = create_cdp_target(
                result["ws_url"], target_url, new_window=separate, require_new_window=separate,
                activate=True, fetch_window_id=True,
            )
            if not created:
                raise RuntimeError(f"Chrome '{name}' không tạo được tab hoặc cửa sổ yêu cầu.")
            result.update(
                target_id=created["target_id"], window_id=created.get("window_id"),
                opened_new_window=created["new_window"], reused_existing_window=not created["new_window"],
            )
        return result

    if busy:
        raise ProfileLockError(f"Chrome '{name}' còn tác vụ đang chạy. Chưa thể khởi động lại.")
    cooldown = float(policy.get("restart_cooldown_seconds", DEFAULT_RESTART_COOLDOWN))
    delay = remaining_restart_cooldown(name, cooldown)
    if delay > 0:
        time.sleep(delay)
    if not _wait_for_helpers_exit(pdir):
        raise RuntimeError(f"Chrome '{name}' vẫn còn tiến trình. Chưa thể khởi động lại.")
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError as exc:
            raise RuntimeError(f"Cổng Chrome :{port} đang bận. Không mở '{name}'.") from exc
    clean_stale_locks(pdir)
    if _has_lock_files(pdir):
        raise ProfileLockError(f"Chrome '{name}' vẫn đang giữ khóa.")
    binary = chrome_bin or os.environ.get("CHROME_BIN") or DEFAULT_CHROME_BIN
    args = build_chrome_args(pdir, port, target_url)
    proc = subprocess.Popen(
        [binary, *args], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True,
    )
    threading.Thread(target=proc.wait, daemon=True).start()
    result["pid"] = proc.pid
    if wait_ready:
        info = wait_for_cdp_ready(port, timeout=ready_timeout, pid=proc.pid, process=proc)
        if not info:
            # Never close a different browser that won a race for the same port.
            if proc.poll() is None:
                _close_locked(pdir, name, meta, policy, settle_seconds=None, expected_pid=proc.pid)
            raise RuntimeError(f"Chrome '{name}' không sẵn sàng trên CDP :{port}.")
        result["ws_url"] = info["ws_url"]
    return result


def close_profile(
    sf_root: Path,
    name: str | None = None,
    *,
    settle_seconds: float | None = None,
    expected_pid: int | None = None,
    _managed: bool = False,
) -> dict[str, Any]:
    manifest = parse_chrome_profiles_manifest(sf_root)
    target = (name or manifest["default_profile"]).strip()
    meta = manifest["profiles"].get(target)
    if not meta:
        raise ValueError(f"Profile {target!r} is not registered in factory.yaml")
    with contextlib.nullcontext() if _managed else lifecycle_lock(target):
        return _close_locked(
            resolve_profile_dir(sf_root, target), target, meta, manifest["lifecycle_policy"],
            settle_seconds=settle_seconds, expected_pid=expected_pid,
        )


def _close_locked(
    pdir: Path, name: str, meta: dict[str, Any], policy: dict[str, Any], *,
    settle_seconds: float | None, expected_pid: int | None,
) -> dict[str, Any]:
    def ensure_idle() -> None:
        # Also check clients that register leases independently, e.g. FeedControlBot.
        if has_active_profile_leases(name):
            raise ProfileLockError(f"Chrome '{name}' đang có tác vụ sử dụng. Hãy đợi tác vụ kết thúc.")

    def current() -> list[dict[str, Any]]:
        rows = find_profile_processes(pdir, include_helpers=False)
        if len(rows) > 1 or (rows and expected_pid is not None and rows[0]["pid"] != expected_pid):
            raise RuntimeError(f"Tiến trình Chrome '{name}' đã thay đổi. Đã hủy lệnh đóng.")
        return rows

    def wait_exit(timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while current():
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.2)
        return True

    def finish(method: str, *, graceful: bool = False, port: int | None = None) -> dict[str, Any]:
        result = {
            "ok": False, "profile": name, "method": method, "cleaned_locks": [],
            "normalized_exit_type": False, "graceful": graceful, "helpers_exited": False,
        }
        if port:
            result["cdp_port_used"] = port
        if not _wait_for_helpers_exit(pdir, timeout=3.0) or current():
            result["error"] = f"Chrome '{name}' còn tiến trình ghi dữ liệu. Đã giữ nguyên khóa."
            return result
        result["helpers_exited"] = True
        singleton_locks = _has_singleton_locks(pdir)
        if graceful and singleton_locks:
            # A genuine graceful exit removes Chrome's ProcessSingleton locks.
            # Remaining singleton locks indicate an unclean exit/kill race -> never mask exit_type.
            graceful = False
            result["graceful"] = False
        profile_dir_sub = meta.get("profile_directory") or DEFAULT_PROFILE_DIRECTORY
        if graceful:
            prev_exit = _read_profile_exit_type(pdir, profile_dir_sub)
            needs_norm = prev_exit in ("Crashed", "SessionEnded")
            normalized = _normalize_clean_exit_preferences(pdir, profile_dir_sub)
            result["normalized_exit_type"] = normalized
            if needs_norm and not normalized:
                result["error"] = f"Không thể cập nhật trạng thái thoát sạch trong Preferences cho '{name}'."
                return result
        try:
            result["cleaned_locks"] = clean_stale_locks(pdir, strict=True)
        except (ProfileLockError, ChromeProfileRepairError, OSError) as exc:
            result["error"] = str(exc)
            return result
        if method != "not_running":
            record_profile_closed(name)
        result["ok"] = True
        return result

    ensure_idle()
    procs = current()
    if not procs:
        return finish("not_running")
    expected_pid = procs[0]["pid"]
    settle = max(
        DEFAULT_COOKIE_FLUSH_SETTLE, float(policy.get("cookie_flush_settle_seconds", 0)),
        float(settle_seconds or 0),
    )
    time.sleep(settle)
    ensure_idle()
    procs = current()
    if not procs:
        return finish("already_closed")
    graceful_timeout = float(policy.get("graceful_close_timeout_seconds", DEFAULT_GRACEFUL_CLOSE_TIMEOUT))
    sigterm_timeout = float(policy.get("sigterm_timeout_seconds", DEFAULT_TERMINATE_TIMEOUT))
    cdp = _find_active_cdp(pdir, procs, meta.get("debug_port"), timeout=2.0)
    ensure_idle()
    if cdp and _send_cdp_browser_close(cdp["ws_url"]) and wait_exit(graceful_timeout):
        return finish("cdp_browser_close", graceful=True, port=cdp["port"])

    ensure_idle()
    if sys.platform == "darwin" and current() and _terminate_macos_app(expected_pid):
        if wait_exit(min(graceful_timeout, sigterm_timeout)):
            return finish("macos_app_terminate", graceful=True)

    # Revalidate the original PID before every escalation. Never target a replacement or a helper.
    method = "already_closed"
    for sig, label, timeout in ((15, "sigterm_main_pid", sigterm_timeout), (9, "sigkill_main_pid", 2.0)):
        ensure_idle()
        if not current():
            break
        try:
            os.kill(expected_pid, sig)
        except ProcessLookupError:
            break
        method = label
        if wait_exit(timeout):
            break
    return finish(method)


def _append_recovery_audit(profile_name: str, entry: dict[str, Any]) -> bool:
    """Best-effort bounded metadata-only repair audit log via dir_fd + O_NOFOLLOW (caller holds lifecycle_lock; 0 secrets)."""
    try:
        state_root = runtime_state_dir()
        rec_dir = state_root / "recovery"
        rec_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        root_fd = os.open(str(state_root.resolve(strict=True)), os.O_RDONLY | os.O_DIRECTORY)
        try:
            rec_fd = os.open("recovery", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
        finally:
            os.close(root_fd)
        safe = re.sub(r"[^A-Za-z0-9_-]+", "_", profile_name)
        hist_name = f"{safe}.history.jsonl"
        tmp_name = f".{safe}.history.tmp.{os.getpid()}.{time.time_ns()}"
        tmp_created = False
        try:
            lines: list[str] = []
            try:
                rfd = os.open(hist_name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=rec_fd)
                try:
                    if stat.S_ISREG(os.fstat(rfd).st_mode):
                        with os.fdopen(rfd, "rb") as fh:
                            rfd = -1
                            lines = [
                                ln
                                for ln in fh.read().decode("utf-8", errors="ignore").splitlines()
                                if ln.strip()
                            ]
                finally:
                    if rfd >= 0:
                        os.close(rfd)
            except FileNotFoundError:
                pass

            record = {
                "ts": datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S"),
                **entry,
            }
            lines.append(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
            lines = lines[-50:]

            wfd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=rec_fd)
            tmp_created = True
            try:
                os.fchmod(wfd, 0o600)
                with os.fdopen(wfd, "wb") as fh:
                    wfd = -1
                    fh.write(("\n".join(lines) + "\n").encode("utf-8"))
                    fh.flush()
                    os.fsync(fh.fileno())
            finally:
                if wfd >= 0:
                    os.close(wfd)
            os.replace(tmp_name, hist_name, src_dir_fd=rec_fd, dst_dir_fd=rec_fd)
            tmp_created = False
            try:
                os.fsync(rec_fd)
            except OSError as exc:
                if exc.errno not in (errno.EINVAL, errno.ENOTSUP):
                    return False
            return True
        finally:
            if tmp_created:
                try:
                    os.unlink(tmp_name, dir_fd=rec_fd)
                except OSError:
                    pass
            os.close(rec_fd)
    except OSError:
        return False


def repair_profile(
    sf_root: Path,
    name: str | None = None,
) -> dict[str, Any]:
    """
    Explicit, fail-closed recovery for a STOPPED registered Chrome profile.

    Cleans verified stale lock files and resets sticky-crash `profile.exit_type`
    (`Crashed`/`SessionEnded` -> `Normal`) under `lifecycle_lock` using `dir_fd` + `O_NOFOLLOW`.
    Never deletes user/temp data files, never reads/exposes secrets, and never masks
    non-repairable warnings (such as `cookies_mtime_lag_hours`, `orphaned_crash_temp_files`,
    or `permissive_dir_mode`).
    """
    manifest = parse_chrome_profiles_manifest(sf_root)
    target = (name or manifest["default_profile"]).strip()
    meta = manifest["profiles"].get(target)
    if not meta:
        raise ChromeProfileRepairError(
            f"Profile {target!r} is not registered in factory.yaml",
            error_code="not_found",
            status_code=404,
        )

    proot = profiles_root(sf_root)
    profile_directory = meta.get("profile_directory") or DEFAULT_PROFILE_DIRECTORY

    with lifecycle_lock(target):
        try:
            pdir = resolve_profile_dir(sf_root, target)
        except ValueError as exc:
            code = "symlink_blocked" if "symlink" in str(exc).lower() else "invalid_structure"
            raise ChromeProfileRepairError(str(exc), error_code=code, status_code=400) from exc

        if active_profile_leases(target):
            raise ChromeProfileRepairError(
                f"Chrome profile '{target}' đang có tác vụ giữ phiên. Hãy đợi tác vụ kết thúc trước khi khắc phục.",
                error_code="busy",
                status_code=409,
            )
        if find_profile_processes(pdir, include_helpers=True):
            raise ChromeProfileRepairError(
                f"Chrome profile '{target}' đang chạy (hoặc còn helper). Hãy Đóng êm trước khi khắc phục.",
                error_code="busy",
                status_code=409,
            )

        # Validate profile dir via dir_fd + O_NOFOLLOW (rejects symlink or missing/non-dir).
        pdir_fd = _open_profile_dir_fd(pdir, profiles_root_path=proot)
        os.close(pdir_fd)

        # Reject invalid nested structure so repair never masks structural corruption.
        local_state = pdir / "Local State"
        if not local_state.is_file():
            nested = [
                child.name
                for child in sorted(pdir.iterdir())
                if child.is_dir() and not child.is_symlink() and (child / "Local State").is_file()
            ]
            if nested:
                raise ChromeProfileRepairError(
                    f"Chrome profile '{target}' có cấu trúc lồng không hợp lệ ({', '.join(nested)}).",
                    error_code="invalid_structure",
                    status_code=400,
                )

        # Verify subdirectory and Preferences (if present) are not symlinks before mutating anything.
        sub_path = pdir / profile_directory
        if sub_path.is_symlink():
            raise ChromeProfileRepairError(
                f"Chrome profile subdirectory must not be a symlink: {profile_directory}",
                error_code="symlink_blocked",
                status_code=400,
            )
        if sub_path.exists():
            sub_fd = _open_profile_subdir_fd(pdir, profile_directory, profiles_root_path=proot)
            try:
                try:
                    pfd = os.open("Preferences", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=sub_fd)
                    try:
                        if not stat.S_ISREG(os.fstat(pfd).st_mode):
                            raise ChromeProfileRepairError(
                                "Chrome Preferences must be a regular file",
                                error_code="invalid_structure",
                                status_code=400,
                            )
                    finally:
                        os.close(pfd)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        raise ChromeProfileRepairError(
                            "Chrome Preferences must not be a symlink",
                            error_code="symlink_blocked",
                            status_code=400,
                        ) from exc
                    raise
            finally:
                os.close(sub_fd)

        prefs_state, previous_exit_type = _inspect_profile_exit_type(pdir, profile_directory)
        if prefs_state in ("invalid", "unreadable"):
            raise ChromeProfileRepairError(
                f"Chrome Preferences của '{target}' bị hỏng hoặc không đọc được ({prefs_state}) — không tự sửa.",
                error_code="invalid_structure",
                status_code=400,
            )

        try:
            cleaned_locks = clean_stale_locks(pdir, profiles_root_path=proot, strict=True)
        except ProfileLockError as exc:
            raise ChromeProfileRepairError(
                str(exc),
                error_code="live_lock",
                status_code=409,
            ) from exc

        # Re-verify idle state and zero singleton locks immediately before Preferences normalization.
        if active_profile_leases(target) or find_profile_processes(pdir, include_helpers=True):
            raise ChromeProfileRepairError(
                f"Chrome profile '{target}' trở nên bận trong lúc khắc phục. Đã hủy sửa Preferences.",
                error_code="busy",
                status_code=409,
            )
        if _has_singleton_locks(pdir):
            raise ChromeProfileRepairError(
                f"Chrome profile '{target}' vẫn còn khóa Singleton sau khi dọn. Đã hủy sửa Preferences.",
                error_code="live_lock",
                status_code=409,
            )

        normalized = False
        if previous_exit_type in ("Crashed", "SessionEnded"):
            normalized = _normalize_clean_exit_preferences(
                pdir,
                profile_directory,
                profiles_root_path=proot,
                raise_on_symlink=True,
            )
            if not normalized:
                raise ChromeProfileRepairError(
                    f"Không thể cập nhật trạng thái thoát sạch trong Preferences cho '{target}'.",
                    error_code="repair_failed",
                    status_code=500,
                )

        repaired = bool(cleaned_locks or normalized)
        observation_error: str | None = None
        concurrent_procs: list[dict[str, Any]] = []
        try:
            concurrent_procs = find_profile_processes(pdir, include_helpers=True)
            after = inspect_profile(sf_root, target, meta, include_size=False, proot=proot)
            remaining_warnings = list(after.get("warnings") or [])
            remaining_issues = list(after.get("issues") or [])
            last_exit_type = after.get("last_exit_type")
            if concurrent_procs:
                observation_error = f"Phát hiện tiến trình Chrome '{target}' khởi chạy xen kẽ sau khi khắc phục."
                if "concurrent_process_detected" not in remaining_warnings:
                    remaining_warnings.append("concurrent_process_detected")
            clean = not remaining_warnings and not remaining_issues and not concurrent_procs
        except (OSError, RuntimeError, ValueError) as exc:
            observation_error = str(exc)
            remaining_warnings = [f"post_repair_inspect_failed:{exc}"]
            remaining_issues = []
            last_exit_type = _read_profile_exit_type(pdir, profile_directory)
            clean = False

        audit_recorded = _append_recovery_audit(
            target,
            {
                "action": "repair",
                "profile": target,
                "previous_exit_type": previous_exit_type,
                "normalized_exit_type": normalized,
                "cleaned_locks": cleaned_locks,
                "clean": clean,
                "remaining_warnings": remaining_warnings,
            },
        )

        out: dict[str, Any] = {
            "ok": True,
            "profile": target,
            "repaired": repaired,
            "clean": clean,
            "audit_recorded": audit_recorded,
            "previous_exit_type": previous_exit_type,
            "last_exit_type": last_exit_type,
            "normalized_exit_type": normalized,
            "cleaned_locks": cleaned_locks,
            "remaining_warnings": remaining_warnings,
            "remaining_issues": remaining_issues,
        }
        if observation_error:
            out["observation_error"] = observation_error
        return out


def _cmd_list(sf_root: Path, as_json: bool) -> int:
    profiles = list_profiles(sf_root, include_size=True, include_file_count=as_json)
    if as_json:
        print(json.dumps(profiles, indent=2, ensure_ascii=False))
        return 0
    if not profiles:
        print("No Chrome profiles found in shared/chrome-profiles/.")
        return 0
    print(f"Chrome Profiles ({profiles_root(sf_root)}):\n")
    for p in profiles:
        if p["running"]:
            state = "RUNNING"
        elif not p["valid_structure"]:
            state = "INVALID"
        elif p["has_stale_lock"]:
            state = "STALE_LOCK"
        elif not p["initialized"]:
            state = "READY"
        else:
            state = "OK"
        port = f"port:{p['debug_port']}" if p.get("debug_port") else "port:-"
        kc = f"keychain:{p['keychain_mode']}"
        scope = f"[{p['scope']}]"
        print(f"  ● {p['name']:<20} {scope:<11} {p['size']:>6}  {port:<10}  {kc:<14}  [{state}]")
        if p.get("project"):
            print(f"      project: {p['project']}")
        if p.get("description"):
            print(f"      desc:    {p['description']}")
        if p.get("last_used"):
            print(f"      updated: {p['last_used']}")
    return 0


def inspect_agent_mcp_readiness(
    sf_root: Path,
    *,
    home_dir: Path | None = None,
    volume_root: Path | None = None,
) -> dict[str, Any]:
    """Read-only diagnostic of WD_BLACK Chrome MCP binary and Antigravity/Codex/Claude global wiring."""
    home = Path(home_dir) if home_dir is not None else Path.home()
    warnings: list[str] = []
    errors: list[str] = []

    binary_path = ""
    try:
        binary_path = str(resolve_chrome_devtools_mcp_binary(volume_root=volume_root))
    except RuntimeError as exc:
        errors.append(str(exc))

    # Antigravity global plugin check (prefers sf-chrome-qa, also recognizes sf-chrome-shared)
    ag_cfg_dir = home / ".gemini" / "config"
    ag_plugins_dir = ag_cfg_dir / "plugins"
    ag_cfg_json = ag_cfg_dir / "config.json"
    ag_enabled_map: dict[str, Any] = {}
    if ag_cfg_json.is_file():
        try:
            parsed = json.loads(ag_cfg_json.read_text(encoding="utf-8"))
            if isinstance(parsed, dict) and isinstance(parsed.get("plugins"), dict):
                ag_enabled_map = parsed["plugins"]
        except (OSError, json.JSONDecodeError) as exc:
            warnings.append(f"antigravity_config_unreadable:{exc}")

    ag_plugin_name = ""
    ag_plugin_ok = False
    for cand in ("sf-chrome-qa", "sf-chrome-shared"):
        pdir = ag_plugins_dir / cand
        if (pdir / "plugin.json").is_file() and (pdir / "mcp_config.json").is_file():
            ag_plugin_name = cand
            entry = ag_enabled_map.get(cand)
            is_enabled = True if entry is None else bool(isinstance(entry, dict) and entry.get("enabled", True))
            has_rule = (pdir / "rules" / "AGENTS.md").is_file()
            if not is_enabled:
                warnings.append(f"antigravity_plugin_disabled:{cand}")
            if not has_rule:
                warnings.append(f"antigravity_plugin_missing_rule:{cand}")
            ag_plugin_ok = is_enabled and has_rule
            break
    if not ag_plugin_name:
        warnings.append("antigravity_chrome_plugin_missing")

    ag_global_mcp = ag_cfg_dir / "mcp_config.json"
    mcp_is_symlink = False
    try:
        mcp_is_symlink = ag_global_mcp.is_symlink()
        if mcp_is_symlink:
            warnings.append("antigravity_mcp_config_symlink_boot_risk")
        if ag_global_mcp.exists():
            raw_mcp = json.loads(ag_global_mcp.read_text(encoding="utf-8"))
            servers = raw_mcp.get("mcpServers") if isinstance(raw_mcp, dict) else None
            if isinstance(servers, dict) and "chrome-devtools-shared" in servers and ag_plugin_name:
                warnings.append("antigravity_duplicate_global_chrome_mcp")
    except (OSError, json.JSONDecodeError):
        warnings.append("antigravity_mcp_config_unreadable")

    # Codex & Claude read-only readiness signals
    codex_rules = home / ".codex" / "AGENTS.md"
    try:
        codex_has_rules = codex_rules.is_file() and codex_rules.stat().st_size > 0
    except OSError:
        codex_has_rules = False
        warnings.append("codex_global_agents_md_unreadable")
    if not codex_has_rules:
        warnings.append("codex_global_agents_md_empty")

    claude_rules = home / ".claude" / "CLAUDE.md"
    try:
        claude_has_rules = claude_rules.is_file() and claude_rules.stat().st_size > 0
    except OSError:
        claude_has_rules = False
        warnings.append("claude_global_rules_unreadable")

    return {
        "ok": len(errors) == 0,
        "binary_path": binary_path,
        "antigravity": {
            "plugin": ag_plugin_name or None,
            "ready": ag_plugin_ok,
            "mcp_config_is_symlink": mcp_is_symlink,
        },
        "codex": {"global_rules_present": codex_has_rules},
        "claude": {"global_rules_present": claude_has_rules},
        "errors": errors,
        "warnings": warnings,
    }


def _cmd_status(sf_root: Path, name: str | None, as_json: bool) -> int:
    if name:
        manifest = parse_chrome_profiles_manifest(sf_root)
        items = [inspect_profile(sf_root, name, manifest["profiles"].get(name), include_size=True)]
    else:
        items = list_profiles(sf_root, include_size=True)
    if as_json:
        print(json.dumps(items[0] if name else items, indent=2, ensure_ascii=False))
        return 0
    for p in items:
        print(f"[{p['name']}] ({p['scope']}, zone={p['security_zone']})")
        print(f"  path:       {p['path']}")
        print(f"  project:    {p['project'] or '-'}")
        cfg_p = p.get("configured_debug_port") or p.get("debug_port")
        live_p = p.get("live_debug_port")
        if live_p and cfg_p and live_p != cfg_p:
            port_line = f"{cfg_p} (LIVE MISMATCH: {live_p}, owner={p.get('owner_classification')})"
        elif live_p:
            port_line = f"{cfg_p} (live={live_p}, owner={p.get('owner_classification')})"
        else:
            port_line = f"{cfg_p or '-'} (owner={p.get('owner_classification')})"
        print(f"  port:       {port_line}")
        print(f"  keychain:   {p['keychain_mode']} (profile-dir={p['profile_directory']})")
        print(f"  size/files: {p['size']} ({p['files']} files)")
        print(f"  state:      {'initialized' if p['initialized'] else 'ready (not launched yet)'}")
        print(f"  last_used:  {p['last_used'] or '-'}")
        print(f"  cookies:    {'present' if p['has_cookies'] else 'none yet'} ({p['cookies_mtime'] or '-'})")
        print(f"  crash_tmp:  {p['orphaned_temp_files']}")
        if p.get("last_exit_type"):
            print(f"  last_exit:  {p['last_exit_type']}")
        print(f"  running:    {p['running']} (pids={p['pids']}, cdp={p['cdp_active']}, ready_on_port={p.get('cdp_ready_on_configured_port')}, leases={p['active_leases']})")
        if p["issues"]:
            print(f"  issues:     {', '.join(p['issues'])}")
        if p["warnings"]:
            print(f"  warnings:   {', '.join(p['warnings'])}")
    return 0


def _cmd_verify(sf_root: Path, as_json: bool, *, include_mcp: bool = False) -> int:
    report = verify_profiles(sf_root)
    if include_mcp:
        mcp_report = inspect_agent_mcp_readiness(sf_root)
        report["agent_mcp"] = mcp_report
        for err in mcp_report["errors"]:
            report["errors"].append(f"agent_mcp: {err}")
        for warn in mcp_report["warnings"]:
            report["warnings"].append(f"agent_mcp: {warn}")
        report["ok"] = len(report["errors"]) == 0
    if as_json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0 if report["ok"] else 1
    status = "PASS" if report["ok"] else "FAIL"
    print(f"Chrome Profile Doctor/Verification: {status} ({report['profile_count']} profiles, default={report['default_profile']})")
    for err in report["errors"]:
        print(f"  ERROR: {err}")
    for warn in report["warnings"]:
        print(f"  WARN:  {warn}")
    return 0 if report["ok"] else 1


def _command_error(exc: Exception, as_json: bool) -> int:
    if as_json:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
    else:
        print(str(exc), file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SoftwareFactory centralized Chrome profile manager")
    parser.add_argument("--sf-root", help="Override SoftwareFactory root path")
    sub = parser.add_subparsers(dest="cmd")

    p_list = sub.add_parser("list", aliases=["ls"])
    p_list.add_argument("--json", action="store_true")

    p_path = sub.add_parser("path")
    p_path.add_argument("profile", nargs="?")
    p_path.add_argument("--project", default=None, help="Resolve profile routed to this project")

    p_status = sub.add_parser("status")
    p_status.add_argument("profile", nargs="?")
    p_status.add_argument("--json", action="store_true")

    p_open = sub.add_parser("open")
    p_open.add_argument("profile", nargs="?")
    p_open.add_argument("url", nargs="?")
    p_open.add_argument("--project", default=None, help="Open the Chrome profile routed to this project")
    p_open.add_argument("--wait-ready", action="store_true")
    p_open.add_argument(
        "--new-window",
        dest="new_window",
        action="store_const",
        const=True,
        default="if_busy",
        help="Always open a separate Chrome window via CDP when profile is running (default: only when another task is active)",
    )
    p_open.add_argument(
        "--no-new-window",
        dest="new_window",
        action="store_const",
        const=False,
        help="Do not open an additional tab/window when the profile is already running",
    )
    p_open.add_argument("--json", action="store_true")

    p_close = sub.add_parser("close")
    p_close.add_argument("profile", nargs="?")
    p_close.add_argument("--project", default=None, help="Close the Chrome profile routed to this project")
    p_close.add_argument("--settle-seconds", type=float, default=None)
    p_close.add_argument("--json", action="store_true")

    p_repair = sub.add_parser("repair")
    p_repair.add_argument("profile", nargs="?")
    p_repair.add_argument("--project", default=None, help="Repair the stopped Chrome profile routed to this project")
    p_repair.add_argument("--json", action="store_true")

    p_create = sub.add_parser("create")
    p_create.add_argument("name", help="New profile name (e.g. my-project)")
    p_create.add_argument("--project", default="", help="Owning project relative path (e.g. projects/tools/my-project)")
    p_create.add_argument("--route-project", default="", help="Immediately route this project name to the new profile")
    p_create.add_argument("--port", type=int, default=None, help="Explicit unique CDP port (auto-allocated if omitted)")
    p_create.add_argument("--url", default="about:blank", help="Default start URL")
    p_create.add_argument("--description", default="", help="Profile description")
    p_create.add_argument("--scope", choices=("dedicated", "shared"), default="dedicated")
    p_create.add_argument("--write-launcher", default=None, help="Optional path to generate canonical open-chrome-profile.sh")
    p_create.add_argument("--json", action="store_true")

    p_route = sub.add_parser("route")
    p_route.add_argument("project", help="Project name to resolve Chrome route for")
    p_route.add_argument("--format", choices=("text", "json", "env", "path"), default="text")
    p_route.add_argument("--json", action="store_true")

    p_routes = sub.add_parser("routes")
    p_routes.add_argument("--json", action="store_true")

    p_rset = sub.add_parser("route-set")
    p_rset.add_argument("project", help="Project name")
    p_rset.add_argument("profile", help="Target Chrome profile name")
    p_rset.add_argument("--json", action="store_true")

    p_cdp = sub.add_parser("cdp-state")
    p_cdp.add_argument("profile", nargs="?")
    p_cdp.add_argument("--json", action="store_true")

    for alias in ("verify", "doctor"):
        p_ver = sub.add_parser(alias)
        p_ver.add_argument("--json", action="store_true")
        p_ver.add_argument("--mcp", action="store_true", help="Also inspect global agent MCP & rule readiness (read-only)")

    args = parser.parse_args(argv)
    sf_root = get_sf_root(args.sf_root)

    if args.cmd in (None, "list", "ls"):
        return _cmd_list(sf_root, getattr(args, "json", False))
    if args.cmd == "path":
        if args.project:
            print(resolve_project_chrome(sf_root, args.project)["path"])
        else:
            print(resolve_profile_dir(sf_root, args.profile))
        return 0
    if args.cmd == "status":
        return _cmd_status(sf_root, args.profile, args.json)
    if args.cmd == "open":
        target_profile = resolve_project_chrome(sf_root, args.project)["profile"] if args.project else args.profile
        # With --project the only positional argument is the URL.
        url = args.url or (args.profile if args.project else None)
        try:
            res = open_profile(
                sf_root, target_profile, url, wait_ready=args.wait_ready,
                new_window_if_running=args.new_window,
            )
        except (ValueError, OSError, RuntimeError) as exc:
            return _command_error(exc, args.json)
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            if res["already_running"] and res.get("opened_new_window"):
                wid = res.get("window_id")
                wid_str = f", window={wid}" if wid is not None else ""
                state = f"already running -> opened new window ({res.get('url') or 'about:blank'}{wid_str})"
            elif res["already_running"] and res.get("reused_existing_window"):
                wid = res.get("window_id")
                wid_str = f", window={wid}" if wid is not None else ""
                state = f"already running -> reused idle window ({res.get('url') or 'about:blank'}{wid_str})"
            elif res["already_running"]:
                state = "already running"
            else:
                state = f"opened (pid={res.get('pid')})"
            print(f"Chrome profile '{res['profile']}' {state} -> {res['path']} (port {res['debug_port']})")
        return 0
    if args.cmd == "close":
        target_profile = resolve_project_chrome(sf_root, args.project)["profile"] if args.project else args.profile
        try:
            res = close_profile(sf_root, target_profile, settle_seconds=args.settle_seconds)
        except (ValueError, OSError, RuntimeError) as exc:
            return _command_error(exc, args.json)
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            print(f"Chrome profile '{res['profile']}' close result: ok={res['ok']} method={res['method']}")
        return 0 if res["ok"] else 1
    if args.cmd == "repair":
        target_profile = resolve_project_chrome(sf_root, args.project)["profile"] if args.project else args.profile
        try:
            res = repair_profile(sf_root, target_profile)
        except ChromeProfileRepairError as exc:
            if args.json:
                print(json.dumps({"ok": False, "error": str(exc), "error_code": exc.error_code}, ensure_ascii=False))
            else:
                print(f"[{exc.error_code}] {exc}", file=sys.stderr)
            return 1
        except (ValueError, OSError, RuntimeError) as exc:
            return _command_error(exc, args.json)
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            status_txt = "CLEAN" if res["clean"] else f"REMAINING WARNINGS: {', '.join(res['remaining_warnings'])}"
            print(
                f"Chrome profile '{res['profile']}' repair: repaired={res['repaired']} "
                f"locks={len(res['cleaned_locks'])} normalized_exit={res['normalized_exit_type']} ({status_txt})"
            )
        return 0
    if args.cmd == "create":
        res = create_profile(
            sf_root,
            args.name,
            project=args.project,
            description=args.description,
            debug_port=args.port,
            start_url=args.url,
            scope=args.scope,
            write_launcher=args.write_launcher,
            route_project=args.route_project,
        )
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            print(f"✅ Created centralized Chrome profile '{res['name']}' ({res['scope']})")
            print(f"   path:       {res['path']}")
            print(f"   debug_port: {res['debug_port']}")
            print(f"   keychain:   {res['keychain_mode']} (profile-dir={res['profile_directory']})")
            if res.get("routed_project"):
                print(f"   routed:     {res['routed_project']} -> {res['name']}")
            if res["launcher_script"]:
                print(f"   launcher:   {res['launcher_script']}")
        return 0
    if args.cmd == "route":
        resolved = resolve_project_chrome(sf_root, args.project)
        fmt = "json" if args.json else args.format
        if fmt == "json":
            print(json.dumps(resolved, indent=2, ensure_ascii=False))
        elif fmt == "path":
            print(resolved["path"])
        elif fmt == "env":
            # Safe shell assignments (single-quoted)
            def _shq(v: Any) -> str:
                return "'" + str(v).replace("'", "'\"'\"'") + "'"

            print(f"SF_ROUTED_PROFILE={_shq(resolved['profile'])}")
            print(f"SF_ROUTED_PROFILE_DIR={_shq(resolved['path'])}")
            print(f"SF_ROUTED_DEBUG_PORT={_shq(resolved['debug_port'])}")
            print(f"SF_ROUTED_START_URL={_shq(resolved['start_url'])}")
        else:
            print(
                f"{resolved['project']} -> {resolved['profile']} "
                f"(port:{resolved['debug_port']}, path:{resolved['path']})"
            )
        return 0
    if args.cmd == "routes":
        rows = list_project_routes(sf_root)
        if args.json:
            print(json.dumps(rows, indent=2, ensure_ascii=False))
        else:
            for r in rows:
                tag = "explicit" if r["explicit"] else "default"
                print(f"  {r['project']:<24} -> {r['profile']:<20} port:{r['debug_port']}  [{tag}]")
        return 0
    if args.cmd == "route-set":
        res = set_project_routes(sf_root, {args.project: args.profile})
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            print(f"✅ Routed {args.project} -> {args.profile}")
            for sf in res["synced_files"]:
                print(f"   synced: {sf}")
        return 0
    if args.cmd == "cdp-state":
        try:
            state = get_profile_cdp_state(sf_root, args.profile)
        except (ValueError, OSError, RuntimeError) as exc:
            return _command_error(exc, args.json)
        if args.json:
            print(json.dumps(state, indent=2, ensure_ascii=False))
        else:
            print(
                f"{state['profile']} ({state['security_zone']}): "
                f"owner={state['owner_classification']} "
                f"configured_port={state['configured_debug_port']} "
                f"live_port={state['live_debug_port']} "
                f"ready={state['cdp_ready_on_configured_port']} "
                f"pids={state['pids']}"
            )
        return 0
    if args.cmd in ("verify", "doctor"):
        return _cmd_verify(sf_root, args.json, include_mcp=bool(getattr(args, "mcp", False)))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
