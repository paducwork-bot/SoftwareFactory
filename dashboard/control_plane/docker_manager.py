#!/usr/bin/env python3
"""Docker Desktop Lifecycle Manager & Per-Project Docker Governance.

Provides:
  1. Live Docker Desktop status telemetry (process RAM, daemon readiness,
     running/total containers, WD_BLACK/DockerData mount verification, RAM headroom).
  2. Guarded Start / Stop controls:
       - Start refuses if `/Volumes/WD_BLACK/System` or `/Volumes/WD_BLACK/DockerData`
         is unmounted (prevents Docker Desktop from creating `Docker.raw` on the 256GB
         internal SSD) or if RAM pressure is critical (unless `force_ram=True`).
       - Stop refuses if running containers > 0 (unless `stop_containers=True`) or
         active SoftwareFactory runs hold a Docker lease (unless `force=True`).
  3. Per-project Docker permission model (`disabled` | `verify_only` | `agent_allowed`)
     with on-demand auto-start, active run lease tracking, and idle auto-stop.
  4. Persistent global policy (`dashboard/data/docker-policy.json`) and audit history
     (`dashboard/data/docker-history.json`).
  5. CLI entrypoint (`sf docker status|start|stop`).
"""

from __future__ import annotations

import argparse
import ctypes
import inspect
import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

DOCKER_APP_PATH = Path("/Applications/Docker.app")
DEFAULT_WD_BLACK_ROOT = Path("/Volumes/WD_BLACK")
DEFAULT_WD_BLACK_VOLUME_UUID = "6730DFC0-C7D4-46BD-96EF-C8E90C5E86A6"
_DEFAULT_SF_ROOT = Path(__file__).resolve().parent.parent.parent
_DOCKER_APP_EXEC_PREFIX = "/Applications/Docker.app/"
_APPLE_VZ_EXEC_PREFIX = "/System/Library/Frameworks/Virtualization.framework/"
_APPLE_VZ_VM_MARKER = "com.apple.Virtualization.VirtualMachine"
DOCKER_DESKTOP_CLI = DOCKER_APP_PATH / "Contents/Resources/bin/docker"
DOCKER_FALLBACK_BINS: tuple[str, ...] = (
    "/opt/homebrew/bin/docker",
    "/usr/local/bin/docker",
    "/Applications/Docker.app/Contents/Resources/bin/docker",
)

VALID_DOCKER_ACCESS_MODES: tuple[str, ...] = ("disabled", "verify_only", "agent_allowed")

DEFAULT_DOCKER_POLICY: dict[str, Any] = {
    "factory_full_access": False,
    "auto_stop_factory_started_only": True,
    "auto_stop_idle_enabled": False,
    "auto_stop_idle_minutes": 30,
    "require_wd_black_mount": True,
    "min_free_ram_mb_to_start": 2048,
    "start_timeout_seconds": 60,
    "stop_timeout_seconds": 20,
}

DEFAULT_PROJECT_DOCKER_POLICY: dict[str, Any] = {
    "access": "disabled",
    "auto_start": False,
    "auto_stop_after_run": False,
}

DOCKER_PROJECT_FILENAMES: frozenset[str] = frozenset({
    "dockerfile",
    "docker-compose.yml",
    "docker-compose.yaml",
    "compose.yml",
    "compose.yaml",
})

