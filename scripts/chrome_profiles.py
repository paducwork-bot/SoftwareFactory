#!/usr/bin/env python3
"""
SoftwareFactory Centralized Chrome Profile Manager
==================================================
Single source of truth for managing persistent Chrome profiles stored under
`<SF_ROOT>/shared/chrome-profiles/` and registered in `factory.yaml`.

Design invariants (from postmortem 2026-11-30 & standards/chrome-profile-standard.md):
  1. Centralized only: project repos MUST NOT store local Chrome profiles.
  2. Shared vs Dedicated:
     - `shared` (port 9220): general profile for projects that do not need isolation.
     - Dedicated profiles (e.g. `feedcontrolbot` 9222, `language-extension` 9224,
       or newly provisioned via `sf chrome create <name>`): isolated per project.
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
import json
import os
import re
import shlex
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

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
_LOCK_FILES = (
    "SingletonLock",
    "SingletonSocket",
    "SingletonCookie",
    "RunningChromeVersion",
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
    return (profiles_root(sf_root) / clean).resolve()


def runtime_state_dir() -> Path:
    env_dir = os.environ.get("SF_CHROME_STATE_DIR", "").strip()
    if env_dir:
        d = Path(env_dir).expanduser()
        d.mkdir(parents=True, exist_ok=True)
        return d
    wd_temp = Path("/Volumes/WD_BLACK/System/Temp")
    if wd_temp.is_dir():
        d = wd_temp / "sf-chrome-state"
        try:
            d.mkdir(parents=True, exist_ok=True)
            return d
        except OSError:
            pass
    d = Path(tempfile.gettempdir()) / "sf-chrome-state"
    d.mkdir(parents=True, exist_ok=True)
    return d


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
            timeout=5.0,
        )
    except Exception:
        return []
    if res.returncode != 0:
        return []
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
        if end == len(command) or command[end].isspace():
            return True
        start = end


def _is_helper_process_command(command: str) -> bool:
    return "--type=" in (command or "")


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
        if not include_helpers and _is_helper_process_command(command):
            continue
        matched.append({
            "pid": pid,
            "debug_port": _extract_debug_port(command),
            "command": command,
        })
    return matched


def check_cdp_port(port: int | None, timeout: float = 0.6) -> dict[str, Any] | None:
    if not port or port <= 0:
        return None
    url = f"http://127.0.0.1:{port}/json/version"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            if isinstance(data, dict) and data.get("webSocketDebuggerUrl"):
                return {
                    "port": port,
                    "browser": data.get("Browser", ""),
                    "ws_url": data["webSocketDebuggerUrl"],
                }
    except Exception:
        return None
    return None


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
    for port in _candidate_debug_ports(profile_dir, procs, configured_port):
        info = check_cdp_port(port, timeout=timeout)
        if info:
            return info
    return None


def wait_for_cdp_ready(port: int, timeout: float = 20.0, poll_interval: float = 0.25) -> dict[str, Any] | None:
    deadline = time.monotonic() + max(0.5, float(timeout))
    while time.monotonic() < deadline:
        info = check_cdp_port(port, timeout=1.0)
        if info:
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


def cdp_call(ws_url: str, method: str, params: dict[str, Any] | None = None, *, timeout: float = 5.0) -> dict[str, Any] | None:
    """Minimal pure-stdlib RFC 6455 WebSocket RPC helper for Chrome DevTools Protocol."""
    m = re.match(r"^ws://([^:/]+)(?::(\d+))?(/.*)$", ws_url)
    if not m:
        return None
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

    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(req)
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    return None
                buf += chunk
            if b"101" not in buf.split(b"\r\n", 1)[0]:
                return None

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

            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                try:
                    raw = _ws_read_text_frame(sock)
                except (OSError, EOFError):
                    return {} if method == "Browser.close" else None
                if raw is None:
                    return {} if method == "Browser.close" else None
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict) and msg.get("id") == 1:
                    return msg.get("result") if "result" in msg else msg
            return {} if method == "Browser.close" else None
    except OSError:
        return None


def _send_cdp_browser_close(ws_url: str, timeout: float = 5.0) -> bool:
    return cdp_call(ws_url, "Browser.close", timeout=timeout) is not None


def list_cdp_targets(port: int, *, timeout: float = 2.0) -> list[dict[str, Any]]:
    """Return open `page` targets reported by Chrome DevTools `/json/list`."""
    if not port or port <= 0:
        return []
    url = f"http://127.0.0.1:{int(port)}/json/list"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            items = json.loads(resp.read().decode("utf-8", errors="ignore"))
        if isinstance(items, list):
            return [t for t in items if isinstance(t, dict) and t.get("type") == "page"]
    except Exception:
        pass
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


def has_active_profile_leases(profile_name: str, *, exclude_pid: int | None = None) -> bool:
    """Check whether any live process currently holds an active lease on `profile_name`."""
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", (profile_name or DEFAULT_PROFILE_NAME).strip() or DEFAULT_PROFILE_NAME)
    leases_dir = runtime_state_dir() / "leases" / safe
    if not leases_dir.is_dir():
        return False
    try:
        entries = sorted(leases_dir.glob("lease-*.json"))
    except OSError:
        return False
    for lp in entries:
        try:
            data = json.loads(lp.read_text(encoding="utf-8"))
            pid = int(data.get("pid") or -1) if isinstance(data, dict) else -1
        except (OSError, ValueError):
            continue
        if pid <= 0:
            continue
        if exclude_pid is not None and pid == exclude_pid:
            continue
        try:
            os.kill(pid, 0)
            return True
        except PermissionError:
            return True
        except ProcessLookupError:
            continue
    return False


def create_cdp_target(
    ws_url: str,
    url: str = "about:blank",
    *,
    new_window: bool = True,
    browser_context_id: str | None = None,
    activate: bool = False,
    fetch_window_id: bool = False,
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
    if not target_id:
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


def _read_profile_exit_type(
    profile_dir: Path,
    profile_directory: str = DEFAULT_PROFILE_DIRECTORY,
) -> str | None:
    """Read ONLY `profile.exit_type` metadata from Preferences (never reads or exposes secrets)."""
    prefs_path = profile_dir / (profile_directory or DEFAULT_PROFILE_DIRECTORY) / "Preferences"
    if not prefs_path.is_file() or prefs_path.is_symlink():
        return None
    try:
        data = json.loads(prefs_path.read_text(encoding="utf-8", errors="ignore"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    prof = data.get("profile")
    if not isinstance(prof, dict):
        return None
    val = prof.get("exit_type")
    return str(val) if isinstance(val, str) and val else None


def _normalize_clean_exit_preferences(
    profile_dir: Path,
    profile_directory: str = DEFAULT_PROFILE_DIRECTORY,
) -> bool:
    """Clear Chromium sticky-crash `profile.exit_type` ONLY after a verified graceful exit with 0 main PIDs."""
    if find_profile_processes(profile_dir, include_helpers=False):
        return False
    prefs_path = profile_dir / (profile_directory or DEFAULT_PROFILE_DIRECTORY) / "Preferences"
    if not prefs_path.is_file() or prefs_path.is_symlink():
        return False
    try:
        st = prefs_path.stat()
        orig_mode = (st.st_mode & 0o777) or 0o600
        data = json.loads(prefs_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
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

    tmp_path = prefs_path.parent / f".Preferences.sf_tmp.{os.getpid()}.{time.time_ns()}"
    try:
        encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, orig_mode)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(encoded)
                fh.flush()
                os.fsync(fh.fileno())
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        os.chmod(tmp_path, orig_mode)
        os.replace(tmp_path, prefs_path)
        return True
    except OSError:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        return False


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


def _has_lock_files(profile_dir: Path) -> list[str]:
    found: list[str] = []
    for name in _LOCK_FILES:
        p = profile_dir / name
        if p.exists() or p.is_symlink():
            found.append(name)
    return found


def clean_stale_locks(profile_dir: Path) -> list[str]:
    """Remove stale Singleton* / DevToolsActivePort locks ONLY if no main Chrome process is running."""
    if find_profile_processes(profile_dir, include_helpers=False):
        return []
    removed: list[str] = []
    for name in _LOCK_FILES:
        p = profile_dir / name
        if p.exists() or p.is_symlink():
            try:
                p.unlink()
                removed.append(name)
            except OSError:
                pass
    return removed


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
    return (
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n\n"
        "# Canonical Chrome profile launcher generated by SoftwareFactory (`sf chrome create`).\n"
        "# Enforces centralized WD_BLACK profile path, `--profile-directory=Default`, and `--use-mock-keychain`.\n\n"
        'SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\n'
        f"PROFILE_NAME={quoted_profile}\n"
        f"DEFAULT_START_URL={quoted_url}\n\n"
        "resolve_default_profile_dir() {\n"
        '  if [[ -n "${SF_ROOT:-}" ]]; then\n'
        '    printf \'%s\\n\' "${SF_ROOT%/}/shared/chrome-profiles/${PROFILE_NAME}"\n'
        "    return 0\n"
        "  fi\n"
        '  local cur="$SCRIPT_DIR"\n'
        '  while [[ "$cur" != "/" ]]; do\n'
        '    if [[ -d "$cur/shared/chrome-profiles" ]]; then\n'
        '      printf \'%s\\n\' "$cur/shared/chrome-profiles/${PROFILE_NAME}"\n'
        "      return 0\n"
        "    fi\n"
        '    cur="$(dirname "$cur")"\n'
        "  done\n"
        '  printf \'%s\\n\' "/Volumes/WD_BLACK/Documents/SoftwareFactory/shared/chrome-profiles/${PROFILE_NAME}"\n'
        "}\n\n"
        'PROFILE_DIR="${CHROME_PROFILE_DIR:-$(resolve_default_profile_dir)}"\n'
        f'DEBUG_PORT="${{CHROME_DEBUG_PORT:-{int(debug_port)}}}"\n'
        'CHROME_BIN="${CHROME_BIN:-/Applications/Google Chrome.app/Contents/MacOS/Google Chrome}"\n'
        'START_URL="${1:-$DEFAULT_START_URL}"\n'
        'case "$START_URL" in\n'
        '  http://*|https://*|about:blank) ;;\n'
        '  *) echo "Blocked disallowed Chrome URL: $START_URL" >&2; exit 2 ;;\n'
        'esac\n\n'
        'mkdir -p "$PROFILE_DIR"\n\n'
        'exec "$CHROME_BIN" \\\n'
        '  --user-data-dir="$PROFILE_DIR" \\\n'
        "  --profile-directory=Default \\\n"
        "  --remote-debugging-address=127.0.0.1 \\\n"
        '  --remote-debugging-port="$DEBUG_PORT" \\\n'
        "  --use-mock-keychain \\\n"
        "  --no-first-run \\\n"
        "  --no-default-browser-check \\\n"
        '  --new-window -- "$START_URL"\n'
    )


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
    running = bool(procs) or bool(cdp)
    orphaned_temps = _count_orphaned_chrome_temps(pdir, profile_directory) if exists else 0
    last_exit_type = _read_profile_exit_type(pdir, profile_directory) if (exists and not running) else None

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

    low_name = name.lower()
    security_zone = str(meta.get("security_zone") or "").strip().lower()
    if security_zone not in ("automation", "throwaway_qa"):
        security_zone = "throwaway_qa" if ("qa" in low_name or "throwaway" in low_name or "ephemeral" in low_name) else "automation"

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
) -> dict[str, Any]:
    manifest = parse_chrome_profiles_manifest(sf_root)
    target_name = (name or manifest["default_profile"]).strip()
    meta = manifest["profiles"].get(target_name)
    if not meta:
        raise ValueError(f"Profile {target_name!r} is not registered in factory.yaml")

    pdir = resolve_profile_dir(sf_root, target_name)
    pdir.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(pdir, 0o700)
    except OSError:
        pass
    port = int(meta.get("debug_port") or 9220)
    target_url = validate_chrome_start_url(url or meta.get("start_url") or "about:blank")
    existing = find_profile_processes(pdir, include_helpers=False)
    cdp_existing = _find_active_cdp(pdir, existing, port, timeout=1.0)
    if existing or cdp_existing:
        active_port = int((cdp_existing or {}).get("port") or (existing[0].get("debug_port") if existing else None) or port)
        ws_url = str((cdp_existing or {}).get("ws_url") or "")
        if not ws_url and wait_ready:
            cdp_ready = wait_for_cdp_ready(active_port, timeout=min(5.0, ready_timeout))
            ws_url = str((cdp_ready or {}).get("ws_url") or "")
        target_id = ""
        window_id: int | None = None
        opened_new_window = False
        reused_existing_window = False
        mode = new_window_if_running
        if mode and ws_url:
            if isinstance(mode, str) and mode.strip().lower() == "if_busy":
                want_new_window = has_active_profile_leases(target_name)
                created = create_cdp_target(
                    ws_url,
                    target_url,
                    new_window=want_new_window,
                    activate=True,
                    fetch_window_id=True,
                )
            else:
                want_new_window = True
                created = create_cdp_target(
                    ws_url,
                    target_url,
                    new_window=True,
                    activate=True,
                    fetch_window_id=True,
                )
            if created and created.get("target_id"):
                target_id = str(created["target_id"])
                window_id = created.get("window_id")
                opened_new_window = bool(created.get("new_window", False))
                reused_existing_window = not opened_new_window
        return {
            "ok": True,
            "already_running": True,
            "opened_new_window": opened_new_window,
            "reused_existing_window": reused_existing_window,
            "target_id": target_id,
            "window_id": window_id,
            "url": target_url,
            "profile": target_name,
            "path": str(pdir),
            "debug_port": active_port,
            "pids": [p["pid"] for p in existing],
            "ws_url": ws_url,
        }

    cooldown = float(manifest["lifecycle_policy"].get("restart_cooldown_seconds", DEFAULT_RESTART_COOLDOWN))
    wait_cd = remaining_restart_cooldown(target_name, cooldown)
    if wait_cd > 0:
        time.sleep(wait_cd)

    clean_stale_locks(pdir)
    binary = chrome_bin or os.environ.get("CHROME_BIN") or DEFAULT_CHROME_BIN
    args = build_chrome_args(
        pdir,
        port,
        target_url,
        profile_directory=meta.get("profile_directory") or DEFAULT_PROFILE_DIRECTORY,
        keychain_mode=meta.get("keychain_mode") or DEFAULT_KEYCHAIN_MODE,
        new_window=True,
    )
    proc = subprocess.Popen(
        [binary, *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    # Reap detached child in background so long-lived callers (e.g. dashboard server) never leave zombie PIDs.
    threading.Thread(target=proc.wait, daemon=True).start()
    ws_url = ""
    if wait_ready:
        cdp_ready = wait_for_cdp_ready(port, timeout=ready_timeout)
        ws_url = (cdp_ready or {}).get("ws_url", "")
    return {
        "ok": True,
        "already_running": False,
        "opened_new_window": False,
        "target_id": "",
        "window_id": None,
        "url": target_url,
        "profile": target_name,
        "path": str(pdir),
        "debug_port": port,
        "pid": proc.pid,
        "ws_url": ws_url,
    }


def close_profile(
    sf_root: Path,
    name: str | None = None,
    *,
    settle_seconds: float | None = None,
) -> dict[str, Any]:
    manifest = parse_chrome_profiles_manifest(sf_root)
    target_name = (name or manifest["default_profile"]).strip()
    meta = manifest["profiles"].get(target_name) or {}
    policy = manifest["lifecycle_policy"]
    pdir = resolve_profile_dir(sf_root, target_name)
    profile_directory = meta.get("profile_directory") or DEFAULT_PROFILE_DIRECTORY
    port = meta.get("debug_port")

    procs = find_profile_processes(pdir, include_helpers=False)
    cdp = _find_active_cdp(pdir, procs, port, timeout=2.0)
    if not procs and not cdp:
        removed = clean_stale_locks(pdir)
        return {
            "ok": True,
            "method": "not_running",
            "profile": target_name,
            "cleaned_locks": removed,
            "normalized_exit_type": False,
        }

    settle = (
        float(settle_seconds)
        if settle_seconds is not None
        else float(policy.get("cookie_flush_settle_seconds", DEFAULT_COOKIE_FLUSH_SETTLE))
    )
    if settle > 0:
        time.sleep(settle)

    # Re-probe after settle in case Chrome was momentarily busy or exited during the flush window.
    procs = find_profile_processes(pdir, include_helpers=False)
    cdp = _find_active_cdp(pdir, procs, port, timeout=2.0)
    if not procs and not cdp:
        _wait_for_helpers_exit(pdir, timeout=2.0)
        removed = clean_stale_locks(pdir)
        record_profile_closed(target_name)
        return {
            "ok": True,
            "method": "not_running",
            "profile": target_name,
            "cleaned_locks": removed,
            "normalized_exit_type": False,
        }

    graceful_timeout = float(policy.get("graceful_close_timeout_seconds", DEFAULT_GRACEFUL_CLOSE_TIMEOUT))
    sigterm_timeout = float(policy.get("sigterm_timeout_seconds", DEFAULT_TERMINATE_TIMEOUT))

    # Tier 1: CDP Browser.close (bypasses beforeunload cleanly, flushes SQLite & removes Singleton* locks)
    if cdp and _send_cdp_browser_close(cdp["ws_url"]):
        active_port = cdp.get("port") or port
        deadline = time.monotonic() + graceful_timeout
        while time.monotonic() < deadline:
            if not find_profile_processes(pdir, include_helpers=False) and not check_cdp_port(active_port, timeout=0.6):
                _wait_for_helpers_exit(pdir, timeout=3.0)
                normalized = _normalize_clean_exit_preferences(pdir, profile_directory)
                removed = clean_stale_locks(pdir)
                record_profile_closed(target_name)
                return {
                    "ok": True,
                    "method": "cdp_browser_close",
                    "profile": target_name,
                    "cdp_port_used": active_port,
                    "cleaned_locks": removed,
                    "normalized_exit_type": normalized,
                }
            time.sleep(0.3)

    # Tier 2 (macOS): native AppKit NSRunningApplication.terminate() (equivalent to Cmd+Q, writes exit_type=Normal)
    remaining = find_profile_processes(pdir, include_helpers=False)
    if remaining and sys.platform == "darwin":
        terminated_any = False
        for proc in remaining:
            if _terminate_macos_app(proc["pid"]):
                terminated_any = True
        if terminated_any:
            appkit_timeout = min(graceful_timeout, sigterm_timeout)
            deadline = time.monotonic() + appkit_timeout
            while time.monotonic() < deadline:
                if not find_profile_processes(pdir, include_helpers=False):
                    _wait_for_helpers_exit(pdir, timeout=3.0)
                    normalized = _normalize_clean_exit_preferences(pdir, profile_directory)
                    removed = clean_stale_locks(pdir)
                    record_profile_closed(target_name)
                    return {
                        "ok": True,
                        "method": "macos_app_terminate",
                        "profile": target_name,
                        "cleaned_locks": removed,
                        "normalized_exit_type": normalized,
                    }
                time.sleep(0.3)

    # Tier 3: SIGTERM to MAIN browser PIDs only (never --type=* helpers)
    # Note: on macOS Chrome this writes exit_type=SessionEnded; only used if CDP & AppKit quit both failed.
    method = "already_closed"
    remaining = find_profile_processes(pdir, include_helpers=False)
    if remaining:
        method = "sigterm_main_pid"
        for proc in remaining:
            try:
                os.kill(proc["pid"], 15)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + sigterm_timeout
        while time.monotonic() < deadline:
            if not find_profile_processes(pdir, include_helpers=False):
                break
            time.sleep(0.3)

    # Tier 4: SIGKILL last resort on MAIN browser PIDs only
    still_alive = find_profile_processes(pdir, include_helpers=False)
    if still_alive:
        method = "sigkill_main_pid"
        for proc in still_alive:
            try:
                os.kill(proc["pid"], 9)
            except ProcessLookupError:
                pass
        time.sleep(0.5)

    _wait_for_helpers_exit(pdir, timeout=2.0)
    removed = clean_stale_locks(pdir)
    record_profile_closed(target_name)
    return {
        "ok": len(find_profile_processes(pdir, include_helpers=False)) == 0,
        "method": method,
        "profile": target_name,
        "cleaned_locks": removed,
        "normalized_exit_type": False,
    }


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
        print(f"[{p['name']}] ({p['scope']})")
        print(f"  path:       {p['path']}")
        print(f"  project:    {p['project'] or '-'}")
        print(f"  port:       {p['debug_port'] or '-'}")
        print(f"  keychain:   {p['keychain_mode']} (profile-dir={p['profile_directory']})")
        print(f"  size/files: {p['size']} ({p['files']} files)")
        print(f"  state:      {'initialized' if p['initialized'] else 'ready (not launched yet)'}")
        print(f"  last_used:  {p['last_used'] or '-'}")
        print(f"  cookies:    {'present' if p['has_cookies'] else 'none yet'} ({p['cookies_mtime'] or '-'})")
        print(f"  crash_tmp:  {p['orphaned_temp_files']}")
        if p.get("last_exit_type"):
            print(f"  last_exit:  {p['last_exit_type']}")
        print(f"  running:    {p['running']} (pids={p['pids']}, cdp={p['cdp_active']})")
        if p["issues"]:
            print(f"  issues:     {', '.join(p['issues'])}")
        if p["warnings"]:
            print(f"  warnings:   {', '.join(p['warnings'])}")
    return 0


def _cmd_verify(sf_root: Path, as_json: bool) -> int:
    report = verify_profiles(sf_root)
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

    for alias in ("verify", "doctor"):
        p_ver = sub.add_parser(alias)
        p_ver.add_argument("--json", action="store_true")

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
        res = open_profile(
            sf_root,
            target_profile,
            args.url,
            wait_ready=args.wait_ready,
            new_window_if_running=args.new_window,
        )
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
        res = close_profile(sf_root, target_profile, settle_seconds=args.settle_seconds)
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            print(f"Chrome profile '{res['profile']}' close result: ok={res['ok']} method={res['method']}")
        return 0 if res["ok"] else 1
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
    if args.cmd in ("verify", "doctor"):
        return _cmd_verify(sf_root, args.json)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
