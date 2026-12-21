"""Classify active leases and enforce fail-closed DB/health gates for Dashboard reload."""
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import shlex
import signal
import subprocess
import sys
from typing import Any

from control_plane.deploy_coordinator import (
    abort_or_fail_cli_deploy_barrier,
    acquire_cli_deploy_barrier,
    recover_failed_deploy_barrier,
    release_cli_deploy_barrier,
    resolve_deploy_barrier_path,
)
from control_plane.run_shim import get_host_boot_id, get_process_start_sig

_LSOF_BIN = "/usr/sbin/lsof"
_PS_BIN = "/bin/ps"
EXPECTED_SCHEMA_VERSION = 38
EXPECTED_SCHEMA_EPOCH = 38

DEFAULT_SF_ROOT = "/Volumes/WD_BLACK/Documents/SoftwareFactory"
DEFAULT_DASHBOARD_PORT = 3456
DEFAULT_FACTORY_DB = "/Volumes/WD_BLACK/System/SoftwareFactory/factory.db"
DEFAULT_HEALTHZ_TOKEN_FILE = "/Volumes/WD_BLACK/System/SoftwareFactory/.healthz.token"
DEFAULT_LAUNCHD_LABEL = "com.softwarefactory.dashboard"
MAX_BARRIER_AGE_SECONDS = 1800


