#!/usr/bin/env python3
"""Independent Process Supervisor (`run_shim.py`) — Phase 1 (v4.0.1).

Launched detached (`start_new_session=True`) by RunManager so that the CLI
execution survives dashboard `server.py` restarts.

Guarantees (P0 #7 + Condition #2):
  1. Registers SIGTERM/SIGINT signal handlers BEFORE spawning the child process.
  2. Spawns the CLI child in its OWN dedicated process group (`child_pgid != supervisor_pid`).
  3. Builds a strict allowlisted environment (no unrelated host secrets) and injects
     immutable non-secret marker `SF_RUN_TOKEN=<run_id>` so orphan descendants can be
     verified unambiguously even after the CLI parent dies.
  4. Streams stdout/stderr directly to files (`stdout.log`, `stderr.log`) on WD_BLACK
     with zero pipe buffers (eliminates pipe-buffer deadlock at any output volume).
  5. Writes atomic `meta.json` immediately after child spawn and atomic `exit.json`
     only after reaping the child AND cleaning any surviving descendants in `child_pgid`.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import signal
import struct
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_LIBSYSTEM: ctypes.CDLL | None = None
try:
    _LIBSYSTEM = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
except OSError:
    _LIBSYSTEM = None

GRACE_PERIOD_SECONDS = 7.0
DESCENDANT_GRACE_SECONDS = 2.0

SAFE_SYSTEM_ENV_KEYS: tuple[str, ...] = (
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "COLORTERM",
)

EXTRA_BIN_DIRS_REL: tuple[str, ...] = (
    "System/Environments/npm-global/bin",
    "System/Environments/pnpm",
    "System/Environments/bun/bin",
    "System/Environments/uv-tools/bin",
    "System/Environments/pipx/bin",
    "System/Environments/cargo/bin",
    "System/Environments/go/bin",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def get_process_start_sig(pid: int) -> str:
    """Return microsecond-precision kernel start signature `tv_sec.tv_usec|comm|pgid`."""
    if not pid or pid <= 0:
        return ""
    if _LIBSYSTEM is not None:
        try:
            binfo = ctypes.create_string_buffer(256)
            ret = _LIBSYSTEM.proc_pidinfo(
                ctypes.c_int32(pid),
                ctypes.c_int32(3),  # PROC_PIDTBSDINFO
                ctypes.c_uint64(0),
                binfo,
                ctypes.c_int32(136),
            )
            if ret >= 136:
                fields = struct.unpack("<12I16s32s5IiQQ", binfo.raw[:136])
                comm = fields[12].split(b"\x00", 1)[0].decode("utf-8", "replace")
                pgid_out = fields[15]
                tv_sec, tv_usec = fields[20], fields[21]
                return f"{tv_sec}.{tv_usec:06d}|{comm}|pgid={pgid_out}"
        except Exception:
            pass
    try:
        res = subprocess.run(
            ["ps", "-o", "lstart=,command=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2,
        )
        return (res.stdout or "").strip()[:300]
    except Exception:
        return ""


def get_host_boot_id() -> str:
    if _LIBSYSTEM is not None:
        try:
            mib = (ctypes.c_int * 2)(1, 21)  # CTL_KERN=1, KERN_BOOTTIME=21
            buf = ctypes.create_string_buffer(16)
            size = ctypes.c_size_t(16)
            if _LIBSYSTEM.sysctl(mib, 2, buf, ctypes.byref(size), None, 0) == 0 and size.value >= 8:
                return str(struct.unpack("<q", buf.raw[:8])[0])
        except Exception:
            pass
    try:
        res = subprocess.run(
            ["sysctl", "-n", "kern.boottime"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        m = re.search(r"sec\s*=\s*(\d+)", res.stdout or "")
        return m.group(1) if m else "unknown"
    except Exception:
        return "unknown"


def list_pgid_pids(pgid: int) -> list[int]:
    """Return all live PIDs currently belonging to `pgid` using macOS proc_listpids."""
    if not pgid or pgid <= 0:
        return []
    if _LIBSYSTEM is not None:
        try:
            buf = (ctypes.c_int32 * 2048)()
            nbytes = _LIBSYSTEM.proc_listpids(
                ctypes.c_uint32(2),  # PROC_PGRP_ONLY
                ctypes.c_uint32(pgid),
                buf,
                ctypes.sizeof(buf),
            )
            if nbytes >= 0:
                return [int(buf[i]) for i in range(nbytes // 4) if buf[i] > 0]
        except Exception:
            pass
    try:
        res = subprocess.run(
            ["ps", "-eo", "pid=,pgid="],
            capture_output=True,
            text=True,
            timeout=3,
        )
        pids: list[int] = []
        for line in (res.stdout or "").splitlines():
            parts = line.split()
            if len(parts) == 2:
                try:
                    p, g = int(parts[0]), int(parts[1])
                except ValueError:
                    continue
                if g == pgid:
                    pids.append(p)
        return pids
    except Exception:
        return []


def process_has_env_marker(pid: int, marker: str) -> bool:
    """Verify whether `pid` carries `marker` (e.g. `SF_RUN_TOKEN=<run_id>`) in its envp."""
    if not pid or pid <= 0 or not marker:
        return False
    needle = marker.encode("utf-8")
    if _LIBSYSTEM is not None:
        try:
            mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN=1, KERN_PROCARGS2=49
            size = ctypes.c_size_t(131072)
            buf = ctypes.create_string_buffer(131072)
            if _LIBSYSTEM.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) == 0 and size.value > 0:
                return needle in buf.raw[: size.value]
        except Exception:
            pass
    try:
        res = subprocess.run(
            ["ps", "eww", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2,
        )
        return marker in (res.stdout or "")
    except Exception:
        return False


def build_allowlisted_env(
    *,
    run_id: str,
    adapter_id: str,
    adapter_env_keys: list[str],
    env_overrides: dict[str, str] | None,
    run_scratch_dir: str,
    volume_root: str = "/Volumes/WD_BLACK",
    source_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Construct a minimal allowlisted environment — strips unrelated host secrets (AC-03)."""
    src = source_env if source_env is not None else dict(os.environ)
    env: dict[str, str] = {}

    for k in SAFE_SYSTEM_ENV_KEYS:
        if src.get(k):
            env[k] = src[k]

    # Build hygienic PATH prioritizing WD_BLACK Environments + standard system paths
    vol = Path(volume_root)
    home = Path(env.get("HOME") or Path.home())
    path_parts: list[str] = [str(vol / rel) for rel in EXTRA_BIN_DIRS_REL]
    path_parts.extend([
        str(home / ".local" / "bin"),
        str(home / ".gemini" / "antigravity" / "bin"),
        "/opt/homebrew/bin",
        "/opt/homebrew/sbin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    ])
    if src.get("PATH"):
        path_parts.extend(p for p in src["PATH"].split(":") if p)
    seen: set[str] = set()
    deduped = []
    for p in path_parts:
        if p and p not in seen:
            seen.add(p)
            deduped.append(p)
    env["PATH"] = ":".join(deduped)

    # Headless CLI & WD_BLACK cache hygiene
    term = env.get("TERM", "").strip().lower()
    if not term or term in ("dumb", "vt100"):
        env["TERM"] = "xterm-256color"
    env.setdefault("COLORTERM", "truecolor")
    env["NO_BROWSER"] = "1"
    env["TMPDIR"] = run_scratch_dir
    env["SF_RUN_TOKEN"] = run_id  # Non-secret lineage marker for orphan descendant verification

    sys_dir = vol / "System"
    env["NPM_CONFIG_PREFIX"] = str(sys_dir / "Environments" / "npm-global")
    env["NPM_CONFIG_CACHE"] = str(sys_dir / "Caches" / "npm_cache")
    env["PNPM_HOME"] = str(sys_dir / "Environments" / "pnpm")
    env["PNPM_STORE_DIR"] = str(vol / ".pnpm-store")
    env["OLLAMA_MODELS"] = str(sys_dir / "Caches" / "ollama")
    env["PIP_CACHE_DIR"] = str(sys_dir / "Caches" / "pip_cache")
    env["UV_CACHE_DIR"] = str(sys_dir / "Caches" / "uv")
    env["CARGO_HOME"] = str(sys_dir / "Environments" / "cargo")
    env["RUSTUP_HOME"] = str(sys_dir / "Environments" / "rustup")
    env["GOPATH"] = str(sys_dir / "Environments" / "go")
    env["GOMODCACHE"] = str(sys_dir / "Caches" / "go-mod")
    env["GOCACHE"] = str(sys_dir / "Caches" / "go-build")
    env["BUN_INSTALL"] = str(sys_dir / "Environments" / "bun")

    if adapter_id == "gemini_local":
        env["GEMINI_CLI_TRUST_WORKSPACE"] = "true"

    # Pass ONLY the specific provider env keys declared for this adapter
    for key in adapter_env_keys:
        if key in src and src[key]:
            env[key] = src[key]

    # Explicit per-adapter overrides (already masked-resolved by caller)
    if env_overrides:
        for k, v in env_overrides.items():
            kc = str(k).strip()
            if kc and v is not None:
                env[kc] = str(v)

    return env


def _terminate_pgid(pgid: int, *, grace_seconds: float, child: subprocess.Popen[Any] | None = None) -> str:
    """Send SIGTERM -> grace -> SIGKILL to `child_pgid` (never supervisor)."""
    sig_used = "SIGTERM"
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return sig_used

    deadline = time.monotonic() + max(0.2, grace_seconds)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if child is not None and child.poll() is None:
            try:
                child.wait(timeout=min(0.25, remaining))
            except subprocess.TimeoutExpired:
                pass
        child_done = child is None or child.poll() is not None
        members = list_pgid_pids(pgid)
        if child_done and not members:
            return sig_used
        if child_done:
            time.sleep(min(0.1, max(0.02, deadline - time.monotonic())))

    # Grace elapsed: escalate to SIGKILL on remaining group members
    if list_pgid_pids(pgid) or (child is not None and child.poll() is None):
        sig_used = "SIGKILL"
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    return sig_used


def _parse_ps_cputime(raw: str) -> float:
    s = raw.strip()
    if not s:
        return 0.0
    days = 0.0
    if "-" in s:
        d_part, s = s.split("-", 1)
        try:
            days = float(d_part)
        except ValueError:
            return 0.0
    parts = s.split(":")
    try:
        if len(parts) == 2:
            return days * 86400.0 + float(parts[0]) * 60.0 + float(parts[1])
        if len(parts) == 3:
            return days * 86400.0 + float(parts[0]) * 3600.0 + float(parts[1]) * 60.0 + float(parts[2])
        if len(parts) == 1:
            return days * 86400.0 + float(parts[0])
    except ValueError:
        return 0.0
    return 0.0


def _probe_pgid_liveness(pgid: int) -> tuple[int, float] | None:
    if pgid <= 0:
        return None
    try:
        res = subprocess.run(
            ["/bin/ps", "-o", "pid=,cputime=", "-g", str(int(pgid))],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if res.returncode != 0:
            return None
        count = 0
        total_cpu = 0.0
        for line in res.stdout.splitlines():
            cols = line.strip().split(None, 1)
            if len(cols) != 2:
                continue
            try:
                int(cols[0])
            except ValueError:
                continue
            count += 1
            total_cpu += _parse_ps_cputime(cols[1])
        return (count, total_cpu) if count > 0 else None
    except Exception:
        return None


def run_supervisor(spec_path: Path) -> int:
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    run_id = str(spec["run_id"])
    cmd: list[str] = list(spec["cmd"])
    cwd = str(spec["cwd"])
    log_dir = Path(spec["log_dir"])
    scratch_dir = Path(spec["scratch_dir"])
    timeout_seconds = float(spec.get("timeout_seconds") or 180)
    raw_max_wall = spec.get("max_wall_seconds")
    if raw_max_wall is not None:
        max_wall_seconds: float | None = None if float(raw_max_wall) <= 0 else max(timeout_seconds, float(raw_max_wall))
    elif bool(spec.get("activity_aware")) or timeout_seconds > 60.0:
        env_wall = os.environ.get("SF_CLI_MAX_WALL_SECONDS", "").strip()
        if env_wall == "0":
            max_wall_seconds = None
        else:
            try:
                max_wall_seconds = max(timeout_seconds, float(env_wall)) if env_wall else max(timeout_seconds, 28800.0)
            except ValueError:
                max_wall_seconds = max(timeout_seconds, 28800.0)
    else:
        max_wall_seconds = timeout_seconds
    grace_seconds = float(spec.get("grace_seconds") or GRACE_PERIOD_SECONDS)
    env = dict(spec["env"])

    log_dir.mkdir(parents=True, exist_ok=True)
    scratch_dir.mkdir(parents=True, exist_ok=True)

    stdout_path = log_dir / "stdout.log"
    stderr_path = log_dir / "stderr.log"
    meta_path = log_dir / "meta.json"
    exit_path = log_dir / "exit.json"

    cancel_state = {"requested": False, "signal": None}

    def _on_cancel_signal(signum: int, _frame: Any) -> None:
        cancel_state["requested"] = True
        cancel_state["signal"] = signum

    # Register signal handlers BEFORE spawning child (P0 #7)
    signal.signal(signal.SIGTERM, _on_cancel_signal)
    signal.signal(signal.SIGINT, _on_cancel_signal)

    started_mono = time.monotonic()
    started_iso = _utc_now_iso()
    supervisor_pid = os.getpid()
    supervisor_start_sig = get_process_start_sig(supervisor_pid)
    host_boot_id = get_host_boot_id()

    stdout_f = open(stdout_path, "ab", buffering=0)
    stderr_f = open(stderr_path, "ab", buffering=0)

    child: subprocess.Popen[bytes] | None = None
    child_pgid: int | None = None
    cancelled = False
    timed_out = False
    signal_name = ""
    orphan_descendants_cleaned = False
    spawn_error = ""
    exit_code: int = -1

    try:
        try:
            child = subprocess.Popen(
                cmd,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=stdout_f,
                stderr=stderr_f,
                start_new_session=True,  # Dedicated child_pgid != supervisor_pid!
            )
            child_pgid = child.pid
            child_start_sig = get_process_start_sig(child.pid)
        except Exception as exc:
            spawn_error = str(exc)
            child_start_sig = ""

        _atomic_write_json(
            meta_path,
            {
                "run_id": run_id,
                "supervisor_pid": supervisor_pid,
                "supervisor_start_sig": supervisor_start_sig,
                "child_pid": child.pid if child else None,
                "child_pgid": child_pgid,
                "child_start_sig": child_start_sig,
                "host_boot_id": host_boot_id,
                "started_at": started_iso,
                "spawn_error": spawn_error,
            },
        )

        if child is not None and child_pgid is not None:
            last_activity_mono = started_mono
            last_log_bytes = 0
            last_io_check_mono = started_mono
            last_liveness_probe = started_mono
            last_pg_cpu: float | None = None
            child_io_grace_start: float | None = None
            activity_enabled = max_wall_seconds is None or max_wall_seconds > timeout_seconds

            while True:
                rc = child.poll()
                if rc is not None:
                    exit_code = int(rc)
                    break

                if cancel_state["requested"]:
                    cancelled = True
                    signal_name = _terminate_pgid(
                        child_pgid, grace_seconds=grace_seconds, child=child
                    )
                    exit_code = int(child.wait())
                    break

                now_mono = time.monotonic()
                wall_elapsed = now_mono - started_mono
                if max_wall_seconds is not None and wall_elapsed >= max_wall_seconds:
                    timed_out = True
                    signal_name = _terminate_pgid(
                        child_pgid, grace_seconds=grace_seconds, child=child
                    )
                    exit_code = int(child.wait())
                    break

                if activity_enabled and (now_mono - last_io_check_mono) >= 1.0:
                    last_io_check_mono = now_mono
                    try:
                        cur_bytes = (
                            (stdout_path.stat().st_size if stdout_path.exists() else 0)
                            + (stderr_path.stat().st_size if stderr_path.exists() else 0)
                        )
                        if cur_bytes > last_log_bytes:
                            last_log_bytes = cur_bytes
                            last_activity_mono = now_mono
                            child_io_grace_start = None
                    except OSError:
                        pass

                idle_elapsed = now_mono - last_activity_mono
                effective_idle_limit = timeout_seconds
                if activity_enabled and idle_elapsed >= min(timeout_seconds * 0.5, 30.0):
                    if (now_mono - last_liveness_probe) >= min(15.0, max(1.0, timeout_seconds * 0.25)):
                        pg = _probe_pgid_liveness(child_pgid)
                        last_liveness_probe = now_mono
                        if pg is not None:
                            proc_count, total_cpu = pg
                            if last_pg_cpu is not None and (total_cpu - last_pg_cpu) >= 0.05:
                                last_activity_mono = now_mono
                                idle_elapsed = 0.0
                                child_io_grace_start = None
                            elif proc_count > 1:
                                if child_io_grace_start is None:
                                    child_io_grace_start = now_mono
                                if (now_mono - child_io_grace_start) < timeout_seconds:
                                    effective_idle_limit = timeout_seconds * 2.0
                            else:
                                child_io_grace_start = None
                            last_pg_cpu = total_cpu
                    elif child_io_grace_start is not None and (now_mono - child_io_grace_start) < timeout_seconds:
                        effective_idle_limit = timeout_seconds * 2.0

                if idle_elapsed >= effective_idle_limit:
                    timed_out = True
                    signal_name = _terminate_pgid(
                        child_pgid, grace_seconds=grace_seconds, child=child
                    )
                    exit_code = int(child.wait())
                    break

                try:
                    child.wait(timeout=0.25)
                except subprocess.TimeoutExpired:
                    pass

            # Condition #2: Even after CLI parent exits/dies, check for surviving descendants in child_pgid!
            remaining = list_pgid_pids(child_pgid)
            if remaining:
                orphan_descendants_cleaned = True
                sig_orphan = _terminate_pgid(
                    child_pgid, grace_seconds=DESCENDANT_GRACE_SECONDS, child=None
                )
                if not signal_name:
                    signal_name = sig_orphan

            if exit_code < 0 and not signal_name:
                try:
                    signal_name = signal.Signals(-exit_code).name
                except ValueError:
                    signal_name = f"SIG{-exit_code}"
    finally:
        stdout_f.close()
        stderr_f.close()
        duration_ms = int((time.monotonic() - started_mono) * 1000)
        _atomic_write_json(
            exit_path,
            {
                "run_id": run_id,
                "exit_code": exit_code,
                "signal_name": signal_name,
                "cancelled": cancelled,
                "timed_out": timed_out,
                "orphan_descendants_cleaned": orphan_descendants_cleaned,
                "spawn_error": spawn_error,
                "duration_ms": duration_ms,
                "stdout_bytes": stdout_path.stat().st_size if stdout_path.exists() else 0,
                "stderr_bytes": stderr_path.stat().st_size if stderr_path.exists() else 0,
                "finished_at": _utc_now_iso(),
            },
        )

    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.stderr.write("Usage: run_shim.py <spec.json>\n")
        sys.exit(2)
    sys.exit(run_supervisor(Path(sys.argv[1])))
