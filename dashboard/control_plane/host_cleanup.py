"""Host RAM / Disk Cleanup Advisor & Safe Auto-Cleanup Engine for SoftwareFactory.

Provides 3 strictly separated safety tiers:
  1. `safe_auto`: 100% safe to run unattended on a schedule or 1-click:
     - Orphan verification servers (`PPID=1` in `.mission-artifacts/verification-*` or
       ephemeral verify ports 3310-3370 not owned by the live dashboard server or LaunchAgents)
     - Old headless `~/.gemini/antigravity-cli/{conversations,brain}` sessions past TTL
     - Oversized generated logs (`.system_generated/{steps/*/output.txt,tasks/task-*.log}`)
       and old heavy `scratch/` folders inside `~/.gemini/antigravity/brain/*`
       (never deletes conversation `.db` files, transcripts, or `.md` artifacts)
     - SoftwareFactory layered retention (`RetentionManager`)
  2. `manual_confirm`: Shown as actionable 1-click proposals requiring explicit user click
     (NEVER executed automatically):
     - Idle Docker Desktop running with 0 containers
     - Idle desktop apps (VS Code, Notes) open for long periods
     - Stale non-LaunchAgent dev servers (Expo Metro, quick cloudflared tunnels,
       local project PostgreSQL instances, standalone dashboard scripts)
     - Heavy browser processes (Safari / Chrome automation when runner is idle)
     - Large bloat directories on the internal SSD (`~/Library/Application Support/Claude`, etc.)
  3. `guided_sudo`: Diagnostics with copyable Terminal commands for admin-only actions
     (NEVER executed via backend):
     - Other logged-in macOS GUI user sessions (Fast User Switching, e.g. `user1`)
     - `coreaudiod` memory leak (>300 MB)
     - Long host uptime (>14 days) with elevated Swap / WindowServer footprint
"""

from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
import signal
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .contracts import utc_now_iso

DEFAULT_CLEANUP_POLICY: dict[str, Any] = {
    "auto_enabled": True,
    "interval_hours": 6,
    "auto_clean_orphan_verify": True,
    "orphan_verify_min_age_minutes": 30,
    "auto_clean_orphan_browsers": True,
    "orphan_browser_min_age_minutes": 30,
    "auto_clean_orphan_tests": True,
    "orphan_test_min_age_minutes": 30,
    "auto_clean_agy_cli": True,
    "agy_cli_max_age_hours": 48,
    "auto_clean_ide_oversized_logs": True,
    "ide_log_min_mb": 50,
    "ide_log_min_age_hours": 24,
    "ide_scratch_min_mb": 100,
    "ide_scratch_min_age_days": 3,
    "auto_run_factory_retention": True,
    "updated_at": "",
}

SAFE_AUTO_IDS: frozenset[str] = frozenset({
    "orphan_verify_servers",
    "orphan_preview_chrome",
    "orphan_test_runners",
    "agy_cli_old_sessions",
    "ide_oversized_logs_scratch",
    "factory_retention",
})

MANUAL_CONFIRM_IDS: frozenset[str] = frozenset({
    "idle_docker_desktop",
    "idle_desktop_apps",
    "stale_dev_servers",
    "heavy_browsers",
})

GUIDED_ONLY_IDS: frozenset[str] = frozenset({
    "other_logged_in_users",
    "coreaudiod_leak",
    "long_uptime_restart",
    "internal_ssd_bloat",
})

MAX_HISTORY_ENTRIES = 60


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}.{threading.get_ident()}")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _fmt_bytes(num_bytes: int | float) -> str:
    b = max(0.0, float(num_bytes))
    if b >= 1024 ** 3:
        return f"{b / (1024 ** 3):.2f} GB"
    if b >= 1024 ** 2:
        return f"{b / (1024 ** 2):.1f} MB"
    if b >= 1024:
        return f"{b / 1024:.0f} KB"
    return f"{int(b)} B"


def _fmt_mb(mb: int | float) -> str:
    v = max(0.0, float(mb))
    if v >= 1024.0:
        return f"{v / 1024.0:.2f} GB"
    return f"{v:.0f} MB"


def _parse_etime_seconds(etime: str) -> int:
    """Parse POSIX ps `etime` format `[[dd-]hh:]mm:ss` into seconds."""
    s = str(etime or "").strip()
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
        return 0
    if len(nums) == 3:
        return days * 86400 + nums[0] * 3600 + nums[1] * 60 + nums[2]
    if len(nums) == 2:
        return days * 86400 + nums[0] * 60 + nums[1]
    if len(nums) == 1:
        return days * 86400 + nums[0]
    return 0


def _fmt_age_seconds(sec: int) -> str:
    s = max(0, int(sec))
    if s >= 86400:
        d = s // 86400
        h = (s % 86400) // 3600
        return f"{d} ngày {h}g"
    if s >= 3600:
        h = s // 3600
        m = (s % 3600) // 60
        return f"{h}g {m}p"
    return f"{max(1, s // 60)} phút"


def _parse_top_size_mb(raw: str) -> float:
    s = str(raw or "").strip().rstrip("+-")
    if not s:
        return 0.0
    m = re.match(r"^([\d.]+)([BKMGT]?)$", s)
    if not m:
        return 0.0
    val = float(m.group(1))
    unit = m.group(2)
    mult = {
        "B": 1.0 / 1048576.0,
        "K": 1.0 / 1024.0,
        "M": 1.0,
        "G": 1024.0,
        "T": 1048576.0,
        "": 1.0 / 1048576.0,
    }[unit]
    return val * mult


def _dir_size_bytes(path: Path) -> int:
    total = 0
    try:
        for root, _dirs, files in os.walk(path):
            for fn in files:
                fp = os.path.join(root, fn)
                try:
                    if not os.path.islink(fp):
                        total += os.lstat(fp).st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _du_bytes(path: Path, timeout: float = 4.0) -> int:
    if not path.exists():
        return 0
    try:
        res = subprocess.run(["du", "-sk", str(path)], capture_output=True, text=True, timeout=timeout)
        if res.returncode == 0 and res.stdout.strip():
            return int(res.stdout.strip().split()[0]) * 1024
    except Exception:
        pass
    return _dir_size_bytes(path)


def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    try:
        n = int(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def sanitize_cleanup_policy(raw: dict[str, Any] | None, *, base: dict[str, Any] | None = None) -> dict[str, Any]:
    src = dict(base or DEFAULT_CLEANUP_POLICY)
    if not isinstance(raw, dict):
        return src
    for bool_key in (
        "auto_enabled",
        "auto_clean_orphan_verify",
        "auto_clean_orphan_browsers",
        "auto_clean_orphan_tests",
        "auto_clean_agy_cli",
        "auto_clean_ide_oversized_logs",
        "auto_run_factory_retention",
    ):
        if bool_key in raw:
            src[bool_key] = bool(raw[bool_key])
    src["interval_hours"] = _clamp_int(raw.get("interval_hours", src["interval_hours"]), 6, 1, 168)
    src["orphan_verify_min_age_minutes"] = _clamp_int(
        raw.get("orphan_verify_min_age_minutes", src["orphan_verify_min_age_minutes"]), 30, 5, 1440
    )
    src["orphan_browser_min_age_minutes"] = _clamp_int(
        raw.get("orphan_browser_min_age_minutes", src["orphan_browser_min_age_minutes"]), 30, 5, 1440
    )
    src["orphan_test_min_age_minutes"] = _clamp_int(
        raw.get("orphan_test_min_age_minutes", src["orphan_test_min_age_minutes"]), 30, 5, 1440
    )
    src["agy_cli_max_age_hours"] = _clamp_int(
        raw.get("agy_cli_max_age_hours", src["agy_cli_max_age_hours"]), 48, 6, 720
    )
    src["ide_log_min_mb"] = _clamp_int(raw.get("ide_log_min_mb", src["ide_log_min_mb"]), 50, 10, 1024)
    src["ide_log_min_age_hours"] = _clamp_int(
        raw.get("ide_log_min_age_hours", src["ide_log_min_age_hours"]), 24, 1, 720
    )
    src["ide_scratch_min_mb"] = _clamp_int(
        raw.get("ide_scratch_min_mb", src["ide_scratch_min_mb"]), 100, 20, 2048
    )
    src["ide_scratch_min_age_days"] = _clamp_int(
        raw.get("ide_scratch_min_age_days", src["ide_scratch_min_age_days"]), 3, 1, 90
    )
    if raw.get("updated_at"):
        src["updated_at"] = str(raw["updated_at"])
    return src


# ── Default macOS Probes (injectable for deterministic unit tests) ────────────


def default_probe_memory_telemetry() -> dict[str, Any]:
    """Collect detailed macOS RAM, Swap, uptime, and load average metrics."""
    total_bytes = 0
    try:
        r = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=2)
        if r.returncode == 0 and r.stdout.strip().isdigit():
            total_bytes = int(r.stdout.strip())
    except Exception:
        pass

    vm: dict[str, int] = {}
    page_size = 16384
    try:
        r = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=2)
        txt = r.stdout or ""
        m_ps = re.search(r"page size of (\d+) bytes", txt)
        if m_ps:
            page_size = int(m_ps.group(1))
        for line in txt.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                digits = re.sub(r"[^\d]", "", v)
                if digits:
                    vm[k.strip().lower()] = int(digits)
    except Exception:
        pass

    def _pages_mb(key: str) -> float:
        return round((vm.get(key, 0) * page_size) / (1024.0 * 1024.0), 1)

    free_mb = _pages_mb("pages free")
    active_mb = _pages_mb("pages active")
    inactive_mb = _pages_mb("pages inactive")
    speculative_mb = _pages_mb("pages speculative")
    wired_mb = _pages_mb("pages wired down")
    compressor_mb = _pages_mb("pages occupied by compressor")
    stored_compressor_mb = _pages_mb("pages stored in compressor")
    available_mb = round(free_mb + inactive_mb + speculative_mb, 1)

    swap_total_mb = 0.0
    swap_used_mb = 0.0
    swap_free_mb = 0.0
    try:
        r = subprocess.run(["sysctl", "-n", "vm.swapusage"], capture_output=True, text=True, timeout=2)
        out = r.stdout or ""
        for key in ("total", "used", "free"):
            m = re.search(rf"{key}\s*=\s*([0-9.]+)([MG])", out)
            if m:
                val = float(m.group(1))
                mb = val * 1024.0 if m.group(2) == "G" else val
                if key == "total":
                    swap_total_mb = round(mb, 1)
                elif key == "used":
                    swap_used_mb = round(mb, 1)
                else:
                    swap_free_mb = round(mb, 1)
    except Exception:
        pass

    mem_free_pct: int | None = None
    try:
        r = subprocess.run(["memory_pressure", "-Q"], capture_output=True, text=True, timeout=3)
        m = re.search(r"memory free percentage:\s*(\d+)%", r.stdout or "", re.IGNORECASE)
        if m:
            mem_free_pct = int(m.group(1))
    except Exception:
        pass

    uptime_seconds = 0
    try:
        r = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True, text=True, timeout=2)
        m = re.search(r"sec\s*=\s*(\d+)", r.stdout or "")
        if m:
            uptime_seconds = max(0, int(time.time()) - int(m.group(1)))
    except Exception:
        pass

    try:
        la1, la5, la15 = os.getloadavg()
        load_avg = [round(la1, 2), round(la5, 2), round(la15, 2)]
    except OSError:
        load_avg = [0.0, 0.0, 0.0]

    total_gb = round(total_bytes / (1024.0 ** 3), 1) if total_bytes else 0.0
    used_gb = round(max(0.0, (total_bytes / (1024.0 ** 2) - available_mb)) / 1024.0, 2) if total_bytes else 0.0

    status = "healthy"
    if (mem_free_pct is not None and mem_free_pct < 35) or available_mb < 4096 or swap_used_mb >= 4096:
        status = "critical"
    elif (mem_free_pct is not None and mem_free_pct < 55) or available_mb < 6144 or swap_used_mb >= 2048:
        status = "warn"

    return {
        "total_ram_gb": total_gb,
        "used_ram_gb": used_gb,
        "free_mb": free_mb,
        "active_mb": active_mb,
        "inactive_mb": inactive_mb,
        "wired_mb": wired_mb,
        "compressor_mb": compressor_mb,
        "stored_in_compressor_mb": stored_compressor_mb,
        "available_mb": available_mb,
        "memory_free_pct": mem_free_pct,
        "swap_total_mb": swap_total_mb,
        "swap_used_mb": swap_used_mb,
        "swap_free_mb": swap_free_mb,
        "uptime_seconds": uptime_seconds,
        "uptime_days": round(uptime_seconds / 86400.0, 1),
        "load_avg": load_avg,
        "status": status,
    }