def _preflight_atomic_file_target(target_path: Path, *, label: str) -> None:
    """Fail closed BEFORE stopping any service if `target_path` or its parent cannot support atomic replace."""
    p = Path(target_path)
    if p.exists() and p.is_dir():
        raise ValueError(f"{label} points to a directory instead of a file: {p}")
    parent = p.parent
    if not parent.exists() or not parent.is_dir():
        raise ValueError(f"{label} parent directory missing or not a directory: {parent}")
    probe = parent / f".sf-preflight-{os.getpid()}-{secrets.token_hex(6)}.tmp"
    fd = -1
    try:
        fd = os.open(
            str(probe),
            os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        os.close(fd)
        fd = -1
    except OSError as exc:
        raise ValueError(f"{label} parent directory is not writable for atomic replace ({parent}): {exc}") from exc
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            probe.unlink(missing_ok=True)
        except OSError:
            pass


def detect_launchd_service_state(
    *,
    label: str = DEFAULT_LAUNCHD_LABEL,
    plist_path: Path | str | None = None,
    uid: int | None = None,
    launchctl_bin: str = "launchctl",
) -> dict[str, Any]:
    """Fail-closed detection of launchd service state.

    Never silently falls back to direct process spawning if an active LaunchAgent plist exists
    on disk and `launchctl print` fails or returns an ambiguous state.
    """
    my_uid = os.getuid() if uid is None else int(uid)
    try:
        proc = subprocess.run(
            [launchctl_bin, "print", f"gui/{my_uid}/{label}"],
            capture_output=True,
            text=True,
            timeout=5.0,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"Failed to query launchd service gui/{my_uid}/{label}: {exc}") from exc

    if proc.returncode == 0:
        out = proc.stdout or ""
        m_state = re.search(r"^\s*state\s*=\s*(.+?)\s*$", out, re.M)
        m_pid = re.search(r"^\s*pid\s*=\s*(\d+)\s*$", out, re.M)
        return {
            "has_launchd": True,
            "state": (m_state.group(1).strip().lower() if m_state else ""),
            "launchd_pid": int(m_pid.group(1)) if m_pid else None,
        }

    # launchctl print returned non-zero: refuse silent fallback to direct mode if plist exists!
    if plist_path and Path(plist_path).is_file():
        err_msg = (proc.stderr or proc.stdout or "").strip()[:200]
        raise RuntimeError(
            f"LaunchAgent plist exists at {plist_path} but `launchctl print gui/{my_uid}/{label}` "
            f"failed (rc={proc.returncode}: {err_msg or 'no output'}); refusing silent fallback to direct mode."
        )
    return {
        "has_launchd": False,
        "state": "unloaded",
        "launchd_pid": None,
    }


def resolve_healthz_token_path(
    *,
    has_launchd: bool,
    plist_path: Path | str | None = None,
    env_override: str = "",
) -> Path:
    """Resolve authoritative healthz token path (plist is single source of truth under launchd).

    If `has_launchd=True`, parses `EnvironmentVariables.SF_HEALTHZ_TOKEN_FILE` from `plist_path`
    (falling back to `DEFAULT_HEALTHZ_TOKEN_FILE` when unset in plist). If `env_override` is also
    set and differs from the authoritative plist path, raises `ValueError` (fail-closed) before
    stopping the service.
    """
    env_val = str(env_override or "").strip()
    if has_launchd:
        if not plist_path or not Path(plist_path).is_file():
            raise ValueError(f"LaunchAgent plist missing or unreadable: {plist_path}")
        with Path(plist_path).open("rb") as fh:
            plist_data = plistlib.load(fh)
        plist_env = plist_data.get("EnvironmentVariables") or {}
        plist_val = str(plist_env.get("SF_HEALTHZ_TOKEN_FILE") or "").strip()
        auth_path = Path(plist_val or DEFAULT_HEALTHZ_TOKEN_FILE).resolve()
        if env_val and Path(env_val).resolve() != auth_path:
            raise ValueError(
                f"SF_HEALTHZ_TOKEN_FILE mismatch: caller env={env_val!r} != LaunchAgent plist={str(auth_path)!r}"
            )
        return auth_path
    return Path(env_val or DEFAULT_HEALTHZ_TOKEN_FILE).resolve()


def resolve_launchd_service_config(
    *,
    has_launchd: bool,
    plist_path: Path | str | None = None,
    expected_label: str = DEFAULT_LAUNCHD_LABEL,
    req_root: str = "",
    req_port: str = "",
    req_db: str = "",
    req_token: str = "",
    req_barrier: str = "",
) -> dict[str, Any]:
    """Resolve and fail-closed validate authoritative service config before stopping any service.

    Single canonical resolver shared by `safe-reload-dashboard.sh` and `DeployCoordinator`:
    validates `Label`, `ProgramArguments` (executable + canonical `<root>/dashboard/server.py`),
    `SF_ROOT`, port, canonical database path, `SF_HEALTHZ_TOKEN_FILE`, AND `SF_DEPLOY_BARRIER_FILE`,
    and preflights atomic-write capability for both token and barrier parent directories BEFORE
    any barrier write, drain, or `bootout`.
    """
    r_root = str(req_root or "").strip()
    r_port = str(req_port or "").strip()
    r_db = str(req_db or "").strip()
    r_tok = str(req_token or "").strip()
    r_bar = str(req_barrier or "").strip()

    if has_launchd:
        if not plist_path or not Path(plist_path).is_file():
            raise ValueError(f"LaunchAgent plist missing or unreadable: {plist_path}")
        with Path(plist_path).open("rb") as fh:
            plist_data = plistlib.load(fh)
        if not isinstance(plist_data, dict):
            raise ValueError(f"Invalid LaunchAgent plist root structure: {plist_path}")

        plist_label = str(plist_data.get("Label") or "").strip()
        if plist_label and plist_label != expected_label:
            raise ValueError(
                f"LaunchAgent plist Label mismatch: plist={plist_label!r} != expected={expected_label!r}"
            )

        prog_args = plist_data.get("ProgramArguments")
        if not prog_args and plist_data.get("Program"):
            prog_args = [str(plist_data["Program"])]
        if not isinstance(prog_args, list) or not prog_args or not all(isinstance(x, str) and x for x in prog_args):
            raise ValueError(f"LaunchAgent plist missing valid ProgramArguments: {plist_path}")

        exe_path = str(prog_args[0]).strip()
        if not os.path.isfile(exe_path) or not os.access(exe_path, os.X_OK):
            raise ValueError(f"LaunchAgent plist executable missing or non-executable: {exe_path!r}")

        server_arg: str | None = None
        chdir_arg: str | None = None
        for idx, tok in enumerate(prog_args):
            if tok == "--chdir" and idx + 1 < len(prog_args):
                chdir_arg = prog_args[idx + 1]
            if tok.endswith("/dashboard/server.py") or tok == "dashboard/server.py":
                server_arg = tok
        if not server_arg:
            raise ValueError(
                f"LaunchAgent plist ProgramArguments does not reference dashboard/server.py: {prog_args!r}"
            )

        plist_env = plist_data.get("EnvironmentVariables") or {}
        if not isinstance(plist_env, dict):
            raise ValueError(f"LaunchAgent plist EnvironmentVariables must be a dict: {plist_path}")

        plist_root_raw = str(plist_env.get("SF_ROOT") or "").strip()
        if os.path.isabs(server_arg):
            server_script = Path(server_arg).resolve()
        else:
            base_dir = Path(chdir_arg or plist_root_raw or DEFAULT_SF_ROOT).resolve()
            server_script = (base_dir / server_arg).resolve()

        if not server_script.is_file():
            raise ValueError(f"LaunchAgent plist dashboard server script missing: {server_script}")
        if server_script.name != "server.py" or server_script.parent.name != "dashboard":
            raise ValueError(f"LaunchAgent plist server script path unexpected: {server_script}")

        script_root = server_script.parent.parent.resolve()
        if plist_root_raw and Path(plist_root_raw).resolve() != script_root:
            raise ValueError(
                f"LaunchAgent plist split-brain: SF_ROOT={plist_root_raw!r} != script root={str(script_root)!r}"
            )
        if chdir_arg and Path(chdir_arg).resolve() != script_root:
            raise ValueError(
                f"LaunchAgent plist split-brain: --chdir={chdir_arg!r} != script root={str(script_root)!r}"
            )
        auth_root = script_root

        plist_port_raw = str(plist_env.get("SF_DASHBOARD_PORT") or "").strip()
        try:
            auth_port = int(plist_port_raw) if plist_port_raw else DEFAULT_DASHBOARD_PORT
        except ValueError as exc:
            raise ValueError(f"LaunchAgent plist invalid SF_DASHBOARD_PORT={plist_port_raw!r}") from exc
        if not (1 <= auth_port <= 65535):
            raise ValueError(f"LaunchAgent plist SF_DASHBOARD_PORT out of range: {auth_port}")

        plist_db_path = str(plist_env.get("SF_DB_PATH") or "").strip()
        plist_fac_db = str(plist_env.get("SF_FACTORY_DB") or "").strip()
        plist_state_dir = str(plist_env.get("SF_STATE_DIR") or "").strip()
        if plist_db_path and plist_fac_db and Path(plist_db_path).resolve() != Path(plist_fac_db).resolve():
            raise ValueError(
                f"LaunchAgent plist split-brain DB config: SF_DB_PATH={plist_db_path!r} != SF_FACTORY_DB={plist_fac_db!r}"
            )
        if plist_db_path or plist_fac_db:
            auth_db = Path(plist_db_path or plist_fac_db).resolve()
        elif plist_state_dir:
            auth_db = (Path(plist_state_dir) / "factory.db").resolve()
        else:
            auth_db = Path(DEFAULT_FACTORY_DB).resolve()

        auth_token = resolve_healthz_token_path(
            has_launchd=True,
            plist_path=plist_path,
            env_override=r_tok,
        )

        # Single canonical barrier path resolver shared with DeployCoordinator & ControlPlaneRuntime!
        plist_bar_raw = str(plist_env.get("SF_DEPLOY_BARRIER_FILE") or "").strip()
        plist_vol_raw = str(plist_env.get("SF_STORAGE_VOLUME") or "").strip() or "/Volumes/WD_BLACK"
        auth_barrier = resolve_deploy_barrier_path(
            env_override=plist_bar_raw,
            storage_volume=plist_vol_raw,
        )

        # Fail closed on ANY caller override that contradicts the authoritative LaunchAgent plist!
        if r_root and Path(r_root).resolve() != auth_root:
            raise ValueError(
                f"SF_ROOT mismatch: caller env={r_root!r} != LaunchAgent plist={str(auth_root)!r}"
            )
        if r_port:
            try:
                req_port_int = int(r_port)
            except ValueError as exc:
                raise ValueError(f"Invalid caller SF_DASHBOARD_PORT={r_port!r}") from exc
            if req_port_int != auth_port:
                raise ValueError(
                    f"SF_DASHBOARD_PORT mismatch: caller env={req_port_int} != LaunchAgent plist={auth_port}"
                )
        if r_db and Path(r_db).resolve() != auth_db:
            raise ValueError(
                f"SF_FACTORY_DB mismatch: caller env={r_db!r} != LaunchAgent plist={str(auth_db)!r}"
            )
        if r_bar and Path(r_bar).resolve() != auth_barrier:
            raise ValueError(
                f"SF_DEPLOY_BARRIER_FILE mismatch: caller env={r_bar!r} != LaunchAgent plist={str(auth_barrier)!r}"
            )

        if not auth_db.exists() or not auth_db.is_file():
            raise ValueError(f"Authoritative FACTORY_DB missing or not a regular file: {auth_db}")
        _preflight_atomic_file_target(auth_token, label="SF_HEALTHZ_TOKEN_FILE")
        _preflight_atomic_file_target(auth_barrier, label="SF_DEPLOY_BARRIER_FILE")

        return {
            "sf_root": str(auth_root),
            "port": auth_port,
            "factory_db": str(auth_db),
            "healthz_token_file": str(auth_token),
            "barrier_file": str(auth_barrier),
            "server_script": str(server_script),
            "executable": exe_path,
        }

    # Non-launchd mode: canonicalize and validate caller/default values strictly.
    auth_root = Path(r_root or DEFAULT_SF_ROOT).resolve()
    server_script = (auth_root / "dashboard" / "server.py").resolve()
    if not server_script.is_file():
        raise ValueError(f"Dashboard server script missing at {server_script}")
    try:
        auth_port = int(r_port) if r_port else DEFAULT_DASHBOARD_PORT
    except ValueError as exc:
        raise ValueError(f"Invalid SF_DASHBOARD_PORT={r_port!r}") from exc
    if not (1 <= auth_port <= 65535):
        raise ValueError(f"SF_DASHBOARD_PORT out of range: {auth_port}")
    auth_db = Path(r_db or DEFAULT_FACTORY_DB).resolve()
    if not auth_db.exists() or not auth_db.is_file():
        raise ValueError(f"FACTORY_DB missing or not a regular file: {auth_db}")
    auth_token = resolve_healthz_token_path(has_launchd=False, env_override=r_tok)
    auth_barrier = resolve_deploy_barrier_path(env_override=r_bar)
    _preflight_atomic_file_target(auth_token, label="SF_HEALTHZ_TOKEN_FILE")
    _preflight_atomic_file_target(auth_barrier, label="SF_DEPLOY_BARRIER_FILE")
    return {
        "sf_root": str(auth_root),
        "port": auth_port,
        "factory_db": str(auth_db),
        "healthz_token_file": str(auth_token),
        "barrier_file": str(auth_barrier),
        "server_script": str(server_script),
        "executable": sys.executable,
    }


def _cmd_matches_dashboard_server(
    pid: int,
    cmd: str,
    *,
    expected_root: Path,
    expected_script: Path,
) -> bool:
    """Return True iff `cmd` invokes Python on the exact canonical `<expected_root>/dashboard/server.py`."""
    try:
        argv = shlex.split(cmd)
    except ValueError:
        argv = cmd.split()
    if len(argv) < 2:
        return False
    exe_name = Path(argv[0]).name
    if not re.fullmatch(r"python(?:3(?:\.\d+)?)?", exe_name, re.I):
        return False
    for tok in argv[1:]:
        if tok.startswith("-"):
            continue
        if tok.endswith("/dashboard/server.py") or tok == "dashboard/server.py":
            if os.path.isabs(tok):
                try:
                    return Path(tok).resolve() == expected_script
                except OSError:
                    return False
            # Relative path: verify process cwd matches expected_root via lsof.
            try:
                out = subprocess.check_output(
                    [_LSOF_BIN, "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
                    text=True,
                    timeout=2.0,
                    stderr=subprocess.DEVNULL,
                )
            except (OSError, subprocess.SubprocessError):
                return False
            for ln in out.splitlines():
                if ln.startswith("n"):
                    cwd_p = Path(ln[1:]).resolve()
                    if cwd_p == expected_root and (cwd_p / tok).resolve() == expected_script:
                        return True
            return False
        # First positional argument was not dashboard/server.py (e.g. another script)
        return False
    return False


def verify_dashboard_server_pid(
    pid: int,
    *,
    sf_root: Path | str,
    uid: int | None = None,
) -> bool:
    """Verify `pid` is owned by `uid` (default current user) and runs `<sf_root>/dashboard/server.py`."""
    if type(pid) is not int or pid <= 1:
        return False
    expected_uid = os.getuid() if uid is None else int(uid)
    expected_root = Path(sf_root).resolve()
    expected_script = (expected_root / "dashboard" / "server.py").resolve()
    try:
        out = subprocess.check_output(
            [_PS_BIN, "-ww", "-p", str(pid), "-o", "uid=,command="],
            text=True,
            timeout=2.0,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return False
    if not out:
        return False
    parts = out.split(None, 1)
    if len(parts) < 2 or not parts[0].isdigit() or int(parts[0]) != expected_uid:
        return False
    return _cmd_matches_dashboard_server(
        pid,
        parts[1],
        expected_root=expected_root,
        expected_script=expected_script,
    )


def find_dashboard_server_pids(
    *,
    sf_root: Path | str,
    has_launchd: bool = False,
    launchd_label: str = DEFAULT_LAUNCHD_LABEL,
    uid: int | None = None,
    launchctl_bin: str = "launchctl",
) -> list[int]:
    """Identify Dashboard server PID(s) strictly scoped to launchd job or owner+canonical SF_ROOT.

    Replaces broad `pgrep -f` so unrelated checkouts or other users' processes are never targeted.
    """
    my_uid = os.getuid() if uid is None else int(uid)
    expected_root = Path(sf_root).resolve()
    expected_script = (expected_root / "dashboard" / "server.py").resolve()

    if has_launchd:
        try:
            proc = subprocess.run(
                [launchctl_bin, "print", f"gui/{my_uid}/{launchd_label}"],
                capture_output=True,
                text=True,
                timeout=5.0,
            )
        except (OSError, subprocess.SubprocessError):
            return []
        if proc.returncode != 0:
            return []
        m = re.search(r"^\s*pid\s*=\s*(\d+)\s*$", proc.stdout or "", re.M)
        if not m:
            return []
        ld_pid = int(m.group(1))
        if verify_dashboard_server_pid(ld_pid, sf_root=expected_root, uid=my_uid):
            return [ld_pid]
        # Wrapper script (e.g., boot_wait_exec.sh) before exec: inspect direct child processes.
        matched: list[int] = []
        try:
            ps_out = subprocess.check_output(
                [_PS_BIN, "-ww", "-u", str(my_uid), "-o", "pid=,ppid=,command="],
                text=True,
                timeout=3.0,
                stderr=subprocess.DEVNULL,
            )
            for ln in ps_out.splitlines():
                cols = ln.strip().split(None, 2)
                if len(cols) < 3 or not cols[0].isdigit() or not cols[1].isdigit():
                    continue
                cpid, cppid, ccmd = int(cols[0]), int(cols[1]), cols[2]
                if cppid == ld_pid and _cmd_matches_dashboard_server(
                    cpid, ccmd, expected_root=expected_root, expected_script=expected_script
                ):
                    matched.append(cpid)
        except (OSError, subprocess.SubprocessError):
            return []
        return sorted(set(matched))

    # Non-launchd: scan ONLY current user's processes matching exact canonical <sf_root>/dashboard/server.py.
    matched = []
    try:
        ps_out = subprocess.check_output(
            [_PS_BIN, "-ww", "-u", str(my_uid), "-o", "pid=,command="],
            text=True,
            timeout=3.0,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    for ln in ps_out.splitlines():
        cols = ln.strip().split(None, 1)
        if len(cols) < 2 or not cols[0].isdigit():
            continue
        pid = int(cols[0])
        if pid == os.getpid():
            continue
        if _cmd_matches_dashboard_server(
            pid, cols[1], expected_root=expected_root, expected_script=expected_script
        ):
            matched.append(pid)
    return sorted(set(matched))


def _pid_is_zombie_or_gone(pid: int) -> bool:
    """Return True if `pid` does not exist or is in POSIX zombie (`Z`) state."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    try:
        st = subprocess.check_output(
            [_PS_BIN, "-p", str(pid), "-o", "stat="],
            text=True,
            timeout=2.0,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return True
    return not st or st.startswith("Z")


def snapshot_dashboard_server_targets(
    *,
    sf_root: Path | str,
    has_launchd: bool = False,
    launchd_label: str = DEFAULT_LAUNCHD_LABEL,
    plist_path: Path | str | None = None,
    allow_stopped_cold_start: bool = False,
    uid: int | None = None,
    launchctl_bin: str = "launchctl",
) -> list[dict[str, Any]]:
    """Snapshot verified Dashboard server PIDs along with microsecond kernel `start_sig`.

    Fail-closed under launchd:
      - If launchd reports a `pid`, that PID (or its direct Python child under a wrapper) MUST verify
        as `<sf_root>/dashboard/server.py` owned by `uid`; otherwise raises `RuntimeError`.
      - If launchd is loaded without a PID, raises `RuntimeError` UNLESS `allow_stopped_cold_start=True`
        (`--force`) AND launchd explicitly reports `state == "not running"`.
    """
    my_uid = os.getuid() if uid is None else int(uid)
    expected_root = Path(sf_root).resolve()

    if has_launchd:
        ld_state = detect_launchd_service_state(
            label=launchd_label,
            plist_path=plist_path,
            uid=my_uid,
            launchctl_bin=launchctl_bin,
        )
        if not ld_state.get("has_launchd"):
            raise RuntimeError(f"Expected launchd service gui/{my_uid}/{launchd_label} to be loaded")
        ld_pid = ld_state.get("launchd_pid")
        state_str = str(ld_state.get("state") or "").strip().lower()
        if ld_pid is None:
            if allow_stopped_cold_start and state_str == "not running":
                return []
            raise RuntimeError(
                f"LaunchAgent gui/{my_uid}/{launchd_label} is loaded (state={state_str or 'unknown'}) "
                f"without a verified server PID; refusing un-fenced reload before barrier/drain/bootout."
            )
        pids = find_dashboard_server_pids(
            sf_root=expected_root,
            has_launchd=True,
            launchd_label=launchd_label,
            uid=my_uid,
            launchctl_bin=launchctl_bin,
        )
        if not pids:
            raise RuntimeError(
                f"LaunchAgent gui/{my_uid}/{launchd_label} reported pid={ld_pid} which failed "
                f"canonical server verification for {expected_root}/dashboard/server.py; refusing reload."
            )
    else:
        pids = find_dashboard_server_pids(
            sf_root=expected_root,
            has_launchd=False,
            uid=my_uid,
        )

    targets: list[dict[str, Any]] = []
    for pid in pids:
        sig = get_process_start_sig(pid)
        if not sig:
            raise RuntimeError(f"Unable to snapshot kernel process start signature for Dashboard PID {pid}")
        if not verify_dashboard_server_pid(pid, sf_root=expected_root, uid=my_uid):
            raise RuntimeError(f"Dashboard PID {pid} changed identity during snapshot")
        targets.append({"pid": pid, "start_sig": sig})
    return targets


def is_dashboard_target_alive(
    pid: int,
    expected_start_sig: str,
    *,
    sf_root: Path | str,
    uid: int | None = None,
) -> bool:
    """Return True iff the exact snapshotted Dashboard server instance is still running (non-zombie)."""
    if _pid_is_zombie_or_gone(pid):
        return False
    cur_sig = get_process_start_sig(pid)
    if not cur_sig or cur_sig != expected_start_sig:
        return False
    return verify_dashboard_server_pid(pid, sf_root=sf_root, uid=uid)


def signal_verified_dashboard_targets(
    targets: list[dict[str, Any]],
    *,
    sf_root: Path | str,
    sig: int = signal.SIGTERM,
    uid: int | None = None,
) -> dict[str, Any]:
    """Re-verify `(pid, start_sig, uid, canonical command)` immediately before EVERY direct signal.

    Note: In production on macOS, the LaunchAgent path terminates the service via `launchctl bootout`
    (managed by `launchd` directly, avoiding userspace PID signaling altogether). For the non-launchd
    direct path, Darwin does not expose Linux `pidfd_send_signal(2)`, so a tiny residual kernel
    window exists between verification and `os.kill(2)`; re-verifying microsecond `proc_pidinfo`
    `start_sig` + UID + canonical command immediately before each signal minimizes that window and
    aborts fail-closed with `RuntimeError` if process identity changed.
    """
    my_uid = os.getuid() if uid is None else int(uid)
    expected_root = Path(sf_root).resolve()
    signaled: list[int] = []
    already_exited: list[int] = []

    for item in targets:
        pid = int(item["pid"])
        exp_sig = str(item.get("start_sig") or "").strip()
        if pid <= 1 or not exp_sig:
            raise RuntimeError(f"Invalid dashboard target snapshot: {item!r}")
        if _pid_is_zombie_or_gone(pid):
            already_exited.append(pid)
            continue
        cur_sig = get_process_start_sig(pid)
        if not cur_sig or cur_sig != exp_sig:
            raise RuntimeError(
                f"PID reuse / identity change detected for PID {pid} "
                f"(expected start_sig={exp_sig!r}, current={cur_sig!r}); refusing to send signal {sig}."
            )
        if not verify_dashboard_server_pid(pid, sf_root=expected_root, uid=my_uid):
            raise RuntimeError(
                f"Process identity mismatch for PID {pid} (no longer canonical {expected_root}/dashboard/server.py); "
                f"refusing to send signal {sig}."
            )
        try:
            os.kill(pid, sig)
            signaled.append(pid)
        except ProcessLookupError:
            already_exited.append(pid)
    return {"ok": True, "signaled": signaled, "already_exited": already_exited}


def acquire_or_validate_deploy_barrier(
    barrier_path: Path | str,
    *,
    target_sha: str,
    max_age_seconds: int = MAX_BARRIER_AGE_SECONDS,
) -> dict[str, Any]:
    """Delegate directly to the single cross-process locked `acquire_cli_deploy_barrier` protocol."""
    return acquire_cli_deploy_barrier(
        barrier_path,
        target_sha=target_sha,
        max_age_seconds=max_age_seconds,
    )


def release_deploy_barrier(
    barrier_path: Path | str,
    *,
    tx_id: str,
    owner_token: str,
    deployed_sha: str,
    live_pid: int,
    live_start_sig: str,
    sf_root: Path | str,
    boot_id: str = "",
    uid: int | None = None,
) -> dict[str, Any]:
    """Release verifier-gated barrier ONLY after authenticated `/api/healthz` AND mandatory final replacement identity check."""
    root_p = Path(sf_root).resolve()
    expected_uid = os.getuid() if uid is None else int(uid)
    return release_cli_deploy_barrier(
        barrier_path,
        tx_id=tx_id,
        owner_token=owner_token,
        deployed_sha=deployed_sha,
        live_pid=live_pid,
        live_start_sig=live_start_sig,
        boot_id=boot_id,
        replacement_validator=lambda pid, sig: is_dashboard_target_alive(
            pid, sig, sf_root=root_p, uid=expected_uid
        ),
    )


def abort_or_fail_deploy_barrier(
    barrier_path: Path | str,
    *,
    tx_id: str,
    owner_token: str,
    stop_attempted: bool,
    old_server_still_alive: bool,
    error: str = "",
) -> dict[str, Any]:
    """Preserve barrier in `failed` state if stop was attempted or old server is gone; clear ONLY on clean pre-stop abort."""
    return abort_or_fail_cli_deploy_barrier(
        barrier_path,
        tx_id=tx_id,
        owner_token=owner_token,
        stop_attempted=stop_attempted,
        old_server_still_alive=old_server_still_alive,
        error=error,
    )


def probe_maint_lock_free(db_path: Path | str) -> bool:
    """Verify no cooperative writer holds `<db_path>.maint.lock` (`LOCK_EX | LOCK_NB` probe)."""
    target = Path(db_path).resolve()
    lock_path = target.with_name(target.name + ".maint.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        try:
            return True
        finally:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass


def inspect_db_open_pids(
    db_path: Path | str,
    *,
    exclude_pids: set[int] | None = None,
    lsof_bin: str | None = None,
) -> list[int]:
    """Fail-closed inspection of OS processes holding `db_path`, `-wal`, or `-shm` open.

    Raises `RuntimeError` if `lsof` is missing, fails, writes stderr, or emits malformed output.
    Returns sorted list of PIDs (excluding `os.getpid()` and `exclude_pids`).
    """
    bin_path = str(lsof_bin or _LSOF_BIN)
    if not os.path.isfile(bin_path) or not os.access(bin_path, os.X_OK):
        raise RuntimeError(f"Fail-closed DB FD check: lsof binary unavailable or non-executable: {bin_path}")

    target = Path(db_path).resolve()
    excluded = {os.getpid()}
    if exclude_pids:
        excluded.update(int(p) for p in exclude_pids)

    holders: set[int] = set()
    for p in (target, Path(str(target) + "-wal"), Path(str(target) + "-shm")):
        if not p.exists():
            continue
        try:
            proc = subprocess.run(
                [bin_path, "-t", "--", str(p)],
                capture_output=True,
                text=True,
                timeout=5.0,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError(f"Fail-closed DB FD check: lsof execution failed for {p}: {exc}") from exc

        stderr_txt = (proc.stderr or "").strip()
        stdout_txt = (proc.stdout or "").strip()
        if stderr_txt:
            raise RuntimeError(
                f"Fail-closed DB FD check: lsof error for {p} (rc={proc.returncode}): {stderr_txt[:200]}"
            )
        if proc.returncode == 1 and not stdout_txt:
            continue
        if proc.returncode != 0:
            raise RuntimeError(
                f"Fail-closed DB FD check: ambiguous lsof exit rc={proc.returncode} for {p}"
            )
        for raw_ln in stdout_txt.splitlines():
            s = raw_ln.strip()
            if not s:
                continue
            if not s.isdigit():
                raise RuntimeError(f"Fail-closed DB FD check: malformed PID output from lsof: {s[:40]!r}")
            pid = int(s)
            if pid not in excluded:
                holders.add(pid)
    return sorted(holders)


def verify_post_reload_health(
    http_code: int,
    body_text: str,
    *,
    expected_sha: str,
    live_pid: int,
    db_path: Path | str,
    expected_schema_version: int = EXPECTED_SCHEMA_VERSION,
    expected_epoch: int = EXPECTED_SCHEMA_EPOCH,
    expected_boot_id: str | None = None,
) -> dict[str, Any]:
    """Fail-closed, type-strict post-reload verification of /api/healthz JSON, build_sha, PID, boot_id, db_path, schema, and DB integrity.

    Requires exact JSON `int` types (`type(v) is int`, rejecting floats/booleans/strings) for
    `pid`, `schema_version`, and `schema_epoch`, exact `build_sha`, exact `boot_id`, exact canonical
    `db_path`, and independent SQLite `PRAGMA integrity_check == ok`.
    """
    import sf_db_maintenance as maint

    if type(http_code) is not int:
        return {"ok": False, "retryable": False, "error": f"Invalid HTTP status type: {http_code!r}"}
    if http_code == 503:
        return {
            "ok": False,
            "retryable": True,
            "error": f"/api/healthz reported HTTP 503 (starting/initializing): {(body_text or '')[:180]}",
        }
    if http_code != 200:
        return {
            "ok": False,
            "retryable": False,
            "error": f"Expected HTTP 200 from authenticated /api/healthz, got HTTP {http_code}",
        }
    if type(live_pid) is not int or live_pid <= 0:
        return {"ok": False, "retryable": False, "error": f"Invalid listening PID: {live_pid!r}"}
    exp_sha = str(expected_sha or "").strip()
    if not exp_sha:
        return {"ok": False, "retryable": False, "error": "Expected git build_sha is empty"}
    try:
        data = json.loads(body_text or "")
    except (ValueError, TypeError) as exc:
        return {"ok": False, "retryable": False, "error": f"Malformed /api/healthz JSON: {exc}"}
    if not isinstance(data, dict) or data.get("ok") is not True:
        return {"ok": False, "retryable": False, "error": f"/api/healthz reported ok!=True: {data!r}"}

    live_sha = data.get("build_sha")
    if type(live_sha) is not str or not live_sha.strip():
        return {"ok": False, "retryable": False, "error": "/api/healthz missing non-empty string build_sha"}
    live_sha = live_sha.strip()
    if live_sha != exp_sha:
        return {
            "ok": False,
            "retryable": False,
            "error": f"/api/healthz build_sha mismatch: live={live_sha} expected={exp_sha}",
        }

    rep_pid = data.get("pid")
    if type(rep_pid) is not int or rep_pid <= 0:
        return {"ok": False, "retryable": False, "error": f"/api/healthz pid must be strict JSON int, got {rep_pid!r}"}
    if rep_pid != live_pid:
        return {
            "ok": False,
            "retryable": False,
            "error": f"/api/healthz pid mismatch: reported={rep_pid} listening={live_pid}",
        }

    exp_boot = str(expected_boot_id if expected_boot_id is not None else get_host_boot_id() or "").strip()
    if not exp_boot:
        return {"ok": False, "retryable": False, "error": "Expected host boot_id is empty (fail-closed)"}
    rep_boot = data.get("boot_id")
    if type(rep_boot) is not str or not rep_boot.strip():
        return {"ok": False, "retryable": False, "error": "/api/healthz missing non-empty boot_id"}
    if rep_boot.strip() != exp_boot:
        return {
            "ok": False,
            "retryable": False,
            "error": f"/api/healthz boot_id mismatch: reported={rep_boot!r} expected={exp_boot!r}",
        }

    db_p = Path(db_path).resolve()
    rep_db_path = data.get("db_path")
    if type(rep_db_path) is not str or not rep_db_path.strip():
        return {"ok": False, "retryable": False, "error": "/api/healthz missing non-empty db_path"}
    if str(Path(rep_db_path).resolve()) != str(db_p):
        return {
            "ok": False,
            "retryable": False,
            "error": f"/api/healthz db_path mismatch: reported={rep_db_path!r} expected={str(db_p)!r}",
        }

    rep_ver = data.get("schema_version")
    rep_ep = data.get("schema_epoch")
    if type(rep_ver) is not int or type(rep_ep) is not int:
        return {
            "ok": False,
            "retryable": False,
            "error": f"/api/healthz schema_version/schema_epoch must be strict JSON ints (got {rep_ver!r}, {rep_ep!r})",
        }

    if rep_ver < expected_schema_version or rep_ep < expected_epoch:
        return {
            "ok": False,
            "retryable": True,
            "error": f"Health schema initializing: version={rep_ver} epoch={rep_ep} expected={expected_schema_version}/{expected_epoch}",
        }
    if rep_ver != expected_schema_version or rep_ep != expected_epoch:
        return {
            "ok": False,
            "retryable": False,
            "error": f"Health schema mismatch: version={rep_ver} epoch={rep_ep} expected={expected_schema_version}/{expected_epoch}",
        }

    if not db_p.is_file():
        return {"ok": False, "retryable": False, "error": f"Database file missing: {db_p}"}
    ok_int, msg_int = maint._integrity_check(db_p)
    if not ok_int:
        return {"ok": False, "retryable": False, "error": f"DB PRAGMA integrity_check failed: {msg_int}"}
    info = maint._read_schema_info(db_p)
    db_ver = int(info.get("schema_version") or 0)
    db_ep = int(info.get("epoch") or 0)
    if db_ver != expected_schema_version or db_ep != expected_epoch:
        return {
            "ok": False,
            "retryable": db_ver < expected_schema_version or db_ep < expected_epoch,
            "error": f"DB schema mismatch: version={db_ver} epoch={db_ep} expected={expected_schema_version}/{expected_epoch}",
        }
    return {
        "ok": True,
        "pid": rep_pid,
        "build_sha": live_sha,
        "boot_id": rep_boot.strip(),
        "db_path": str(db_p),
        "schema_version": db_ver,
        "schema_epoch": db_ep,
        "integrity": msg_int,
    }


def independent_review(row, dashboard_pids, root):
    """Only the detached local review CLI can continue across a Dashboard restart."""
    key, kind, owner, acquired = row
    if kind != "resource_review" or not re.fullmatch(r"resource-review:[\w.-]+/[\w.-]+", key):
        return False
    boot, _, raw = (owner or "").partition("|pid=")
    if not boot or not raw.isdecimal() or boot != get_host_boot_id():
        return False
    try:
        pid = int(raw)
        if pid <= 1 or pid in dashboard_pids:
            return False
        sig = get_process_start_sig(pid)
        if float(sig.split("|")[0]) > datetime.fromisoformat(acquired).timestamp():
            return False
        proc = subprocess.check_output(
            ["/bin/ps", "-ww", "-p", raw, "-o", "uid=,ppid=,command="], text=True, timeout=2
        ).split()
        if len(proc) < 5 or proc[:2] != [str(os.getuid()), "1"]:
            return False
        if not re.fullmatch(r"python(?:3(?:\.\d+)?)?", Path(proc[2]).name, re.I):
            return False
        args = proc[3:]
        while args and args[0] in ("-B", "-u"):
            args.pop(0)
        if len(args) < 2 or args[1] != "backfill":
            return False
        cwd = subprocess.check_output(
            ["/usr/sbin/lsof", "-a", "-p", raw, "-d", "cwd", "-Fn"], text=True, timeout=2
        ).splitlines()
        root = Path(root).resolve()
        return (f"n{root}" in cwd and (root / args[0]).resolve() == root / "scripts/sf_resource_reviews.py"
                and get_process_start_sig(pid) == sig)
    except (OSError, ValueError, TypeError, OverflowError, subprocess.SubprocessError):
        return False


def blocking_leases(conn, dashboard_pids, root):
    rows = conn.execute("""SELECT lease_key,workload_kind,host_boot_id,acquired_at
        FROM factory_execution_leases WHERE julianday(expires_at)>julianday('now')""")
    return sum(not independent_review(row, dashboard_pids, root) for row in rows)