_SKIP_SCAN_DIRS: frozenset[str] = frozenset({
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "dist",
    "build",
    ".next",
    ".turbo",
    "__pycache__",
})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    try:
        n = int(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _fmt_age_seconds(seconds: float) -> str:
    sec = max(0, int(seconds))
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m"
    if sec < 86400:
        h = sec // 3600
        m = (sec % 3600) // 60
        return f"{h}h {m}m" if m else f"{h}h"
    d = sec // 86400
    h = (sec % 86400) // 3600
    return f"{d}d {h}h" if h else f"{d}d"


def _parse_etime_seconds(raw: str) -> int:
    s = (raw or "").strip()
    if not s:
        return 0
    days = 0
    if "-" in s:
        d_part, s = s.split("-", 1)
        try:
            days = int(d_part)
        except ValueError:
            days = 0
    parts = s.split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return days * 86400
    if len(nums) == 3:
        return days * 86400 + nums[0] * 3600 + nums[1] * 60 + nums[2]
    if len(nums) == 2:
        return days * 86400 + nums[0] * 60 + nums[1]
    if len(nums) == 1:
        return days * 86400 + nums[0]
    return days * 86400


def sanitize_docker_policy(
    raw: dict[str, Any] | None,
    *,
    base: dict[str, Any] | None = None,
) -> dict[str, Any]:
    src = dict(base or DEFAULT_DOCKER_POLICY)
    if not isinstance(raw, dict):
        return src
    for bool_key in (
        "factory_full_access",
        "auto_stop_factory_started_only",
        "auto_stop_idle_enabled",
        "require_wd_black_mount",
    ):
        if bool_key in raw:
            src[bool_key] = bool(raw[bool_key])
    src["auto_stop_idle_minutes"] = _clamp_int(
        raw.get("auto_stop_idle_minutes", src["auto_stop_idle_minutes"]), 30, 5, 1440
    )
    src["min_free_ram_mb_to_start"] = _clamp_int(
        raw.get("min_free_ram_mb_to_start", src["min_free_ram_mb_to_start"]), 2048, 512, 16384
    )
    src["start_timeout_seconds"] = _clamp_int(
        raw.get("start_timeout_seconds", src["start_timeout_seconds"]), 60, 10, 180
    )
    src["stop_timeout_seconds"] = _clamp_int(
        raw.get("stop_timeout_seconds", src["stop_timeout_seconds"]), 20, 5, 90
    )
    if raw.get("updated_at"):
        src["updated_at"] = str(raw["updated_at"])
    return src


def sanitize_project_docker_policy(
    raw: dict[str, Any] | None,
    *,
    strict: bool = False,
) -> dict[str, Any]:
    """Validate & normalize per-project Docker policy."""
    if not isinstance(raw, dict):
        if strict and raw is not None:
            raise ValueError("docker_policy must be an object")
        return dict(DEFAULT_PROJECT_DOCKER_POLICY)

    access_raw = str(raw.get("access") or "disabled").strip().lower()
    if access_raw not in VALID_DOCKER_ACCESS_MODES:
        if strict:
            raise ValueError(
                f"Invalid docker_policy.access: {access_raw!r} "
                f"(must be one of {', '.join(VALID_DOCKER_ACCESS_MODES)})"
            )
        access_raw = "disabled"

    if access_raw == "disabled":
        auto_start = False
        auto_stop_after_run = False
    else:
        auto_start = bool(raw.get("auto_start", True))
        auto_stop_after_run = bool(raw.get("auto_stop_after_run", False))

    return {
        "access": access_raw,
        "auto_start": auto_start,
        "auto_stop_after_run": auto_stop_after_run,
    }


def command_uses_docker(cmd: list[str] | str | None) -> bool:
    """Return True if a command or argv invokes `docker` or `docker-compose`."""
    if not cmd:
        return False
    tokens: list[str] = []
    if isinstance(cmd, str):
        try:
            tokens = shlex.split(cmd)
        except ValueError:
            tokens = cmd.split()
    elif isinstance(cmd, (list, tuple)):
        tokens = [str(x) for x in cmd if x is not None]
    else:
        return False

    for idx, tok in enumerate(tokens):
        low = tok.strip().lower()
        base = os.path.basename(low)
        if base in ("docker", "docker-compose"):
            return True
        # Catch wrapper forms like `sh -c "docker compose up"` or `env FOO=1 docker ...`
        if idx > 0 and re.search(r"(?:^|[\s;|&`(])(?:docker|docker-compose)(?:\s|$)", low):
            return True
    return False


def project_has_docker_files(project_dir: Path | str | None) -> bool:
    """Detect whether a project directory declares a Dockerfile or Compose manifest."""
    if not project_dir:
        return False
    root = Path(project_dir)
    if not root.is_dir():
        return False
    try:
        for entry in root.iterdir():
            name_l = entry.name.lower()
            if entry.is_file() and (name_l in DOCKER_PROJECT_FILENAMES or name_l.startswith("dockerfile.")):
                return True
        for entry in root.iterdir():
            if not entry.is_dir() or entry.name in _SKIP_SCAN_DIRS or entry.name.startswith("."):
                continue
            try:
                for sub in entry.iterdir():
                    sn = sub.name.lower()
                    if sub.is_file() and (sn in DOCKER_PROJECT_FILENAMES or sn.startswith("dockerfile.")):
                        return True
            except OSError:
                continue
    except OSError:
        return False
    return False


def find_docker_binary() -> str | None:
    found = shutil.which("docker")
    if found:
        return found
    for cand in DOCKER_FALLBACK_BINS:
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _default_probe_docker_procs(current_user: str) -> list[dict[str, Any]]:
    procs: list[dict[str, Any]] = []
    try:
        res = subprocess.run(
            ["ps", "-axo", "pid=,rss=,etime=,user=,command="],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if res.returncode != 0:
            return procs
        for line in (res.stdout or "").splitlines():
            m = re.match(r"^\s*(\d+)\s+(\d+)\s+(\S+)\s+(\S+)\s+(.*)$", line)
            if not m:
                continue
            pid = int(m.group(1))
            rss_kb = int(m.group(2))
            etime = m.group(3)
            user = m.group(4)
            cmd = m.group(5)
            if user != current_user:
                continue
            if "/Applications/Docker.app/" not in cmd:
                continue
            procs.append({
                "pid": pid,
                "mem_mb": round(rss_kb / 1024.0, 1),
                "etime_seconds": _parse_etime_seconds(etime),
                "cmd": cmd,
            })
    except Exception:
        pass
    return procs


def _desktop_command(binary, *args, timeout):
    """Target the same local socket as Mission trials even when shell context points elsewhere."""
    env = {key:os.environ[key] for key in ("HOME","USER","LANG","PATH","TMPDIR") if key in os.environ}
    endpoint = "unix://" + str(Path.home()/".docker/run/docker.sock")
    return subprocess.run([binary,"--host",endpoint,*args], env=env, capture_output=True,
                          text=True, timeout=timeout)


def _default_probe_daemon(docker_bin: str | None) -> dict[str, Any]:
    if not docker_bin:
        return {
            "daemon_ready": False,
            "server_version": "",
            "containers_running": 0,
            "containers_total": 0,
            "containers": [],
            "error": "docker binary not found",
        }
    info_res: subprocess.CompletedProcess[str] | None = None
    try:
        info_res = _desktop_command(docker_bin, "info", "--format", "{{.ServerVersion}}", timeout=4)
    except Exception as exc:
        return {
            "daemon_ready": False,
            "server_version": "",
            "containers_running": 0,
            "containers_total": 0,
            "containers": [],
            "error": str(exc)[:200],
        }
    if info_res.returncode != 0:
        err = (info_res.stderr or info_res.stdout or f"exit={info_res.returncode}").strip()
        return {
            "daemon_ready": False,
            "server_version": "",
            "containers_running": 0,
            "containers_total": 0,
            "containers": [],
            "error": err[:240],
        }

    version = (info_res.stdout or "").strip().splitlines()[-1].strip() if (info_res.stdout or "").strip() else ""
    containers: list[dict[str, Any]] = []
    ps_res = None
    try:
        ps_res = _desktop_command(docker_bin, "ps", "-a", "--format",
                                  "{{.ID}}\t{{.Names}}\t{{.Image}}\t{{.State}}\t{{.Status}}", timeout=4)
        if ps_res.returncode == 0:
            for ln in (ps_res.stdout or "").splitlines():
                if not ln.strip():
                    continue
                parts = ln.split("\t")
                cid = parts[0].strip() if len(parts) > 0 else ""
                name = parts[1].strip() if len(parts) > 1 else ""
                image = parts[2].strip() if len(parts) > 2 else ""
                state = parts[3].strip().lower() if len(parts) > 3 else ""
                status_txt = parts[4].strip() if len(parts) > 4 else ""
                if cid:
                    containers.append({
                        "id": cid,
                        "name": name,
                        "image": image,
                        "state": state,
                        "status": status_txt,
                        "running": state == "running",
                    })
    except Exception:
        pass

    inventory_verified = bool(ps_res is not None and ps_res.returncode == 0 and
                              len(containers) == len(ps_res.stdout.strip().splitlines()))
    running_cnt = sum(1 for c in containers if c.get("running"))
    return {
        "daemon_ready": True,
        "server_version": version,
        "inventory_verified": inventory_verified,
        "containers_running": running_cnt,
        "containers_total": len(containers),
        "containers": containers,
        "error": "",
    }


def _load_pinned_volume_uuid(sf_root: Path | None, volume_root: Path) -> str | None:
    """Return immutable pinned WD_BLACK VolumeUUID for /Volumes/WD_BLACK.

    Independent of mutable `SF_ROOT` and `os.environ` so forged environment or config paths
    cannot redirect `/Volumes/WD_BLACK` authorization to another volume.
    """
    del sf_root
    if volume_root != DEFAULT_WD_BLACK_ROOT:
        return None
    return DEFAULT_WD_BLACK_VOLUME_UUID


_LIBSYSTEM_PROC_PIDPATH: Any = None


def _proc_pidpath(pid: int) -> str:
    """Query macOS kernel-direct executable path via libSystem `proc_pidpath` (best-effort)."""
    global _LIBSYSTEM_PROC_PIDPATH
    if sys.platform != "darwin" or pid <= 0:
        return ""
    try:
        if _LIBSYSTEM_PROC_PIDPATH is None:
            lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
            fn = lib.proc_pidpath
            fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
            fn.restype = ctypes.c_int
            _LIBSYSTEM_PROC_PIDPATH = fn
        buf = ctypes.create_string_buffer(4096)
        n = int(_LIBSYSTEM_PROC_PIDPATH(int(pid), buf, 4096))
        if n > 0:
            path = buf.value.decode("utf-8", errors="replace").strip()
            return path if path.startswith("/") else ""
    except (OSError, AttributeError, ValueError):
        pass
    return ""


def _default_diskutil_info(volume_root: Path) -> dict[str, Any] | None:
    try:
        res = subprocess.run(
            ["/usr/sbin/diskutil", "info", "-plist", str(volume_root)],
            timeout=3,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env={"PATH": "/usr/sbin:/usr/bin:/bin"},
        )
        if res.returncode != 0 or not res.stdout:
            return None
        parsed = plistlib.loads(res.stdout)
        return parsed if isinstance(parsed, dict) else None
    except (OSError, ValueError, plistlib.InvalidFileException, subprocess.TimeoutExpired):
        return None


def _verify_volume_mount(
    volume_root: Path,
    docker_data: Path,
    raw_path: Path,
    *,
    expected_volume_uuid: str | None = None,
    sf_root: Path | None = None,
    diskutil_probe: Callable[[Path], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Verify WD_BLACK mountpoint, device boundary, non-symlink identity, and VolumeUUID."""
    out: dict[str, Any] = {
        "wd_black_mounted": False,
        "docker_data_ready": False,
        "raw_exists": False,
        "raw_valid": True,
        "raw_size_gb": None,
        "volume_uuid": "",
        "reason": "",
    }
    try:
        if volume_root.is_symlink() or not volume_root.is_dir():
            out["reason"] = f"Volume root `{volume_root}` missing or symlinked"
            return out
        if volume_root.resolve() != volume_root:
            out["reason"] = f"Volume root `{volume_root}` does not resolve to itself"
            return out
        vol_stat = os.lstat(volume_root)
    except OSError:
        out["reason"] = f"Unable to stat volume root `{volume_root}`"
        return out

    requires_external_mount = (volume_root.parent == Path("/Volumes")) or (
        expected_volume_uuid is not None
    ) or (diskutil_probe is not None)
    if requires_external_mount:
        if volume_root.parent == Path("/Volumes"):
            try:
                parent_stat = os.lstat(volume_root.parent)
                if not os.path.ismount(str(volume_root)) or vol_stat.st_dev == parent_stat.st_dev:
                    out["reason"] = f"`{volume_root}` is not a mounted external volume"
                    return out
            except OSError:
                out["reason"] = f"Unable to verify mountpoint `{volume_root}`"
                return out
        dinfo = diskutil_probe(volume_root) if diskutil_probe is not None else _default_diskutil_info(volume_root)
        if not isinstance(dinfo, dict):
            out["reason"] = f"Unable to verify volume identity for `{volume_root}` via diskutil"
            return out
        if dinfo.get("Internal") is not False:
            out["reason"] = f"`{volume_root}` is reported as an internal volume, refusing"
            return out
        if dinfo.get("WritableVolume") is not True:
            out["reason"] = f"`{volume_root}` is not writable"
            return out
        actual_uuid = str(dinfo.get("VolumeUUID") or "").strip()
        out["volume_uuid"] = actual_uuid
        if volume_root == DEFAULT_WD_BLACK_ROOT:
            target_uuid = DEFAULT_WD_BLACK_VOLUME_UUID
        else:
            target_uuid = expected_volume_uuid
        if target_uuid and actual_uuid.upper() != target_uuid.strip().upper():
            out["reason"] = f"Volume UUID mismatch for `{volume_root}` (got `{actual_uuid or 'unknown'}`)"
            return out

    sys_dir = volume_root / "System"
    try:
        if sys_dir.is_symlink() or not sys_dir.is_dir() or os.lstat(sys_dir).st_dev != vol_stat.st_dev:
            out["reason"] = f"`{sys_dir}` missing, symlinked, or on a different device"
            return out
    except OSError:
        out["reason"] = f"Unable to inspect `{sys_dir}`"
        return out
    out["wd_black_mounted"] = True

    try:
        if (
            docker_data.is_symlink()
            or not docker_data.is_dir()
            or docker_data.resolve() != docker_data
            or os.lstat(docker_data).st_dev != vol_stat.st_dev
        ):
            out["reason"] = f"`{docker_data}` missing, symlinked, or outside `{volume_root}` device"
            return out
        out["docker_data_ready"] = True
    except OSError:
        out["reason"] = f"Unable to inspect `{docker_data}`"
        return out

    try:
        if os.path.lexists(raw_path):
            raw_stat = os.lstat(raw_path)
            if (
                raw_path.is_symlink()
                or not raw_path.is_file()
                or raw_path.resolve() != raw_path
                or raw_stat.st_dev != vol_stat.st_dev
            ):
                out["raw_valid"] = False
                out["raw_exists"] = False
                out["reason"] = f"`{raw_path}` is symlinked or resides on another device"
            else:
                out["raw_exists"] = True
                out["raw_size_gb"] = round(raw_stat.st_size / (1024 ** 3), 2)
    except OSError:
        out["raw_valid"] = False
        out["reason"] = f"Unable to inspect `{raw_path}`"
    return out


def _parse_lsof_records(stdout: str) -> list[dict[str, Any]]:
    """Parse `lsof -F pucn` output into per-PID records with UID, command, and open paths."""
    records: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    for line in (stdout or "").splitlines():
        if not line:
            continue
        tag, val = line[0], line[1:]
        if tag == "p":
            if cur is not None:
                records.append(cur)
            try:
                pid_val: int | None = int(val.strip())
            except ValueError:
                pid_val = None
            cur = {"pid": pid_val, "uid": None, "cmd": "", "files": []}
        elif cur is not None:
            if tag == "u":
                try:
                    cur["uid"] = int(val.strip())
                except ValueError:
                    cur["uid"] = None
            elif tag == "c":
                cur["cmd"] = val
            elif tag == "n":
                cur["files"].append(val)
    if cur is not None:
        records.append(cur)
    return records


def _parse_ps_proc_table(stdout: str) -> dict[int, dict[str, Any]]:
    """Parse `/bin/ps -ww -axo pid=,uid=,ppid=,comm=` into {pid: {uid, ppid, comm}}."""
    table: dict[int, dict[str, Any]] = {}
    for line in (stdout or "").splitlines():
        m = re.match(r"^\s*(\d+)\s+(\d+)\s+(\d+)\s+(.*)$", line)
        if not m:
            continue
        table[int(m.group(1))] = {
            "uid": int(m.group(2)),
            "ppid": int(m.group(3)),
            "comm": m.group(4).strip(),
        }
    return table


def _active_vm_disk(raw: Path, *, expected_uid: int | None = None) -> bool:
    """Runtime process-to-raw verification for a running Docker Desktop VM on WD_BLACK.

    Verifies that:
      1. `raw` is a non-symlink regular file resolving to itself.
      2. A live process owned by `expected_uid` holds `raw` open (via `lsof -nP +c 0 -Fpucn`).
      3. That PID's untruncated executable path (via `/bin/ps -ww`) is under `/Applications/Docker.app/`
         or is Apple's `com.apple.Virtualization.VirtualMachine` XPC service while a same-UID
         `/Applications/Docker.app/` process is active.
      4. None of the user's live Docker.app or verified VM holder PIDs has any other `.raw` disk
         open outside `raw` (catches simultaneous internal-SSD `Docker.raw` without touching
         TCC-protected `~/Library/Containers` directories on disk).
    """
    try:
        if raw.is_symlink() or not raw.is_file() or raw.resolve() != raw:
            return False
        uid = os.getuid() if expected_uid is None else int(expected_uid)
        raw_str = os.path.normpath(str(raw))
        clean_env = {"PATH": "/usr/sbin:/usr/bin:/bin", "COLUMNS": "4096"}

        probe = subprocess.run(
            ["/usr/sbin/lsof", "-nP", "+c", "0", "-Fpucn", raw_str],
            timeout=3,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=clean_env,
        )
        if probe.returncode != 0:
            return False

        holders = _parse_lsof_records(probe.stdout)
        candidate_pids = {
            int(rec["pid"])
            for rec in holders
            if rec["pid"] is not None
            and rec["uid"] == uid
            and any(os.path.normpath(f) == raw_str for f in rec["files"])
        }
        if not candidate_pids:
            return False

        ps_res = subprocess.run(
            ["/bin/ps", "-ww", "-axo", "pid=,uid=,ppid=,comm="],
            timeout=3,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=clean_env,
        )
        if ps_res.returncode != 0:
            return False
        proc_table = _parse_ps_proc_table(ps_res.stdout)

        def _exec_path(pid: int, info: dict[str, Any]) -> str:
            # Prefer macOS kernel `proc_pidpath` for live PIDs; fall back to `ps -ww comm=`
            # only when it is already an absolute path (fail closed on basename-only `comm`).
            kernel_path = _proc_pidpath(pid)
            if kernel_path:
                return kernel_path
            comm_val = str(info.get("comm") or "").strip()
            return comm_val if comm_val.startswith("/") else ""

        exec_paths: dict[int, str] = {
            pid: _exec_path(pid, info)
            for pid, info in proc_table.items()
            if info["uid"] == uid
        }

        docker_app_pids = {
            pid
            for pid, path in exec_paths.items()
            if path.startswith(_DOCKER_APP_EXEC_PREFIX)
        }
        all_vz_vm_pids = {
            pid
            for pid, path in exec_paths.items()
            if path.startswith(_APPLE_VZ_EXEC_PREFIX) and _APPLE_VZ_VM_MARKER in path
        }

        def _has_docker_ancestor(pid: int) -> bool:
            seen: set[int] = set()
            cur_pid = pid
            for _ in range(16):
                if cur_pid in seen or cur_pid <= 1:
                    return False
                seen.add(cur_pid)
                info = proc_table.get(cur_pid)
                if info is None:
                    return False
                ppid = info["ppid"]
                if ppid in docker_app_pids:
                    return True
                cur_pid = ppid
            return False

        verified_holders: set[int] = set()
        for pid in candidate_pids:
            path = exec_paths.get(pid, "")
            if not path:
                continue
            if path.startswith(_DOCKER_APP_EXEC_PREFIX):
                verified_holders.add(pid)
            elif (
                pid in all_vz_vm_pids
                # On macOS, `com.apple.Virtualization.VirtualMachine.xpc` is launched by launchd
                # (`ppid=1`) on behalf of `com.docker.virtualization`, so ancestry may terminate
                # at PID 1; require either Docker ancestry or a live same-UID Docker.app process.
                and (_has_docker_ancestor(pid) or bool(docker_app_pids))
            ):
                verified_holders.add(pid)

        if not verified_holders:
            return False

        # Cross-check all live Docker.app, verified VM holders, AND any other same-UID Apple
        # Virtualization.VirtualMachine PIDs so a second VM holding an internal Docker.raw
        # cannot hide outside `verified_holders`.
        strict_docker_pids = docker_app_pids | verified_holders
        inspect_pids = sorted(strict_docker_pids | all_vz_vm_pids)
        cross = subprocess.run(
            ["/usr/sbin/lsof", "-nP", "+c", "0", "-a", "-p", ",".join(str(p) for p in inspect_pids), "-Fpucn"],
            timeout=3,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=clean_env,
        )
        if cross.returncode != 0:
            return False

        inspect_set = set(inspect_pids)
        saw_expected_raw = False
        for rec in _parse_lsof_records(cross.stdout):
            rpid = rec["pid"]
            if rpid is None or rpid not in inspect_set or rec["uid"] != uid:
                continue
            is_strict_docker = rpid in strict_docker_pids
            for fpath in rec["files"]:
                if not fpath or not fpath.lower().endswith(".raw"):
                    continue
                norm = os.path.normpath(fpath)
                if norm == raw_str:
                    if rpid in verified_holders:
                        saw_expected_raw = True
                    continue
                if is_strict_docker:
                    return False
                # For another same-UID Apple VZ VM (not holding WD_BLACK Docker.raw), fail closed
                # if it holds any Docker raw disk (e.g., internal `Docker.raw` or `com.docker.*`).
                low = norm.lower()
                if os.path.basename(low) == "docker.raw" or "docker" in low:
                    return False
        return saw_expected_raw
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False


def _read_docker_data_folder_subprocess(cfg_path: Path, volume_root: Path) -> tuple[str, bool, bool, str]:
    """Bounded subprocess reader for Docker settings-store.json (attended use only)."""
    reader = """
import json, sys
try:
    with open(sys.argv[1], "rb") as stream:
        folder = json.loads(stream.read(2097152)).get("DataFolder")
    if not isinstance(folder, str) or not folder or len(folder) > 4096:
        sys.exit(3)
    print(json.dumps(folder))
except PermissionError:
    sys.exit(2)
except (OSError, ValueError, AttributeError):
    sys.exit(3)
"""
    try:
        result = subprocess.run(
            [sys.executable, "-IBS", "-c", reader, str(cfg_path)],
            timeout=2,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env={"PATH": "/usr/bin:/bin", "TMPDIR": str(volume_root / "System/Temp")},
        )
        if result.returncode == 0:
            folder = json.loads(result.stdout)
            if isinstance(folder, str) and folder:
                return folder, True, False, ""
            return "", False, False, "Docker DataFolder is unavailable"
        if result.returncode == 2:
            return "", False, True, "macOS TCC blocked reading Docker settings-store.json"
        return "", False, False, "Docker DataFolder is unavailable"
    except subprocess.TimeoutExpired:
        return "", False, False, "Docker DataFolder read timed out after 2s"
    except (ValueError, OSError):
        return "", False, False, "Docker DataFolder probe failed"


def _default_probe_storage(
    volume_root: Path,
    home_dir: Path,
    *,
    running: bool = False,
    allow_settings_probe: bool = False,
    expected_volume_uuid: str | None = None,
    sf_root: Path | None = None,
    settings_reader: Callable[[Path], tuple[str, bool, bool, str]] | None = None,
    mount_checker: Callable[[Path, Path, Path], dict[str, Any]] | None = None,
    diskutil_probe: Callable[[Path], dict[str, Any] | None] | None = None,
    active_vm_checker: Callable[[Path], bool] | None = None,
) -> dict[str, Any]:
    docker_data = volume_root / "DockerData"
    raw_path = docker_data / "Docker.raw"
    mount_info = (
        mount_checker(volume_root, docker_data, raw_path)
        if mount_checker is not None
        else _verify_volume_mount(
            volume_root,
            docker_data,
            raw_path,
            expected_volume_uuid=expected_volume_uuid,
            sf_root=sf_root,
            diskutil_probe=diskutil_probe,
        )
    )
    wd_mounted = bool(mount_info.get("wd_black_mounted"))
    data_dir_ready = bool(mount_info.get("docker_data_ready"))
    raw_exists = bool(mount_info.get("raw_exists"))
    raw_valid = bool(mount_info.get("raw_valid", True))
    raw_size_gb = mount_info.get("raw_size_gb")
    volume_uuid = str(mount_info.get("volume_uuid") or "")
    mount_reason = str(mount_info.get("reason") or "")

    data_folder_setting = ""
    tcc_blocked = False
    setting_verified = False
    setting_note = ""
    verification_mode = "active_vm_disk" if running else "passive_skipped"

    vm_checker = active_vm_checker or _active_vm_disk
    active_disk = bool(running and wd_mounted and data_dir_ready and raw_valid and vm_checker(raw_path))
    if running:
        if active_disk:
            setting_note = "Verified active Docker.raw on WD_BLACK (runtime process-to-raw check)"
        else:
            setting_note = (
                mount_reason
                or "Docker.raw on WD_BLACK is not verified as the exclusive active VM disk."
            )
    elif allow_settings_probe:
        verification_mode = "attended_settings"
        cfg_path = home_dir / "Library/Group Containers/group.com.docker/settings-store.json"
        if settings_reader is not None:
            data_folder_setting, setting_verified, tcc_blocked, setting_note = settings_reader(cfg_path)
        else:
            data_folder_setting, setting_verified, tcc_blocked, setting_note = _read_docker_data_folder_subprocess(
                cfg_path, volume_root
            )
    else:
        # Strict unattended TCC boundary: NEVER open, stat, resolve, or spawn a reader on
        # `~/Library/Group Containers/group.com.docker/settings-store.json` in passive paths
        # (even if a `settings_reader` callback was supplied).
        setting_note = (
            mount_reason
            or "Passive probe skipped reading Docker settings-store.json to avoid unattended macOS TCC prompts. "
               "Open Docker Desktop manually or run `sf docker start --allow-tcc-settings-probe` in a local desktop terminal."
        )

    vol_prefix = str(volume_root)
    try:
        docker_data_resolved_ok = data_dir_ready and (not docker_data.is_symlink()) and (docker_data.resolve() == docker_data)
    except OSError:
        docker_data_resolved_ok = False
    setting_on_wd_black = bool(
        setting_verified
        and docker_data_resolved_ok
        and isinstance(data_folder_setting, str)
        and data_folder_setting
        and Path(os.path.normpath(data_folder_setting)) == docker_data
    )
    safe_to_start = bool(wd_mounted and data_dir_ready and raw_valid and (active_disk if running else setting_on_wd_black))
    return {
        "volume_root": vol_prefix,
        "volume_uuid": volume_uuid,
        "wd_black_mounted": wd_mounted,
        "docker_data_dir": str(docker_data),
        "docker_data_ready": data_dir_ready,
        "docker_raw_exists": raw_exists,
        "raw_valid": raw_valid,
        "active_disk_verified": active_disk,
        "docker_raw_size_gb": raw_size_gb,
        "data_folder_setting": data_folder_setting,
        "setting_verified": setting_verified,
        "setting_on_wd_black": setting_on_wd_black,
        "tcc_blocked": tcc_blocked,
        "verification_mode": verification_mode,
        "note": setting_note,
        "safe_to_start": safe_to_start,
    }


def _default_launch_docker(app_path: Path) -> tuple[bool, str]:
    # Avoid forwarding developer tokens and large shell environments to Desktop's supervisor.
    env = {k: os.environ[k] for k in ("HOME", "USER", "LOGNAME", "LANG") if k in os.environ}
    env.update(PATH="/usr/bin:/bin:/usr/sbin:/sbin", TMPDIR="/Volumes/WD_BLACK/System/Temp")
    errors: list[str] = []
    # LaunchServices may report success before Electron exits with unexpected EOF.
    # Prefer the Desktop CLI and let the Manager poll the daemon as usual.
    if app_path == DOCKER_APP_PATH and DOCKER_DESKTOP_CLI.is_file():
        try:
            r2 = subprocess.run(
                [str(DOCKER_DESKTOP_CLI), "desktop", "start", "--detach"],
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            if r2.returncode == 0:
                return True, "Started via docker desktop start"
            errors.append((r2.stderr or r2.stdout or f"docker-desktop exit={r2.returncode}").strip()[:180])
        except Exception as exc:
            errors.append(f"docker-desktop: {exc}"[:180])

    if app_path.exists():
        try:
            r = subprocess.run(
                ["open", "-g", "-a", str(app_path)],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            if r.returncode == 0:
                return True, f"Launched {app_path.name} in background"
            errors.append((r.stderr or r.stdout or f"open exit={r.returncode}").strip()[:180])
        except Exception as exc:
            errors.append(f"open: {exc}"[:180])

    return False, "; ".join(e for e in errors if e) or "Docker Desktop application not found"


def _default_stop_containers(docker_bin: str | None, container_ids: list[str]) -> tuple[bool, str]:
    if not container_ids:
        return True, "No running containers"
    if not docker_bin:
        return False, "docker binary not found"
    try:
        r = _desktop_command(docker_bin, "stop", "-t", "10", *container_ids, timeout=45)
        if r.returncode == 0:
            return True, f"Stopped {len(container_ids)} container(s)"
        return False, (r.stderr or r.stdout or f"docker stop exit={r.returncode}").strip()[:200]
    except Exception as exc:
        return False, str(exc)[:200]


def _default_quit_docker() -> tuple[bool, str]:
    errors: list[str] = []
    if DOCKER_DESKTOP_CLI.is_file():
        try:
            r = subprocess.run(
                [str(DOCKER_DESKTOP_CLI), "desktop", "stop"],
                capture_output=True,
                text=True,
                timeout=20,
            )
            if r.returncode == 0:
                return True, "Stopped via docker desktop stop"
            errors.append((r.stderr or r.stdout or f"docker-desktop stop exit={r.returncode}").strip()[:160])
        except Exception as exc:
            errors.append(f"docker-desktop stop: {exc}"[:160])

    for app_name in ("Docker Desktop", "Docker"):
        try:
            r2 = subprocess.run(
                ["osascript", "-e", f'tell application "{app_name}" to quit'],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if r2.returncode == 0:
                return True, f"Sent graceful quit to {app_name}"
            errors.append(f"{app_name}: {(r2.stderr or r2.stdout or f'exit={r2.returncode}').strip()[:140]}")
        except Exception as exc:
            errors.append(f"{app_name}: {exc}"[:140])

    return False, "; ".join(e for e in errors if e) or "Failed to quit Docker Desktop"


class DockerEngineManager:
    """Thread-safe lifecycle & governance controller for Docker Desktop on macOS."""

    def __init__(
        self,
        *,
        sf_root: Path,
        storage_guard: Any = None,
        governor: Any = None,
        data_dir: Path | None = None,
        home_dir: Path | None = None,
        volume_root: Path | str | None = None,
        app_path: Path | None = None,
        docker_bin_finder: Callable[[], str | None] | None = None,
        procs_probe: Callable[[], list[dict[str, Any]]] | None = None,
        daemon_probe: Callable[[str | None], dict[str, Any]] | None = None,
        storage_probe: Callable[..., dict[str, Any]] | None = None,
        ram_probe: Callable[[], dict[str, Any]] | None = None,
        launch_fn: Callable[[], tuple[bool, str]] | None = None,
        stop_containers_fn: Callable[[list[str]], tuple[bool, str]] | None = None,
        quit_fn: Callable[[], tuple[bool, str]] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        now_fn: Callable[[], float] | None = None,
        current_user: str | None = None,
        expected_volume_uuid: str | None = None,
    ) -> None:
        self.sf_root = Path(sf_root)
        self.storage_guard = storage_guard
        self.governor = governor
        self.data_dir = Path(data_dir) if data_dir is not None else (self.sf_root / "dashboard" / "data")
        self.home_dir = Path(home_dir) if home_dir is not None else Path.home()
        if volume_root is not None:
            self.volume_root = Path(volume_root)
        elif storage_guard is not None and getattr(storage_guard, "config", None) is not None:
            self.volume_root = Path(storage_guard.config.volume_root)
        else:
            self.volume_root = DEFAULT_WD_BLACK_ROOT
        self.app_path = Path(app_path) if app_path is not None else DOCKER_APP_PATH
        self._current_user = current_user or os.environ.get("USER") or self.home_dir.name
        self._expected_volume_uuid = None if self.volume_root == DEFAULT_WD_BLACK_ROOT else expected_volume_uuid

        self.policy_path = self.data_dir / "docker-policy.json"
        self.history_path = self.data_dir / "docker-history.json"

        self._docker_bin_finder = docker_bin_finder or find_docker_binary
        self._procs_probe = procs_probe or (lambda: _default_probe_docker_procs(self._current_user))
        self._daemon_probe = daemon_probe or _default_probe_daemon
        self._storage_probe = storage_probe
        self._ram_probe = ram_probe
        self._launch_fn = launch_fn or (lambda: _default_launch_docker(self.app_path))
        self._stop_containers_fn = stop_containers_fn or (
            lambda ids: _default_stop_containers(self._docker_bin_finder(), ids)
        )
        self._quit_fn = quit_fn or _default_quit_docker
        self._sleep = sleep_fn or time.sleep
        self._now = now_fn or time.time

        self._lock = threading.Lock()
        self._op_lock = threading.Lock()
        self._status_cache: dict[str, Any] | None = None
        self._status_cache_ts: float = 0.0
        self._status_cache_ttl: float = 4.0

        self._started_by: str = "external"  # "external" | "manual" | "factory"
        self._started_at_ts: float | None = None
        self._idle_since_ts: float | None = None
        self._leases: dict[str, dict[str, Any]] = {}

    # ── Policy & History Persistence ──────────────────────────────────────────

    def get_policy(self) -> dict[str, Any]:
        with self._lock:
            if self.policy_path.is_file():
                try:
                    raw = json.loads(self.policy_path.read_text(encoding="utf-8"))
                    return sanitize_docker_policy(raw)
                except Exception:
                    pass
            return dict(DEFAULT_DOCKER_POLICY)

    def update_policy(self, patch: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(patch, dict):
            return {"ok": False, "error": "Policy payload must be an object"}
        with self._lock:
            cur = dict(DEFAULT_DOCKER_POLICY)
            if self.policy_path.is_file():
                try:
                    cur = sanitize_docker_policy(json.loads(self.policy_path.read_text(encoding="utf-8")))
                except Exception:
                    pass
            merged = sanitize_docker_policy(patch, base=cur)
            merged["updated_at"] = _utc_now_iso()
            self.data_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.policy_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(merged, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            os.replace(tmp, self.policy_path)
            self._status_cache = None
            return {"ok": True, "policy": merged}

    def get_history(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            if not self.history_path.is_file():
                return []
            try:
                rows = json.loads(self.history_path.read_text(encoding="utf-8"))
                if isinstance(rows, list):
                    return rows[: max(1, min(100, int(limit)))]
            except Exception:
                pass
            return []

    def _append_history(self, entry: dict[str, Any]) -> None:
        with self._lock:
            rows: list[dict[str, Any]] = []
            if self.history_path.is_file():
                try:
                    parsed = json.loads(self.history_path.read_text(encoding="utf-8"))
                    if isinstance(parsed, list):
                        rows = parsed
                except Exception:
                    rows = []
            rows.insert(0, entry)
            rows = rows[:100]
            try:
                self.data_dir.mkdir(parents=True, exist_ok=True)
                tmp = self.history_path.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(rows, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                os.replace(tmp, self.history_path)
            except OSError:
                pass

    # ── Leases ────────────────────────────────────────────────────────────────

    def acquire_lease(self, lease_id: str, *, project_slug: str = "", scope: str = "verify") -> None:
        lid = str(lease_id or "").strip()
        if not lid:
            return
        with self._lock:
            self._leases[lid] = {
                "lease_id": lid,
                "project_slug": project_slug,
                "scope": scope,
                "acquired_at": _utc_now_iso(),
                "acquired_ts": self._now(),
            }
            self._idle_since_ts = None

    def release_lease(self, lease_id: str) -> None:
        lid = str(lease_id or "").strip()
        if not lid:
            return
        with self._lock:
            self._leases.pop(lid, None)

    def active_leases(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(v) for v in self._leases.values()]

    # ── Telemetry & Status ────────────────────────────────────────────────────

    def _probe_ram(self) -> dict[str, Any]:
        if self._ram_probe is not None:
            try:
                out = self._ram_probe()
                if isinstance(out, dict):
                    return out
            except Exception:
                pass
        if self.governor is not None:
            try:
                ev = self.governor.evaluate(active_agent_runs=0, persist=False)
                if isinstance(ev, dict):
                    return {
                        "ram_available_mb": ev.get("ram_available_mb"),
                        "swap_used_mb": ev.get("swap_used_mb"),
                        "pressure": str(ev.get("pressure") or "normal"),
                        "heavy_workloads": list(ev.get("heavy_workloads") or []),
                    }
            except Exception:
                pass
        return {
            "ram_available_mb": None,
            "swap_used_mb": None,
            "pressure": "unknown",
            "heavy_workloads": [],
        }

    def _run_storage_probe(self, *, running: bool, allow_settings_probe: bool) -> dict[str, Any]:
        if self._storage_probe is None:
            return _default_probe_storage(
                self.volume_root,
                self.home_dir,
                running=running,
                allow_settings_probe=allow_settings_probe,
                expected_volume_uuid=self._expected_volume_uuid,
                sf_root=self.sf_root,
            )
        try:
            params = inspect.signature(self._storage_probe).parameters
        except (TypeError, ValueError):
            params = {}
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        kwargs: dict[str, Any] = {}
        if has_var_kw or "running" in params:
            kwargs["running"] = running
        if has_var_kw or "allow_settings_probe" in params:
            kwargs["allow_settings_probe"] = allow_settings_probe
        return self._storage_probe(**kwargs) if kwargs else self._storage_probe()

    def status(self, *, force: bool = False, allow_settings_probe: bool = False) -> dict[str, Any]:
        now = self._now()
        with self._lock:
            if (
                not force
                and not allow_settings_probe
                and self._status_cache is not None
                and (now - self._status_cache_ts) < self._status_cache_ttl
            ):
                return {**self._status_cache, "cached": True}

        docker_bin = self._docker_bin_finder()
        app_installed = self.app_path.exists()
        installed = bool(app_installed or docker_bin)
        procs = self._procs_probe() if installed else []
        app_running = len(procs) > 0
        mem_mb = round(sum(float(p.get("mem_mb") or 0.0) for p in procs), 1)
        uptime_seconds = max((int(p.get("etime_seconds") or 0) for p in procs), default=0)

        daemon = self._daemon_probe(docker_bin) if (docker_bin and (app_running or not app_installed)) else {
            "daemon_ready": False,
            "server_version": "",
            "containers_running": 0,
            "containers_total": 0,
            "containers": [],
            "error": "" if not app_running else "docker binary not found",
        }
        # Verify the Desktop socket even if process enumeration omitted the VM.
        if not app_running and docker_bin and app_installed:
            probe_try = self._daemon_probe(docker_bin)
            if probe_try.get("daemon_ready"):
                daemon = probe_try

        daemon_ready = bool(daemon.get("daemon_ready"))
        containers = list(daemon.get("containers") or [])
        containers_running = int(daemon.get("containers_running") or 0)
        containers_total = int(daemon.get("containers_total") or len(containers))

        if not installed:
            state = "not_installed"
        elif daemon_ready:
            state = "running"
        elif app_running:
            state = "starting"
        else:
            state = "stopped"

        storage = self._run_storage_probe(running=daemon_ready, allow_settings_probe=allow_settings_probe)
        ram = self._probe_ram()
        policy = self.get_policy()

        with self._lock:
            leases = [dict(v) for v in self._leases.values()]
            if state == "running" and containers_running == 0 and not leases:
                if self._idle_since_ts is None:
                    self._idle_since_ts = now
            else:
                self._idle_since_ts = None
            if state == "stopped":
                self._started_by = "external"
                self._started_at_ts = None
            idle_seconds = int(max(0.0, now - self._idle_since_ts)) if self._idle_since_ts is not None else 0
            started_by = self._started_by

        payload: dict[str, Any] = {
            "ok": True,
            "state": state,
            "installed": installed,
            "app_installed": app_installed,
            "docker_bin": docker_bin or "",
            "app_running": app_running,
            "daemon_ready": daemon_ready,
            "inventory_verified": bool(daemon.get("inventory_verified",daemon_ready)),
            "desktop_socket_present": (self.home_dir / ".docker/run/docker.sock").is_socket(),
            "server_version": str(daemon.get("server_version") or ""),
            "daemon_error": str(daemon.get("error") or "") if not daemon_ready and app_running else "",
            "procs_count": len(procs),
            "mem_mb": mem_mb,
            "uptime_seconds": uptime_seconds,
            "uptime_human": _fmt_age_seconds(uptime_seconds) if uptime_seconds > 0 else "—",
            "containers_running": containers_running,
            "containers_total": containers_total,
            "containers": containers,
            "storage": storage,
            "ram": ram,
            "started_by": started_by,
            "idle_seconds": idle_seconds,
            "idle_human": _fmt_age_seconds(idle_seconds) if idle_seconds > 0 else "0s",
            "active_leases": leases,
            "policy": policy,
            "sandbox_socket_env_unlocked": (
                str(os.environ.get("SF_ALLOW_SANDBOX_DOCKER_SOCKET") or "").strip().lower() in ("1", "true", "yes")
            ),
            "history": self.get_history(limit=12),
            "checked_at": _utc_now_iso(),
            "cached": False,
        }

        if not allow_settings_probe:
            with self._lock:
                self._status_cache = dict(payload)
                self._status_cache_ts = now

        return payload

    # ── Start / Stop Operations ───────────────────────────────────────────────

    @staticmethod
    def _running_storage_error(cur: dict[str, Any]) -> dict[str, Any] | None:
        st = cur.get("storage") or {}
        if st.get("wd_black_mounted") and st.get("docker_data_ready") and st.get("active_disk_verified"):
            return None
        return {
            "ok": False,
            "code": "docker_running_storage_unverified",
            "already_running": True,
            "started_by_call": False,
            "error": (
                "Docker Engine đang chạy nhưng chưa xác minh được VM disk độc quyền trên WD_BLACK "
                f"(`{st.get('docker_data_dir') or '/Volumes/WD_BLACK/DockerData'}/Docker.raw`). "
                "Từ chối xác nhận an toàn (không tự tắt Docker để bảo vệ workload hiện tại). "
                + str(st.get("note") or "")
            ).strip(),
            "status": cur,
        }

    @staticmethod
    def _stopped_storage_error(cur: dict[str, Any]) -> dict[str, Any] | None:
        st = cur.get("storage") or {}
        if not st.get("wd_black_mounted") or not st.get("docker_data_ready"):
            return {
                "ok": False,
                "code": "wd_black_not_mounted",
                "error": (
                    f"Từ chối bật Docker: không tìm thấy `{st.get('docker_data_dir')}` hoặc "
                    f"`{st.get('volume_root')}` chưa mount đúng volume WD_BLACK. "
                    "Khởi động lúc này có thể khiến Docker tạo VM disk lên SSD nội bộ."
                ),
                "status": cur,
            }
        if st.get("raw_valid") is False:
            return {
                "ok": False,
                "code": "docker_raw_invalid",
                "error": (
                    f"Từ chối bật Docker: `{st.get('docker_data_dir')}/Docker.raw` không hợp lệ "
                    "(symlink hoặc nằm trên thiết bị khác WD_BLACK). "
                    + str(st.get("note") or "")
                ).strip(),
                "status": cur,
            }
        if not st.get("setting_verified"):
            return {
                "ok": False,
                "code": "docker_storage_unverified",
                "error": "Chưa xác minh được Docker DataFolder trên WD_BLACK. " + str(st.get("note") or ""),
                "status": cur,
            }
        if not st.get("setting_on_wd_black"):
            return {
                "ok": False,
                "code": "docker_data_not_on_wd_black",
                "error": (
                    f"Từ chối bật Docker: Docker DataFolder đang trỏ tới "
                    f"`{st.get('data_folder_setting')}` (ngoài `{st.get('volume_root')}`)."
                ),
                "status": cur,
            }
        return None

    def start(
        self,
        *,
        reason: str = "manual",
        project_slug: str = "",
        wait_ready: bool = True,
        force_ram: bool = False,
        timeout_seconds: int | None = None,
        allow_settings_probe: bool = False,
    ) -> dict[str, Any]:
        """Start Docker Desktop with best-effort WD_BLACK preflight & runtime verification.

        Note: macOS Docker Desktop provides no OS/CLI flag to pin DataFolder at launch time, so a
        small TOCTOU window remains between attended preflight and VM disk open. We narrow it by
        re-verifying mount/settings immediately before launch and requiring post-ready runtime
        process-to-raw verification before reporting success (never auto-stopping workloads).
        """
        with self._op_lock:
            t0 = self._now()
            policy = self.get_policy()
            cur = self.status(force=True, allow_settings_probe=allow_settings_probe)

            if not cur["installed"]:
                return {
                    "ok": False,
                    "code": "docker_not_installed",
                    "error": "Docker Desktop chưa được cài đặt trên máy này (brew install --cask docker).",
                    "status": cur,
                }

            if cur["daemon_ready"]:
                if policy["require_wd_black_mount"]:
                    err = self._running_storage_error(cur)
                    if err is not None:
                        return err
                return {
                    "ok": True,
                    "already_running": True,
                    "started_by_call": False,
                    "message": f"Docker Engine {cur['server_version'] or ''} đang chạy sẵn.".strip(),
                    "status": cur,
                }

            # Preflight 1: Mandatory WD_BLACK mount & DataFolder guard
            if policy["require_wd_black_mount"]:
                err = self._stopped_storage_error(cur)
                if err is not None:
                    return err

            # Preflight 2: 24GB RAM headroom guard
            ram = cur["ram"]
            avail_mb = ram.get("ram_available_mb")
            pressure = str(ram.get("pressure") or "normal")
            min_ram = int(policy["min_free_ram_mb_to_start"])
            if not force_ram and (
                pressure == "critical"
                or (isinstance(avail_mb, (int, float)) and avail_mb < min_ram)
            ):
                return {
                    "ok": False,
                    "code": "ram_pressure_critical",
                    "requires_force_ram": True,
                    "error": (
                        f"RAM khả dụng thấp ({avail_mb if avail_mb is not None else '?'} MB, "
                        f"pressure={pressure}, ngưỡng tối thiểu {min_ram} MB). "
                        "Hãy dọn RAM trong Host Cleanup hoặc bật với tuỳ chọn Force."
                    ),
                    "status": cur,
                }

            # Immediate pre-launch re-verification to narrow TOCTOU window and detect external launch
            if policy["require_wd_black_mount"] and not cur["app_running"]:
                recheck = self.status(force=True, allow_settings_probe=allow_settings_probe)
                if recheck["daemon_ready"]:
                    err = self._running_storage_error(recheck)
                    if err is not None:
                        return err
                    return {
                        "ok": True,
                        "already_running": True,
                        "started_by_call": False,
                        "message": f"Docker Engine {recheck['server_version'] or ''} đang chạy sẵn.".strip(),
                        "status": recheck,
                    }
                if recheck["app_running"]:
                    return {
                        "ok": False,
                        "code": "docker_started_externally_during_preflight",
                        "error": (
                            "Docker Desktop đã bắt đầu khởi động từ tiến trình bên ngoài trong lúc preflight. "
                            "Tạm dừng để chờ daemon ổn định rồi xác minh active Docker.raw trên WD_BLACK."
                        ),
                        "status": recheck,
                    }
                err = self._stopped_storage_error(recheck)
                if err is not None:
                    return err

            # Launch Docker Desktop if processes aren't already booting
            launch_msg = "Docker Desktop đang khởi động"
            if not cur["app_running"]:
                ok_launch, launch_msg = self._launch_fn()
                if not ok_launch:
                    self._append_history({
                        "action": "start",
                        "ok": False,
                        "reason": reason,
                        "project": project_slug,
                        "error": launch_msg,
                        "at": _utc_now_iso(),
                    })
                    return {
                        "ok": False,
                        "code": "launch_failed",
                        "error": f"Không thể mở Docker Desktop: {launch_msg}",
                        "status": self.status(force=True),
                    }

            with self._lock:
                self._started_by = "manual" if reason == "manual" else "factory"
                self._started_at_ts = self._now()
                self._idle_since_ts = None
                self._status_cache = None

            if not wait_ready:
                st_now = self.status(force=True)
                if st_now["daemon_ready"]:
                    if policy["require_wd_black_mount"]:
                        post_err = self._running_storage_error(st_now)
                        if post_err is not None:
                            self._append_history({
                                "action": "start",
                                "ok": False,
                                "reason": reason,
                                "project": project_slug,
                                "wait_ready": False,
                                "error": "docker_running_storage_unverified",
                                "at": _utc_now_iso(),
                            })
                            return {
                                **post_err,
                                "already_running": False,
                                "started_by_call": True,
                                "ready": True,
                                "wait_ready": False,
                            }
                    self._append_history({
                        "action": "start",
                        "ok": True,
                        "reason": reason,
                        "project": project_slug,
                        "message": launch_msg,
                        "wait_ready": False,
                        "at": _utc_now_iso(),
                    })
                    return {
                        "ok": True,
                        "already_running": False,
                        "started_by_call": True,
                        "ready": True,
                        "runtime_disk_verified": bool(st_now["storage"].get("active_disk_verified")),
                        "message": launch_msg,
                        "status": st_now,
                    }
                if policy["require_wd_black_mount"]:
                    self._append_history({
                        "action": "start",
                        "ok": False,
                        "reason": reason,
                        "project": project_slug,
                        "wait_ready": False,
                        "error": "start_verification_pending",
                        "at": _utc_now_iso(),
                    })
                    return {
                        "ok": False,
                        "code": "start_verification_pending",
                        "pending": True,
                        "already_running": False,
                        "started_by_call": True,
                        "ready": False,
                        "runtime_disk_verified": False,
                        "error": (
                            "Docker Desktop đã được gửi lệnh mở (--no-wait) nhưng daemon chưa sẵn sàng nên "
                            "chưa xác minh được active Docker.raw trên WD_BLACK. Chạy `sf docker status` sau khi daemon sẵn sàng."
                        ),
                        "status": st_now,
                    }
                self._append_history({
                    "action": "start",
                    "ok": True,
                    "reason": reason,
                    "project": project_slug,
                    "message": launch_msg,
                    "wait_ready": False,
                    "at": _utc_now_iso(),
                })
                return {
                    "ok": True,
                    "already_running": False,
                    "started_by_call": True,
                    "ready": False,
                    "message": launch_msg,
                    "status": st_now,
                }

            deadline = self._now() + max(5, int(timeout_seconds or policy["start_timeout_seconds"]))
            st_now = self.status(force=True)
            while not st_now["daemon_ready"] and self._now() < deadline:
                self._sleep(1.5)
                st_now = self.status(force=True)

            elapsed_s = round(max(0.0, self._now() - t0), 1)
            if st_now["daemon_ready"]:
                if policy["require_wd_black_mount"]:
                    post_err = self._running_storage_error(st_now)
                    if post_err is not None:
                        self._append_history({
                            "action": "start",
                            "ok": False,
                            "reason": reason,
                            "project": project_slug,
                            "elapsed_seconds": elapsed_s,
                            "error": "docker_running_storage_unverified",
                            "at": _utc_now_iso(),
                        })
                        return {
                            **post_err,
                            "already_running": False,
                            "started_by_call": True,
                            "ready": True,
                            "elapsed_seconds": elapsed_s,
                        }
                self._append_history({
                    "action": "start",
                    "ok": True,
                    "reason": reason,
                    "project": project_slug,
                    "elapsed_seconds": elapsed_s,
                    "server_version": st_now["server_version"],
                    "at": _utc_now_iso(),
                })
                return {
                    "ok": True,
                    "already_running": False,
                    "started_by_call": True,
                    "ready": True,
                    "elapsed_seconds": elapsed_s,
                    "message": f"Đã khởi động Docker Engine {st_now['server_version']} ({elapsed_s}s).",
                    "status": st_now,
                }

            self._append_history({
                "action": "start",
                "ok": False,
                "reason": reason,
                "project": project_slug,
                "elapsed_seconds": elapsed_s,
                "error": "Timed out waiting for Docker daemon",
                "at": _utc_now_iso(),
            })
            return {
                "ok": False,
                "code": "start_timeout",
                "error": f"Docker Desktop đã mở nhưng daemon chưa sẵn sàng sau {elapsed_s}s.",
                "elapsed_seconds": elapsed_s,
                "status": st_now,
            }

    def stop(
        self,
        *,
        reason: str = "manual",
        stop_containers: bool = False,
        force: bool = False,
        timeout_seconds: int | None = None,
    ) -> dict[str, Any]:
        with self._op_lock:
            t0 = self._now()
            policy = self.get_policy()
            cur = self.status(force=True)

            if cur["state"] in ("stopped", "not_installed"):
                return {
                    "ok": True,
                    "already_stopped": True,
                    "message": "Docker Desktop đã tắt sẵn.",
                    "status": cur,
                }

            leases = self.active_leases()
            if leases and not force:
                holders = ", ".join(sorted({l.get("project_slug") or l.get("lease_id") for l in leases}))
                return {
                    "ok": False,
                    "code": "active_factory_leases",
                    "active_leases": leases,
                    "error": f"Không thể tắt Docker vì có tác vụ SoftwareFactory đang giữ lease: {holders}.",
                    "status": cur,
                }

            if not cur.get("inventory_verified") and not force:
                return {"ok":False, "code":"docker_inventory_unverified", "status":cur,
                        "error":"Chưa xác minh được danh sách container đang chạy. Giữ Docker hoạt động."}
            running_ctrs = [c for c in (cur.get("containers") or []) if c.get("running")]
            if running_ctrs and not stop_containers:
                names = ", ".join(c.get("name") or c.get("id") for c in running_ctrs[:6])
                return {
                    "ok": False,
                    "code": "containers_running",
                    "requires_container_stop": True,
                    "running_containers": running_ctrs,
                    "error": (
                        f"Đang có {len(running_ctrs)} container chạy ({names}). "
                        "Xác nhận dừng container trước khi tắt Docker Desktop."
                    ),
                    "status": cur,
                }

            stopped_ctr_count = 0
            if running_ctrs and stop_containers:
                ids = [str(c["id"]) for c in running_ctrs if c.get("id")]
                ok_sc, msg_sc = self._stop_containers_fn(ids)
                if not ok_sc and not force:
                    return {
                        "ok": False,
                        "code": "stop_containers_failed",
                        "error": f"Không dừng được container: {msg_sc}",
                        "status": self.status(force=True),
                    }
                stopped_ctr_count = len(ids)

            ok_quit, quit_msg = self._quit_fn()
            if not ok_quit:
                self._append_history({
                    "action": "stop",
                    "ok": False,
                    "reason": reason,
                    "error": quit_msg,
                    "at": _utc_now_iso(),
                })
                return {
                    "ok": False,
                    "code": "quit_failed",
                    "error": f"Không thể thoát Docker Desktop: {quit_msg}",
                    "status": self.status(force=True),
                }

            deadline = self._now() + max(5, int(timeout_seconds or policy["stop_timeout_seconds"]))
            st_now = self.status(force=True)
            while st_now["state"] not in ("stopped", "not_installed") and self._now() < deadline:
                self._sleep(1.0)
                st_now = self.status(force=True)

            elapsed_s = round(max(0.0, self._now() - t0), 1)
            reclaimed_ram = round(float(cur.get("mem_mb") or 0.0), 1) if st_now["state"] == "stopped" else 0.0
            ok_stopped = st_now["state"] in ("stopped", "not_installed")
            self._append_history({
                "action": "stop",
                "ok": ok_stopped,
                "reason": reason,
                "stopped_containers": stopped_ctr_count,
                "reclaimed_ram_mb": reclaimed_ram,
                "elapsed_seconds": elapsed_s,
                "message": quit_msg,
                "at": _utc_now_iso(),
            })
            if ok_stopped:
                return {
                    "ok": True,
                    "already_stopped": False,
                    "stopped_containers": stopped_ctr_count,
                    "reclaimed_ram_mb": reclaimed_ram,
                    "elapsed_seconds": elapsed_s,
                    "message": f"Đã tắt Docker Desktop ({quit_msg}).",
                    "status": st_now,
                }
            return {
                "ok": False,
                "code": "stop_timeout",
                "error": f"Đã gửi lệnh thoát nhưng tiến trình Docker Desktop vẫn chưa dừng hẳn sau {elapsed_s}s.",
                "elapsed_seconds": elapsed_s,
                "status": st_now,
            }

    # ── Per-Project Permission Enforcement & On-Demand Start ──────────────────

    def effective_project_policy(
        self,
        project_docker_policy: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Resolve effective per-project Docker policy, honoring global `factory_full_access`."""
        pol = sanitize_project_docker_policy(project_docker_policy)
        global_pol = self.get_policy()
        if global_pol.get("factory_full_access") and pol["access"] == "disabled":
            return {
                "access": "agent_allowed",
                "auto_start": True,
                "auto_stop_after_run": False,
                "inherited_global": True,
            }
        return {**pol, "inherited_global": False}

    def ensure_running_for_project(
        self,
        project_slug: str,
        project_docker_policy: dict[str, Any] | None,
        *,
        scope: str = "verify",
        reason: str = "project_demand",
        lease_id: str | None = None,
    ) -> dict[str, Any]:
        """Enforce per-project Docker permission and optionally auto-start Docker Desktop."""
        pol = self.effective_project_policy(project_docker_policy)
        access = pol["access"]

        if access == "disabled":
            return {
                "ok": False,
                "allowed": False,
                "code": "docker_permission_denied",
                "error": (
                    f"Dự án `{project_slug}` chưa được cấp quyền Docker (`docker_policy.access=disabled`). "
                    "Hãy bật `verify_only` hoặc `agent_allowed` trong Project Governance hoặc Tools Hub → Docker Engine."
                ),
            }

        if scope == "agent" and access != "agent_allowed":
            return {
                "ok": False,
                "allowed": False,
                "code": "docker_agent_permission_denied",
                "error": (
                    f"Dự án `{project_slug}` đang ở chế độ `verify_only` (chỉ cho phép H1 Verify/Preflight, "
                    "chặn agent trong Seatbelt). Đổi sang `agent_allowed` nếu thực sự muốn agent gọi Docker."
                ),
            }

        cur = self.status(force=True)
        if cur["daemon_ready"]:
            global_pol = self.get_policy()
            if global_pol["require_wd_black_mount"]:
                err = self._running_storage_error(cur)
                if err is not None:
                    return {
                        **err,
                        "allowed": True,
                        "policy": pol,
                    }
            if lease_id:
                self.acquire_lease(lease_id, project_slug=project_slug, scope=scope)
            return {
                "ok": True,
                "allowed": True,
                "already_running": True,
                "started_by_call": False,
                "policy": pol,
                "status": cur,
            }

        if not pol["auto_start"]:
            return {
                "ok": False,
                "allowed": True,
                "code": "docker_not_running",
                "error": (
                    f"Dự án `{project_slug}` có quyền Docker ({access}) nhưng Docker Desktop đang tắt "
                    "và `auto_start` đang OFF. Hãy bật Docker Desktop hoặc bật `auto_start` cho dự án."
                ),
                "status": cur,
            }

        start_res = self.start(
            reason=reason or f"project:{project_slug}:{scope}",
            project_slug=project_slug,
            wait_ready=True,
        )
        if not start_res.get("ok"):
            return {
                **start_res,
                "allowed": True,
                "started_by_call": False,
                "policy": pol,
            }

        if lease_id:
            self.acquire_lease(lease_id, project_slug=project_slug, scope=scope)
        return {
            **start_res,
            "allowed": True,
            "policy": pol,
        }

    def release_project_lease(
        self,
        lease_id: str | None,
        *,
        project_docker_policy: dict[str, Any] | None = None,
        started_by_call: bool = False,
    ) -> dict[str, Any]:
        if lease_id:
            self.release_lease(lease_id)
        pol = sanitize_project_docker_policy(project_docker_policy)
        if not (pol["auto_stop_after_run"] and started_by_call):
            return {"ok": True, "auto_stopped": False}
        if self.active_leases():
            return {"ok": True, "auto_stopped": False, "reason": "other_leases_active"}
        cur = self.status(force=True)
        if cur["containers_running"] > 0:
            return {"ok": True, "auto_stopped": False, "reason": "containers_running"}
        res = self.stop(reason="auto_stop_after_run", stop_containers=False)
        return {"ok": bool(res.get("ok")), "auto_stopped": bool(res.get("ok")), "stop_result": res}

    # ── Scheduled Idle Auto-Stop ──────────────────────────────────────────────

    def maybe_auto_stop_idle(self) -> dict[str, Any]:
        """Called periodically by ControlPlaneRuntime to reclaim RAM from idle Docker Desktop."""
        policy = self.get_policy()
        if not policy["auto_stop_idle_enabled"] and not policy["auto_stop_factory_started_only"]:
            return {"ok": True, "skipped": True, "reason": "auto_stop_disabled"}

        cur = self.status(force=True)
        if cur["state"] != "running":
            return {"ok": True, "skipped": True, "reason": f"state_{cur['state']}"}
        if not cur.get("inventory_verified"):
            return {"ok":True, "skipped":True, "reason":"docker_inventory_unverified"}
        if cur["containers_running"] > 0:
            return {"ok": True, "skipped": True, "reason": "containers_running"}
        if cur["active_leases"]:
            return {"ok": True, "skipped": True, "reason": "active_leases"}

        # Decide eligibility: either global auto-stop for all Docker sessions, or factory-started sessions only
        eligible = bool(policy["auto_stop_idle_enabled"]) or (
            bool(policy["auto_stop_factory_started_only"]) and cur.get("started_by") == "factory"
        )
        if not eligible:
            return {"ok": True, "skipped": True, "reason": "manual_session_protected"}

        threshold_sec = int(policy["auto_stop_idle_minutes"]) * 60
        idle_sec = int(cur.get("idle_seconds") or 0)
        if idle_sec < threshold_sec:
            return {
                "ok": True,
                "skipped": True,
                "reason": "below_idle_threshold",
                "idle_seconds": idle_sec,
                "threshold_seconds": threshold_sec,
            }

        res = self.stop(reason="scheduled_idle_auto_stop", stop_containers=False)
        return {"ok": bool(res.get("ok")), "skipped": False, "result": res}


# ── CLI Entrypoint (`sf docker status|start|stop`) ───────────────────────────


def _is_local_attended_tty() -> tuple[bool, str]:
    """Require a local non-SSH interactive TTY before opting into macOS TCC settings probing."""
    for env_key in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"):
        if os.environ.get(env_key):
            return False, (
                f"Từ chối `--allow-tcc-settings-probe` trong phiên SSH (`{env_key}` đang bật): "
                "cần thao tác trực tiếp tại màn hình macOS để xử lý hộp thoại TCC nếu xuất hiện."
            )
    if not sys.stdin or not sys.stdin.isatty():
        return False, (
            "Từ chối `--allow-tcc-settings-probe` khi không có TTY tương tác: "
            "chỉ chạy từ Terminal cục bộ có mặt người dùng tại desktop macOS."
        )
    return True, ""


def _cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SoftwareFactory Docker Desktop Lifecycle Controller")
    parser.add_argument("action", choices=("status", "start", "stop"), nargs="?", default="status")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    parser.add_argument("--force-ram", action="store_true", help="Override critical RAM pressure guard on start")
    parser.add_argument("--no-wait", action="store_true", help="Do not wait for daemon readiness on start")
    parser.add_argument("--stop-containers", action="store_true", help="Stop running containers before quitting Docker")
    parser.add_argument("--force", action="store_true", help="Force stop even if leases exist")
    parser.add_argument(
        "--allow-tcc-settings-probe",
        action="store_true",
        help="Explicit attended opt-in (local macOS desktop / Screen Sharing TTY only; rejected over SSH) to probe Docker settings-store.json",
    )
    args = parser.parse_args(argv)

    if args.allow_tcc_settings_probe:
        ok_tty, tty_err = _is_local_attended_tty()
        if not ok_tty:
            err_payload = {"ok": False, "code": "attended_desktop_required", "error": tty_err}
            if args.as_json:
                print(json.dumps(err_payload, indent=2, ensure_ascii=False))
            else:
                print(f"❌ {tty_err}")
            return 2

    sf_root = Path(os.environ.get("SF_ROOT") or Path(__file__).resolve().parent.parent.parent)
    mgr = DockerEngineManager(sf_root=sf_root)

    if args.action == "status":
        res = mgr.status(force=True, allow_settings_probe=args.allow_tcc_settings_probe)
    elif args.action == "start":
        res = mgr.start(
            reason="cli",
            wait_ready=not args.no_wait,
            force_ram=args.force_ram,
            allow_settings_probe=args.allow_tcc_settings_probe,
        )
    else:
        res = mgr.stop(reason="cli", stop_containers=args.stop_containers, force=args.force)

    if args.as_json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        if args.action == "status":
            st = res
            wd = st["storage"]
            print(f"Docker State    : {st['state']} (v{st['server_version'] or '—'})")
            print(f"Processes / RAM : {st['procs_count']} procs · {st['mem_mb']} MB · uptime {st['uptime_human']}")
            print(f"Containers      : {st['containers_running']} running / {st['containers_total']} total")
            print(
                f"WD_BLACK Guard  : {'OK' if wd['safe_to_start'] else 'BLOCKED'} "
                f"({wd['data_folder_setting'] or wd['docker_data_dir']})"
            )
            if st["containers"]:
                print("Container List  :")
                for c in st["containers"]:
                    print(f"  - {c['name']} ({c['image']}) [{c['state']}] {c['status']}")
        else:
            icon = "✅" if res.get("ok") else "❌"
            print(f"{icon} {res.get('message') or res.get('error') or ''}")

    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(_cli_main())