def default_probe_processes() -> list[dict[str, Any]]:
    """Collect running processes merged with macOS `top` physical footprint when available."""
    procs: dict[int, dict[str, Any]] = {}
    try:
        res = subprocess.run(
            ["ps", "-axww", "-o", "pid,ppid,user,etime,pcpu,rss,command"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        for line in (res.stdout or "").splitlines()[1:]:
            parts = line.strip().split(None, 6)
            if len(parts) < 7:
                continue
            try:
                pid = int(parts[0])
                ppid = int(parts[1])
                rss_mb = round(int(parts[5]) / 1024.0, 1)
                cpu = float(parts[4])
            except ValueError:
                continue
            procs[pid] = {
                "pid": pid,
                "ppid": ppid,
                "user": parts[2],
                "etime": parts[3],
                "etime_seconds": _parse_etime_seconds(parts[3]),
                "cpu": cpu,
                "rss_mb": rss_mb,
                "mem_mb": rss_mb,
                "cmprs_mb": 0.0,
                "cmd": parts[6],
                "cwd": "",
                "ports": [],
            }
    except Exception:
        return []

    # Enrich with `top` physical memory footprint (`mem`) & compressed memory (`cmprs`)
    try:
        res_top = subprocess.run(
            ["top", "-l", "1", "-o", "mem", "-stats", "pid,mem,cmprs"],
            capture_output=True,
            text=True,
            timeout=6,
        )
        in_table = False
        for line in (res_top.stdout or "").splitlines():
            if line.startswith("PID "):
                in_table = True
                continue
            if not in_table:
                continue
            parts = line.strip().split()
            if len(parts) >= 3 and parts[0].isdigit():
                pid = int(parts[0])
                if pid in procs:
                    mem_mb = round(_parse_top_size_mb(parts[1]), 1)
                    cmprs_mb = round(_parse_top_size_mb(parts[2]), 1)
                    if mem_mb > 0:
                        procs[pid]["mem_mb"] = mem_mb
                    procs[pid]["cmprs_mb"] = cmprs_mb
    except Exception:
        pass

    # Enrich listening TCP ports via lsof
    try:
        res_ports = subprocess.run(
            ["lsof", "-nP", "-iTCP", "-sTCP:LISTEN"],
            capture_output=True,
            text=True,
            timeout=4,
        )
        for line in (res_ports.stdout or "").splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 9 and parts[1].isdigit():
                pid = int(parts[1])
                if pid in procs:
                    m = re.search(r":(\d+)\s*$", parts[8])
                    if m:
                        port = int(m.group(1))
                        if port not in procs[pid]["ports"]:
                            procs[pid]["ports"].append(port)
    except Exception:
        pass

    # Enrich CWD for node / next-server / npm / python / postgres / cloudflared / test runner PIDs
    interesting_pids = [
        str(p["pid"])
        for p in procs.values()
        if any(
            k in p["cmd"].lower()
            for k in (
                "next-server",
                "next dev",
                "npm ",
                "expo",
                "cloudflared",
                "postgres",
                "dashboard_server",
                "dist/cli.js",
                ".test.",
                ".spec.",
                "tests/",
                "vitest",
                "jest",
                "pytest",
                "unittest",
                "playwright",
                "feedcrawler",
                "agent-scroll",
            )
        )
    ]
    if interesting_pids:
        try:
            res_cwd = subprocess.run(
                ["lsof", "-a", "-d", "cwd", "-Fpn", "-p", ",".join(interesting_pids[:80])],
                capture_output=True,
                text=True,
                timeout=4,
            )
            cur_pid: int | None = None
            for line in (res_cwd.stdout or "").splitlines():
                if line.startswith("p") and line[1:].isdigit():
                    cur_pid = int(line[1:])
                elif line.startswith("n") and cur_pid is not None and cur_pid in procs:
                    procs[cur_pid]["cwd"] = line[1:]
        except Exception:
            pass

    return list(procs.values())


def default_probe_launch_agents(home_dir: Path) -> dict[str, Any]:
    """Return running launchctl PIDs -> labels and KeepAlive labels from ~/Library/LaunchAgents."""
    pid_to_label: dict[int, str] = {}
    label_to_pid: dict[str, int] = {}
    try:
        res = subprocess.run(["launchctl", "list"], capture_output=True, text=True, timeout=3)
        for line in (res.stdout or "").splitlines()[1:]:
            parts = line.split("\t")
            if len(parts) >= 3:
                pid_s, _st, label = parts[0].strip(), parts[1].strip(), parts[2].strip()
                if pid_s.isdigit():
                    pid = int(pid_s)
                    pid_to_label[pid] = label
                    label_to_pid[label] = pid
    except Exception:
        pass

    keepalive_labels: set[str] = set()
    la_dir = home_dir / "Library" / "LaunchAgents"
    if la_dir.is_dir():
        for pf in la_dir.glob("*.plist"):
            try:
                with open(pf, "rb") as f:
                    pl = plistlib.load(f)
                lbl = str(pl.get("Label") or pf.stem)
                if pl.get("KeepAlive"):
                    keepalive_labels.add(lbl)
            except Exception:
                pass

    return {
        "pid_to_label": pid_to_label,
        "label_to_pid": label_to_pid,
        "keepalive_labels": keepalive_labels,
    }


def default_probe_docker_containers() -> int | None:
    """Return total container count (`docker ps -a -q`) or None if Docker CLI is unavailable."""
    if not shutil.which("docker"):
        return None
    try:
        res = subprocess.run(["docker", "ps", "-a", "-q"], capture_output=True, text=True, timeout=4)
        if res.returncode != 0:
            return None
        lines = [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]
        return len(lines)
    except Exception:
        return None


def default_probe_uid(username: str) -> int | None:
    try:
        res = subprocess.run(["id", "-u", username], capture_output=True, text=True, timeout=2)
        if res.returncode == 0 and res.stdout.strip().isdigit():
            return int(res.stdout.strip())
    except Exception:
        pass
    return None


# ── Core Engine ───────────────────────────────────────────────────────────────


class HostCleanupEngine:
    """Scans host RAM/Disk hygiene, generates tiered proposals, and executes safe cleanups."""

    def __init__(
        self,
        *,
        sf_root: Path,
        data_dir: Path | None = None,
        home_dir: Path | None = None,
        retention_runner: Callable[..., dict[str, Any]] | None = None,
        memory_probe: Callable[[], dict[str, Any]] | None = None,
        process_probe: Callable[[], list[dict[str, Any]]] | None = None,
        launch_agents_probe: Callable[[Path], dict[str, Any]] | None = None,
        docker_containers_probe: Callable[[], int | None] | None = None,
        uid_probe: Callable[[str], int | None] | None = None,
        kill_fn: Callable[[int, int], None] | None = None,
        quit_app_fn: Callable[[str], tuple[bool, str]] | None = None,
        pg_stop_fn: Callable[[Path], tuple[bool, str]] | None = None,
        current_user: str | None = None,
        self_pid: int | None = None,
        now_fn: Callable[[], float] | None = None,
    ) -> None:
        self.sf_root = Path(sf_root)
        self.data_dir = Path(data_dir) if data_dir is not None else (self.sf_root / "dashboard" / "data")
        self.home_dir = Path(home_dir) if home_dir is not None else Path.home()
        self.policy_path = self.data_dir / "cleanup-policy.json"
        self.history_path = self.data_dir / "cleanup-history.json"
        self._retention_runner = retention_runner
        self._memory_probe = memory_probe or default_probe_memory_telemetry
        self._process_probe = process_probe or default_probe_processes
        self._launch_agents_probe = launch_agents_probe or default_probe_launch_agents
        self._docker_containers_probe = docker_containers_probe or default_probe_docker_containers
        self._uid_probe = uid_probe or default_probe_uid
        self._kill_fn = kill_fn or os.kill
        self._quit_app_fn = quit_app_fn or self._default_quit_app
        self._pg_stop_fn = pg_stop_fn or self._default_pg_stop
        self._current_user = current_user or os.environ.get("USER") or self.home_dir.name
        self._self_pid = int(self_pid) if self_pid is not None else os.getpid()
        self._now = now_fn or time.time

        self._lock = threading.Lock()
        self._scan_cache: dict[str, Any] | None = None
        self._scan_ts: float = 0.0
        self._scan_ttl: float = 20.0

    # ── Policy & History Persistence ──────────────────────────────────────────

    def get_policy(self) -> dict[str, Any]:
        with self._lock:
            if self.policy_path.is_file():
                try:
                    raw = json.loads(self.policy_path.read_text(encoding="utf-8"))
                    return sanitize_cleanup_policy(raw)
                except (OSError, json.JSONDecodeError):
                    pass
            return dict(DEFAULT_CLEANUP_POLICY)

    def update_policy(self, patch: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(patch, dict):
            return {"ok": False, "error": "Policy payload must be a JSON object"}
        with self._lock:
            cur = dict(DEFAULT_CLEANUP_POLICY)
            if self.policy_path.is_file():
                try:
                    cur = sanitize_cleanup_policy(json.loads(self.policy_path.read_text(encoding="utf-8")))
                except (OSError, json.JSONDecodeError):
                    pass
            updated = sanitize_cleanup_policy(patch, base=cur)
            updated["updated_at"] = utc_now_iso()
            _atomic_write_json(self.policy_path, updated)
            self._scan_cache = None
            self._scan_ts = 0.0
        return {"ok": True, "policy": updated}

    def get_history(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock:
            if not self.history_path.is_file():
                return []
            try:
                rows = json.loads(self.history_path.read_text(encoding="utf-8"))
                if isinstance(rows, list):
                    return rows[: max(1, int(limit))]
            except (OSError, json.JSONDecodeError):
                pass
            return []

    def _record_history(self, entry: dict[str, Any]) -> None:
        with self._lock:
            rows: list[dict[str, Any]] = []
            if self.history_path.is_file():
                try:
                    raw = json.loads(self.history_path.read_text(encoding="utf-8"))
                    if isinstance(raw, list):
                        rows = raw
                except (OSError, json.JSONDecodeError):
                    pass
            rows.insert(0, entry)
            rows = rows[:MAX_HISTORY_ENTRIES]
            _atomic_write_json(self.history_path, rows)

    def invalidate_cache(self) -> None:
        with self._lock:
            self._scan_cache = None
            self._scan_ts = 0.0

    # ── Process Tree Safety Helpers ───────────────────────────────────────────

    def _collect_protected_pids(
        self,
        procs: list[dict[str, Any]],
        la_info: dict[str, Any],
    ) -> set[int]:
        """Return PIDs that must NEVER be terminated (dashboard + descendants, Antigravity, KeepAlive LaunchAgents)."""
        by_pid = {p["pid"]: p for p in procs}
        children: dict[int, list[int]] = {}
        for p in procs:
            children.setdefault(p["ppid"], []).append(p["pid"])

        protected: set[int] = {0, 1, self._self_pid}

        # Protect dashboard server ancestors + entire descendant tree (active verify runs, codex, agy)
        cur = self._self_pid
        for _ in range(16):
            if cur not in by_pid:
                break
            pp = by_pid[cur]["ppid"]
            protected.add(pp)
            if pp <= 1 or pp == cur:
                break
            cur = pp

        stack = [self._self_pid]
        while stack:
            node = stack.pop()
            for ch in children.get(node, ()):
                if ch not in protected:
                    protected.add(ch)
                    stack.append(ch)

        # Protect KeepAlive LaunchAgents + their child trees + Antigravity IDE
        keepalive = set(la_info.get("keepalive_labels") or ())
        pid_to_label = la_info.get("pid_to_label") or {}
        seed_roots: list[int] = []
        for pid, lbl in pid_to_label.items():
            if lbl in keepalive or "antigravity" in lbl.lower():
                seed_roots.append(pid)
        for p in procs:
            cmd = p["cmd"]
            if (
                "/Applications/Antigravity.app/" in cmd
                or "com.softwarefactory.dashboard" in cmd
                or "SoftwareFactory/dashboard/server.py" in cmd
            ):
                seed_roots.append(p["pid"])

        for root_pid in seed_roots:
            if root_pid in protected:
                continue
            protected.add(root_pid)
            st = [root_pid]
            while st:
                n = st.pop()
                for ch in children.get(n, ()):
                    if ch not in protected:
                        protected.add(ch)
                        st.append(ch)

        return protected

    # ── Detection Helpers ─────────────────────────────────────────────────────

    def _detect_orphan_verify_servers(
        self,
        procs: list[dict[str, Any]],
        protected: set[int],
        policy: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Detect orphaned verification Next.js / Vite servers (PPID=1 or `.mission-artifacts/verification-*`)."""
        min_age = int(policy.get("orphan_verify_min_age_minutes", 30)) * 60
        by_pid = {p["pid"]: p for p in procs}
        children: dict[int, list[int]] = {}
        for p in procs:
            children.setdefault(p["ppid"], []).append(p["pid"])

        matched_pids: set[int] = set()
        items: list[dict[str, Any]] = []

        def _is_verify_artifact(p: dict[str, Any]) -> bool:
            hay = f"{p['cmd']} {p['cwd']}"
            return "/.mission-artifacts/verification-" in hay or "/.mission-artifacts/verify-" in hay

        def _is_orphan_ephemeral_dev(p: dict[str, Any]) -> bool:
            if p["ppid"] != 1:
                return False
            cmd = p["cmd"]
            if str(self.sf_root) not in cmd and str(self.sf_root) not in p["cwd"]:
                return False
            m_port = re.search(r"--port\s+(33[1-6]\d)\b", cmd)
            if not m_port:
                m_port = re.search(r"-p\s+(33[1-6]\d)\b", cmd)
            if m_port and ("next/dist/bin/next" in cmd or "vite/bin/vite.js" in cmd):
                return p["etime_seconds"] >= min_age
            return False

        for p in procs:
            pid = p["pid"]
            if pid in protected or pid in matched_pids:
                continue
            if p["user"] != self._current_user:
                continue
            is_art = _is_verify_artifact(p)
            is_eph = _is_orphan_ephemeral_dev(p)
            if not (is_art or is_eph):
                continue
            if is_art and p["etime_seconds"] < min_age:
                continue
            # Prefer grouping by root orphan process (so parent + child next-server count as one group)
            root = p
            while root["ppid"] in by_pid and root["ppid"] not in protected:
                parent = by_pid[root["ppid"]]
                if _is_verify_artifact(parent) or _is_orphan_ephemeral_dev(parent):
                    root = parent
                else:
                    break
            if root["pid"] in matched_pids:
                continue

            # Collect entire subtree of this orphan root
            group_pids: list[int] = []
            st = [root["pid"]]
            while st:
                cur = st.pop()
                if cur in protected or cur in matched_pids:
                    continue
                matched_pids.add(cur)
                group_pids.append(cur)
                for ch in children.get(cur, ()):
                    st.append(ch)

            mem_mb = round(sum(by_pid[g]["mem_mb"] for g in group_pids if g in by_pid), 1)
            ports = sorted({pt for g in group_pids if g in by_pid for pt in by_pid[g]["ports"]})
            cwd_sample = next((by_pid[g]["cwd"] for g in group_pids if g in by_pid and by_pid[g]["cwd"]), "")
            proj_name = Path(cwd_sample).name if cwd_sample else "verify-server"
            m_proj = re.search(r"/projects/[^/]+/([^/]+)", cwd_sample or root["cmd"])
            if m_proj:
                proj_name = m_proj.group(1)
            items.append({
                "pids": group_pids,
                "root_pid": root["pid"],
                "project": proj_name,
                "ports": ports,
                "mem_mb": mem_mb,
                "etime": root["etime"],
                "etime_seconds": root["etime_seconds"],
                "cmd": root["cmd"][:160],
                "cwd": cwd_sample,
            })

        items.sort(key=lambda x: -x["mem_mb"])
        return items

    @staticmethod
    def _extract_user_data_dir(cmd: str) -> str:
        m = re.search(r"--user-data-dir=(.+?)(?=\s+--|\s+about:|\s+https?://|\s*$)", cmd or "")
        if not m:
            return ""
        return m.group(1).strip().strip('"').strip("'")

    @staticmethod
    def _extract_debug_port(cmd: str) -> int | None:
        m = re.search(r"--remote-debugging-port=(\d+)", cmd or "")
        if not m:
            return None
        try:
            port = int(m.group(1))
            return port if port > 0 else None
        except ValueError:
            return None

    @staticmethod
    def _is_browser_helper_cmd(cmd: str) -> bool:
        c = cmd or ""
        return "--type=" in c or "chrome_crashpad_handler" in c or "crashpad_handler" in c

    @classmethod
    def _detect_browser_flavor(cls, cmd: str) -> str | None:
        """Return canonical browser family if cmd is a Chrome/Chromium main binary, else None."""
        c = cmd or ""
        if cls._is_browser_helper_cmd(c):
            return None
        if "/Google Chrome for Testing.app/Contents/MacOS/" in c:
            return "Chrome for Testing"
        if "/chrome-headless-shell" in c or "chrome-headless-shell" in Path(c.split()[0]).name if c.strip() else False:
            return "Chrome Headless Shell"
        if "/Chromium.app/Contents/MacOS/Chromium" in c:
            return "Chromium (Playwright)"
        if "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" in c:
            return "Google Chrome"
        if (
            ("/ms-playwright/" in c or "/Caches/playwright/" in c or "/Caches/cloakbrowser/" in c)
            and any(k in c.lower() for k in ("chrome", "chromium", "headless-shell"))
        ):
            return "Chromium (Playwright)"
        return None

    @staticmethod
    def _short_caller_label(cmd: str, pid: int, la_info: dict[str, Any], self_pid: int) -> str | None:
        c = cmd or ""
        low = c.lower()
        pid_to_label = la_info.get("pid_to_label") or {}
        if pid == self_pid or "SoftwareFactory/dashboard/server.py" in c or "dashboard/server.py" in c:
            return "SoftwareFactory Dashboard"
        if pid in pid_to_label:
            lbl = pid_to_label[pid]
            if "antigravity" in lbl.lower():
                return "Antigravity IDE"
            return f"LaunchAgent ({lbl})"
        if "/Applications/Antigravity.app/" in c:
            return "Antigravity Agent" if "language_server" in c else "Antigravity IDE"
        if "/Applications/ChatGPT.app/" in c or "/.codex/" in c or "codex-cli" in low:
            return "Codex / ChatGPT"
        if "feedcrawler" in low or "run_daily.py" in low or "run_account_pools.py" in low:
            if "run_account_pools.py" in low:
                return "FeedControlBot (30s poller)"
            if "run_daily.py" in low:
                return "FeedControlBot (daily)"
            return "FeedControlBot"
        if "agent-scroll" in low or "dist/cli.js facebook" in low or "dist/cli.js threads" in low or "npm start facebook" in low or "npm start threads" in low:
            m_sub = re.search(r"\b(facebook|threads|run|login)\b", low)
            sub = m_sub.group(1) if m_sub else ""
            return f"agent-scroll ({sub})" if sub else "agent-scroll"
        if "web_qa_flow.py" in low:
            return "Web QA Flow"
        if "chrome_profiles.py" in low:
            return "sf chrome CLI"
        if any(k in low for k in ("--test", "vitest", "jest", "pytest", "unittest", "playwright test", "npm test")):
            m_tf = re.search(r"([A-Za-z0-9_.-]+\.(?:test|spec)\.[cm]?[jt]sx?|test_[A-Za-z0-9_]+\.py)", c)
            return f"Test Runner ({m_tf.group(1)})" if m_tf else "Test Runner"
        if low.startswith(("npm ", "pnpm ", "npx ", "node ", "python", "/opt/homebrew/bin/node")):
            short = Path(c.split()[0]).name
            rest = " ".join(c.split()[1:4])
            return f"{short} {rest}".strip()[:60]
        if c.strip() in ("-zsh", "-bash", "zsh", "bash") or "/Terminal.app/" in c or "/iTerm.app/" in c:
            return "Terminal"
        return None

    def _find_attached_automation_clients(self, procs: list[dict[str, Any]], profile_name: str) -> list[str]:
        """Detect live automation CLI processes likely attached to a shared/registered Chrome profile."""
        clients: list[str] = []
        seen: set[str] = set()
        for p in procs:
            if p["user"] != self._current_user:
                continue
            cmd = p["cmd"]
            low = cmd.lower()
            if self._is_browser_helper_cmd(cmd) or self._detect_browser_flavor(cmd):
                continue
            label = ""
            if "dist/cli.js facebook" in low:
                label = "agent-scroll (facebook)"
            elif "dist/cli.js threads" in low:
                label = "agent-scroll (threads)"
            elif "feedcrawler" in low and ("run_daily.py" in low or "run_account_pools.py" in low or "crawl_target.py" in low):
                label = "FeedControlBot"
            elif "web_qa_flow.py" in low:
                label = "Web QA Flow"
            if label and label not in seen:
                # Match explicit profile flag if present; otherwise associate with shared profile
                m_prof = re.search(r"--profile(?:\s+|=)([A-Za-z0-9._-]+)", cmd)
                if m_prof and m_prof.group(1) != profile_name:
                    continue
                if not m_prof and profile_name not in ("shared", "feedcontrolbot"):
                    continue
                seen.add(label)
                clients.append(label)
        return clients

    def summarize_live_browsers(
        self,
        procs: list[dict[str, Any]],
        protected: set[int],
        la_info: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Group all live Chrome/Chromium/Playwright processes with caller attribution & RAM totals."""
        by_pid = {p["pid"]: p for p in procs}
        children: dict[int, list[int]] = {}
        for p in procs:
            children.setdefault(p["ppid"], []).append(p["pid"])

        profiles_root_str = str((self.sf_root / "shared" / "chrome-profiles").resolve())
        profiles_root_raw = str(self.sf_root / "shared" / "chrome-profiles")

        # 1) Find all main browser root processes owned by current user
        roots: list[tuple[dict[str, Any], str]] = []
        for p in procs:
            if p["user"] != self._current_user:
                continue
            flavor = self._detect_browser_flavor(p["cmd"])
            if flavor:
                roots.append((p, flavor))

        # 2) Build clusters by collecting direct child helpers + helpers matching exact user-data-dir
        claimed_pids: set[int] = set()
        clusters: list[dict[str, Any]] = []

        for root, flavor in roots:
            rpid = root["pid"]
            if rpid in claimed_pids:
                continue
            cmd = root["cmd"]
            udd = self._extract_user_data_dir(cmd)
            debug_port = self._extract_debug_port(cmd)
            mode = "headless" if ("--headless" in cmd or flavor == "Chrome Headless Shell") else "headed"

            cluster_pids: list[int] = [rpid]
            claimed_pids.add(rpid)
            stack = [rpid]
            while stack:
                cur = stack.pop()
                for ch in children.get(cur, ()):
                    if ch not in claimed_pids and ch in by_pid:
                        claimed_pids.add(ch)
                        cluster_pids.append(ch)
                        stack.append(ch)

            if udd:
                needle = f"--user-data-dir={udd}"
                for p in procs:
                    pid = p["pid"]
                    if pid in claimed_pids or p["user"] != self._current_user:
                        continue
                    if self._is_browser_helper_cmd(p["cmd"]) and needle in p["cmd"]:
                        claimed_pids.add(pid)
                        cluster_pids.append(pid)

            mem_mb = round(sum(by_pid[g]["mem_mb"] for g in cluster_pids if g in by_pid), 1)
            cpu_sum = round(sum(by_pid[g]["cpu"] for g in cluster_pids if g in by_pid), 1)
            ports = sorted({
                pt
                for g in cluster_pids
                if g in by_pid
                for pt in by_pid[g].get("ports", ())
            })
            if debug_port and debug_port not in ports:
                ports.append(debug_port)
                ports.sort()

            # Classify category & profile name
            udd_norm = udd.rstrip("/")
            prof_name = Path(udd_norm).name if udd_norm else "default"
            low_cmd = cmd.lower()
            low_udd = udd_norm.lower()
            is_protected = rpid in protected

            if udd_norm and (
                udd_norm.startswith(profiles_root_str + "/")
                or udd_norm.startswith(profiles_root_raw + "/")
                or "/shared/chrome-profiles/" in udd_norm
            ):
                category = "registered_profile"
            elif "sf-preview-chrome-" in low_udd:
                category = "sf_preview_orphan" if (root["ppid"] == 1 and not is_protected) else "sf_preview_active"
            elif (
                flavor in ("Chrome for Testing", "Chromium (Playwright)", "Chrome Headless Shell")
                or "playwright" in low_udd
                or "playwright" in low_cmd
                or "sf-webqa-" in low_udd
                or "sf-chrome-test" in low_udd
                or "--test-type" in low_cmd
                or "--enable-automation" in low_cmd
            ):
                category = "playwright_test"
                if prof_name == "default" or not udd_norm:
                    prof_name = "playwright-temp"
            else:
                category = "other_chrome"
                if not udd_norm:
                    prof_name = "personal"

            # Trace ancestry chain for Caller / Origin attribution
            caller_chain: list[dict[str, Any]] = []
            labels_seen: list[str] = []
            cur_ppid = root["ppid"]
            visited_anc: set[int] = {rpid}
            for _ in range(8):
                if cur_ppid <= 1 or cur_ppid in visited_anc or cur_ppid not in by_pid:
                    break
                visited_anc.add(cur_ppid)
                anc = by_pid[cur_ppid]
                lbl = self._short_caller_label(anc["cmd"], cur_ppid, la_info, self._self_pid)
                if lbl and lbl not in labels_seen:
                    labels_seen.append(lbl)
                    caller_chain.append({
                        "pid": cur_ppid,
                        "label": lbl,
                        "cmd": anc["cmd"][:140],
                    })
                cur_ppid = anc["ppid"]

            # Order outermost caller -> immediate launcher (e.g. Antigravity Agent -> agent-scroll (facebook))
            caller_chain.reverse()
            labels_ordered = [c_item["label"] for c_item in caller_chain]

            if labels_ordered:
                # De-duplicate "Antigravity IDE" when "Antigravity Agent" is already in the chain
                if "Antigravity Agent" in labels_ordered and "Antigravity IDE" in labels_ordered:
                    labels_ordered = [x for x in labels_ordered if x != "Antigravity IDE"]
                caller_label = " → ".join(labels_ordered[:3])
            elif category == "sf_preview_orphan":
                caller_label = "Orphaned Dashboard Preview (PPID=1)"
            elif category == "registered_profile":
                attached = self._find_attached_automation_clients(procs, prof_name)
                if attached:
                    caller_label = "Attached: " + ", ".join(attached[:2])
                else:
                    caller_label = "Mở thủ công / Detached (PPID=1)"
            elif category == "playwright_test":
                caller_label = "Orphaned Test Browser (PPID=1)" if root["ppid"] == 1 else "Automated Test"
            else:
                caller_label = "Người dùng / LaunchServices (PPID=1)"

            is_orphan = (
                category == "sf_preview_orphan"
                or (category == "playwright_test" and root["ppid"] == 1 and not is_protected)
            )
            if is_orphan:
                status = "orphan"
            elif is_protected:
                status = "protected"
            else:
                status = "active"

            if category == "registered_profile":
                stop_mode = "profile_close"
            elif not is_protected and category in ("sf_preview_orphan", "playwright_test"):
                stop_mode = "sigterm"
            elif is_protected:
                stop_mode = "protected"
            else:
                stop_mode = "manual_only"

            clusters.append({
                "root_pid": rpid,
                "ppid": root["ppid"],
                "pids": cluster_pids,
                "procs_count": len(cluster_pids),
                "helper_count": max(0, len(cluster_pids) - 1),
                "browser": flavor,
                "mode": mode,
                "category": category,
                "profile": prof_name,
                "user_data_dir": udd,
                "debug_port": debug_port,
                "ports": ports,
                "mem_mb": mem_mb,
                "mem_human": _fmt_mb(mem_mb),
                "cpu": cpu_sum,
                "etime": root["etime"],
                "etime_seconds": root["etime_seconds"],
                "etime_human": _fmt_age_seconds(root["etime_seconds"]),
                "caller_label": caller_label,
                "caller_chain": caller_chain,
                "is_orphan": is_orphan,
                "protected": is_protected,
                "status": status,
                "stop_mode": stop_mode,
                "can_stop": stop_mode in ("profile_close", "sigterm"),
                "cmd": cmd[:200],
            })

        # Sort: orphans first, then registered/playwright/preview by RAM descending
        cat_rank = {
            "sf_preview_orphan": 0,
            "playwright_test": 1,
            "registered_profile": 2,
            "sf_preview_active": 3,
            "other_chrome": 4,
        }
        clusters.sort(key=lambda b: (0 if b["is_orphan"] else 1, cat_rank.get(b["category"], 9), -b["mem_mb"]))

        orphan_list = [b for b in clusters if b["is_orphan"]]
        total_mem = round(sum(b["mem_mb"] for b in clusters), 1)
        orphan_mem = round(sum(b["mem_mb"] for b in orphan_list), 1)
        summary = {
            "total_clusters": len(clusters),
            "total_procs": sum(b["procs_count"] for b in clusters),
            "total_mem_mb": total_mem,
            "total_mem_human": _fmt_mb(total_mem),
            "headed_count": sum(1 for b in clusters if b["mode"] == "headed"),
            "headless_count": sum(1 for b in clusters if b["mode"] == "headless"),
            "orphan_count": len(orphan_list),
            "orphan_mem_mb": orphan_mem,
            "orphan_mem_human": _fmt_mb(orphan_mem),
            "registered_running_count": sum(1 for b in clusters if b["category"] == "registered_profile"),
        }
        return clusters, summary

    def scan_live_browsers(self) -> dict[str, Any]:
        """Fast standalone scan of live Chrome/Chromium/Playwright processes with caller attribution."""
        procs = self._process_probe()
        la_info = self._launch_agents_probe(self.home_dir)
        protected = self._collect_protected_pids(procs, la_info)
        browsers, summary = self.summarize_live_browsers(procs, protected, la_info)
        return {
            "ok": True,
            "scanned_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "live_browsers": browsers,
            "live_summary": summary,
        }

    def stop_browser_process(self, pid: int) -> dict[str, Any]:
        """Safely stop a verified orphaned preview or test Chrome/Chromium root PID via SIGTERM."""
        try:
            target_pid = int(pid)
        except (TypeError, ValueError):
            return {"ok": False, "status": 400, "error": "PID không hợp lệ."}
        if target_pid <= 1:
            return {"ok": False, "status": 400, "error": "PID không hợp lệ."}

        procs = self._process_probe()
        la_info = self._launch_agents_probe(self.home_dir)
        protected = self._collect_protected_pids(procs, la_info)
        browsers, _ = self.summarize_live_browsers(procs, protected, la_info)

        match = next((b for b in browsers if int(b["root_pid"]) == target_pid), None)
        if not match:
            return {
                "ok": False,
                "status": 404,
                "error": f"Không tìm thấy tiến trình Chrome/Chromium chính PID {target_pid} đang chạy.",
            }
        if match["protected"] or target_pid in protected:
            return {
                "ok": False,
                "status": 403,
                "error": f"PID {target_pid} đang được bảo vệ bởi tiến trình hoạt động ({match['caller_label']}).",
            }
        if match["category"] == "registered_profile":
            return {
                "ok": False,
                "status": 400,
                "error": f"Profile '{match['profile']}' là profile đăng ký — hãy dùng nút Đóng êm (/api/chrome-profiles/close).",
            }
        if match["category"] == "other_chrome":
            return {
                "ok": False,
                "status": 403,
                "error": "Không tự ý tắt Chrome cá nhân ngoài phạm vi automation/preview.",
            }

        stopped, errs = self._terminate_pids_safely([target_pid], protected)
        if errs or stopped == 0:
            return {
                "ok": False,
                "status": 500,
                "error": errs[0] if errs else f"Không gửi được SIGTERM tới PID {target_pid}.",
            }

        entry = {
            "executed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "timestamp_epoch": self._now(),
            "trigger": "manual",
            "mode": "selected",
            "proposal_ids": ["orphan_preview_chrome"],
            "freed_ram_mb": round(float(match["mem_mb"]), 1),
            "freed_disk_bytes": 0,
            "freed_disk_human": "0 B",
            "processes_stopped": match["procs_count"],
            "files_removed": 0,
            "errors_count": 0,
            "results": [{
                "id": "stop_browser_process",
                "ok": True,
                "root_pid": target_pid,
                "profile": match["profile"],
                "category": match["category"],
                "freed_ram_mb": match["mem_mb"],
            }],
        }
        self._record_history(entry)
        self.invalidate_cache()
        return {
            "ok": True,
            "stopped_pid": target_pid,
            "profile": match["profile"],
            "browser": match["browser"],
            "procs_count": match["procs_count"],
            "freed_ram_mb": match["mem_mb"],
            "freed_ram_human": match["mem_human"],
        }

    def _detect_orphan_preview_chrome(
        self,
        procs: list[dict[str, Any]],
        protected: set[int],
        policy: dict[str, Any],
        *,
        live_browsers: list[dict[str, Any]] | None = None,
        la_info: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Detect orphaned headless sf-preview-chrome-* and temp Playwright/test Chrome clusters (PPID=1)."""
        min_age = int(policy.get("orphan_browser_min_age_minutes", 30)) * 60
        if live_browsers is None:
            live_browsers, _ = self.summarize_live_browsers(procs, protected, la_info or {})
        items: list[dict[str, Any]] = []
        for b in live_browsers:
            if not b.get("is_orphan"):
                continue
            if b.get("protected") or b.get("category") == "registered_profile":
                continue
            if int(b.get("etime_seconds") or 0) < min_age:
                continue
            items.append({
                "root_pid": b["root_pid"],
                "pids": b["pids"],
                "procs_count": b["procs_count"],
                "helper_count": b["helper_count"],
                "profile": b["profile"],
                "browser": b["browser"],
                "mode": b["mode"],
                "category": b["category"],
                "mem_mb": b["mem_mb"],
                "etime": b["etime"],
                "etime_seconds": b["etime_seconds"],
                "etime_human": b["etime_human"],
                "caller_label": b["caller_label"],
                "user_data_dir": b["user_data_dir"],
                "cmd": b["cmd"],
            })
        items.sort(key=lambda x: -x["mem_mb"])
        return items

    def _detect_orphan_test_runners(
        self,
        procs: list[dict[str, Any]],
        protected: set[int],
        policy: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Detect stuck orphaned test runner processes (PPID=1, node --test / vitest / jest / pytest / unittest)."""
        min_age = int(policy.get("orphan_test_min_age_minutes", 30)) * 60
        by_pid = {p["pid"]: p for p in procs}
        children: dict[int, list[int]] = {}
        for p in procs:
            children.setdefault(p["ppid"], []).append(p["pid"])

        server_exclude_tokens = (
            "dashboard/server.py",
            "dashboard_server.py",
            "next-server",
            "next dev",
            "vite/bin/vite",
            "expo/bin/cli",
            "dist/cli.js serve",
            "uvicorn",
            "gunicorn",
            "cloudflared",
            "postgres",
        )
        test_file_re = re.compile(
            r"(?:^|[\s/])([^\s/]*\.(?:test|spec)\.[cm]?[jt]sx?|test_[A-Za-z0-9_]+\.py)(?:\s|$)"
        )

        matched_pids: set[int] = set()
        items: list[dict[str, Any]] = []

        for p in procs:
            pid = p["pid"]
            if pid in protected or pid in matched_pids:
                continue
            if p["user"] != self._current_user or p["ppid"] != 1:
                continue
            if p["etime_seconds"] < min_age or p["cpu"] >= 15.0:
                continue
            cmd = p["cmd"]
            low = cmd.lower()
            if any(tok in low for tok in server_exclude_tokens):
                continue
            if self._is_browser_helper_cmd(cmd) or self._detect_browser_flavor(cmd):
                continue

            runner = ""
            is_node = ("/node " in low or low.startswith("node ") or "/bin/node " in low)
            is_python = ("python" in low)
            m_tf = test_file_re.search(cmd)

            if is_node and (
                "--test-concurrency=" in low
                or "--test-isolation=" in low
                or " --test " in low
                or m_tf is not None
            ):
                runner = "node --test"
            elif "vitest" in low and ("vitest run" in low or "/vitest" in low or m_tf is not None):
                runner = "vitest"
            elif "jest" in low and ("/jest" in low or "jest " in low):
                runner = "jest"
            elif "playwright" in low and " test" in low:
                runner = "playwright test"
            elif "pytest" in low and ("/pytest" in low or low.startswith("pytest ") or "-m pytest" in low):
                runner = "pytest"
            elif is_python and ("-m unittest" in low or (m_tf is not None and m_tf.group(1).endswith(".py"))):
                runner = "unittest"

            if not runner:
                continue

            group_pids: list[int] = []
            st = [pid]
            while st:
                cur = st.pop()
                if cur in protected or cur in matched_pids:
                    continue
                matched_pids.add(cur)
                group_pids.append(cur)
                for ch in children.get(cur, ()):
                    st.append(ch)

            mem_mb = round(sum(by_pid[g]["mem_mb"] for g in group_pids if g in by_pid), 1)
            cwd_sample = p.get("cwd") or ""
            proj_name = Path(cwd_sample).name if cwd_sample else ""
            m_proj = re.search(r"/projects/[^/]+/([^/]+)", cwd_sample or cmd)
            if m_proj:
                proj_name = m_proj.group(1)
            elif not proj_name:
                proj_name = "SoftwareFactory" if str(self.sf_root) in (cwd_sample or cmd) else runner

            test_target = m_tf.group(1) if m_tf else cmd[-80:].strip()
            items.append({
                "root_pid": pid,
                "pids": group_pids,
                "runner": runner,
                "project": proj_name,
                "test_target": test_target,
                "mem_mb": mem_mb,
                "cpu": p["cpu"],
                "etime": p["etime"],
                "etime_seconds": p["etime_seconds"],
                "etime_human": _fmt_age_seconds(p["etime_seconds"]),
                "cwd": cwd_sample,
                "cmd": cmd[:180],
            })

        items.sort(key=lambda x: -x["mem_mb"])
        return items

    def _scan_agy_cli_old_sessions(self, policy: dict[str, Any]) -> dict[str, Any]:
        """Scan `~/.gemini/antigravity-cli/{conversations,brain}` for headless sessions older than TTL."""
        cli_root = self.home_dir / ".gemini" / "antigravity-cli"
        max_age_sec = int(policy.get("agy_cli_max_age_hours", 48)) * 3600
        now = self._now()
        conv_dir = cli_root / "conversations"
        brain_dir = cli_root / "brain"

        old_conv_files: list[Path] = []
        old_brain_dirs: list[Path] = []
        kept_conv = 0
        kept_brain = 0
        reclaim_bytes = 0

        if conv_dir.is_dir():
            for entry in conv_dir.iterdir():
                if entry.is_symlink():
                    continue
                try:
                    st = entry.lstat()
                    if (now - st.st_mtime) > max_age_sec:
                        if entry.is_file():
                            old_conv_files.append(entry)
                            reclaim_bytes += st.st_size
                    else:
                        kept_conv += 1
                except OSError:
                    pass

        if brain_dir.is_dir():
            for entry in brain_dir.iterdir():
                if not entry.is_dir() or entry.is_symlink():
                    continue
                try:
                    latest = entry.stat().st_mtime
                    for child in entry.iterdir():
                        try:
                            cm = child.lstat().st_mtime
                            if cm > latest:
                                latest = cm
                        except OSError:
                            pass
                    if (now - latest) > max_age_sec:
                        old_brain_dirs.append(entry)
                        reclaim_bytes += _dir_size_bytes(entry)
                    else:
                        kept_brain += 1
                except OSError:
                    pass

        return {
            "cli_root": str(cli_root),
            "max_age_hours": int(policy.get("agy_cli_max_age_hours", 48)),
            "old_conv_files": old_conv_files,
            "old_brain_dirs": old_brain_dirs,
            "old_conv_count": len(old_conv_files),
            "old_brain_count": len(old_brain_dirs),
            "kept_conv_count": kept_conv,
            "kept_brain_count": kept_brain,
            "reclaim_bytes": reclaim_bytes,
        }

    def _scan_ide_oversized_logs_scratch(self, policy: dict[str, Any]) -> dict[str, Any]:
        """Scan `~/.gemini/antigravity/brain/*` for oversized generated logs & old scratch dirs."""
        brain_root = self.home_dir / ".gemini" / "antigravity" / "brain"
        log_min_bytes = int(policy.get("ide_log_min_mb", 50)) * 1024 * 1024
        log_min_age_sec = int(policy.get("ide_log_min_age_hours", 24)) * 3600
        scratch_min_bytes = int(policy.get("ide_scratch_min_mb", 100)) * 1024 * 1024
        scratch_min_age_sec = int(policy.get("ide_scratch_min_age_days", 3)) * 86400
        now = self._now()

        targets: list[dict[str, Any]] = []
        total_bytes = 0

        if not brain_root.is_dir():
            return {"targets": [], "reclaim_bytes": 0}

        for conv_dir in brain_root.iterdir():
            if not conv_dir.is_dir() or conv_dir.is_symlink():
                continue

            # 1) Oversized .system_generated logs (> ide_log_min_mb, older than ide_log_min_age_hours)
            sysgen = conv_dir / ".system_generated"
            if sysgen.is_dir():
                for sub_glob in ("steps/*/output.txt", "tasks/task-*.log"):
                    for fp in sysgen.glob(sub_glob):
                        try:
                            if fp.is_symlink() or not fp.is_file():
                                continue
                            st = fp.lstat()
                            if st.st_size >= log_min_bytes and (now - st.st_mtime) > log_min_age_sec:
                                targets.append({
                                    "kind": "oversized_log",
                                    "conv_id": conv_dir.name,
                                    "path": str(fp),
                                    "size_bytes": st.st_size,
                                    "size_human": _fmt_bytes(st.st_size),
                                })
                                total_bytes += st.st_size
                        except OSError:
                            pass

            # 2) Heavy old scratch/ directories (> ide_scratch_min_mb, older than ide_scratch_min_age_days)
            scratch = conv_dir / "scratch"
            if scratch.is_dir() and not scratch.is_symlink():
                try:
                    latest = scratch.stat().st_mtime
                    sz = 0
                    for r_dir, _ds, fs in os.walk(scratch):
                        for fn in fs:
                            fp = os.path.join(r_dir, fn)
                            try:
                                if not os.path.islink(fp):
                                    st = os.lstat(fp)
                                    sz += st.st_size
                                    if st.st_mtime > latest:
                                        latest = st.st_mtime
                            except OSError:
                                pass
                    if sz >= scratch_min_bytes and (now - latest) > scratch_min_age_sec:
                        targets.append({
                            "kind": "heavy_scratch",
                            "conv_id": conv_dir.name,
                            "path": str(scratch),
                            "size_bytes": sz,
                            "size_human": _fmt_bytes(sz),
                        })
                        total_bytes += sz
                except OSError:
                    pass

        targets.sort(key=lambda x: -x["size_bytes"])
        return {"targets": targets, "reclaim_bytes": total_bytes}

    def _detect_idle_docker(self, procs: list[dict[str, Any]]) -> dict[str, Any] | None:
        docker_procs = [
            p for p in procs
            if p["user"] == self._current_user and "/Applications/Docker.app/" in p["cmd"]
        ]
        if not docker_procs:
            return None
        container_cnt = self._docker_containers_probe()
        if container_cnt != 0:
            return None
        mem_mb = round(sum(p["mem_mb"] for p in docker_procs), 1)
        max_etime = max((p["etime_seconds"] for p in docker_procs), default=0)
        return {
            "procs_count": len(docker_procs),
            "pids": [p["pid"] for p in docker_procs],
            "mem_mb": mem_mb,
            "containers_count": 0,
            "etime_seconds": max_etime,
            "etime_human": _fmt_age_seconds(max_etime),
        }

    def _detect_idle_desktop_apps(self, procs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        app_specs = [
            ("Visual Studio Code", "/Applications/Visual Studio Code.app/", 80.0),
            ("Notes", "/System/Applications/Notes.app/", 50.0),
        ]
        found: list[dict[str, Any]] = []
        for app_name, prefix, min_mb in app_specs:
            matched = [p for p in procs if p["user"] == self._current_user and prefix in p["cmd"]]
            if not matched:
                continue
            mem_mb = round(sum(p["mem_mb"] for p in matched), 1)
            cpu_sum = round(sum(p["cpu"] for p in matched), 1)
            max_age = max((p["etime_seconds"] for p in matched), default=0)
            if mem_mb >= min_mb and cpu_sum < 5.0:
                found.append({
                    "app_name": app_name,
                    "bundle_prefix": prefix,
                    "procs_count": len(matched),
                    "pids": [p["pid"] for p in matched],
                    "mem_mb": mem_mb,
                    "cpu": cpu_sum,
                    "etime_seconds": max_age,
                    "etime_human": _fmt_age_seconds(max_age),
                })
        return found

    def _detect_stale_dev_servers(
        self,
        procs: list[dict[str, Any]],
        protected: set[int],
    ) -> list[dict[str, Any]]:
        """Detect long-running non-LaunchAgent dev tools (Expo, quick cloudflared, local postgres, scripts)."""
        by_pid = {p["pid"]: p for p in procs}
        children: dict[int, list[int]] = {}
        for p in procs:
            children.setdefault(p["ppid"], []).append(p["pid"])

        items: list[dict[str, Any]] = []
        seen: set[int] = set()
        for p in procs:
            pid = p["pid"]
            if pid in protected or pid in seen or p["user"] != self._current_user:
                continue
            cmd = p["cmd"]
            kind = ""
            label = ""
            pg_data_dir = ""
            if "expo/bin/cli" in cmd and "start" in cmd:
                kind = "expo"
                label = "Expo Metro Dev Server"
            elif "cloudflared" in cmd and "--config /dev/null" in cmd:
                kind = "quick_tunnel"
                label = "Cloudflared Quick Tunnel"
            elif "postgres" in cmd and "/.local/postgres" in cmd and " -D " in cmd:
                m_d = re.search(r"-D\s+(\S+)", cmd)
                if m_d:
                    kind = "local_postgres"
                    pg_data_dir = m_d.group(1)
                    label = f"Local PostgreSQL ({Path(pg_data_dir).parent.parent.name})"
            elif "dashboard_server.py" in cmd or ("dist/cli.js serve" in cmd and p["etime_seconds"] >= 14400):
                kind = "dev_script"
                label = Path(p["cwd"]).name if p["cwd"] else "Standalone Dev Server"

            if not kind:
                continue
            if p["etime_seconds"] < 3600:
                continue

            grp = [pid]
            seen.add(pid)
            for ch in children.get(pid, ()):
                if ch not in protected:
                    grp.append(ch)
                    seen.add(ch)
            mem_mb = round(sum(by_pid[g]["mem_mb"] for g in grp if g in by_pid), 1)
            ports = sorted({pt for g in grp if g in by_pid for pt in by_pid[g]["ports"]})
            items.append({
                "kind": kind,
                "label": label,
                "root_pid": pid,
                "pids": grp,
                "ports": ports,
                "mem_mb": mem_mb,
                "etime_seconds": p["etime_seconds"],
                "etime_human": _fmt_age_seconds(p["etime_seconds"]),
                "pg_data_dir": pg_data_dir,
                "cwd": p["cwd"],
                "cmd": cmd[:150],
            })

        items.sort(key=lambda x: -x["mem_mb"])
        return items

    def _detect_heavy_browsers(
        self,
        procs: list[dict[str, Any]],
        la_info: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Detect heavy Safari or idle automation Chrome sessions on the current user."""
        found: list[dict[str, Any]] = []
        # 1) Safari + WebKit (current user)
        safari_procs = [
            p for p in procs
            if p["user"] == self._current_user and ("Safari.app" in p["cmd"] or "WebKit" in p["cmd"])
        ]
        if safari_procs:
            mem_mb = round(sum(p["mem_mb"] for p in safari_procs), 1)
            if mem_mb >= 800.0:
                found.append({
                    "kind": "safari",
                    "app_name": "Safari",
                    "label": f"Safari + WebKit ({self._current_user})",
                    "procs_count": len(safari_procs),
                    "mem_mb": mem_mb,
                    "cpu": round(sum(p["cpu"] for p in safari_procs), 1),
                    "note": "Thoát êm Safari (mở lại chọn History → Reopen All Windows để giữ tab nhưng giảm RAM).",
                })

        # 2) Chrome automation profiles (e.g. feedcontrolbot) when runner is NOT running
        # Skip ephemeral sf-preview-chrome-* and temp playwright profiles (handled in Tier 1 safe_auto)
        label_to_pid = la_info.get("label_to_pid") or {}
        chrome_by_profile: dict[str, list[dict[str, Any]]] = {}
        for p in procs:
            if p["user"] != self._current_user or "Google Chrome" not in p["cmd"]:
                continue
            udd = self._extract_user_data_dir(p["cmd"])
            prof = Path(udd).name if udd else "default"
            if prof.startswith("sf-preview-chrome-") or "playwright_chromiumdev_profile" in prof:
                continue
            chrome_by_profile.setdefault(prof, []).append(p)

        for prof, plist in chrome_by_profile.items():
            mem_mb = round(sum(p["mem_mb"] for p in plist), 1)
            cpu_sum = round(sum(p["cpu"] for p in plist), 1)
            if mem_mb < 600.0 and cpu_sum < 15.0:
                continue
            main_proc = next((p for p in plist if "--type=" not in p["cmd"]), plist[0])
            runner_active = (
                prof == "feedcontrolbot"
                and (
                    "com.feedcontrolbot.runner" in label_to_pid
                    or "com.feedcontrolbot.account-pools" in label_to_pid
                )
            )
            if runner_active:
                continue
            found.append({
                "kind": "chrome_profile",
                "profile": prof,
                "root_pid": main_proc["pid"],
                "label": f"Google Chrome [{prof}]",
                "procs_count": len(plist),
                "mem_mb": mem_mb,
                "cpu": cpu_sum,
                "ports": sorted({pt for p in plist for pt in p["ports"]}),
                "note": "Đóng êm cửa sổ Chrome profile này (giữ nguyên cookie/session trên WD_BLACK).",
            })
        return found

    def _detect_other_logged_in_users(self, procs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Detect other human macOS accounts (UID >= 500) holding active GUI sessions."""
        by_user: dict[str, list[dict[str, Any]]] = {}
        for p in procs:
            u = p["user"]
            if u == self._current_user or u == "root" or u.startswith("_"):
                continue
            by_user.setdefault(u, []).append(p)

        found: list[dict[str, Any]] = []
        for u, plist in by_user.items():
            has_gui = any("loginwindow" in p["cmd"] or "Safari.app" in p["cmd"] or "Finder.app" in p["cmd"] for p in plist)
            mem_mb = round(sum(p["mem_mb"] for p in plist), 1)
            if not has_gui and mem_mb < 400.0:
                continue
            uid = self._uid_probe(u)
            found.append({
                "user": u,
                "uid": uid,
                "procs_count": len(plist),
                "mem_mb": mem_mb,
                "has_gui": has_gui,
                "command": f"sudo launchctl bootout gui/{uid}" if uid is not None else f"sudo launchctl bootout gui/$(id -u {u})",
            })
        found.sort(key=lambda x: -x["mem_mb"])
        return found

    def _detect_coreaudiod_leak(self, procs: list[dict[str, Any]]) -> dict[str, Any] | None:
        for p in procs:
            if p["user"] == "_coreaudiod" and p["cmd"].endswith("/coreaudiod"):
                if p["mem_mb"] >= 300.0:
                    return {
                        "pid": p["pid"],
                        "mem_mb": p["mem_mb"],
                        "cmprs_mb": p["cmprs_mb"],
                        "command": "sudo killall coreaudiod",
                    }
        return None

    def _detect_internal_ssd_bloat(self) -> list[dict[str, Any]]:
        """Detect notable non-symlink bloat folders on internal SSD (e.g. Claude VM, large Logs/Caches)."""
        found: list[dict[str, Any]] = []
        checks = [
            (
                "Claude Desktop VM & Data",
                self.home_dir / "Library" / "Application Support" / "Claude",
                500 * 1024 * 1024,
                "Dữ liệu/VM của Claude Desktop trên SSD nội bộ (nếu chỉ dùng CLI có thể gỡ app).",
            ),
            (
                "macOS User Logs",
                self.home_dir / "Library" / "Logs",
                300 * 1024 * 1024,
                "Thư mục log tích tụ trên ổ trong — kiểm tra app ghi log lớn.",
            ),
            (
                "Antigravity IDE Data (~/.gemini/antigravity)",
                self.home_dir / ".gemini" / "antigravity",
                4 * 1024 * 1024 * 1024,
                "Lịch sử hội thoại IDE > 4 GB — cân nhắc xóa bớt hội thoại cũ không cần dùng.",
            ),
        ]
        for label, path, min_bytes, note in checks:
            if not path.exists() or path.is_symlink():
                continue
            sz = _du_bytes(path, timeout=3.0)
            if sz >= min_bytes:
                found.append({
                    "label": label,
                    "path": str(path),
                    "size_bytes": sz,
                    "size_human": _fmt_bytes(sz),
                    "note": note,
                })
        return found

    # ── Public Scan / Advisor API ─────────────────────────────────────────────

    def scan(self, *, force: bool = False) -> dict[str, Any]:
        """Collect host telemetry + tiered cleanup proposals + policy & recent history."""
        now_m = time.monotonic()
        if not force:
            with self._lock:
                if self._scan_cache is not None and (now_m - self._scan_ts) < self._scan_ttl:
                    out = dict(self._scan_cache)
                    out["cached"] = True
                    return out

        policy = self.get_policy()
        history = self.get_history(limit=25)
        memory = self._memory_probe()
        procs = self._process_probe()
        la_info = self._launch_agents_probe(self.home_dir)
        protected = self._collect_protected_pids(procs, la_info)

        proposals: list[dict[str, Any]] = []

        # ── Live Browser & Automation Tracker ─────────────────────────────────
        live_browsers, live_browser_summary = self.summarize_live_browsers(procs, protected, la_info)

        # ── Tier 1: safe_auto ─────────────────────────────────────────────────
        orphans = self._detect_orphan_verify_servers(procs, protected, policy)
        orphan_ram = round(sum(o["mem_mb"] for o in orphans), 1)
        proposals.append({
            "id": "orphan_verify_servers",
            "tier": "safe_auto",
            "title": "Server verify mồ côi (PPID=1 / .mission-artifacts)",
            "description": (
                f"Phát hiện {len(orphans)} server verify cũ không còn gắn với Dashboard hiện tại "
                f"(idle > {policy['orphan_verify_min_age_minutes']} phút)."
                if orphans
                else "Không có server verify mồ côi nào đang treo."
            ),
            "actionable": len(orphans) > 0,
            "auto_enabled": bool(policy.get("auto_clean_orphan_verify", True)),
            "reclaim_ram_mb": orphan_ram,
            "reclaim_disk_bytes": 0,
            "reclaim_disk_human": "0 B",
            "count": len(orphans),
            "evidence": orphans[:15],
            "impact": "An toàn 100% — bỏ qua hoàn toàn các vòng verify đang chạy của Dashboard và mọi Production LaunchAgent.",
        })

        orphan_browsers = self._detect_orphan_preview_chrome(
            procs,
            protected,
            policy,
            live_browsers=live_browsers,
            la_info=la_info,
        )
        orphan_browser_ram = round(sum(b["mem_mb"] for b in orphan_browsers), 1)
        proposals.append({
            "id": "orphan_preview_chrome",
            "tier": "safe_auto",
            "title": "Chrome Preview / Test mồ côi (PPID=1 · headless/temp)",
            "description": (
                f"Phát hiện {len(orphan_browsers)} cụm Chrome preview/test bị sót không còn tiến trình cha "
                f"(> {policy['orphan_browser_min_age_minutes']} phút, chiếm {_fmt_mb(orphan_browser_ram)})."
                if orphan_browsers
                else "Không có cụm Chrome preview/test mồ côi nào đang tồn đọng."
            ),
            "actionable": len(orphan_browsers) > 0,
            "auto_enabled": bool(policy.get("auto_clean_orphan_browsers", True)),
            "reclaim_ram_mb": orphan_browser_ram,
            "reclaim_disk_bytes": 0,
            "reclaim_disk_human": "0 B",
            "count": len(orphan_browsers),
            "evidence": orphan_browsers[:15],
            "impact": "An toàn 100% — chỉ dừng Chrome headless/temp mồ côi (`sf-preview-chrome-*`, Playwright temp); tuyệt đối không đụng profile `shared/chrome-profiles/` hay Chrome cá nhân.",
        })

        orphan_tests = self._detect_orphan_test_runners(procs, protected, policy)
        orphan_test_ram = round(sum(t["mem_mb"] for t in orphan_tests), 1)
        proposals.append({
            "id": "orphan_test_runners",
            "tier": "safe_auto",
            "title": "Tiến trình test bị treo mồ côi (PPID=1 · node/pytest)",
            "description": (
                f"Phát hiện {len(orphan_tests)} tiến trình test mồ côi treo > {policy['orphan_test_min_age_minutes']} phút "
                f"(chiếm {_fmt_mb(orphan_test_ram)})."
                if orphan_tests
                else "Không có tiến trình test mồ côi nào đang treo."
            ),
            "actionable": len(orphan_tests) > 0,
            "auto_enabled": bool(policy.get("auto_clean_orphan_tests", True)),
            "reclaim_ram_mb": orphan_test_ram,
            "reclaim_disk_bytes": 0,
            "reclaim_disk_human": "0 B",
            "count": len(orphan_tests),
            "evidence": orphan_tests[:15],
            "impact": "An toàn 100% — chỉ dừng tiến trình test mất tiến trình cha (`PPID=1`, CPU thấp); bỏ qua mọi test đang chạy từ IDE/Dashboard.",
        })

        agy_scan = self._scan_agy_cli_old_sessions(policy)
        agy_cnt = agy_scan["old_conv_count"] + agy_scan["old_brain_count"]
        proposals.append({
            "id": "agy_cli_old_sessions",
            "tier": "safe_auto",
            "title": f"Lịch sử agy CLI tự động cũ (> {policy['agy_cli_max_age_hours']} giờ)",
            "description": (
                f"{agy_scan['old_conv_count']} file .db + {agy_scan['old_brain_count']} thư mục brain cũ "
                f"trong ~/.gemini/antigravity-cli (giữ lại {agy_scan['kept_conv_count']} phiên gần nhất)."
                if agy_cnt > 0
                else f"Gọn gàng — không có phiên agy CLI nào cũ hơn {policy['agy_cli_max_age_hours']} giờ."
            ),
            "actionable": agy_cnt > 0 and agy_scan["reclaim_bytes"] >= 1024 * 1024,
            "auto_enabled": bool(policy.get("auto_clean_agy_cli", True)),
            "reclaim_ram_mb": 0.0,
            "reclaim_disk_bytes": agy_scan["reclaim_bytes"],
            "reclaim_disk_human": _fmt_bytes(agy_scan["reclaim_bytes"]),
            "count": agy_cnt,
            "evidence": [
                {
                    "path": agy_scan["cli_root"],
                    "old_conv_files": agy_scan["old_conv_count"],
                    "old_brain_dirs": agy_scan["old_brain_count"],
                    "kept_recent": agy_scan["kept_conv_count"],
                }
            ],
            "impact": "An toàn 100% — chỉ xóa phiên headless tự động cũ, giữ nguyên phiên mới & toàn bộ cấu hình IDE/plugins.",
        })

        ide_scan = self._scan_ide_oversized_logs_scratch(policy)
        ide_targets = ide_scan["targets"]
        proposals.append({
            "id": "ide_oversized_logs_scratch",
            "tier": "safe_auto",
            "title": f"Log/Scratch tạm phình to trong IDE brain (≥ {policy['ide_log_min_mb']} MB)",
            "description": (
                f"Tìm thấy {len(ide_targets)} file log/thư mục scratch tạm phình bất thường trong ~/.gemini/antigravity/brain."
                if ide_targets
                else "Không có file log hay thư mục scratch tạm nào vượt ngưỡng."
            ),
            "actionable": len(ide_targets) > 0,
            "auto_enabled": bool(policy.get("auto_clean_ide_oversized_logs", True)),
            "reclaim_ram_mb": 0.0,
            "reclaim_disk_bytes": ide_scan["reclaim_bytes"],
            "reclaim_disk_human": _fmt_bytes(ide_scan["reclaim_bytes"]),
            "count": len(ide_targets),
            "evidence": ide_targets[:15],
            "impact": "An toàn 100% — chỉ xóa output log & scratch tạm cũ; giữ nguyên 100% file hội thoại .db và artifacts .md.",
        })

        ret_preview: dict[str, Any] = {}
        if self._retention_runner is not None:
            try:
                ret_preview = self._retention_runner(dry_run=True) or {}
            except Exception:
                ret_preview = {}
        ret_freed = int(ret_preview.get("freed_bytes") or 0)
        ret_items = (
            int(ret_preview.get("deleted_log_files_count") or 0)
            + int(ret_preview.get("truncated_log_files_count") or 0)
            + int(ret_preview.get("expired_prompts_nulled") or 0)
            + int(ret_preview.get("pruned_resource_snapshots") or 0)
        )
        proposals.append({
            "id": "factory_retention",
            "tier": "safe_auto",
            "title": "Factory Layered Retention (sf-runs logs, snapshots, worktrees)",
            "description": (
                f"Sẵn sàng thu hồi {_fmt_bytes(ret_freed)} ({ret_items} mục hết TTL) trên WD_BLACK."
                if ret_items > 0 or ret_freed > 0
                else "Dữ liệu retention trên WD_BLACK đang sạch theo TTL."
            ),
            "actionable": ret_items > 0 or ret_freed >= 1024 * 1024,
            "auto_enabled": bool(policy.get("auto_run_factory_retention", True)),
            "reclaim_ram_mb": 0.0,
            "reclaim_disk_bytes": ret_freed,
            "reclaim_disk_human": _fmt_bytes(ret_freed),
            "count": ret_items,
            "evidence": [
                {
                    "deleted_log_files": int(ret_preview.get("deleted_log_files_count") or 0),
                    "truncated_log_files": int(ret_preview.get("truncated_log_files_count") or 0),
                    "expired_prompts": int(ret_preview.get("expired_prompts_nulled") or 0),
                    "pruned_snapshots": int(ret_preview.get("pruned_resource_snapshots") or 0),
                }
            ],
            "impact": "An toàn 100% — bảo toàn vĩnh viễn lịch sử runs, KPI, approvals và chat.",
        })

        # ── Tier 2: manual_confirm ────────────────────────────────────────────
        docker_idle = self._detect_idle_docker(procs)
        if docker_idle:
            proposals.append({
                "id": "idle_docker_desktop",
                "tier": "manual_confirm",
                "title": "Docker Desktop đang chạy rỗng (0 container)",
                "description": (
                    f"Docker Desktop ({docker_idle['procs_count']} tiến trình) đang bật suốt {docker_idle['etime_human']} "
                    f"với 0 container nào tồn tại."
                ),
                "actionable": True,
                "auto_enabled": False,
                "reclaim_ram_mb": docker_idle["mem_mb"],
                "reclaim_disk_bytes": 0,
                "reclaim_disk_human": "0 B",
                "count": docker_idle["procs_count"],
                "evidence": [docker_idle],
                "impact": "Thoát êm Docker Desktop qua macOS (`quit app`); mở lại bất cứ lúc nào cần container.",
            })

        idle_apps = self._detect_idle_desktop_apps(procs)
        if idle_apps:
            apps_ram = round(sum(a["mem_mb"] for a in idle_apps), 1)
            names = ", ".join(a["app_name"] for a in idle_apps)
            proposals.append({
                "id": "idle_desktop_apps",
                "tier": "manual_confirm",
                "title": f"Ứng dụng Desktop mở nhàn rỗi ({names})",
                "description": f"{len(idle_apps)} ứng dụng đang mở nền ít sử dụng (CPU < 5%), chiếm {_fmt_mb(apps_ram)}.",
                "actionable": True,
                "auto_enabled": False,
                "reclaim_ram_mb": apps_ram,
                "reclaim_disk_bytes": 0,
                "reclaim_disk_human": "0 B",
                "count": len(idle_apps),
                "evidence": idle_apps,
                "impact": "Thoát êm qua AppleScript (`quit app`), macOS tự lưu trạng thái mở trước đó.",
            })

        stale_devs = self._detect_stale_dev_servers(procs, protected)
        if stale_devs:
            dev_ram = round(sum(s["mem_mb"] for s in stale_devs), 1)
            proposals.append({
                "id": "stale_dev_servers",
                "tier": "manual_confirm",
                "title": "Dev server / công cụ nền không thuộc LaunchAgent",
                "description": f"Phát hiện {len(stale_devs)} công cụ dev chạy nền > 1 giờ ({_fmt_mb(dev_ram)}).",
                "actionable": True,
                "auto_enabled": False,
                "reclaim_ram_mb": dev_ram,
                "reclaim_disk_bytes": 0,
                "reclaim_disk_human": "0 B",
                "count": len(stale_devs),
                "evidence": stale_devs[:15],
                "impact": "Dừng gọn bằng `SIGTERM` (riêng PostgreSQL cục bộ tắt an toàn qua `pg_ctl -m fast stop`).",
            })

        heavy_browsers = self._detect_heavy_browsers(procs, la_info)
        if heavy_browsers:
            br_ram = round(sum(b["mem_mb"] for b in heavy_browsers), 1)
            proposals.append({
                "id": "heavy_browsers",
                "tier": "manual_confirm",
                "title": "Trình duyệt đang ngốn RAM / CPU cao",
                "description": ", ".join(f"{b['label']} ({_fmt_mb(b['mem_mb'])}, CPU {b['cpu']}%)" for b in heavy_browsers),
                "actionable": True,
                "auto_enabled": False,
                "reclaim_ram_mb": br_ram,
                "reclaim_disk_bytes": 0,
                "reclaim_disk_human": "0 B",
                "count": len(heavy_browsers),
                "evidence": heavy_browsers,
                "impact": "Đóng êm trình duyệt được chọn; dữ liệu profile/tab history vẫn được giữ nguyên.",
            })

        # ── Tier 3: guided_sudo / advisory ────────────────────────────────────
        other_users = self._detect_other_logged_in_users(procs)
        if other_users:
            ou_ram = round(sum(u["mem_mb"] for u in other_users), 1)
            cmds = "; ".join(u["command"] for u in other_users)
            proposals.append({
                "id": "other_logged_in_users",
                "tier": "guided_sudo",
                "title": "Tài khoản macOS khác đang đăng nhập ngầm (Fast User Switching)",
                "description": ", ".join(
                    f"{u['user']} (uid={u['uid']}, {u['procs_count']} tiến trình, {_fmt_mb(u['mem_mb'])})"
                    for u in other_users
                ),
                "actionable": True,
                "auto_enabled": False,
                "reclaim_ram_mb": ou_ram,
                "reclaim_disk_bytes": 0,
                "reclaim_disk_human": "0 B",
                "count": len(other_users),
                "evidence": other_users,
                "command": cmds,
                "impact": f"Đăng xuất riêng tài khoản phụ trong Terminal — giữ nguyên 100% tài khoản chính `{self._current_user}`.",
            })

        ca_leak = self._detect_coreaudiod_leak(procs)
        if ca_leak:
            proposals.append({
                "id": "coreaudiod_leak",
                "tier": "guided_sudo",
                "title": f"Rò rỉ RAM hệ thống: coreaudiod đang chiếm {_fmt_mb(ca_leak['mem_mb'])}",
                "description": "Bình thường coreaudiod chỉ tốn 20–50 MB. Reset giúp macOS tự dựng lại sạch sau 1–2 giây.",
                "actionable": True,
                "auto_enabled": False,
                "reclaim_ram_mb": max(0.0, round(ca_leak["mem_mb"] - 40.0, 1)),
                "reclaim_disk_bytes": 0,
                "reclaim_disk_human": "0 B",
                "count": 1,
                "evidence": [ca_leak],
                "command": ca_leak["command"],
                "impact": "Âm thanh khựng 1–2 giây rồi tự phục hồi sạch; không ảnh hưởng server hay ứng dụng.",
            })

        if memory.get("uptime_days", 0) >= 14.0 and (memory.get("swap_used_mb", 0) >= 2500.0):
            proposals.append({
                "id": "long_uptime_restart",
                "tier": "guided_sudo",
                "title": f"Uptime dài ({memory['uptime_days']} ngày) kèm Swap cao ({_fmt_mb(memory['swap_used_mb'])})",
                "description": "Khởi động lại macOS khi thuận tiện sẽ reset sạch WindowServer, launchservicesd và Swap về 0.",
                "actionable": True,
                "auto_enabled": False,
                "reclaim_ram_mb": round(memory.get("swap_used_mb", 0) * 0.8, 1),
                "reclaim_disk_bytes": 0,
                "reclaim_disk_human": "0 B",
                "count": 1,
                "evidence": [{"uptime_days": memory["uptime_days"], "swap_used_mb": memory["swap_used_mb"]}],
                "command": "sudo shutdown -r now",
                "impact": "Mọi dịch vụ LaunchAgent đã có `boot_wait_exec.sh` tự dựng lại sau khi máy khởi động.",
            })

        ssd_bloat = self._detect_internal_ssd_bloat()
        if ssd_bloat:
            bloat_bytes = sum(x["size_bytes"] for x in ssd_bloat)
            proposals.append({
                "id": "internal_ssd_bloat",
                "tier": "guided_sudo",
                "title": "Thư mục phình lớn trên SSD nội bộ",
                "description": ", ".join(f"{x['label']} ({x['size_human']})" for x in ssd_bloat),
                "actionable": True,
                "auto_enabled": False,
                "reclaim_ram_mb": 0.0,
                "reclaim_disk_bytes": bloat_bytes,
                "reclaim_disk_human": _fmt_bytes(bloat_bytes),
                "count": len(ssd_bloat),
                "evidence": ssd_bloat,
                "command": "",
                "impact": "Gợi ý rà soát thủ công — không tự xóa dữ liệu ứng dụng trên ổ nội bộ.",
            })

        # Top RAM consumer summary for quick visual context
        top_consumers = self._summarize_top_ram_groups(procs)

        actionable = [p for p in proposals if p["actionable"]]
        safe_actionable = [p for p in actionable if p["tier"] == "safe_auto"]
        manual_actionable = [p for p in actionable if p["tier"] == "manual_confirm"]
        guided_actionable = [p for p in actionable if p["tier"] == "guided_sudo"]

        last_auto = next((h for h in history if h.get("trigger") == "auto"), None)
        next_auto_in_minutes: int | None = None
        if policy.get("auto_enabled"):
            interval_sec = int(policy.get("interval_hours", 6)) * 3600
            if last_auto and last_auto.get("timestamp_epoch"):
                rem = max(0.0, (float(last_auto["timestamp_epoch"]) + interval_sec) - self._now())
                next_auto_in_minutes = int(round(rem / 60.0))
            else:
                next_auto_in_minutes = 0

        result = {
            "ok": True,
            "scanned_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "cached": False,
            "memory": memory,
            "top_ram_groups": top_consumers,
            "live_browsers": live_browsers,
            "live_browser_summary": live_browser_summary,
            "proposals": proposals,
            "summary": {
                "actionable_total": len(actionable),
                "safe_auto_count": len(safe_actionable),
                "manual_confirm_count": len(manual_actionable),
                "guided_sudo_count": len(guided_actionable),
                "reclaimable_ram_mb": round(sum(p["reclaim_ram_mb"] for p in actionable), 1),
                "reclaimable_disk_bytes": sum(p["reclaim_disk_bytes"] for p in actionable),
                "reclaimable_disk_human": _fmt_bytes(sum(p["reclaim_disk_bytes"] for p in actionable)),
                "safe_auto_ram_mb": round(sum(p["reclaim_ram_mb"] for p in safe_actionable), 1),
                "safe_auto_disk_bytes": sum(p["reclaim_disk_bytes"] for p in safe_actionable),
                "safe_auto_disk_human": _fmt_bytes(sum(p["reclaim_disk_bytes"] for p in safe_actionable)),
                "next_auto_in_minutes": next_auto_in_minutes,
                "last_auto_at": last_auto.get("executed_at") if last_auto else None,
            },
            "policy": policy,
            "history": history,
        }
        with self._lock:
            self._scan_cache = result
            self._scan_ts = time.monotonic()
        return dict(result)

    def _summarize_top_ram_groups(self, procs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        buckets: dict[str, list[float]] = {}
        for p in procs:
            cmd = p["cmd"]
            u = p["user"]
            if "/Applications/Antigravity.app/" in cmd:
                key = "Antigravity IDE"
            elif "Google Chrome" in cmd:
                key = f"Google Chrome ({u})"
            elif "Safari.app" in cmd or "WebKit" in cmd:
                key = f"Safari + WebKit ({u})"
            elif "/Applications/Docker.app/" in cmd:
                key = "Docker Desktop"
            elif "/Applications/Visual Studio Code.app/" in cmd:
                key = "Visual Studio Code"
            elif "next-server" in cmd or "/node" in cmd or cmd.startswith("node "):
                key = f"Node.js / Next.js ({u})"
            elif "coreaudiod" in cmd or "avconferenced" in cmd:
                key = "Audio/Video Daemons"
            elif "WindowServer" in cmd:
                key = "WindowServer"
            elif "kernel_task" in cmd:
                key = "macOS Kernel"
            elif "postgres" in cmd:
                key = "PostgreSQL"
            elif u != self._current_user and u != "root" and not u.startswith("_"):
                key = f"Other User ({u})"
            else:
                continue
            row = buckets.setdefault(key, [0.0, 0.0])
            row[0] += p["mem_mb"]
            row[1] += 1.0

        ranked = [
            {"group": k, "mem_mb": round(v[0], 1), "mem_human": _fmt_mb(v[0]), "procs": int(v[1])}
            for k, v in buckets.items()
            if v[0] >= 50.0
        ]
        ranked.sort(key=lambda x: -x["mem_mb"])
        return ranked[:8]

    # ── Execution Engine ──────────────────────────────────────────────────────

    @staticmethod
    def _default_quit_app(app_name: str) -> tuple[bool, str]:
        try:
            r = subprocess.run(
                ["osascript", "-e", f'tell application "{app_name}" to quit'],
                capture_output=True,
                text=True,
                timeout=8,
            )
            if r.returncode == 0:
                return True, f"Sent graceful quit to {app_name}"
            return False, (r.stderr or r.stdout or f"exit={r.returncode}").strip()[:200]
        except Exception as exc:
            return False, str(exc)[:200]

    @staticmethod
    def _default_pg_stop(pg_data_dir: Path) -> tuple[bool, str]:
        pg_ctl = shutil.which("pg_ctl") or "/opt/homebrew/opt/postgresql@16/bin/pg_ctl"
        if not Path(pg_ctl).exists():
            return False, "pg_ctl not found"
        try:
            r = subprocess.run(
                [pg_ctl, "-D", str(pg_data_dir), "-m", "fast", "stop"],
                capture_output=True,
                text=True,
                timeout=12,
            )
            if r.returncode == 0:
                return True, "PostgreSQL stopped cleanly via pg_ctl"
            return False, (r.stderr or r.stdout or f"exit={r.returncode}").strip()[:200]
        except Exception as exc:
            return False, str(exc)[:200]

    def _terminate_pids_safely(self, pids: list[int], protected: set[int]) -> tuple[int, list[str]]:
        stopped = 0
        errors: list[str] = []
        targets = [pid for pid in pids if pid not in protected and pid > 1]
        for pid in targets:
            try:
                self._kill_fn(pid, signal.SIGTERM)
                stopped += 1
            except ProcessLookupError:
                pass
            except Exception as exc:
                errors.append(f"PID {pid}: {exc}")
        return stopped, errors

    def execute_cleanup(
        self,
        *,
        proposal_ids: list[str] | None = None,
        mode: str = "selected",
        dry_run: bool = False,
        trigger: str = "manual",
        allow_manual: bool = False,
        sub_target: str | None = None,
    ) -> dict[str, Any]:
        """Execute selected or safe_auto cleanup actions with strict safety guards."""
        sub_target_clean = str(sub_target or "").strip()
        policy = self.get_policy()
        if mode == "safe_auto":
            req_ids: list[str] = []
            if policy.get("auto_clean_orphan_verify", True):
                req_ids.append("orphan_verify_servers")
            if policy.get("auto_clean_orphan_browsers", True):
                req_ids.append("orphan_preview_chrome")
            if policy.get("auto_clean_orphan_tests", True):
                req_ids.append("orphan_test_runners")
            if policy.get("auto_clean_agy_cli", True):
                req_ids.append("agy_cli_old_sessions")
            if policy.get("auto_clean_ide_oversized_logs", True):
                req_ids.append("ide_oversized_logs_scratch")
            if policy.get("auto_run_factory_retention", True):
                req_ids.append("factory_retention")
        else:
            req_ids = [str(x).strip() for x in (proposal_ids or []) if str(x).strip()]

        if not req_ids:
            return {"ok": False, "error": "Chưa chọn hạng mục dọn dẹp nào."}

        procs = self._process_probe()
        la_info = self._launch_agents_probe(self.home_dir)
        protected = self._collect_protected_pids(procs, la_info)

        results: list[dict[str, Any]] = []
        total_freed_disk = 0
        total_freed_ram = 0.0
        total_procs_stopped = 0
        total_files_removed = 0
        errors: list[str] = []

        for pid_key in req_ids:
            if pid_key in GUIDED_ONLY_IDS:
                results.append({
                    "id": pid_key,
                    "ok": False,
                    "skipped": True,
                    "reason": "requires_terminal_sudo",
                })
                continue

            if pid_key in MANUAL_CONFIRM_IDS and (trigger == "auto" or not allow_manual):
                results.append({
                    "id": pid_key,
                    "ok": False,
                    "skipped": True,
                    "reason": "manual_confirmation_required",
                })
                continue

            if pid_key == "orphan_verify_servers":
                orphans = self._detect_orphan_verify_servers(procs, protected, policy)
                all_pids = [p for o in orphans for p in o["pids"]]
                est_ram = round(sum(o["mem_mb"] for o in orphans), 1)
                if dry_run:
                    results.append({
                        "id": pid_key,
                        "ok": True,
                        "dry_run": True,
                        "count": len(orphans),
                        "pids": all_pids,
                        "freed_ram_mb": est_ram,
                    })
                    total_freed_ram += est_ram
                else:
                    stopped, errs = self._terminate_pids_safely(all_pids, protected)
                    errors.extend(errs)
                    total_procs_stopped += stopped
                    total_freed_ram += est_ram if stopped else 0.0
                    results.append({
                        "id": pid_key,
                        "ok": len(errs) == 0,
                        "count": len(orphans),
                        "processes_stopped": stopped,
                        "freed_ram_mb": est_ram if stopped else 0.0,
                        "errors": errs,
                    })

            elif pid_key == "orphan_preview_chrome":
                orphan_browsers = self._detect_orphan_preview_chrome(
                    procs,
                    protected,
                    policy,
                    la_info=la_info,
                )
                if sub_target_clean:
                    orphan_browsers = [
                        b for b in orphan_browsers
                        if str(b["root_pid"]) == sub_target_clean
                        or b["profile"].lower() == sub_target_clean.lower()
                    ]
                root_pids = [int(b["root_pid"]) for b in orphan_browsers]
                est_ram = round(sum(b["mem_mb"] for b in orphan_browsers), 1)
                est_procs = sum(int(b["procs_count"]) for b in orphan_browsers)
                if dry_run:
                    results.append({
                        "id": pid_key,
                        "ok": True,
                        "dry_run": True,
                        "count": len(orphan_browsers),
                        "pids": root_pids,
                        "freed_ram_mb": est_ram,
                    })
                    total_freed_ram += est_ram
                else:
                    stopped, errs = self._terminate_pids_safely(root_pids, protected)
                    errors.extend(errs)
                    total_procs_stopped += est_procs if stopped else 0
                    total_freed_ram += est_ram if stopped else 0.0
                    results.append({
                        "id": pid_key,
                        "ok": len(errs) == 0,
                        "count": len(orphan_browsers),
                        "processes_stopped": est_procs if stopped else 0,
                        "freed_ram_mb": est_ram if stopped else 0.0,
                        "errors": errs,
                    })

            elif pid_key == "orphan_test_runners":
                orphan_tests = self._detect_orphan_test_runners(procs, protected, policy)
                if sub_target_clean:
                    orphan_tests = [
                        t for t in orphan_tests
                        if str(t["root_pid"]) == sub_target_clean
                        or t["test_target"].lower() == sub_target_clean.lower()
                    ]
                all_pids = [p for t in orphan_tests for p in t["pids"]]
                est_ram = round(sum(t["mem_mb"] for t in orphan_tests), 1)
                if dry_run:
                    results.append({
                        "id": pid_key,
                        "ok": True,
                        "dry_run": True,
                        "count": len(orphan_tests),
                        "pids": all_pids,
                        "freed_ram_mb": est_ram,
                    })
                    total_freed_ram += est_ram
                else:
                    stopped, errs = self._terminate_pids_safely(all_pids, protected)
                    errors.extend(errs)
                    total_procs_stopped += stopped
                    total_freed_ram += est_ram if stopped else 0.0
                    results.append({
                        "id": pid_key,
                        "ok": len(errs) == 0,
                        "count": len(orphan_tests),
                        "processes_stopped": stopped,
                        "freed_ram_mb": est_ram if stopped else 0.0,
                        "errors": errs,
                    })

            elif pid_key == "agy_cli_old_sessions":
                scan = self._scan_agy_cli_old_sessions(policy)
                cli_root_res = (self.home_dir / ".gemini" / "antigravity-cli").resolve()
                removed = 0
                freed = 0
                errs = []
                if dry_run:
                    removed = scan["old_conv_count"] + scan["old_brain_count"]
                    freed = scan["reclaim_bytes"]
                else:
                    for fp in scan["old_conv_files"]:
                        try:
                            resolved = fp.resolve()
                            resolved.relative_to(cli_root_res)
                            sz = fp.lstat().st_size
                            fp.unlink(missing_ok=True)
                            removed += 1
                            freed += sz
                        except Exception as exc:
                            errs.append(f"{fp.name}: {exc}")
                    for dp in scan["old_brain_dirs"]:
                        try:
                            resolved = dp.resolve()
                            resolved.relative_to(cli_root_res)
                            if resolved == cli_root_res:
                                continue
                            sz = _dir_size_bytes(dp)
                            shutil.rmtree(dp)
                            removed += 1
                            freed += sz
                        except Exception as exc:
                            errs.append(f"{dp.name}: {exc}")
                errors.extend(errs)
                total_files_removed += removed
                total_freed_disk += freed
                results.append({
                    "id": pid_key,
                    "ok": len(errs) == 0,
                    "dry_run": dry_run,
                    "items_removed": removed,
                    "freed_disk_bytes": freed,
                    "freed_disk_human": _fmt_bytes(freed),
                    "errors": errs,
                })

            elif pid_key == "ide_oversized_logs_scratch":
                scan = self._scan_ide_oversized_logs_scratch(policy)
                brain_root_res = (self.home_dir / ".gemini" / "antigravity" / "brain").resolve()
                removed = 0
                freed = 0
                errs = []
                if dry_run:
                    removed = len(scan["targets"])
                    freed = scan["reclaim_bytes"]
                else:
                    for item in scan["targets"]:
                        tp = Path(item["path"])
                        try:
                            resolved = tp.resolve()
                            resolved.relative_to(brain_root_res)
                            if resolved == brain_root_res:
                                continue
                            if tp.is_dir() and not tp.is_symlink():
                                shutil.rmtree(tp)
                            else:
                                tp.unlink(missing_ok=True)
                            removed += 1
                            freed += int(item["size_bytes"])
                        except Exception as exc:
                            errs.append(f"{tp.name}: {exc}")
                errors.extend(errs)
                total_files_removed += removed
                total_freed_disk += freed
                results.append({
                    "id": pid_key,
                    "ok": len(errs) == 0,
                    "dry_run": dry_run,
                    "items_removed": removed,
                    "freed_disk_bytes": freed,
                    "freed_disk_human": _fmt_bytes(freed),
                    "errors": errs,
                })

            elif pid_key == "factory_retention":
                if self._retention_runner is None:
                    results.append({"id": pid_key, "ok": True, "skipped": True, "reason": "retention_unavailable"})
                else:
                    try:
                        rep = self._retention_runner(dry_run=dry_run) or {}
                        freed = int(rep.get("freed_bytes") or 0)
                        cnt = (
                            int(rep.get("deleted_log_files_count") or 0)
                            + int(rep.get("truncated_log_files_count") or 0)
                            + len(rep.get("cleaned_worktrees") or [])
                        )
                        total_freed_disk += freed
                        total_files_removed += cnt
                        results.append({
                            "id": pid_key,
                            "ok": bool(rep.get("ok", True)),
                            "dry_run": dry_run,
                            "items_removed": cnt,
                            "freed_disk_bytes": freed,
                            "freed_disk_human": _fmt_bytes(freed),
                        })
                    except Exception as exc:
                        errors.append(f"factory_retention: {exc}")
                        results.append({"id": pid_key, "ok": False, "error": str(exc)})

            elif pid_key == "idle_docker_desktop":
                dock = self._detect_idle_docker(procs)
                if not dock:
                    results.append({"id": pid_key, "ok": True, "skipped": True, "reason": "not_idle_or_has_containers"})
                elif dry_run:
                    total_freed_ram += dock["mem_mb"]
                    results.append({"id": pid_key, "ok": True, "dry_run": True, "freed_ram_mb": dock["mem_mb"]})
                else:
                    ok_q, msg_q = self._quit_app_fn("Docker Desktop")
                    if not ok_q:
                        ok_q, msg_q = self._quit_app_fn("Docker")
                    if ok_q:
                        total_procs_stopped += dock["procs_count"]
                        total_freed_ram += dock["mem_mb"]
                    else:
                        errors.append(f"Docker Desktop: {msg_q}")
                    results.append({
                        "id": pid_key,
                        "ok": ok_q,
                        "message": msg_q,
                        "freed_ram_mb": dock["mem_mb"] if ok_q else 0.0,
                    })

            elif pid_key == "idle_desktop_apps":
                apps = self._detect_idle_desktop_apps(procs)
                if sub_target_clean:
                    apps = [a for a in apps if a["app_name"].lower() == sub_target_clean.lower()]
                if not apps:
                    results.append({"id": pid_key, "ok": True, "skipped": True, "reason": "none_found"})
                elif dry_run:
                    est = round(sum(a["mem_mb"] for a in apps), 1)
                    total_freed_ram += est
                    results.append({"id": pid_key, "ok": True, "dry_run": True, "apps": [a["app_name"] for a in apps], "freed_ram_mb": est})
                else:
                    closed = []
                    errs = []
                    freed_r = 0.0
                    for a in apps:
                        ok_q, msg_q = self._quit_app_fn(a["app_name"])
                        if ok_q:
                            closed.append(a["app_name"])
                            freed_r += a["mem_mb"]
                            total_procs_stopped += a["procs_count"]
                        else:
                            errs.append(f"{a['app_name']}: {msg_q}")
                    errors.extend(errs)
                    total_freed_ram += freed_r
                    results.append({
                        "id": pid_key,
                        "ok": len(errs) == 0,
                        "closed_apps": closed,
                        "freed_ram_mb": round(freed_r, 1),
                        "errors": errs,
                    })

            elif pid_key == "stale_dev_servers":
                devs = self._detect_stale_dev_servers(procs, protected)
                if sub_target_clean:
                    devs = [
                        d for d in devs
                        if str(d["root_pid"]) == sub_target_clean or d["label"].lower() == sub_target_clean.lower()
                    ]
                if not devs:
                    results.append({"id": pid_key, "ok": True, "skipped": True, "reason": "none_found"})
                elif dry_run:
                    est = round(sum(d["mem_mb"] for d in devs), 1)
                    total_freed_ram += est
                    results.append({"id": pid_key, "ok": True, "dry_run": True, "count": len(devs), "freed_ram_mb": est})
                else:
                    stopped_all = 0
                    freed_r = 0.0
                    errs = []
                    for d in devs:
                        if d["kind"] == "local_postgres" and d.get("pg_data_dir"):
                            ok_pg, msg_pg = self._pg_stop_fn(Path(d["pg_data_dir"]))
                            if ok_pg:
                                stopped_all += len(d["pids"])
                                freed_r += d["mem_mb"]
                            else:
                                errs.append(f"{d['label']}: {msg_pg}")
                        else:
                            st_c, st_errs = self._terminate_pids_safely(d["pids"], protected)
                            stopped_all += st_c
                            errs.extend(st_errs)
                            if st_c:
                                freed_r += d["mem_mb"]
                    errors.extend(errs)
                    total_procs_stopped += stopped_all
                    total_freed_ram += freed_r
                    results.append({
                        "id": pid_key,
                        "ok": len(errs) == 0,
                        "processes_stopped": stopped_all,
                        "freed_ram_mb": round(freed_r, 1),
                        "errors": errs,
                    })

            elif pid_key == "heavy_browsers":
                browsers = self._detect_heavy_browsers(procs, la_info)
                if sub_target_clean:
                    browsers = [
                        b for b in browsers
                        if b["label"].lower() == sub_target_clean.lower()
                        or b.get("kind", "").lower() == sub_target_clean.lower()
                        or (b.get("profile") and f"chrome:{b['profile']}".lower() == sub_target_clean.lower())
                    ]
                if not browsers:
                    results.append({"id": pid_key, "ok": True, "skipped": True, "reason": "none_found"})
                elif dry_run:
                    est = round(sum(b["mem_mb"] for b in browsers), 1)
                    total_freed_ram += est
                    results.append({"id": pid_key, "ok": True, "dry_run": True, "count": len(browsers), "freed_ram_mb": est})
                else:
                    freed_r = 0.0
                    errs = []
                    closed = []
                    for b in browsers:
                        if b["kind"] == "safari":
                            ok_q, msg_q = self._quit_app_fn("Safari")
                            if ok_q:
                                closed.append(b["label"])
                                freed_r += b["mem_mb"]
                                total_procs_stopped += b["procs_count"]
                            else:
                                errs.append(f"Safari: {msg_q}")
                        elif b["kind"] == "chrome_profile" and b.get("root_pid"):
                            st_c, st_errs = self._terminate_pids_safely([int(b["root_pid"])], protected)
                            errs.extend(st_errs)
                            if st_c:
                                closed.append(b["label"])
                                freed_r += b["mem_mb"]
                                total_procs_stopped += st_c
                    errors.extend(errs)
                    total_freed_ram += freed_r
                    results.append({
                        "id": pid_key,
                        "ok": len(errs) == 0,
                        "closed": closed,
                        "freed_ram_mb": round(freed_r, 1),
                        "errors": errs,
                    })
            else:
                results.append({"id": pid_key, "ok": False, "error": f"Unknown proposal id: {pid_key}"})

        now_epoch = self._now()
        entry = {
            "executed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "timestamp_epoch": now_epoch,
            "trigger": "dry_run" if dry_run else trigger,
            "mode": mode,
            "proposal_ids": req_ids,
            "freed_ram_mb": round(total_freed_ram, 1),
            "freed_disk_bytes": total_freed_disk,
            "freed_disk_human": _fmt_bytes(total_freed_disk),
            "processes_stopped": total_procs_stopped,
            "files_removed": total_files_removed,
            "errors_count": len(errors),
            "results": results,
        }
        if not dry_run:
            self._record_history(entry)
            self.invalidate_cache()

        return {
            "ok": len(errors) == 0,
            "dry_run": dry_run,
            "trigger": trigger,
            "entry": entry,
            "errors": errors,
        }

    def maybe_run_scheduled_cleanup(self) -> dict[str, Any]:
        """Called periodically by ControlPlaneRuntime maintenance scheduler. Runs ONLY safe_auto rules."""
        policy = self.get_policy()
        if not policy.get("auto_enabled", True):
            return {"ok": True, "skipped": True, "reason": "auto_disabled"}

        interval_sec = int(policy.get("interval_hours", 6)) * 3600
        history = self.get_history(limit=20)
        last_auto = next((h for h in history if h.get("trigger") == "auto"), None)
        now = self._now()
        if last_auto and last_auto.get("timestamp_epoch"):
            elapsed = now - float(last_auto["timestamp_epoch"])
            if elapsed < interval_sec:
                return {
                    "ok": True,
                    "skipped": True,
                    "reason": "interval_not_elapsed",
                    "next_in_minutes": int(round((interval_sec - elapsed) / 60.0)),
                }

        return self.execute_cleanup(
            mode="safe_auto",
            dry_run=False,
            trigger="auto",
            allow_manual=False,
        )
