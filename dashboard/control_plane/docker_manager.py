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
import json
import os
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


def _active_vm_disk(raw: Path) -> bool:
    """A running VM can be verified even when Desktop settings require macOS consent."""
    try:
        if not raw.is_file() or raw.resolve() != raw:
            return False
        probe = subprocess.run(["/usr/sbin/lsof", "-nP", "-Fpcn", str(raw)],
                               timeout=3, capture_output=True, text=True)
        return probe.returncode == 0 and any(
            line.startswith(("ccom.apple.Virtualization.", "ccom.docker.virtualization", "ccom.docker.backend"))
            for line in probe.stdout.splitlines()
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False


def _default_probe_storage(volume_root: Path, home_dir: Path, *, running=False) -> dict[str, Any]:
    sys_dir = volume_root / "System"
    docker_data = volume_root / "DockerData"
    wd_mounted = sys_dir.is_dir()
    data_dir_ready = docker_data.is_dir()
    raw_path = docker_data / "Docker.raw"
    raw_exists = False
    raw_size_gb: float | None = None
    if data_dir_ready:
        try:
            if raw_path.is_file():
                raw_exists = True
                raw_size_gb = round(raw_path.stat().st_size / (1024 ** 3), 2)
        except OSError:
            pass

    cfg_path = home_dir / "Library/Group Containers/group.com.docker/settings-store.json"
    data_folder_setting = ""
    tcc_blocked = False
    setting_verified = False
    setting_note = ""
    # macOS can block open() indefinitely while a privacy prompt is outstanding.
    # Keep the read interruptible and return only DataFolder, never the full Desktop config.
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
    active_disk = running and _active_vm_disk(raw_path)
    if running:
        setting_note = ("Verified active Docker.raw on WD_BLACK" if active_disk else
                        "Docker.raw not currently open by the VM. Check again after wake.")
    else:
        try:
            result = subprocess.run(
                [sys.executable, "-IBS", "-c", reader, str(cfg_path)], timeout=2,
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                env={"PATH":"/usr/bin:/bin", "TMPDIR":str(volume_root / "System/Temp")},
            )
            if result.returncode == 0:
                data_folder_setting = json.loads(result.stdout)
                setting_verified = True
            elif result.returncode == 2:
                tcc_blocked = True
                setting_note = "macOS TCC blocked reading Docker settings-store.json"
            else:
                setting_note = "Docker DataFolder is unavailable"
        except subprocess.TimeoutExpired:
            setting_note = "Docker DataFolder read timed out after 2s"
        except (ValueError, OSError):
            setting_note = "Docker DataFolder probe failed"

    vol_prefix = str(volume_root)
    setting_on_wd_black = (setting_verified and Path(os.path.normpath(data_folder_setting)) == docker_data
                           and docker_data.resolve() == docker_data)
    safe_to_start = wd_mounted and data_dir_ready and (active_disk if running else setting_on_wd_black)
    return {
        "volume_root": vol_prefix,
        "wd_black_mounted": wd_mounted,
        "docker_data_dir": str(docker_data),
        "docker_data_ready": data_dir_ready,
        "docker_raw_exists": raw_exists,
        "active_disk_verified": active_disk,
        "docker_raw_size_gb": raw_size_gb,
        "data_folder_setting": data_folder_setting,
        "setting_verified": setting_verified,
        "setting_on_wd_black": setting_on_wd_black,
        "tcc_blocked": tcc_blocked,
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
        storage_probe: Callable[[], dict[str, Any]] | None = None,
        ram_probe: Callable[[], dict[str, Any]] | None = None,
        launch_fn: Callable[[], tuple[bool, str]] | None = None,
        stop_containers_fn: Callable[[list[str]], tuple[bool, str]] | None = None,
        quit_fn: Callable[[], tuple[bool, str]] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        now_fn: Callable[[], float] | None = None,
        current_user: str | None = None,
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
            self.volume_root = Path("/Volumes/WD_BLACK")
        self.app_path = Path(app_path) if app_path is not None else DOCKER_APP_PATH
        self._current_user = current_user or os.environ.get("USER") or self.home_dir.name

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

    def status(self, *, force: bool = False) -> dict[str, Any]:
        now = self._now()
        with self._lock:
            if (
                not force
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

        storage = (self._storage_probe() if self._storage_probe else
                   _default_probe_storage(self.volume_root, self.home_dir, running=daemon_ready))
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

        with self._lock:
            self._status_cache = dict(payload)
            self._status_cache_ts = now

        return payload

    # ── Start / Stop Operations ───────────────────────────────────────────────

    def start(
        self,
        *,
        reason: str = "manual",
        project_slug: str = "",
        wait_ready: bool = True,
        force_ram: bool = False,
        timeout_seconds: int | None = None,
    ) -> dict[str, Any]:
        with self._op_lock:
            t0 = self._now()
            policy = self.get_policy()
            cur = self.status(force=True)

            if not cur["installed"]:
                return {
                    "ok": False,
                    "code": "docker_not_installed",
                    "error": "Docker Desktop chưa được cài đặt trên máy này (brew install --cask docker).",
                    "status": cur,
                }

            if cur["daemon_ready"]:
                return {
                    "ok": True,
                    "already_running": True,
                    "started_by_call": False,
                    "message": f"Docker Engine {cur['server_version'] or ''} đang chạy sẵn.".strip(),
                    "status": cur,
                }

            # Preflight 1: Mandatory WD_BLACK mount & DataFolder guard
            st = cur["storage"]
            if policy["require_wd_black_mount"]:
                if not st["wd_black_mounted"] or not st["docker_data_ready"]:
                    return {
                        "ok": False,
                        "code": "wd_black_not_mounted",
                        "error": (
                            f"Từ chối bật Docker: không tìm thấy `{st['docker_data_dir']}` hoặc "
                            f"`{st['volume_root']}/System` chưa mount. "
                            "Khởi động lúc này có thể khiến Docker tạo VM disk lên SSD nội bộ."
                        ),
                        "status": cur,
                    }
                if not st["setting_verified"]:
                    return {
                        "ok": False,
                        "code": "docker_storage_unverified",
                        "error": "Chưa xác minh được Docker DataFolder trên WD_BLACK. " + st.get("note", ""),
                        "status": cur,
                    }
                if not st["setting_on_wd_black"]:
                    return {
                        "ok": False,
                        "code": "docker_data_not_on_wd_black",
                        "error": (
                            f"Từ chối bật Docker: Docker DataFolder đang trỏ tới "
                            f"`{st['data_folder_setting']}` (ngoài `{st['volume_root']}`)."
                        ),
                        "status": cur,
                    }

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
                    "ready": bool(st_now["daemon_ready"]),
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


def _cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SoftwareFactory Docker Desktop Lifecycle Controller")
    parser.add_argument("action", choices=("status", "start", "stop"), nargs="?", default="status")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    parser.add_argument("--force-ram", action="store_true", help="Override critical RAM pressure guard on start")
    parser.add_argument("--no-wait", action="store_true", help="Do not wait for daemon readiness on start")
    parser.add_argument("--stop-containers", action="store_true", help="Stop running containers before quitting Docker")
    parser.add_argument("--force", action="store_true", help="Force stop even if leases exist")
    args = parser.parse_args(argv)

    sf_root = Path(os.environ.get("SF_ROOT") or Path(__file__).resolve().parent.parent.parent)
    mgr = DockerEngineManager(sf_root=sf_root)

    if args.action == "status":
        res = mgr.status(force=True)
    elif args.action == "start":
        res = mgr.start(reason="cli", wait_ready=not args.no_wait, force_ram=args.force_ram)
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
